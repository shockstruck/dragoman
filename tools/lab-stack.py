#!/usr/bin/env python3
"""Does a UniFi Network controller accept the simulated stack? (docs/testing.md, "Stack test")

    python3 tools/lab-stack.py --out DIR

Needs Docker, the agent image `dragoman:lab` (docker build -t dragoman:lab agent/) and requirements-dev.txt. It
starts a throwaway controller with its MongoDB, adopts the simulated switch as a stackable model, first as one
unit (the control) and then as two, changes a port on each unit and records what the controller stored and sent.
A third run repeats the two units with unit 1's MAC the device's own (tools/lab-stack-master.py); the verdict is
about the second, the agent as it is.
.github/workflows/lab-stack.yml runs it on a GitHub-hosted runner; it has nothing to do with a real controller.

The controller's logs hold the database password and are never read. Credentials are made up for the run. What is
collected goes to a private directory, then through tools/sanitize-replies.py into DIR; the report is written from
the scrubbed copies only. Exit 0 with a verdict, 1 when the control run fails and nothing can be concluded.
"""

import argparse
import http.cookiejar
import json
import os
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


def start_sim(folder, mac, units, variant=False):
    env = env_file(folder, "sim.env", {
        "DEVICE_BACKEND": "sim", "DEVICE_MAC": mac, "INFORM_URL": f"http://{CONTROLLER_IP}:8080/inform",
        "DEVICE_STACK_UNITS": str(units), "DEVICE_CFG_HISTORY": "20", **MODEL})
    mount, command = [], []
    if variant:
        mount = ["-v", f"{os.path.join(TOOLS, 'lab-stack-master.py')}:/lab/shim.py:ro"]
        command = ["python", "/lab/shim.py"]
    docker("run", "-d", "--name", SIM, "--network", NETWORK, "--ip", SIM_IP, "--env-file", env,
           "--sysctl", "net.ipv4.ip_unprivileged_port_start=0", "-v", f"{VOLUME}:/state", *mount, AGENT_IMAGE, *command)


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


def settle(api, mac, previous):
    """Wait until a config other than `previous` has arrived and stopped changing."""
    wait_for("a new config", lambda: system_cfg() not in ("", previous), 180)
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


def v2_record(api, mac):
    """What the web UI reads of the device's stack (the v2 device list)."""
    for d in api.call("/v2/api/site/default/device").get("network_devices", []):
        if d.get("mac") == mac:
            return {k: d[k] for k in STACK_FIELDS if k in d}
    return None


def set_ports(api, device, changed):
    """PUT the overrides; returns every answer. The controller refuses a switch that claims no out-of-band port while
    its record holds a config for one, so a refused request is sent again with that list emptied."""
    keys = {(e.get("unit_id"), e["port_idx"]) for e in changed}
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


def run_switch(folder, api, mac, units, network_id, variant=False):
    """Adopt the simulated switch with `units` units, change its ports; returns (what happened, the config texts)."""
    out, cfgs = {"units": units}, {}
    log(f"--- {units} unit(s){', unit 1 with the device MAC' if variant else ''}")
    start_sim(folder, mac, units, variant)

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


def notes(stack, variant, variant_cfgs):
    """Lines under the verdict that do not change it."""
    out = []
    answers = stack.get("override_answers") or []
    if len(answers) > 1 and answers[-1].get("rc") == "ok":
        out.append(f"port settings were refused ({answers[0].get('msg')}) until sent with an empty oob_port_config")
    if variant:
        lacking = missing(variant, variant_cfgs)
        result = "works" if not lacking else "; ".join(lacking) if not variant["adopted"] else \
            "works in part: " + "; ".join(lacking)
        out.append(f"variant, unit 1's stack_table MAC = the device's MAC: {result}")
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
    args = ap.parse_args()
    creds = Secrets()
    with tempfile.TemporaryDirectory() as folder:
        os.chmod(folder, 0o711)   # MongoDB's user reads its init script from here; the files keep their own modes
        try:
            api, version = start_controller(folder, creds)
            make_admin(folder, api, creds)
            network = api.call("/api/s/default/rest/networkconf",
                               {"name": "lab-vlan30", "purpose": "vlan-only", "vlan_enabled": True, "vlan": 30,
                                "enabled": True})
            network_id = network["data"][0]["_id"]
            control = run_switch(folder, api, "02:4e:49:43:00:01", 1, network_id)
            stop_sim(api, "02:4e:49:43:00:01")
            stack = run_switch(folder, api, "02:4e:49:43:00:02", 2, network_id)
            stop_sim(api, "02:4e:49:43:00:02")
            variant = run_switch(folder, api, "02:4e:49:43:00:03", 2, network_id, variant=True)
        except Exception as exc:
            sys.exit(creds.hide(f"the test could not run: {type(exc).__name__}: {exc}"))
        finally:
            for name in (SIM, CONTROLLER, MONGO):
                docker("rm", "-f", "-v", name, check=False)
            docker("volume", "rm", "-f", VOLUME, check=False)
            docker("network", "rm", NETWORK, check=False)
        clean = scrub(folder, args.out, {"control": control, "stack": stack, "variant": variant}, creds)
    code, line = verdict(*clean["control"], *clean["stack"])
    text = report(version, clean, line, notes(clean["stack"][0], *clean["variant"]))
    with open(os.path.join(args.out, "report.md"), "w") as fh:
        fh.write(text)
    print(text)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as fh:
            fh.write(text[:900_000])
    return code


if __name__ == "__main__":
    sys.exit(main())
