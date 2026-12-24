#!/usr/bin/env python3
"""The agent: a UniFi switch as far as the controller can tell (README.md).

It speaks the inform protocol (inform.py) like a real switch: it reports in with the default key until the
controller adopts it, takes the authkey and config the controller sends (setparam), then keeps reporting what its
backend reads: made-up but plausible port counters from the simulated switch here, a real switch's from
cisco.py, routeros.py, swos.py, tplink.py, horaco.py, junos.py, fastiron.py, edgeswitch.py or snmp.py (DEVICE_BACKEND). This
module itself touches no hardware.

The payload copies the fields a real USW-Pro-24-PoE sends (captured from a live switch and decoded with
tools/decode-pcap.py); every identifying value is invented. State (key, cfgversion, the controller's
config texts) lives in STATE_DIR so an adoption survives a restart. Logs show message types and sizes only,
never a key or a config text.
"""

import http.client
import json
import logging
import os
import random
import re
import signal
import socket
import sys
import threading
import time
import urllib.error
import urllib.request

import settings
if __name__ == "__main__":
    # As a container's PID 1 the agent would ignore SIGTERM (PID 1 has no default action), and docker stop would wait
    # out its timeout and kill it; exiting at once is no worse than that kill.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    # Before the agent's own modules: some read their settings at import (settings.py, docs/deploy.md).
    settings.check_or_exit()

from backend import Backend, poe_fields
import capabilities
import cisco_lagmirror as lagmirror
import identity
import inform
import lifecycle
import mactimes
import oneoff
import rates
import sshd
from devauth import DeviceAuth
from redact import redact, redact_text

INFORM_URL = os.environ.get("INFORM_URL", "http://controller:8080/inform")
STATE_DIR = os.environ.get("STATE_DIR", "/state")
MAC = os.environ.get("DEVICE_MAC", "02:4e:49:43:00:01").lower()     # locally administered, "NIC"
MODEL = os.environ.get("DEVICE_MODEL", "US24PRO")
MODEL_DISPLAY = os.environ.get("DEVICE_MODEL_DISPLAY", "USW-Pro-24-PoE")
VERSION = os.environ.get("DEVICE_VERSION", "8.0.8.17876")
HOSTNAME = os.environ.get("DEVICE_HOSTNAME", "lab-sw01")
SYSID = int(os.environ.get("DEVICE_SYSID", "0")) or None   # the catalog's systemIdHexadecimal, as a number
# Port layout: copper ports first, then SFP+ cages; the last cage is the uplink. The copper defaults are a
# gigabit US24PRO port; a 2.5G port as a real USW Flex 2.5G reports it is media 2P5GE, caps 1048687, 2500.
COPPER_PORTS = int(os.environ.get("DEVICE_COPPER_PORTS", "24"))
SFP_PORTS = int(os.environ.get("DEVICE_SFP_PORTS", "2"))
COPPER_MEDIA = os.environ.get("DEVICE_COPPER_MEDIA", "GE")
COPPER_CAPS = int(os.environ.get("DEVICE_COPPER_CAPS", "1048623"))
COPPER_SPEED = int(os.environ.get("DEVICE_COPPER_SPEED", "1000"))
NUM_PORTS = COPPER_PORTS + SFP_PORTS
# PoE on the first DEVICE_POE_PORTS copper ports (default all; 0 for none), each with the poe_caps bits DEVICE_POE_CAPS
# (default 35: 802.3af, at and bt type 3, as a USW Pro 24 PoE port), DEVICE_POE_BUDGET watts in all (default 400), and
# DEVICE_POE_CYCLE seconds without power for a power-cycle (default 5).
POE_PORTS = min(int(os.environ.get("DEVICE_POE_PORTS", str(COPPER_PORTS))), COPPER_PORTS)
POE_CAPS = int(os.environ.get("DEVICE_POE_CAPS", "35"))
POE_BUDGET = int(os.environ.get("DEVICE_POE_BUDGET", "400"))
POE_CYCLE = float(os.environ.get("DEVICE_POE_CYCLE", "5"))
CLIENTS = int(os.environ.get("DEVICE_CLIENTS", "0"))   # made-up clients (02:00:00:...) on the simulated ports
# Experiment (docs/protocol.md, "Stacking"): 2-4 makes the simulated switch a stack of that many units, each with the
# port layout above. 1 is an ordinary switch.
STACK_UNITS = int(os.environ.get("DEVICE_STACK_UNITS", "1"))
# What the simulated switch claims (capabilities.FEATURES): by default what the Catalyst backend honours, so the
# controller sends the lab the same settings it sends a Catalyst. It configures nothing either way.
SIM_FEATURES = [f for f in os.environ.get("DEVICE_FEATURES", ",".join(
    ("device-ssh", "stp", "stp-bpdu-guard", "stp-auto-edge", "storm-control", "storm-control-percent", "isolation",
     "port-security", "lacp", "jumbo", "dhcp-snooping", "igmp-snooping", "igmp-snooping-advanced", "vlan-access",
     "vlan-tagging", "lldp-med", "egress-rate-limit", "loop-protection", "dot1x", "l3-routing",
     "acl-ip"))).split(",") if f]
FLAGS = inform.ENCRYPTED | inform.GCM | inform.ZLIB
# Whether a run of empty-body HTTP 400s on the adopted key is acted on as a Forget (lifecycle.py).
FORGET_ON_REJECT = os.environ.get("DEVICE_FORGET_ON_REJECT", "0") == "1"
CFG_HISTORY = int(os.environ.get("DEVICE_CFG_HISTORY", "0"))   # past config texts kept under cfg/, secrets redacted
MESSAGE_LOG_MAX = 4 << 20   # bytes: a fuller messages.jsonl becomes messages.jsonl.1, replacing the older one
BEAT_EVERY = 30             # seconds between heartbeats while the loop waits (an accepted upgrade's silence)
ANSWER_DEADLINE = 30        # seconds an inform may take in all, however slowly its answer trickles in
MAX_INTERVAL = 300          # seconds: the longest wait a controller's noop can ask for

log = logging.getLogger("dragoman")
STATE_FILE = os.path.join(STATE_DIR, "state.json")
BOOT = time.time()
DEVICE = oneoff.Device(VERSION)   # locate flag, pretended upgrades
AUTH = DeviceAuth()               # the SSH login: factory until the controller's config names the site's
LEARN = mactimes.LearnTimes()     # MAC learn times; main() gives it its file in STATE_DIR
RATES = rates.Rates()             # per-port byte rates
REJECTED = lifecycle.RejectedKey(act=FORGET_ON_REJECT)


def load_state():
    """The saved state, or a new device's when there is none. A state file that cannot be read stops the agent
    instead of starting it unadopted: falling back would silently drop an adoption (as pins.json does, pin.py)."""
    try:
        with open(STATE_FILE) as fh:
            state = json.load(fh)
    except FileNotFoundError:
        return {"authkey": inform.DEFAULT_KEY, "cfgversion": "?", "adopted": False, "inform_url": INFORM_URL}
    except (OSError, ValueError) as exc:
        raise SystemExit(f"{STATE_FILE} unreadable ({exc}); fix or delete it (deleting it forgets the adoption)")
    if not isinstance(state, dict) or not inform.valid_key(state.get("authkey")):
        raise SystemExit(f"{STATE_FILE} holds no valid authkey; fix or delete it (deleting it forgets the adoption)")
    return state


def save_state(state):
    tmp = STATE_FILE + ".tmp"
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as fh:
        json.dump(state, fh, indent=1)
    os.replace(tmp, STATE_FILE)


def save_text(name, text):
    """Written whole (a temporary file, then a rename): a stop in the middle leaves the previous text."""
    path = os.path.join(STATE_DIR, name)
    with open(os.open(path + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as fh:
        fh.write(text)
    os.replace(path + ".tmp", path)


def kv(text):
    """key=value lines of a UniFi config text."""
    out = {}
    for line in text.splitlines():
        key, sep, value = line.partition("=")
        if sep:
            out[key.strip()] = value.strip()
    return out


def stack_settings(cfg_kv, units):
    """{unit_id: {key: value}} from a parsed system_cfg: `stack.N.` keys are unit N's, without the prefix. Keys
    without one are taken as unit 1's (assumed), which its `stack.1.` keys override."""
    out = {unit: {} for unit in range(1, units + 1)}
    out[1].update({k: v for k, v in cfg_kv.items() if not k.startswith("stack.")})
    for key, value in cfg_kv.items():
        m = re.fullmatch(r"stack\.(\d+)\.(.+)", key)
        if m and int(m.group(1)) in out:
            out[int(m.group(1))][m.group(2)] = value
    return out


class Ports(Backend):
    """The simulated backend: made-up traffic, a few ports 'connected', counters that only ever grow, and PoE on
    the copper ports with made-up powered devices (backend.py has the contract; cisco.CiscoBackend is the
    real-hardware one, DEVICE_BACKEND=cisco). It configures nothing but its PoE, whose effects it reports: a port
    whose powered device loses power goes down.

    With DEVICE_STACK_UNITS above 1 its ports are numbered through the whole stack here (unit 2's first port follows
    unit 1's last); stack_inform() turns them into unit_id and port_idx."""

    features = frozenset(SIM_FEATURES)
    # Counts are sent only for claimed features (capabilities.LIMITS); the layer 3 and ACL ones are a USW Pro
    # Aggregation's for L3 and the Catalyst backend's for ACL rules.
    limits = {"max_aggregate_sessions": NUM_PORTS // 2, "max_mirror_sessions": 1, "max_vlan_count": 1000,
              "max_l3_intf": 64, "max_static_routes": 256, "max_custom_ip_acls": 64, "max_custom_mac_acls": 64,
              "max_qos_profiles": 8, "max_class_maps": 64}

    def apply(self, system_cfg):
        # No hardware to configure, but aggregation is reported back as a real switch does, and PoE is honoured.
        if self.stack_units > 1:
            system_cfg = self._stack_cfg(system_cfg)
        self.lags = lagmirror.lags(lagmirror.ports_from_text(system_cfg))
        return self.apply_poe(kv(system_cfg))

    def _stack_cfg(self, system_cfg):
        """A stack's system_cfg as one unit's would read, port numbers running through the stack."""
        cfg = kv(system_cfg)
        units = stack_settings(cfg, self.stack_units)
        for unit, settings in units.items():
            if any(k.startswith(f"stack.{unit}.") for k in cfg):
                # Only port and stacking settings: a unit's other keys may be anything a switch's config holds.
                shown = "\n".join(f"{k}={v}" for k, v in settings.items()
                                  if k.startswith(("switch.port.", "switch.stacking.")))
                log.info("stack unit %d: %d settings; %s", unit, len(settings),
                         redact_text(shown).replace("\n", ", ") or "none for its ports")
        flat = []
        for unit, settings in units.items():
            for key, value in settings.items():
                m = re.fullmatch(r"switch\.port\.(\d+)\.(.+)", key)
                if m and 1 <= int(m.group(1)) <= NUM_PORTS:
                    flat.append(f"switch.port.{(unit - 1) * NUM_PORTS + int(m.group(1))}.{m.group(2)}={value}")
        return "\n".join(flat)

    def place(self, port):
        """(unit_id, port_idx) of a port numbered through the stack."""
        unit, idx = divmod(port - 1, NUM_PORTS)
        return unit + 1, idx + 1

    def _name(self, port):
        return "%d/%d" % self.place(port) if self.stack_units > 1 else str(port)

    def stack_port(self, port, unit_id):
        """A command's port and optional unit_id (absent: unit 1, assumed) as a port number through the stack, or
        None when the stack has no such port. An ordinary switch ignores unit_id."""
        if self.stack_units == 1:
            return port
        try:
            unit = 1 if unit_id is None else int(unit_id)
        except (TypeError, ValueError):
            return None
        if not (1 <= unit <= self.stack_units and 1 <= port <= NUM_PORTS):
            return None
        return (unit - 1) * NUM_PORTS + port

    def capabilities(self):
        fields = super().capabilities()
        return capabilities.stack_claim(fields) if self.stack_units > 1 else fields

    def __init__(self):
        rnd = random.Random(MAC)
        self.stack_units = STACK_UNITS
        if self.stack_units > 1:
            self.limits = {**self.limits, "max_aggregate_sessions":
                           min(NUM_PORTS // 2 * self.stack_units, capabilities.STACK_MAX_AGGREGATES)}
        ports = range(1, NUM_PORTS * self.stack_units + 1)
        copper_ports = [i for i in ports if self.place(i)[1] <= COPPER_PORTS]
        self.up = {i for i in copper_ports if rnd.random() < 0.4} | {NUM_PORTS}
        # Powered devices: half the connected copper ports, each with a class and a steady draw in watts.
        self.pd = {i: (rnd.choice((3, 4)), rnd.uniform(4, 12)) for i in sorted(self.up)
                   if self.place(i)[1] <= POE_PORTS and rnd.random() < 0.5}
        self.poe_mode = {i: "auto" for i in ports if self.place(i)[1] <= POE_PORTS}
        self.cycling = {}   # port -> when its power comes back after a power-cycle
        self.rate = {i: rnd.randint(2_000, 4_000_000) for i in ports}
        self.counters = {i: [0, 0, 0, 0] for i in self.rate}  # rx_bytes, tx_bytes, rx_packets, tx_packets
        self.last = time.time()
        self.lags = {}
        # DEVICE_CLIENTS made-up client MACs, spread over the connected copper ports (learn times: mactimes.py).
        copper = sorted(p for p in self.up if self.place(p)[1] <= COPPER_PORTS) or [1]
        self.clients = {}
        for n in range(CLIENTS):
            self.clients.setdefault(copper[n % len(copper)], []).append(f"02:00:00:{n >> 8 & 0xff:02x}:{n & 0xff:02x}:01")

    # --- PoE (backend.Backend's hooks) ---
    def poe_ports(self):
        return {i: POE_CAPS for i in self.poe_mode}

    def unit_poe_budget(self):
        return POE_BUDGET if POE_PORTS else 0

    def poe_budget(self):
        return self.unit_poe_budget() * self.stack_units

    def set_poe_mode(self, port, mode):
        if self.poe_mode.get(port) != mode:
            log.info("PoE port %s: %s -> %s", self._name(port), self.poe_mode.get(port), mode)
        self.poe_mode[port] = mode
        return True

    def power_cycle(self, port):
        if port not in self.poe_mode:
            log.info("power-cycle port %s: not a PoE port", self._name(port))
            return
        if self.poe_mode[port] == "off":
            log.info("power-cycle port %s: PoE is off there; nothing to cycle", self._name(port))
            return
        log.info("power-cycle port %s: power off for %g s", self._name(port), POE_CYCLE)
        self.cycling[port] = time.time() + POE_CYCLE

    def _powered(self):
        """{port: watts} for the powered devices that get power now: mode on, not in a power cycle, and within the
        budget by their steady draw, lower port numbers first (as a real switch's default priority). Each unit of a
        stack has its own budget."""
        now = time.time()
        out, left = {}, {}
        for port, (_, watts) in sorted(self.pd.items()):
            unit = self.place(port)[0]
            spare = left.get(unit, self.unit_poe_budget())
            if self.poe_mode.get(port, "off") == "off" or self.cycling.get(port, 0) > now or watts > spare:
                continue
            out[port], left[unit] = watts, spare - watts
        return out

    def system(self):
        return {"cpu": f"{random.uniform(5, 15):.1f}", "mem_total": 134217728, "mem_used": 52428800,
                "loadavg": {"loadavg_1": "0.30", "loadavg_5": "0.25", "loadavg_15": "0.20"}}

    def poe_status(self):
        powered = self._powered()
        out = {}
        for port, mode in self.poe_mode.items():
            watts = powered[port] * random.uniform(0.97, 1.03) if port in powered else None
            volts = (24.0 if mode == "pasv24" else 53.6) if watts else 0.0
            out[port] = {"poe_mode": mode, "poe_enable": watts is not None, "poe_good": watts is not None,
                         "poe_class": f"Class {self.pd[port][0]}" if watts is not None else "Unknown",
                         "poe_power": f"{watts or 0:.2f}", "poe_voltage": f"{volts:.2f}",
                         "poe_current": f"{1000 * watts / volts:.2f}" if watts else "0.00"}
        return out

    def _link(self, powered):
        """Connected ports now: a port whose powered device has no power is down."""
        return {i for i in self.up if i not in self.pd or i in powered}

    def tick(self):
        now = time.time()
        dt, self.last = now - self.last, now
        for i in self._link(self._powered()):
            rx = int(self.rate[i] * dt * random.uniform(0.5, 1.5))
            tx = int(self.rate[i] * dt * random.uniform(0.3, 1.2))
            c = self.counters[i]
            c[0] += rx; c[1] += tx; c[2] += rx // 800 + 1; c[3] += tx // 800 + 1

    def table(self):
        rows = []
        link = self._link(self._powered())
        for i in self.rate:
            sfp = self.place(i)[1] > COPPER_PORTS
            up = i in link
            rx_b, tx_b, rx_p, tx_p = self.counters[i]
            row = {
                "port_idx": i, "enable": True, "up": up, "media": "SFP+" if sfp else COPPER_MEDIA,
                "speed": (10000 if sfp else COPPER_SPEED) if up else 0, "full_duplex": True, "autoneg": not sfp,
                "speed_caps": 1048928 if sfp else COPPER_CAPS, "port_caps": 0, "is_uplink": i == NUM_PORTS,
                "flowctrl_rx": False, "flowctrl_tx": False, "jumbo": False, "anomalies": 0,
                "dot1x_mode": "unknown", "dot1x_status": "disabled", "link_down_count": 0,
                "rx_bytes": rx_b, "tx_bytes": tx_b, "rx_packets": rx_p, "tx_packets": tx_p,
                "rx_broadcast": rx_p // 200, "tx_broadcast": tx_p // 150, "rx_multicast": rx_p // 50,
                "tx_multicast": tx_p // 40, "rx_dropped": 0, "tx_dropped": 0, "rx_errors": 0, "tx_errors": 0,
                "stp_edge_port": not sfp, "stp_pathcost": (2000 if sfp else 20000) if up else 0,
                "stp_role": "designated" if up else "disabled", "stp_state": "forwarding" if up else "disabled",
                "stp_state_change_count": [{"change_count": 0, "mst": 0}],
                "mac_table": [{"mac": m, "vlan": 1, "static": False, "age": random.randint(0, 20)}
                              for m in self.clients.get(i, []) if up],
                "mac_table_count": len(self.clients.get(i, [])) if up else 0,
            }
            if sfp:
                row["sfp_found"] = up
            rows.append(row)
        return lagmirror.annotate(rows, self.lags)


def satisfaction(row):
    """(satisfaction, satisfaction_reason) as a UniFi switch scores a port, up or down: 100, less 10 (reason bit 1)
    once it has dropped packets, less 15 (bit 2) once it has counted errors. From disunified's sample of 30 switches
    (MIT; NOTICE), confirmed on a USW-Pro-24-PoE on Network 11.2 (down ports 100 or 90, up ports 100, 90 and 75)."""
    score, reason = 100, 0
    if row.get("rx_dropped", 0) + row.get("tx_dropped", 0) > 0:
        score, reason = score - 10, reason | 1
    if row.get("rx_errors", 0) + row.get("tx_errors", 0) > 0:
        score, reason = score - 15, reason | 2
    return score, reason


def device_satisfaction(table):
    """The switch's own score: the mean of its ports in use, 100 with none."""
    scores = [row["satisfaction"] for row in table if row.get("up")]
    return round(sum(scores) / len(scores)) if scores else 100


def with_environment(body, env):
    """Overlay what a backend really reads (temperature, fan, supply budget); a None value drops the made-up field."""
    body.update({k: v for k, v in env.items() if v is not None})
    for k in [k for k, v in env.items() if v is None]:
        body.pop(k, None)
    return body


def stack_inform(body, ports):
    """Turn a simulated stack's inform into UniFi's stack format: one inform, a stack_table row per unit, and every
    port row's unit_id with port_idx from 1 on each unit (docs/protocol.md, "Stacking": an experiment). Unit 1 is the
    device itself, with its MAC and serial: Network 10.6.109 made no switch stack of a unit 1 with another MAC."""
    table = []
    for unit in range(1, ports.stack_units + 1):
        used = sum(float(r.get("poe_power") or 0) for r in body["port_table"] if ports.place(r["port_idx"])[0] == unit)
        mac = MAC if unit == 1 else f"02:53:{MAC[9:]}:{unit:02x}"   # units 2 up: made up, locally administered
        entry = {"unit_id": unit, "role": {1: "controller", 2: "backup"}.get(unit, "member"), "mac": mac,
                 "serial": mac.replace(":", "").upper(), "version": body["version"],
                 "total_max_power": ports.unit_poe_budget()}
        if used:
            entry["poe_power_used"] = f"{used:.2f}"
        table.append(entry)
    for row in body["port_table"]:
        row["unit_id"], row["port_idx"] = ports.place(row["port_idx"])
        if "aggregated_by" in row:
            row["aggregated_by"] = ports.place(row["aggregated_by"])[1]
    body.update(stack_unit=1, stack_table=table, stack_neighbor_table=[])
    return body


def payload(state, ports, ip):
    now = time.time()
    table = RATES.apply(LEARN.apply(ports.table(), now), now, stale=getattr(ports, "table_stale", False))
    for row in table:
        row["satisfaction"], row["satisfaction_reason"] = satisfaction(row)
    poe_used = poe_fields(ports, table)   # port_poe, poe_caps and readings from the backend's PoE hooks
    real = ports.system()
    uptime = DEVICE.uptime(real.get("uptime", int(now - BOOT)), now)
    stats, percent = dict(real.get("loadavg", {})), {"uptime": str(uptime)}   # only what the backend knows
    if real.get("mem_total"):
        stats.update(mem_total=real["mem_total"], mem_used=real["mem_used"], mem_buffer=0)
        percent["mem"] = f"{100 * real['mem_used'] / real['mem_total']:.1f}"
    if real.get("cpu"):
        percent["cpu"] = real["cpu"]
    adopted = state["adopted"]
    serial = MAC.replace(":", "").upper()
    caps = caps_fields(ports)
    if "switch_caps" in caps:   # a real switch names what it cannot do, with a 0
        caps["switch_caps"] = {**dict.fromkeys(identity.NO_LIMITS, 0), **caps["switch_caps"]}
    body = with_environment({
        "mac": MAC, "serial": serial, "model": MODEL, "model_display": MODEL_DISPLAY,
        "version": DEVICE.version(state),
        # The controller refuses a hostname in inform_url ("invalid inform_ip", HTTP 400): report an IP literal.
        "hostname": HOSTNAME, "ip": ip, "netmask": "255.255.255.0",
        "inform_url": lifecycle.ip_literal(state["inform_url"]),
        # State 2 once adopted, as in every real inform we have (docs/protocol.md, "Adoption").
        "default": not adopted, "state": 2 if adopted else 1, "discovery_response": False,
        **lifecycle.ConfigApply(state).report(),   # cfgversion (only what was applied), commit_errors
        **identity.fields(MODEL),   # bootloader, board revision, manufacturer: a real one's, or a guess
        **identity.common(MAC, ip, now, uptime),
        # With DEVICE_IP the container's own network is not the one the controller sees.
        **({} if os.environ.get("DEVICE_IP") else identity.network()),
        "satisfaction": device_satisfaction(table), "satisfaction_reason": 0,
        **({"sysid": SYSID} if SYSID else {}),
        "uptime": uptime, "time": int(now), "time_ms": int((now % 1) * 1000),
        "inform_min_interval": 15, "uplink": "eth0", "isolated": False, "internet": True,
        "has_fan": True, "fan_level": 40, "has_temperature": True, "general_temperature": 41,
        "has_speaker": False, "has_eth1": False, "overheating": False, "locating": DEVICE.locating,
        "dualboot": True,
        "total_max_power": ports.poe_budget(), "poe_power_used": f"{poe_used:.2f}", "stp_priority": 32768,
        "root_switch": MAC, "port_table": table, "lldp_table": ports.lldp(),
        "if_table": [{"name": "eth0", "mac": MAC, "ip": ip, "netmask": "255.255.255.0", "up": True,
                      "full_duplex": True, "num_port": len(table),
                      "speed": next((p["speed"] for p in table if p.get("is_uplink") and p.get("speed")), 1000),
                      **identity.counters()}],
        **({"sys_stats": stats} if stats else {}), "system-stats": percent,
        **caps,
    }, ports.environment())
    return stack_inform(body, ports) if getattr(ports, "stack_units", 1) in range(2, 5) else body


def caps_fields(ports):
    """Capability claims for what the backend really does (backend.Backend.capabilities). No udapi_version or
    udapi_caps: the agent runs no UDAPI config plane, and Network 10.6.109 stores the claims without them
    (docs/protocol.md)."""
    return ports.capabilities()


def local_ip():
    if os.environ.get("DEVICE_IP"):   # an address published for the agent, when the controller is outside Docker
        return os.environ["DEVICE_IP"]
    host = INFORM_URL.split("//", 1)[1].split("/", 1)[0].split(":")[0]
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.connect((host, 8080))
        return s.getsockname()[0]


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """A 30x answer to an inform is an error, never followed: only the controller's own mgmt_cfg or set-adopt moves
    the agent to another inform URL."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _capturing(base, socks):
    """`base` (an http.client connection class) that puts its socket in `socks` once connected."""
    class Conn(base):
        def connect(self):
            super().connect()
            socks.append(self.sock)
    return Conn


def opener(socks):
    class HTTP(urllib.request.HTTPHandler):
        def http_open(self, req):
            return self.do_open(_capturing(http.client.HTTPConnection, socks), req)

    class HTTPS(urllib.request.HTTPSHandler):
        def https_open(self, req):
            return self.do_open(_capturing(http.client.HTTPSConnection, socks), req, context=self._context)
    return urllib.request.build_opener(NoRedirect, HTTP, HTTPS)


def cut(socks, late):
    """The deadline passed: end the connection, which ends whatever read is waiting on it."""
    late.set()
    for s in socks:
        try:
            s.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass


def post(url, body):
    """One inform: (HTTP status, answer). The socket timeout counts from the last byte, so an answer sent a byte at a
    time would hold the loop for as long as it lasts; ANSWER_DEADLINE ends it. Every failure is an OSError
    (urllib.error.HTTPError included) or an InformError."""
    socks, late = [], threading.Event()
    timer = threading.Timer(ANSWER_DEADLINE, cut, (socks, late))
    timer.daemon = True
    timer.start()
    try:
        return _post(opener(socks), url, body, late)
    except http.client.HTTPException as exc:   # not HTTP at all: http.client's own errors are no OSErrors
        raise OSError(f"bad HTTP answer ({type(exc).__name__})") from None
    finally:
        timer.cancel()


def _post(opener_, url, body, late):
    req = urllib.request.Request(url, data=body, method="POST", headers={
        "Content-Type": "application/x-binary", "User-Agent": "AirControl Agent v1.0"})
    with opener_.open(req, timeout=15) as resp:
        raw = resp.read(inform.MAX_PACKET + 1)
        if late.is_set():
            raise OSError(f"answer not complete after {ANSWER_DEADLINE} s")
        if len(raw) > inform.MAX_PACKET:
            raise inform.InformError(f"answer over {inform.MAX_PACKET} bytes")
        return resp.status, raw


def take_mgmt(mgmt, state, backend):
    """The key and inform URL from a mgmt_cfg (lifecycle.py). Returns False when nothing else of the reply may be
    taken: an adoption over inform is refused (the backend's adopt_guard), or the device is still not adopted."""
    # The inform URL this mgmt_cfg would leave the agent on: an adoption is judged by it, not by the one before.
    target = state["inform_url"]
    for name in ("mgmt.servers.1.url", "servers.1.url"):
        url = mgmt.get(name)
        if url and url != target:
            problem = lifecycle.url_problem(url)
            if problem:
                log.info("mgmt_cfg inform URL ignored: %s", problem)
            else:
                target = url
    key = mgmt.get("authkey")
    if key and key != state["authkey"]:
        if not inform.valid_key(key):
            log.info("mgmt_cfg authkey ignored: not 32 hex digits")
        elif lifecycle.accept_authkey(state, key):
            guard = getattr(backend, "adopt_guard", None)
            reason = guard("inform", target) if guard else None
            if reason:
                log.info("adoption over inform refused: %s", reason)
                return False
            state["authkey"], state["adopted"] = key, True
            adopted(backend, state)
            log.info("adoption over inform: new key received")
        else:
            log.info("mgmt_cfg carries another authkey while this device is adopted: ignored (only a device on the "
                     "default key takes one)")
    if not state["adopted"]:
        return False   # sealed with the public default key and adopting nothing: anyone could have sent it
    state["inform_url"] = target
    return True


def record(reply, state):
    """Keep every non-noop reply for reading: messages.jsonl (secrets redacted), and with DEVICE_CFG_HISTORY=N the
    last N system_cfg texts under cfg/ (secrets redacted too) so successive versions can be compared. Only the
    current config, system_cfg.txt, is kept whole: the agent applies it again at start."""
    entry = {"time": time.strftime("%Y-%m-%dT%H:%M:%S"), "cfgversion_before": state["cfgversion"],
             "reply": redact({k: v for k, v in reply.items() if k != "system_cfg"})}
    if "system_cfg" in reply and CFG_HISTORY:
        os.makedirs(os.path.join(STATE_DIR, "cfg"), mode=0o700, exist_ok=True)
        name = time.strftime("%Y%m%d-%H%M%S") + ".txt"
        save_text(os.path.join("cfg", name), redact_text(reply["system_cfg"]))
        entry["system_cfg_saved"] = name
        prune_history(CFG_HISTORY)
    log_message(entry)


def log_message(entry):
    """One line in messages.jsonl (mode 0600). A file over MESSAGE_LOG_MAX moves to messages.jsonl.1 first, so the
    log never holds more than twice that."""
    path = os.path.join(STATE_DIR, "messages.jsonl")
    try:
        if os.path.getsize(path) >= MESSAGE_LOG_MAX:
            os.replace(path, path + ".1")
    except OSError:
        pass
    with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600), "a") as fh:
        fh.write(json.dumps(entry) + "\n")


def prune_history(keep):
    """Delete all but the newest `keep` config copies in cfg/ (and the folder when none is left); returns how many
    went. Copies an older agent kept whole are redacted in place."""
    folder = os.path.join(STATE_DIR, "cfg")
    try:
        names = sorted(n for n in os.listdir(folder) if n.endswith(".txt"))
    except FileNotFoundError:
        return 0
    gone = names[:max(0, len(names) - keep)]
    for n in gone:
        os.remove(os.path.join(folder, n))
    for n in names[len(gone):]:
        with open(os.path.join(folder, n)) as fh:
            text = fh.read()
        if redact_text(text) != text:
            save_text(os.path.join("cfg", n), redact_text(text))
    if keep == 0 and not os.listdir(folder):
        os.rmdir(folder)
    return len(gone)


def tidy_state():
    """At start: the config copies beyond DEVICE_CFG_HISTORY go (they hold old RADIUS secrets and login hashes), and
    the message log is made private."""
    gone = prune_history(CFG_HISTORY)
    if gone:
        log.info("removed %d old config copies from %s/cfg (DEVICE_CFG_HISTORY=%d)", gone, STATE_DIR, CFG_HISTORY)
    for name in ("messages.jsonl", "messages.jsonl.1"):
        try:
            os.chmod(os.path.join(STATE_DIR, name), 0o600)
        except FileNotFoundError:
            pass


def answered(status, body_len, sent_key, state, backend):
    """Every HTTP answer to an inform. A run of empty-body 400s to the adopted key is a Forget whose one setdefault
    the agent never got: it acts as that setdefault (lifecycle.RejectedKey)."""
    if REJECTED.note(status, body_len, sent_key != inform.DEFAULT_KEY):
        handle({"_type": "setdefault", "_reason": "missed Forget: HTTP 400 run on the adopted key"}, state, backend)


def adopted(backend, state):
    """A new adoption. The config kept from an earlier one is not this controller's: it is deleted, so a restart
    does not apply it, and the device reports no cfgversion until the new controller's config arrives. A backend
    that drives a real switch then holds that first config until it matches the switch (seed.py)."""
    try:
        os.remove(os.path.join(STATE_DIR, "system_cfg.txt"))
    except FileNotFoundError:
        pass
    state["cfgversion"] = "?"
    state.pop("pending_cfg", None)
    state.pop("last_answer", None)
    hook = getattr(backend, "adopted", None)
    if hook:
        hook()


def interval(value, default=10):
    """The wait a noop asks for, in whole seconds within 1..MAX_INTERVAL; anything else waits the default."""
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return default
    try:
        seconds = int(float(value))
    except (ValueError, OverflowError):
        return default
    return min(max(seconds, 1), MAX_INTERVAL)


def handle(reply, state, backend):
    """Act on one controller reply; return the seconds to wait before the next inform."""
    kind = reply.get("_type")
    if kind == "noop":
        return interval(reply.get("interval"))
    if kind != "setparam" and not state["adopted"]:
        # The default key is public, so the answer proves nothing about its sender. The only thing a controller
        # sends on it is the setparam that adopts (docs/protocol.md, "Over inform").
        log.info("%r answer ignored: this device is not adopted", kind)
        return 10
    if kind == "setparam":
        mgmt = kv(reply["mgmt_cfg"]) if isinstance(reply.get("mgmt_cfg"), str) else {}
        version = str(reply.get("cfgversion") or mgmt.get("cfgversion") or "")
        cfg = lifecycle.ConfigApply(state)
        if isinstance(reply.get("system_cfg"), str) and cfg.waiting(version):
            # The config that failed, sent again with every answer until it is confirmed: nothing new to keep or
            # log until its pause is over.
            return 10
    record(reply, state)
    if kind == "setparam":
        names = sorted(k for k in reply if not k.startswith("_"))
        log.info("setparam with %s", ", ".join(names))
        if not take_mgmt(mgmt, state, backend):
            log.info("setparam ignored: this device is not adopted")
            return 10
        if isinstance(reply.get("mgmt_cfg"), str):
            save_text("mgmt_cfg.txt", reply["mgmt_cfg"])
        for key in ("system_cfg", "port_cfg"):
            if key in reply and isinstance(reply[key], str):
                save_text(f"{key}.txt", reply[key])
                log.info("saved %s (%d lines)", key, reply[key].count("\n") + 1)
                if key == "system_cfg":
                    state["offers"] = sorted(backend.offers)
        if isinstance(reply.get("blocked_sta"), str):
            # Every setparam carries the controller's blocked clients. A config applied below takes the new list
            # with it; otherwise the backend applies a change on its own.
            applying = isinstance(reply.get("system_cfg"), str) and cfg.due(version)
            try:
                backend.blocked_sta(reply["blocked_sta"], apply=not applying)
            except Exception as exc:   # must not stop the informs; the next setparam carries the list again
                log.info("backend blocked clients failed: %s", exc)
        if isinstance(reply.get("system_cfg"), str):
            AUTH.configure(reply["system_cfg"])
            # A config the backend did not take keeps the old cfgversion; the controller sends it again with every
            # answer, and it is retried when its pause is over (lifecycle.ConfigApply).
            if cfg.due(version):
                try:
                    ok, error = lifecycle.apply_result(backend.apply(reply["system_cfg"]))
                except Exception as exc:   # a failed push must not stop the informs
                    log.info("backend apply failed: %s", exc)
                    ok, error = False, f"backend error: {exc}"
                cfg.done(version, ok, error)
        elif version:
            cfg.claim(version)
        save_state(state)
        log.info("adopted=%s cfgversion=%s%s", state["adopted"], state["cfgversion"],
                 f" (owed: {cfg.pending['cfgversion']})" if cfg.pending else "")
        return 10 if cfg.pending else 2
    if kind == "setdefault":
        log.info("%s: forgetting the adoption", reply.get("_reason") or "controller asked for factory defaults")
        state.update({"authkey": inform.DEFAULT_KEY, "cfgversion": "?", "adopted": False, "inform_url": INFORM_URL})
        state.pop("pending_cfg", None)
        state.pop("last_answer", None)
        save_state(state)
        AUTH.reset()
        backend.forgotten()
        DEVICE.note_restart()
        return 5
    if kind == "upgrade":
        wait = DEVICE.upgrade(reply, state)
        save_state(state)
        return wait
    if kind == "reboot":
        global BOOT
        restarted = backend.reboot(reply)   # real hardware decides for itself (cisco: CISCO_ALLOW_RELOAD)
        if restarted is None:              # nothing to restart: the reported uptime starts again
            log.info("reboot requested: uptime reset")
            BOOT = time.time()
        if restarted is not False:
            DEVICE.note_restart()
        return 10
    if kind == "cmd":
        log.info("cmd %s received", reply.get("cmd"))
        DEVICE.note_cmd(reply)
        backend.command(reply)
        return 5
    log.info("unhandled reply type %r (keys %s)", kind, sorted(reply))
    return 10


def beat(outcome, last_ok, problem=None):
    """The heartbeat file the image's health check reads (healthcheck.py): written once per inform cycle and every
    BEAT_EVERY seconds of a longer wait, whatever the controller answered, so its age says whether the loop runs.
    The text says how the last inform went; `problem` (Backend.problem()) why the switch behind it is not served."""
    path = os.path.join(STATE_DIR, "heartbeat")
    try:
        with open(os.open(path + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as fh:
            json.dump({"time": int(time.time()), "inform": outcome, "last_answered": last_ok, "problem": problem}, fh)
        os.replace(path + ".tmp", path)
    except OSError as exc:
        log.info("heartbeat not written: %s", exc)


def pause(seconds, wake, heartbeat):
    """Wait `seconds`, or until `wake` is set (an adoption), calling heartbeat() every BEAT_EVERY seconds."""
    while seconds > BEAT_EVERY:
        if wake.wait(BEAT_EVERY):
            return
        heartbeat()
        seconds -= BEAT_EVERY
    wake.wait(seconds)


def console(backend):
    """The backend's CLI for an SSH login with the site's credentials, only with DEVICE_CONSOLE=1. Off by default: the
    controller's debug console does not use it (that is WebRTC, cmd build-ssh-session), so it would only be a second
    way in."""
    return getattr(backend, "shell", None) if os.environ.get("DEVICE_CONSOLE", "0") == "1" else None


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    # Mask switch secrets (the RADIUS key) on the handlers too, so a logger added later cannot bypass it.
    from cisco_dot1x import MaskFilter
    for handler in logging.getLogger().handlers:
        handler.addFilter(MaskFilter())
    # asyncssh logs each command in full at INFO, which would print the authkey from set-adopt.
    logging.getLogger("asyncssh").setLevel(logging.WARNING)
    os.umask(0o077)   # the state directory holds keys, the switch's config and the site's password hashes
    os.makedirs(STATE_DIR, mode=0o700, exist_ok=True)
    state = load_state()
    kind = os.environ.get("DEVICE_BACKEND", "sim")
    if kind == "cisco":
        from cisco import CiscoBackend
        ports = CiscoBackend(STATE_DIR, mac=MAC)
    elif kind == "routeros":
        from routeros import RouterOSBackend
        ports = RouterOSBackend(STATE_DIR, mac=MAC)
    elif kind == "swos":
        from swos import SwosBackend
        ports = SwosBackend(STATE_DIR, mac=MAC)
    elif kind == "tplink":
        from tplink import TplinkBackend
        ports = TplinkBackend(STATE_DIR, mac=MAC)
    elif kind == "horaco":
        from horaco import HoracoBackend
        ports = HoracoBackend(STATE_DIR, mac=MAC)
    elif kind == "junos":
        from junos import JunosBackend
        ports = JunosBackend(STATE_DIR, mac=MAC)
    elif kind == "fastiron":
        from fastiron import FastIronBackend
        ports = FastIronBackend(STATE_DIR, mac=MAC)
    elif kind == "edgeswitch":
        from edgeswitch import EdgeSwitchBackend
        ports = EdgeSwitchBackend(STATE_DIR, mac=MAC)
    elif kind == "snmp":
        from snmp import SnmpBackend
        ports = SnmpBackend(STATE_DIR, mac=MAC)
    else:
        ports = Ports()
    off = [f for f in os.environ.get("DEVICE_FEATURES_OFF", "").split(",") if f]
    if off:
        ports.withhold(off)   # settings.py checked the names against what this backend can withhold
        log.info("not claimed (DEVICE_FEATURES_OFF): %s", ", ".join(sorted(off)))
    lock = threading.Lock()
    adopt_now = threading.Event()

    def on_adopt(url, key, login="factory"):
        # Called from the SSH thread when the controller runs set-adopt / set-inform. The factory login is public,
        # so it adopts only a device that is not adopted; once adopted, a site login is needed to move it.
        if key is not None and not inform.valid_key(key):
            log.info("set-adopt ignored: the key is not 32 hex digits")
            return
        with lock:
            if login != "site" and state["adopted"]:
                log.info("set-adopt/set-inform with the factory login refused: this device is adopted")
                return
            problem = lifecycle.url_problem(url)
            if problem:
                log.info("set-adopt/set-inform URL ignored (%s); keeping the current one", problem)
            else:
                state["inform_url"] = url
            if key:
                state["authkey"] = key
                state["adopted"] = True
                adopted(ports, state)
            save_state(state)
        log.info("adoption over SSH: inform url set, new key %s", "received" if key else "not sent")
        adopt_now.set()

    tidy_state()
    LEARN.load(os.path.join(STATE_DIR, "mac-learned.json"))
    saved = os.path.join(STATE_DIR, "system_cfg.txt")
    if state["adopted"] and os.path.exists(saved):
        # Re-apply the last config the controller sent (a backend that keeps no state of its own, or one whose
        # apply was off until now, gets the controller's settings without waiting for the next change). If that
        # config had failed before, its cfgversion is reported once it applies.
        try:
            with open(saved) as fh:
                text = fh.read()
            AUTH.configure(text)
            if lifecycle.outdated(text, ports.offers, state.get("offers")):
                log.info("the saved config is from before this backend offered all it does now; asking the controller for a new one")
                state["cfgversion"] = "?"
                state.pop("pending_cfg", None)
                save_state(state)
            else:
                ok, error = lifecycle.apply_result(ports.apply(text))
        except Exception as exc:
            log.info("backend apply at start failed: %s", exc)
            ok, error = False, f"backend error: {exc}"
        if state.get("pending_cfg"):
            owed = state["pending_cfg"]["cfgversion"]
            lifecycle.ConfigApply(state).done(owed, ok, error)
            if ok:
                log.info("config %s applied at start; reporting it now", owed)
            save_state(state)
    sshd.start(on_adopt, STATE_DIR, int(os.environ.get("DEVICE_SSH_PORT", "22")), auth=AUTH, shell=console(ports),
               adopt_guard=getattr(ports, "adopt_guard", None))
    log.info("device %s %s at %s, adopted=%s", MODEL, MAC, INFORM_URL, state["adopted"])
    wait, outcome, last_ok, was_cut = 1, "starting", None, None
    while True:
        beat(outcome, last_ok, ports.problem())
        # An adoption cuts the wait short, as a real device informs at once.
        pause(wait, adopt_now, lambda: beat(outcome, last_ok, ports.problem()))
        adopt_now.clear()
        ports.tick()
        if ports.offline():
            ports.table()   # a read: if it works, the switch is back and this inform goes out
            if ports.offline():
                # The switch has been unreachable too long to report its last reading as current: no inform, so
                # the controller shows the device disconnected, as it would a real switch that went away.
                wait, outcome = 15, "not informing: switch unreachable"
                continue
        cut = ports.cut_off()
        if cut:
            ports.table()   # a fresh read: if the link is back, this inform goes out
            cut = ports.cut_off()
        if cut != was_cut:
            log.info("%s", f"{cut}: not informing, so the controller shows the switch disconnected" if cut
                     else "the uplink is up again: informing")
            was_cut = cut
        if cut:
            wait, outcome = 15, f"not informing: {cut}"
            continue
        try:
            ip = local_ip()
            # Only the state copy needs the lock: building the payload reads the switch (seconds, at worst a
            # minute), and the SSH thread's adoption takes the same lock.
            with lock:
                snap = dict(state)
            body = json.dumps(payload(snap, ports, ip)).encode()
            packet = inform.encode(body, MAC, snap["authkey"], FLAGS)
            url = snap["inform_url"]
            status, raw = post(url, packet)
        except urllib.error.HTTPError as exc:
            # A controller answers 404 to a device it has not adopted yet; 400 with an empty body to a key it does
            # not know (a forgotten device) and to an inform_url it refuses.
            try:
                body_len = len(exc.read(inform.MAX_PACKET + 1) or b"")
            except (OSError, http.client.HTTPException):
                body_len = -1   # unknown: not counted as an empty answer
            log.info("inform: HTTP %s%s", exc.code, "" if body_len else " (empty)")
            answered(exc.code, body_len, snap["authkey"], state, ports)
            wait, outcome = 10, f"HTTP {exc.code}"
            continue
        except OSError as exc:
            log.info("inform failed: %s", exc)
            wait, outcome = 15, "no answer"
            continue
        except inform.InformError as exc:
            log.info("inform: answer refused (%s)", exc)
            wait, outcome = 10, "answer refused"
            continue
        answered(status, len(raw), snap["authkey"], state, ports)
        outcome, last_ok = f"HTTP {status}", int(time.time())
        if not raw:
            wait = 10
            continue
        # The controller answers with the key the inform was sent with: the default key only while the device
        # still held it (adoption over inform). Never fall back to the public default key once adopted.
        try:
            reply = json.loads(inform.decode_answer(raw, snap["authkey"])[1])
        except (ValueError, RecursionError):
            reply = None
        if state["authkey"] != snap["authkey"]:
            # Adopted over SSH while this answer was on its way: it was sealed with the key before (the public default
            # one), which no longer counts.
            log.info("inform: answer to the key before the adoption ignored")
            wait = 1
            continue
        if not isinstance(reply, dict):
            log.info("inform: answer not readable (%d bytes); ignored", len(raw))
            wait = 10
            continue
        if state["adopted"] and reply.get("_type") != "noop":
            if lifecycle.replayed(state, reply):
                log.info("inform: %r answer ignored: not newer than the last one (played back?)", reply.get("_type"))
                wait = 10
                continue
            save_state(state)
        try:
            wait = handle(reply, state, ports)
        except Exception:
            # One reply the agent cannot act on must not stop it: log it and inform again.
            log.exception("inform: answer %r not handled", reply.get("_type"))
            wait = 10


if __name__ == "__main__":
    main()
