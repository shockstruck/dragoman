#!/usr/bin/env python3
"""Does a UniFi Network controller accept the simulated stack? (docs/testing.md, "Stack test")

    python3 tools/lab-stack.py --out DIR [--scenario stack|stack-48]

Needs Docker, the agent image `dragoman:lab` (docker build -t dragoman:lab agent/) and requirements-dev.txt. It
starts a throwaway controller with its MongoDB, adopts the simulated switch as a stackable model, first as one
unit (the control) and then as two, changes a port on each unit and records what the controller stored and sent.
With --scenario stack-48 it asks instead what the controller sends a stack of two 48-port units (docs/testing.md,
"Stack settings"): no control and no verdict, one answer per question.
.github/workflows/lab-stack.yml runs it on a GitHub-hosted runner; it has nothing to do with a real controller.

The controller's logs hold the database password and are never read. Credentials are made up for the run. What is
collected goes to a private directory, then through tools/sanitize-replies.py into DIR; the report is written from
the scrubbed copies only. Exit 0 with a verdict, 1 when the control run fails and nothing can be concluded; with
stack-48, 1 when no switch stack formed.
"""

import argparse
import http.cookiejar
import json
import os
import re
import secrets
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

TOOLS = os.path.dirname(os.path.abspath(__file__))
CONTROLLER_IMAGE = ("lscr.io/linuxserver/unifi-network-application:10.6.109"
                    "@sha256:21db65868209269be91392b8a7267a4d868c8dbfac7e46cb64f1a02afdddb385")
MONGO_IMAGE = "mongo:8.0@sha256:409c6c0c62512e19f2b24460e17d5114ed147d555ef4b782d72c902cb816c81c"
AGENT_IMAGE = "dragoman:lab"
NETWORK, MONGO, CONTROLLER, SIM, VOLUME = "lab-net", "lab-mongo", "lab-unifi", "lab-sim", "lab-sim-state"
SUBNET, CONTROLLER_IP, SIM_IP = "172.30.0.0/24", "172.30.0.10", "172.30.0.20"
BASE = "https://127.0.0.1:8443"

# ECS-24S-PoE, from the controller's device database (/usr/lib/unifi/dl/uidb/uidb.json): it lists the STACKING
# capability, and its 24 copper ports, 4 SFP28 and 2 QSFP28 cages and PoE are what the simulated switch can report.
MODEL = {"DEVICE_MODEL": "USWF004", "DEVICE_MODEL_DISPLAY": "Switch Enterprise Campus 24S PoE",
         "DEVICE_SYSID": str(0xf004), "DEVICE_VERSION": "7.4.119.17363", "DEVICE_COPPER_PORTS": "24",
         "DEVICE_SFP_PORTS": "6", "DEVICE_COPPER_MEDIA": "2P5GE", "DEVICE_COPPER_CAPS": "1048687",
         "DEVICE_COPPER_SPEED": "2500"}
PORTS_PER_UNIT = 30
# ECS-48S-PoE, from the same database: 48 copper ports, 4 SFP28 and 2 QSFP28 cages, STACKING and PoE.
MODEL_48 = {**MODEL, "DEVICE_MODEL": "USWF006", "DEVICE_MODEL_DISPLAY": "Switch Enterprise Campus 48S PoE",
            "DEVICE_SYSID": str(0xf006), "DEVICE_COPPER_PORTS": "48", "DEVICE_COPPER_MEDIA": "GE",
            "DEVICE_COPPER_CAPS": "1048623", "DEVICE_COPPER_SPEED": "1000"}
# (ports each unit reports, of them in cages): 48 and 4 cages first, then every port the model has.
SHAPES = ((52, 4), (54, 6))
QUESTIONS = {
    1: "Does the controller form a stack of two 48-port units?",
    2: "Aggregation across units",
    3: "Aggregation within unit 2",
    4: "Port mirroring",
    5: "VLAN indexes",
    6: "Order of events between adoption and the stack",
    7: "Port overrides by unit",
    8: "Power-cycle of a unit 2 port",
    9: "Two override groups at once",
    10: "An override group beside a lag_groups entry across units",
    11: "Two lag_groups entries across units",
    12: "Two lag_groups entries, each within one unit",
    13: "Settings of an aggregated group",
}
LAG_QUESTIONS = (9, 10, 11, 12, 13)
# The member ports of the groups whose settings question 13 changes.
LAG_SETTING_PORTS = (5, 7, 8)
STACKING = "/v2/api/site/default/stacking"
# One port changed on each unit: (unit_id, port_idx). The control switch has unit 1's only.
CHANGES = ((1, 2), (2, 3))
DEVICE_FIELDS = ("mac", "model", "name", "state", "adopted", "version", "unsupported", "unsupported_reason",
                 "model_incompatible", "upgradable", "cfgversion", "num_port", "total_max_power", "stacking",
                 "stacking_group_id", "stack_table", "stack_unit", "stack_unit_count", "stack_unit_limit",
                 "stack_unit_limit_exceeded", "stack_neighbor_table", "port_overrides", "oob_port_config", "switch_caps")
STACK_FIELDS = ("stacking", "stacking_group_id", "stack_unit_count", "stack_table")
PORT_FIELDS = ("unit_id", "port_idx", "name", "media", "poe_mode", "native_networkconf_id", "forward",
               "tagged_vlan_mgmt")


def log(message):
    print(f"{time.strftime('%H:%M:%S')} {message}", flush=True)


class Secrets:
    def __init__(self):
        self.root, self.db, self.admin = (secrets.token_hex(16) for _ in range(3))

    def hide(self, text):
        for value in (self.root, self.db, self.admin):
            text = text.replace(value, "<secret>")
        return text


def docker(*args, check=True, creds=None):
    r = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=900)
    if check and r.returncode:
        err = r.stderr.strip()[-500:]
        raise RuntimeError(f"docker {args[0]} failed: {creds.hide(err) if creds else err}")
    return r.stdout + (r.stderr if args[0] == "logs" else "")


def private_file(folder, name, text):
    path = os.path.join(folder, name)
    with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as fh:
        fh.write(text)
    return path


def env_file(folder, name, env):
    return private_file(folder, name, "".join(f"{k}={v}\n" for k, v in env.items()))


def wait_for(what, fn, timeout, every=5):
    """fn()'s first true result, or None after `timeout` seconds."""
    end = time.time() + timeout
    while time.time() < end:
        try:
            got = fn()
        except (OSError, ValueError, RuntimeError):
            got = None
        if got:
            return got
        time.sleep(every)
    log(f"gave up waiting for {what} after {timeout} s")
    return None


class API:
    def __init__(self):
        ctx = ssl._create_unverified_context()
        self.opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=ctx),
                                                  urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        self.csrf = None

    def call(self, path, body=None, method=None):
        data = None if body is None else json.dumps(body).encode()
        headers = {"Content-Type": "application/json"}
        if self.csrf:
            headers["X-Csrf-Token"] = self.csrf
        req = urllib.request.Request(BASE + path, data=data, method=method, headers=headers)
        try:
            with self.opener.open(req, timeout=60) as r:
                self.csrf = r.headers.get("X-Csrf-Token") or self.csrf
                raw = r.read()
                return json.loads(raw) if raw.strip() else {}
        except urllib.error.HTTPError as exc:
            return {"meta": {"rc": "error", "http": exc.code, "msg": exc.read()[:300].decode("utf-8", "replace")}}

    def device(self, mac):
        for d in self.call("/api/s/default/stat/device").get("data", []):
            if d.get("mac") == mac:
                return d
        return None


def start_controller(folder, creds):
    docker("network", "create", "--subnet", SUBNET, NETWORK)
    init = private_file(folder, "init-mongo.js", f"""
db.getSiblingDB("admin").createUser({{user: "unifi", pwd: "{creds.db}", roles: ["clusterMonitor",
  {{role: "dbOwner", db: "unifi"}}, {{role: "dbOwner", db: "unifi_stat"}},
  {{role: "dbOwner", db: "unifi_audit"}}, {{role: "dbOwner", db: "unifi_restore"}}]}});
""")
    os.chmod(init, 0o644)   # read inside the container by MongoDB's own user
    env = env_file(folder, "mongo.env", {"MONGO_INITDB_ROOT_USERNAME": "root", "MONGO_INITDB_ROOT_PASSWORD": creds.root})
    log("starting MongoDB")
    docker("run", "-d", "--name", MONGO, "--network", NETWORK, "--env-file", env,
           "-v", f"{init}:/docker-entrypoint-initdb.d/init-mongo.js:ro", MONGO_IMAGE, creds=creds)
    env = env_file(folder, "controller.env", {
        "PUID": "1000", "PGID": "1000", "TZ": "Etc/UTC", "MONGO_USER": "unifi", "MONGO_PASS": creds.db,
        "MONGO_HOST": MONGO, "MONGO_PORT": "27017", "MONGO_DBNAME": "unifi", "MONGO_AUTHSOURCE": "admin",
        "MEM_LIMIT": "2048"})
    log("starting the controller")
    docker("run", "-d", "--name", CONTROLLER, "--network", NETWORK, "--ip", CONTROLLER_IP,
           "-p", "127.0.0.1:8443:8443", "--env-file", env, CONTROLLER_IMAGE, creds=creds)
    api = API()

    def up():
        meta = api.call("/status").get("meta", {})
        return meta if meta.get("up") else None

    status = wait_for("the controller", up, 600)
    if not status:
        raise RuntimeError("the controller did not come up")
    log(f"controller up, version {status.get('server_version')}")
    return api, status.get("server_version")


def make_admin(folder, api, creds):
    """An admin written to MongoDB: on Network 10.6 `add-default-admin` creates nothing (docs/testing.md, "Traps")."""
    from passlib.hash import sha512_crypt
    script = private_file(folder, "admin.js", f"""
db = connect("mongodb://root:{creds.root}@127.0.0.1:27017/admin").getSiblingDB("unifi");
const sites = db.site.find({{name: {{$in: ["super", "default"]}}}}).toArray();
if (sites.length < 2) {{ print("NOSITES"); quit(); }}
const id = new ObjectId();
db.admin.insertOne({{_id: id, name: "lab", email: "lab@example.invalid",
  x_shadow: "{sha512_crypt.using(rounds=5000).hash(creds.admin)}", time_created: Long.fromNumber(Math.floor(Date.now() / 1000)),
  last_site_name: "default"}});
for (const s of sites) db.privilege.insertOne({{admin_id: id.toString(), site_id: s._id.toString(), role: "admin",
  permissions: []}});
print("CREATED");
""")
    os.chmod(script, 0o644)
    docker("cp", script, f"{MONGO}:/tmp/admin.js", creds=creds)

    def create():
        return "CREATED" in docker("exec", MONGO, "mongosh", "--quiet", "--nodb", "/tmp/admin.js", creds=creds)

    if not wait_for("the controller's sites", create, 180):
        raise RuntimeError("no admin could be written to MongoDB")
    login = {"username": "lab", "password": creds.admin}
    first = api.call("/api/login", login).get("meta", {})
    installed = api.call("/api/cmd/system", {"cmd": "set-installed"}).get("meta", {})
    again = api.call("/api/login", login).get("meta", {})
    log(f"login rc={first.get('rc')}, set-installed rc={installed.get('rc')}, login rc={again.get('rc')}")
    if again.get("rc") != "ok":
        raise RuntimeError(f"admin login refused: {creds.hide(str(again))}")


def start_sim(folder, mac, units, model=MODEL, history=20):
    env = env_file(folder, "sim.env", {
        "DEVICE_BACKEND": "sim", "DEVICE_MAC": mac, "INFORM_URL": f"http://{CONTROLLER_IP}:8080/inform",
        "DEVICE_STACK_UNITS": str(units), "DEVICE_CFG_HISTORY": str(history), **model})
    docker("run", "-d", "--name", SIM, "--network", NETWORK, "--ip", SIM_IP, "--env-file", env,
           "--sysctl", "net.ipv4.ip_unprivileged_port_start=0", "-v", f"{VOLUME}:/state", AGENT_IMAGE)


def stop_sim(api, mac):
    docker("rm", "-f", SIM, check=False)
    docker("volume", "rm", "-f", VOLUME, check=False)
    api.call("/api/s/default/cmd/sitemgr", {"cmd": "delete-device", "mac": mac})
    wait_for("the device to be deleted", lambda: api.device(mac) is None, 60)


def system_cfg():
    return docker("exec", SIM, "cat", "/state/system_cfg.txt", check=False)


def record_of(device):
    if not device:
        return None
    out = {k: device[k] for k in DEVICE_FIELDS if k in device}
    out["record_fields"] = sorted(device)
    out["port_table"] = [{k: p[k] for k in PORT_FIELDS if k in p} for p in device.get("port_table", [])]
    return out


def settle(api, mac, previous, timeout=180):
    """Wait until a config other than `previous` has arrived and stopped changing."""
    wait_for("a new config", lambda: system_cfg() not in ("", previous), timeout)
    last = [None]

    def steady():
        now = system_cfg()
        same, last[0] = now == last[0], now
        d = api.device(mac)
        return same and d and d.get("state") == 1

    wait_for("the config to settle", steady, 180, every=20)


def port_override(unit, idx, stacked, network_id):
    entry = {"port_idx": idx, "name": f"lab-u{unit}p{idx}", "forward": "customize",
             "native_networkconf_id": network_id, "tagged_vlan_mgmt": "block_all", "poe_mode": "off"}
    if stacked:
        entry["unit_id"] = unit
    return entry


def v2_device(api, mac):
    for d in api.call("/v2/api/site/default/device").get("network_devices", []):
        if d.get("mac") == mac:
            return d
    return None


def v2_record(api, mac):
    """What the web UI reads of the device's stack (the v2 device list)."""
    d = v2_device(api, mac)
    return None if d is None else {k: d[k] for k in STACK_FIELDS if k in d}


def lag_fields(value, at=""):
    """{path: value} of every field of a record that speaks of aggregation, wherever it sits."""
    out = {}
    if isinstance(value, dict):
        for k, v in value.items():
            path = f"{at}.{k}" if at else k
            if re.search(r"(?<!f)lag|aggregat|lacp|op_mode", k):
                if (k, v) != ("op_mode", "switch"):
                    out[path] = v
            else:
                out.update(lag_fields(v, path))
    elif isinstance(value, list):
        for n, item in enumerate(value):
            port = isinstance(item, dict) and "port_idx" in item
            out.update(lag_fields(item, f"{at}[{item.get('unit_id')}/{item['port_idx']}]" if port else f"{at}[{n}]"))
    return out


def set_ports(api, device, changed, drop=()):
    """PUT the overrides; returns every answer. The controller refuses a switch that claims no out-of-band port while
    its record holds a config for one, so a refused request is sent again with that list emptied."""
    keys = {(e.get("unit_id"), e["port_idx"]) for e in changed} | set(drop)
    kept = [e for e in device.get("port_overrides", []) if (e.get("unit_id"), e.get("port_idx")) not in keys]
    answers = []
    for extra in ({}, {"oob_port_config": []}):
        meta = api.call(f"/api/s/default/rest/device/{device['_id']}", {"port_overrides": kept + changed, **extra},
                        method="PUT").get("meta") or {}
        answers.append({"also_sent": extra, **meta})
        log(f"port overrides{' with ' + json.dumps(extra) if extra else ''}: {meta.get('rc')} {meta.get('msg', '')}")
        if meta.get("rc") == "ok":
            break
    return answers


def adopt(api, mac):
    """Adopt the started switch once it shows as pending; returns what happened."""
    out = {}

    def pending():
        d = api.device(mac)
        return d if d and d.get("state") == 2 and not d.get("adopted") else None

    out["pending"] = bool(wait_for("the device to show as pending", pending, 180))
    if out["pending"]:
        time.sleep(10)
        out["adopt_answer"] = api.call("/api/s/default/cmd/devmgr", {"cmd": "adopt", "mac": mac}).get("meta")

        def connected():
            d = api.device(mac)
            return d if d and d.get("adopted") and d.get("state") == 1 else None

        out["adopted"] = bool(wait_for("adoption", connected, 300))
    else:
        out["adopted"] = False
    return out


def run_switch(folder, api, mac, units, network_id):
    """Adopt the simulated switch with `units` units, change its ports; returns (what happened, the config texts)."""
    out, cfgs = {"units": units}, {}
    log(f"--- {units} unit(s)")
    start_sim(folder, mac, units)

    out.update(adopt(api, mac))
    if out["adopted"]:
        settle(api, mac, "")
        if units > 1:
            wait_for("a switch stack", lambda: api.call("/v2/api/site/default/stacking"), 60)
            settle(api, mac, "")
        cfgs["before"] = system_cfg()
        out["device_adopted"] = record_of(api.device(mac))
        changed = [port_override(u, i, units > 1, network_id) for u, i in CHANGES if u <= units]
        out["override_sent"] = changed
        out["override_answers"] = set_ports(api, api.device(mac), changed)
        out["override_answer"] = out["override_answers"][-1]
        if out["override_answer"].get("rc") == "ok":
            settle(api, mac, cfgs["before"])
        cfgs["after"] = system_cfg()
    out["device"] = record_of(api.device(mac))
    out["v2_device"] = v2_record(api, mac)
    out["switch_stacks"] = api.call("/v2/api/site/default/stacking")
    lines = docker("logs", SIM, check=False).splitlines()
    out["agent_log"] = lines[-200:]
    log(f"pending={out['pending']} adopted={out['adopted']}")
    return out, cfgs


# --- the report, from scrubbed data only --------------------------------------------------------------------------

def cfg_lines(text):
    return [line for line in text.splitlines() if line and not line.startswith("#")]


def added(before, after):
    old = set(cfg_lines(before))
    return [line for line in cfg_lines(after) if line not in old]


def removed(before, after):
    return added(after, before)


def units_of(device):
    """{unit_id: number of ports} in the controller's port table; a switch with no unit_id counts as unit 1."""
    out = {}
    for p in (device or {}).get("port_table", []):
        out[p.get("unit_id", 1)] = out.get(p.get("unit_id", 1), 0) + 1
    return out


def sent_to(unit, port, lines):
    """Whether changed config lines name `port` of `unit`; keys without `stack.` are unit 1's."""
    wanted = f"switch.port.{port}."
    if unit == 1:
        return any(line.startswith((wanted, f"stack.1.{wanted}")) for line in lines)
    return any(line.startswith(f"stack.{unit}.{wanted}") for line in lines)


def stored_override(device, unit, port, stacked):
    for e in (device or {}).get("port_overrides", []):
        if e.get("port_idx") == port and (not stacked or e.get("unit_id") == unit) and e.get("name") == f"lab-u{unit}p{port}":
            return True
    return False


def missing(run, cfgs):
    """What a run lacks, as short sentences; empty when everything asked for happened."""
    if not run["adopted"]:
        return ["not adopted"]
    out, units, device = [], run["units"], run.get("device")
    if (run.get("override_answer") or {}).get("rc") != "ok":
        out.append("the controller refused the port settings")
    stored = units_of(device)
    if stored != {u: PORTS_PER_UNIT for u in range(1, units + 1)}:
        out.append(f"the port table holds {stored or 'no ports'} (unit: ports), not {PORTS_PER_UNIT} on each of {units}")
    if units > 1:
        seen = run.get("v2_device") or {}
        members = ((device or {}).get("stacking") or seen.get("stacking") or {}).get("members") \
            or (device or {}).get("stack_table") or []
        if len(members) != units:
            out.append(f"the device record lists {len(members)} stack member(s), not {units}")
        if not ((device or {}).get("stacking_group_id") or seen.get("stacking_group_id") or run.get("switch_stacks")):
            out.append("the controller made no switch stack of it")
    changed = added(cfgs.get("before", ""), cfgs.get("after", ""))
    for unit, port in CHANGES:
        if unit > units:
            continue
        if not stored_override(device, unit, port, units > 1):
            out.append(f"the setting for unit {unit} port {port} was not stored")
        if not sent_to(unit, port, changed):
            out.append(f"no changed system_cfg line for unit {unit} port {port}")
    return out


def refusal(run):
    device = run.get("device") or {}
    if not run.get("pending"):
        return "the device never showed as pending"
    answer = run.get("adopt_answer") or {}
    parts = [f"adopt answered {answer.get('rc')} {answer.get('msg', '')}".strip(), f"state {device.get('state')}"]
    parts += [f"{k}={device[k]}" for k in ("unsupported_reason", "model_incompatible") if device.get(k)]
    return ", ".join(parts)


def verdict(control, control_cfgs, stack, stack_cfgs):
    """(exit code, verdict line). The control decides whether the stack's result can be read at all."""
    lacking = missing(control, control_cfgs)
    if lacking:
        return 1, "no verdict: the single-unit control failed (" + "; ".join(lacking) + ")"
    if not stack["adopted"]:
        return 0, f"refused: {refusal(stack)}"
    lacking = missing(stack, stack_cfgs)
    if lacking:
        return 0, "works in part: " + "; ".join(lacking)
    return 0, "works"


def block(title, lines):
    return [f"<details><summary>{title} ({len(lines)})</summary>", "", "```", *(lines or ["none"]), "```", "",
            "</details>", ""]


def notes(stack):
    """Lines under the verdict that do not change it."""
    out = []
    answers = stack.get("override_answers") or []
    if len(answers) > 1 and answers[-1].get("rc") == "ok":
        out.append(f"port settings were refused ({answers[0].get('msg')}) until sent with an empty oob_port_config")
    return out


def report(version, runs, line, under=()):
    out = ["# Stack test", "", f"Controller: UniFi Network {version}. Model: {MODEL['DEVICE_MODEL_DISPLAY']} "
           f"(`{MODEL['DEVICE_MODEL']}`).", ""]
    for name, (run, cfgs) in runs.items():
        device = run.get("device") or {}
        before, after = cfgs.get("before", ""), cfgs.get("after", "")
        out += [f"## {name}", "", f"- adopted: {'yes' if run['adopted'] else 'no'} (state {device.get('state')})",
                f"- ports stored (unit: ports): {units_of(device)}",
                f"- stack members: {json.dumps((device.get('stacking') or {}).get('members'))}",
                f"- stack in the v2 device list: {json.dumps(run.get('v2_device'))[:2000]}",
                f"- stacking_group_id: {device.get('stacking_group_id')}",
                f"- switch stacks: {json.dumps(run.get('switch_stacks'))[:1000]}",
                f"- port settings answers: {json.dumps(run.get('override_answers'))}",
                f"- out-of-band port config in the record: {json.dumps(device.get('oob_port_config'))}",
                f"- stored overrides: {json.dumps(device.get('port_overrides'))[:2000]}", ""]
        out += block("system_cfg lines added by the port settings", added(before, after))
        out += block("system_cfg lines removed by them", removed(before, after))
        if run["units"] > 1:
            out += block("system_cfg lines for unit 2", [l for l in cfg_lines(after) if l.startswith("stack.2.")])
            out += block("other system_cfg lines that mention a stack",
                         [l for l in cfg_lines(after) if "stack" in l and not l.startswith("stack.2.")])
        out += block("agent log, last lines", run.get("agent_log", [])[-40:])
    out += ["## Verdict", "", *[f"- note: {n}" for n in under], "", line, ""]
    return "\n".join(out)


# --- what the controller sends a 48-port stack ----------------------------------------------------------------------

def formed(stacks):
    """Whether the v2 API's answer holds a switch stack of two units."""
    return isinstance(stacks, list) and any(len(s.get("units") or []) == 2 for s in stacks)


def accepted(answer):
    """Whether a write was taken: the legacy API's list of attempts, or the v2 API's answer."""
    if isinstance(answer, list) and answer and "also_sent" in answer[-1]:
        return answer[-1].get("rc") == "ok"
    meta = answer.get("meta") if isinstance(answer, dict) else None
    return not meta or meta.get("rc") == "ok"


def messages():
    """The agent's record of every reply but noop, secrets redacted."""
    text = docker("exec", SIM, "cat", "/state/messages.jsonl", check=False)
    return [json.loads(line) for line in text.splitlines() if line.startswith("{")]


def arrivals():
    """Every config so far, oldest first: (when each came, the texts the agent kept)."""
    came = [{k: m.get(k) for k in ("time", "cfgversion_before", "system_cfg_saved")}
            for m in messages() if m.get("system_cfg_saved")]
    names = sorted(docker("exec", SIM, "ls", "/state/cfg", check=False).split())
    return came, {n: docker("exec", SIM, "cat", f"/state/cfg/{n}") for n in names if n.endswith(".txt")}


def adopt_stack(folder, api, out):
    """Question 1: adopt two units of each shape until the controller makes a stack; returns its MAC or None."""
    for n, (ports, cages) in enumerate(SHAPES):
        mac = f"02:4e:49:43:00:{3 + n:02x}"
        log(f"--- 2 units of {ports} ports")
        start_sim(folder, mac, 2, {**MODEL_48, "DEVICE_SFP_PORTS": str(cages)}, history=200)
        attempt = {"ports_per_unit": ports, **adopt(api, mac)}
        out["attempts"].append(attempt)
        if attempt["adopted"]:
            wait_for("a switch stack", lambda: formed(api.call(STACKING)), 120)
            settle(api, mac, "")
        attempt["device"] = record_of(api.device(mac))
        attempt["v2_device"] = v2_record(api, mac)
        attempt["switch_stacks"] = api.call(STACKING)
        attempt["formed"] = attempt["adopted"] and formed(attempt["switch_stacks"])
        if attempt["formed"]:
            return mac
        attempt["agent_log"] = docker("logs", SIM, check=False).splitlines()[-100:]
        stop_sim(api, mac)
    return None


class Steps:
    """One change at a time, each with the config it left behind. A step that fails is recorded, not raised."""

    def __init__(self, api, mac, out, cfgs):
        self.api, self.mac, self.out, self.cfgs = api, mac, out, cfgs
        self.last = "00-adopted"
        cfgs[self.last] = system_cfg()

    def do(self, question, title, action):
        name = f"{len(self.out['steps']) + 1:02d}-q{question}"
        step = {"question": question, "title": title, "before": self.last, "after": name}
        self.out["steps"].append(step)
        log(f"question {question}: {title}")
        before = system_cfg()
        try:
            step["request"], step["answer"] = action()
            if accepted(step["answer"]):
                settle(self.api, self.mac, before, 90)
            device = self.api.device(self.mac) or {}
            step["stored"] = device.get("port_overrides")
            step["switch_stacks"] = self.api.call(STACKING)
            if question in LAG_QUESTIONS:
                step["lag_fields"] = {"device record": lag_fields(device),
                                      "v2 device list": lag_fields(v2_device(self.api, self.mac))}
        except Exception as exc:
            step["error"] = f"{type(exc).__name__}: {exc}"
            log(f"step failed: {step['error']}")
        self.cfgs[name], self.last = system_cfg(), name

    def ports(self, question, title, changed, drop=()):
        def action():
            request = {"call": "PUT /api/s/default/rest/device/<id>", "port_overrides_added": changed,
                       "removed (unit_id, port_idx)": list(drop)}
            return request, set_ports(self.api, self.api.device(self.mac), changed, drop)

        self.do(question, title, action)

    def lags(self, question, title, lag_groups):
        def action():
            stack = self.api.call(STACKING)[0]
            body = {"_id": stack["_id"], "lag_groups": lag_groups}
            path = f"{STACKING}/{stack['_id']}"
            answer = self.api.call(path, body, method="PUT")
            return {"call": f"PUT {STACKING}/<id>", "body": body}, answer

        self.do(question, title, action)

    def power_cycle(self):
        def action():
            def powered():
                return [p["port_idx"] for p in (self.api.device(self.mac) or {}).get("port_table", [])
                        if p.get("unit_id") == 2 and p.get("poe_good")]

            ports = wait_for("a powered port on unit 2", powered, 90)
            if not ports:
                raise RuntimeError("no port of unit 2 reports a powered device")
            body = {"cmd": "power-cycle", "mac": self.mac, "port_idx": ports[0], "unit_id": 2}
            answer = self.api.call("/api/s/default/cmd/devmgr", body)

            def arrived():
                return [m["reply"] for m in messages() if m["reply"].get("cmd") == "power-cycle"]

            self.out["commands"] = wait_for("the command to arrive", arrived, 90) or []
            return {"call": "POST /api/s/default/cmd/devmgr", "body": body}, answer

        self.do(8, "power-cycle a powered port of unit 2", action)


def settings_steps(steps, networks):
    """Questions 2 to 5, 7 and 8, against the formed stack."""
    n30, n40, n50 = networks

    def port(unit, idx, name=None, **fields):
        return {**({} if unit is None else {"unit_id": unit}), "port_idx": idx,
                "name": name or f"lab-u{unit}p{idx}", **fields}

    def vlans(unit, idx, native, *excluded):
        tagged = {"tagged_vlan_mgmt": "custom", "excluded_networkconf_ids": list(excluded)} if excluded \
            else {"tagged_vlan_mgmt": "block_all"}
        return port(unit, idx, forward="customize", native_networkconf_id=native, **tagged)

    def lag(*members):
        return [{"lag_idx": 1, "unit_lags": [{"unit_index": u, "ports": list(p)} for u, p in members]}]

    def aggregate(unit, first):
        return port(unit, first, op_mode="aggregate", aggregate_members=[first, first + 1])

    def mirror(unit, idx, source, **fields):
        return port(unit, idx, op_mode="mirror", mirror_port_idx=source, **fields)

    steps.ports(7, "port 3 of unit 1 and port 3 of unit 2 in one list", [vlans(1, 3, n30), vlans(2, 3, n30)])
    steps.ports(7, "an entry without unit_id, for a port no other entry names",
                [port(None, 6, "lab-nounit6", forward="customize", native_networkconf_id=n30,
                      tagged_vlan_mgmt="block_all")])
    steps.ports(7, "an entry without unit_id beside both units' port 3",
                [port(None, 3, "lab-nounit3", forward="customize", native_networkconf_id=n40,
                      tagged_vlan_mgmt="block_all")])
    steps.ports(5, "different networks on ports of the two units",
                [vlans(1, 11, n30), vlans(2, 11, n50), vlans(1, 12, n40, n50), vlans(2, 12, n40, n30)],
                drop=[(None, 3), (None, 6)])
    steps.lags(2, "one LACP group of port 5 on each unit (the stack's lag_groups)", lag((1, [5]), (2, [5])))
    steps.lags(2, "that group removed", [])
    steps.ports(3, "ports 7 and 8 of unit 2 as a port override", [aggregate(2, 7)])
    steps.ports(3, "that override removed", [], drop=[(2, 7)])
    steps.lags(3, "ports 13 and 14 of unit 2 as the stack's lag_groups", lag((2, [13, 14])))
    steps.lags(3, "that group removed", [])
    steps.ports(4, "unit 2: port 10 mirrors port 9", [mirror(2, 10, 9)])
    steps.ports(4, "that mirror removed", [], drop=[(2, 10)])
    # The override names no unit for the source: mirror_unit_id is a guess, to see whether anything keeps it.
    steps.ports(4, "port 16 of unit 2 mirrors port 15 of unit 1", [mirror(2, 16, 15, mirror_unit_id=1)])
    steps.ports(4, "that mirror removed", [], drop=[(2, 16)])
    steps.power_cycle()


def lag_steps(steps, networks):
    """Whether two aggregation groups can get one number, and who receives a group's VLANs."""
    n30, n40, n50 = networks

    def port(unit, idx, **fields):
        return {"unit_id": unit, "port_idx": idx, "name": f"lab-u{unit}p{idx}", **fields}

    def tagged(native, *excluded):
        return {"forward": "customize", "native_networkconf_id": native, "tagged_vlan_mgmt": "custom",
                "excluded_networkconf_ids": list(excluded)}

    def aggregate(unit, first, **fields):
        return port(unit, first, op_mode="aggregate", aggregate_members=[first, first + 1], **fields)

    def group(idx, *members):
        return {"lag_idx": idx, "unit_lags": [{"unit_index": u, "ports": list(p)} for u, p in members]}

    def across(idx, number=5):
        return group(idx, (1, [number]), (2, [number]))

    def override(question, title, *changed):
        steps.ports(question, title, list(changed))

    def no_override(question, *keys):
        steps.ports(question, "overrides removed: " + ", ".join(f"unit {u} port {i}" for u, i in keys), [],
                    drop=list(keys))

    def lag_groups(question, title, *groups):
        steps.lags(question, title, list(groups))

    old = [(e.get("unit_id"), e["port_idx"]) for e in (steps.api.device(steps.mac) or {}).get("port_overrides", [])]
    steps.ports(9, "every earlier override removed", [], drop=old)

    both = ((1, 3), (2, 7))
    override(9, "override groups on ports 3-4 of unit 1 and 7-8 of unit 2, in one write",
             aggregate(1, 3), aggregate(2, 7))
    no_override(9, *both)
    override(9, "the override group on unit 1 alone", aggregate(1, 3))
    override(9, "then the override group on unit 2, in a second write", aggregate(2, 7))
    no_override(9, *both)

    for idx in (1, 2):
        override(10, f"the override group on unit 2, before lag_idx {idx}", aggregate(2, 7))
        lag_groups(10, f"then a lag_groups entry across units with lag_idx {idx}", across(idx))
        lag_groups(10, "lag_groups emptied")
        no_override(10, (2, 7))
    lag_groups(10, "a lag_groups entry across units with lag_idx 1, first", across(1))
    override(10, "then the override group on unit 2", aggregate(2, 7))
    no_override(10, (2, 7))
    lag_groups(10, "lag_groups emptied")

    lag_groups(11, "lag_groups across units: port 5 of each as lag_idx 1, port 6 of each as lag_idx 2",
               across(1), across(2, 6))
    lag_groups(11, "lag_groups emptied")

    lag_groups(12, "lag_groups: unit 1 ports 13-14 as lag_idx 1, unit 2 ports 13-14 as lag_idx 2",
               group(1, (1, [13, 14])), group(2, (2, [13, 14])))
    lag_groups(12, "lag_groups emptied")

    settings = tagged(n30, n50)
    override(13, "override group on ports 7-8 of unit 2 with a native and a tagged network",
             aggregate(2, 7, **settings))
    no_override(13, (2, 7))
    lag_groups(13, "a lag_groups entry of port 5 on each unit, no settings yet", across(1))
    override(13, "those settings on port 5 of unit 1 only", port(1, 5, **settings))
    steps.ports(13, "those settings on port 5 of unit 2 only", [port(2, 5, **settings)], drop=[(1, 5)])
    override(13, "those settings on port 5 of both units", port(1, 5, **settings), port(2, 5, **settings))
    no_override(13, (1, 5), (2, 5))
    lag_groups(13, "lag_groups emptied")


def run_settings(folder, api, networks):
    """The stack-48 scenario; returns (what happened, the config texts)."""
    out, cfgs = {"attempts": [], "steps": []}, {}
    mac = adopt_stack(folder, api, out)
    if not mac:
        return out, cfgs
    out["arrivals"], history = arrivals()
    cfgs.update({f"arrived-{name[:-4]}": text for name, text in history.items()})
    steps = Steps(api, mac, out, cfgs)
    settings_steps(steps, networks)
    lag_steps(steps, networks)
    out["agent_log"] = docker("logs", SIM, check=False).splitlines()[-200:]
    return out, cfgs


def vlan_indexes(text):
    """{unit: {index: VLAN id}} of a stack's system_cfg."""
    out = {}
    for unit, index, vlan in re.findall(r"^stack\.(\d+)\.switch\.vlan\.(\d+)\.id=(\d+)$", text, re.M):
        out.setdefault(int(unit), {})[int(index)] = int(vlan)
    return out


def lag_lines(text):
    return [l for l in cfg_lines(text) if re.search(r"(?<!f)lag|aggr|lacp|bond|trunk|channel", l)]


def config_shape(text):
    """What tells a config of a formed stack from one before it."""
    lines = cfg_lines(text)
    return {"lines": len(lines), "stack.status": next((l.split("=")[1] for l in lines
                                                        if l.startswith("stack.status=")), None),
            "switch.port. lines without stack.": sum(l.startswith("switch.port.") for l in lines),
            "units": sorted({int(m.group(1)) for l in lines if (m := re.match(r"stack\.(\d+)\.", l))})}


def report_settings(version, run, cfgs):
    out = ["# Stack settings", "", f"Controller: UniFi Network {version}. Model: {MODEL_48['DEVICE_MODEL_DISPLAY']} "
           f"(`{MODEL_48['DEVICE_MODEL']}`), 2 simulated units.", "", f"## 1. {QUESTIONS[1]}", ""]
    for a in run["attempts"]:
        device = a.get("device") or {}
        out += [f"- {a['ports_per_unit']} ports a unit: {'stack formed' if a.get('formed') else 'no stack'}; adopted "
                f"{a['adopted']}, adopt answer {json.dumps(a.get('adopt_answer'))}, ports stored (unit: ports) "
                f"{units_of(device)}",
                f"  - switch stacks: {json.dumps(a.get('switch_stacks'))[:1000]}"]
    out.append("")
    if not any(a.get("formed") for a in run["attempts"]):
        return "\n".join(out + [f"No stack formed: questions 2 to {max(QUESTIONS)} are not determinable.", ""])
    for q in range(2, max(QUESTIONS) + 1):
        out += [f"## {q}. {QUESTIONS[q]}", ""]
        if q == 6:
            out += [f"Configs received from adoption until the stack had settled ({len(run.get('arrivals', []))} "
                    "saves):", ""]
            out += [f"- {c['time']} {c['system_cfg_saved']} (cfgversion before: {c['cfgversion_before']})"
                    for c in run.get("arrivals", [])]
            out.append("")
            for name in sorted(n for n in cfgs if n.startswith("arrived-")):
                out.append(f"- {name}: {json.dumps(config_shape(cfgs[name]))}")
                bare = [l for l in cfg_lines(cfgs[name]) if l.startswith("switch.port.")]
                if bare:
                    out += ["", *block(f"{name}: switch.port. lines without stack.", bare)]
            out.append("")
        for step in (s for s in run["steps"] if s["question"] == q):
            before, after = cfgs.get(step["before"], ""), cfgs.get(step["after"], "")
            result = f"not determinable: {step['error']}" if "error" in step else \
                "accepted" if accepted(step.get("answer")) else "refused"
            out += [f"### {step['title']}: {result}", "",
                    f"- request: `{json.dumps(step.get('request'))}`",
                    f"- answer: `{json.dumps(step.get('answer'))[:1500]}`",
                    f"- stored port overrides: `{json.dumps(step.get('stored'))}`",
                    f"- switch stacks: `{json.dumps(step.get('switch_stacks'))[:None if q in LAG_QUESTIONS else 1500]}`",
                    ""]
            if q in LAG_QUESTIONS:
                out += [f"- aggregation fields: `{json.dumps(step.get('lag_fields'))}`", ""]
                out += block("system_cfg lines about aggregation", lag_lines(after))
            if q == 13:
                ports = "|".join(map(str, LAG_SETTING_PORTS))
                out += [f"- VLAN index to id, by unit: `{json.dumps(vlan_indexes(after))}`", ""]
                out += block("system_cfg lines of the groups' ports",
                             [l for l in cfg_lines(after) if re.search(rf"\.port\.({ports})\.", l)])
            if q == 5:
                out += [f"- VLAN index to id, by unit: `{json.dumps(vlan_indexes(after))}`", ""]
                out += block("VLAN membership of ports 11 and 12",
                             [l for l in cfg_lines(after) if re.search(r"\.vlan\.\d+\.port\.1[12]\.", l)])
            out += block("system_cfg lines added", added(before, after))
            out += block("system_cfg lines removed", removed(before, after))
        if q == 8:
            out += ["Commands as they reached the agent:", "",
                    *[f"- `{json.dumps(c)}`" for c in run.get("commands", [])], ""]
    return "\n".join(out)


def scrub(folder, out_dir, runs, creds):
    """The collected data through tools/sanitize-replies.py into out_dir; returns the scrubbed copy of `runs`."""
    raw = os.path.join(folder, "raw")
    os.makedirs(raw, mode=0o700)
    files = []
    for name, (run, cfgs) in runs.items():
        files.append(private_file(raw, f"{name}.json", json.dumps(run)))
        files += [private_file(raw, f"{name}-system_cfg-{when}.txt", text) for when, text in cfgs.items()]
    os.makedirs(out_dir, exist_ok=True)
    subprocess.run([sys.executable, "-I", os.path.join(TOOLS, "sanitize-replies.py"), "--out", out_dir, *files],
                   check=True)

    def read(path):
        with open(path) as fh:
            text = fh.read()
        if creds.hide(text) != text:
            raise RuntimeError("a run credential survived scrubbing; nothing is kept")
        return text

    clean = {}
    try:
        for name, (_, cfgs) in runs.items():
            clean[name] = (json.loads(read(os.path.join(out_dir, f"{name}.json"))),
                           {when: read(os.path.join(out_dir, f"{name}-system_cfg-{when}.txt")) for when in cfgs})
    except RuntimeError:
        for path in files:
            os.remove(os.path.join(out_dir, os.path.basename(path)))
        raise
    return clean


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--out", required=True)
    ap.add_argument("--scenario", choices=("stack", "stack-48"), default="stack")
    args = ap.parse_args()
    creds = Secrets()
    with tempfile.TemporaryDirectory() as folder:
        os.chmod(folder, 0o711)   # MongoDB's user reads its init script from here; the files keep their own modes
        try:
            api, version = start_controller(folder, creds)
            make_admin(folder, api, creds)
            def network(vlan):
                made = api.call("/api/s/default/rest/networkconf",
                                {"name": f"lab-vlan{vlan}", "purpose": "vlan-only", "vlan_enabled": True, "vlan": vlan,
                                 "enabled": True})
                return made["data"][0]["_id"]

            network_id = network(30)
            if args.scenario == "stack-48":
                runs = {"stack48": run_settings(folder, api, (network_id, network(40), network(50)))}
            else:
                control = run_switch(folder, api, "02:4e:49:43:00:01", 1, network_id)
                stop_sim(api, "02:4e:49:43:00:01")
                runs = {"control": control,
                        "stack": run_switch(folder, api, "02:4e:49:43:00:02", 2, network_id)}
        except Exception as exc:
            sys.exit(creds.hide(f"the test could not run: {type(exc).__name__}: {exc}"))
        finally:
            for name in (SIM, CONTROLLER, MONGO):
                docker("rm", "-f", "-v", name, check=False)
            docker("volume", "rm", "-f", VOLUME, check=False)
            docker("network", "rm", NETWORK, check=False)
        clean = scrub(folder, args.out, runs, creds)
    if args.scenario == "stack-48":
        run, cfgs = clean["stack48"]
        code = 0 if any(a.get("formed") for a in run["attempts"]) else 1
        text = report_settings(version, run, cfgs)
    else:
        code, line = verdict(*clean["control"], *clean["stack"])
        text = report(version, clean, line, notes(clean["stack"][0]))
    with open(os.path.join(args.out, "report.md"), "w") as fh:
        fh.write(text)
    print(text)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as fh:
            fh.write(text[:900_000])
    return code


if __name__ == "__main__":
    sys.exit(main())
