"""Every environment variable the agent reads, checked before it starts (docs/deploy.md, "Settings").

SPEC is the one list of settings: name, default, which backend reads it, how its value is checked and what it does.
dragoman.py calls check_or_exit() before anything else, so a wrong value stops the agent with one line per
problem and exit code 78 (EX_CONFIG) instead of a traceback, or a flag that silently stays off. The settings table
in docs/deploy.md is generated from SPEC (tools/env-table.py) and tests/test_settings.py fails when the table, SPEC
and the variables the code reads disagree.

Values of secret settings are never printed, not even in an error.
"""

import ipaddress
import os
import re
import sys
import urllib.parse
from typing import Callable, NamedTuple, Optional

import capabilities
import portcfg

EX_CONFIG = 78   # sysexits.h: configuration error
# A variable with one of these prefixes that is not in SPEC is a typo or a leftover, never ignored silently.
PREFIXES = ("DEVICE_", "CISCO_", "ROUTEROS_", "JUNOS_", "SNMP_", "CONTROLLER_", "HEARTBEAT_")


class Setting(NamedTuple):
    name: str
    default: Optional[str]      # None: no default (unset means off, or required for its backend)
    scope: str                  # "all", "real" (all but sim), a backend's name, or "image" (its health check)
    check: Optional[Callable]   # value -> None, or raises ValueError with the reason; None: any non-empty text
    doc: str
    secret: bool = False
    required: bool = False      # required when its backend runs
    empty_ok: bool = False      # the code reads an empty value as unset


# --- value checks ------------------------------------------------------------------------------------------------

def flag(v):
    if v not in ("0", "1"):
        raise ValueError("must be 0 or 1")


def choice(*options):
    def check(v):
        if v not in options:
            raise ValueError(f"must be one of {', '.join(options)}")
    return check


def integer(lo=None, hi=None):
    def check(v):
        try:
            n = int(v)
        except ValueError:
            raise ValueError("must be a whole number") from None
        if (lo is not None and n < lo) or (hi is not None and n > hi):
            raise ValueError(f"must be {lo}-{hi}" if hi is not None else f"must be at least {lo}")
    return check


def number(lo=0):
    def check(v):
        try:
            n = float(v)
        except ValueError:
            raise ValueError("must be a number") from None
        if n != n or n < lo:
            raise ValueError(f"must be a number of at least {lo}")
    return check


def inform_url(v):
    try:
        parts = urllib.parse.urlsplit(v)
        parts.port   # raises ValueError for a bad port
    except ValueError as exc:
        raise ValueError(f"is not a URL ({exc})") from None
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError("must be http://<controller>:8080/inform")
    if parts.username is not None or parts.query or parts.fragment:
        raise ValueError("must not carry a login, query or fragment")


def mac(v):
    if not re.fullmatch(r"[0-9a-fA-F]{2}(:[0-9a-fA-F]{2}){5}", v):
        raise ValueError("must be six hex bytes separated by colons, e.g. 74:83:c2:12:34:56")
    if int(v[:2], 16) & 1:
        raise ValueError("is a multicast address; a device MAC has the low bit of its first byte clear")


def ipv4(v):
    try:
        ipaddress.IPv4Address(v)
    except ValueError:
        raise ValueError("must be an IPv4 address") from None


def host(v):
    if any(c.isspace() for c in v) or "/" in v:
        raise ValueError("must be a host name or address")


def features(v):
    unknown = sorted(set(f for f in v.split(",") if f) - set(capabilities.FEATURES))
    if unknown:
        raise ValueError(f"unknown features {', '.join(unknown)} (known: {', '.join(sorted(capabilities.FEATURES))})")


def port_list(v):
    portcfg.expand_ports(v)


def index_list(v):
    if v != "auto" and not re.fullmatch(r"[0-9]{1,10}(-[0-9]{1,10})?(,[0-9]{1,10}(-[0-9]{1,10})?)*", v):
        raise ValueError("must be auto, or interface numbers like 1-24,49-52")
    for part in v.split(",") if v != "auto" else ():
        lo, _, hi = part.partition("-")
        if not int(lo) <= int(hi or lo) < int(lo) + 128:
            raise ValueError(f"{part} is not a rising range of at most 128 interfaces")


def readable_file(v):
    if not os.path.isfile(v) or not os.access(v, os.R_OK):
        raise ValueError("is not a readable file in the container (mount it)")


# --- the settings ------------------------------------------------------------------------------------------------

SPEC = [
    # Where and what
    Setting("INFORM_URL", "http://controller:8080/inform", "all", inform_url,
            "The controller's inform URL, `http://<controller>:8080/inform`."),
    Setting("STATE_DIR", "/state", "all", None,
            "Where the agent keeps its key, the controller's config texts, its message log, the heartbeat and the "
            "switch's pinned identity. Mount a volume here; it must be writable by the container's user (uid 1000)."),
    Setting("DEVICE_BACKEND", "sim", "all", choice("sim", "cisco", "routeros", "junos", "snmp"),
            "`sim` (a simulated switch with made-up traffic), `cisco` (a Catalyst, `docs/cisco.md`), `routeros` (a "
            "MikroTik, `docs/routeros.md`), `junos` (a Juniper EX or QFX, `docs/junos.md`) or `snmp` (TP-Link Omada, Netgear "
            "and others, read-only, `docs/snmp.md`)."),
    Setting("DEVICE_MAC", None, "all", mac,
            "The device's identity. Use a Ubiquiti OUI (recent Protect releases refuse other prefixes and Network "
            "may follow) with the low three bytes derived from something stable, e.g. a hash of the switch's "
            "serial. A new MAC is a new device: the controller adopts it again. Two agents with one MAC are one "
            "device to the controller, so there is no default.", required=True),
    Setting("DEVICE_MODEL", "US24PRO", "all", None,
            "The UniFi model code it poses as (`docs/testing.md` has tested choices)."),
    Setting("DEVICE_MODEL_DISPLAY", "USW-Pro-24-PoE", "all", None, "The model's display name."),
    Setting("DEVICE_SYSID", "0", "all", integer(0),
            "The catalog's `systemIdHexadecimal` for the model, as a decimal number; `0` leaves it out."),
    Setting("DEVICE_VERSION", "8.0.8.17876", "all", None, "The firmware version it reports."),
    Setting("DEVICE_HOSTNAME", "lab-sw01", "all", None, "Initial device name, until the controller names it."),
    Setting("DEVICE_IP", None, "all", ipv4,
            "The address to report when the controller cannot reach the container's own (bridge networking); "
            "publish the adoption SSH port there (`docs/deploy.md`, \"Networking\").", empty_ok=True),
    Setting("DEVICE_SSH_PORT", "22", "all", integer(1, 65535),
            "The port of the agent's SSH server, which a controller's SSH adoption reaches on port 22 of "
            "`DEVICE_IP`. Below 1024 the container needs `net.ipv4.ip_unprivileged_port_start=0`."),
    # Lifecycle
    Setting("DEVICE_FEATURES_OFF", None, "all", features,
            "Features the backend honours but must not claim, a comma list of `capabilities.FEATURES` names: the "
            "controller then offers and sends nothing for them, and the switch's own setting is left alone. The "
            "Catalyst can withhold `lldp-med`, `egress-rate-limit`, `loop-protection`, `dot1x`, `l3-routing`, "
            "`acl-ip` and `igmp-snooping` (with `igmp-snooping-advanced`) (`docs/cisco.md`, \"Withheld features\"); the "
            "MikroTik `igmp-snooping`, the others nothing.",
            empty_ok=True),
    Setting("FIRST_PUSH", "hold", "real", choice("hold", "apply"),
            "`hold`: the controller's first config after an adoption is applied only once it matches the switch; "
            "`apply`: as it comes (`docs/seed.md`)."),
    Setting("DEVICE_FORGET_ON_REJECT", "0", "all", flag,
            "`0`: a run of empty-body HTTP 400s on the adopted key (a Forget whose setdefault never arrived) is only "
            "logged; `1` puts the agent back on the default key, pending. Anyone who can answer the informs can send "
            "such 400s and then adopt the agent, so set `1` only on a network you trust (`docs/protocol.md`, "
            "\"Lifecycle\")."),
    Setting("DEVICE_CONSOLE", "0", "all", flag,
            "`1` turns on the SSH console (the backend's CLI for a login with the site's device credentials). The "
            "controller's debug console does not use it (`docs/protocol.md`, \"Device SSH\")."),
    Setting("DEVICE_ACCEPT_UPGRADE", "0", "all", flag,
            "`1` makes a firmware upgrade look done: silent for `DEVICE_UPGRADE_SILENCE` seconds, then the new "
            "version (`docs/protocol.md`). Nothing is installed."),
    Setting("DEVICE_UPGRADE_SILENCE", "90", "all", integer(0, 3600),
            "Seconds of silence for an accepted upgrade (the heartbeat goes on meanwhile)."),
    Setting("DEVICE_CFG_HISTORY", "0", "all", integer(0, 10000),
            "How many of the controller's past config texts to keep under `STATE_DIR/cfg/`, secrets redacted, for "
            "comparing versions; `0` keeps none (older copies are deleted at start). The current config is always "
            "kept, whole, in `system_cfg.txt`."),
    Setting("HEARTBEAT_MAX_AGE", "300", "image", integer(30),
            "The health check fails when the agent's loop has not written its heartbeat for this many seconds."),
    # Controller REST access (seeding)
    Setting("CONTROLLER_URL", None, "real", None,
            "Optional REST access to the controller, to write the switch's own port settings into its device record "
            "after an adoption (`docs/seed.md`): `https://<console>` or a self-hosted controller's "
            "`https://<host>:8443`.", empty_ok=True),
    Setting("CONTROLLER_API_KEY", None, "real", None,
            "A UniFi OS console's API key; or `CONTROLLER_USER` + `CONTROLLER_PASS`. Keep it in an env file.",
            secret=True, empty_ok=True),
    Setting("CONTROLLER_USER", None, "real", None, "A self-hosted controller's local admin.", empty_ok=True),
    Setting("CONTROLLER_PASS", None, "real", None, "That admin's password. Keep it in an env file.",
            secret=True, empty_ok=True),
    Setting("CONTROLLER_SITE", "default", "real", None, "The site's short name.", empty_ok=True),
    Setting("CONTROLLER_CA", None, "real", readable_file,
            "A PEM file in the container to verify the controller's certificate with.", empty_ok=True),
    Setting("CONTROLLER_PIN", None, "real", None,
            "Instead of a CA: the SHA-256 fingerprint of the controller's certificate (a UniFi OS console's own "
            "self-signed one).", empty_ok=True),
    Setting("CONTROLLER_INSECURE", "0", "real", flag, "`1` skips the certificate check (a self-signed lab controller)."),
    # Simulated backend
    Setting("DEVICE_COPPER_PORTS", "24", "sim", integer(0, 64), "Copper ports, numbered first."),
    Setting("DEVICE_SFP_PORTS", "2", "sim", integer(0, 16), "SFP+ cages after them; the last port is the uplink."),
    Setting("DEVICE_COPPER_MEDIA", "GE", "sim", None, "Copper port media: `GE`, or `2P5GE` for 2.5G."),
    Setting("DEVICE_COPPER_CAPS", "1048623", "sim", integer(0),
            "Copper `speed_caps` bitmap (`1048687` for 2.5G, as a USW Flex 2.5G reports)."),
    Setting("DEVICE_COPPER_SPEED", "1000", "sim", integer(10, 100000), "Copper link speed in Mbit/s."),
    Setting("DEVICE_CLIENTS", "0", "sim", integer(0, 4096), "This many made-up clients on its connected ports."),
    Setting("DEVICE_FEATURES", "the Catalyst's", "sim", features,
            "What it claims to the controller, a comma list of `capabilities.FEATURES` names (default: what the "
            "Catalyst backend honours; empty claims nothing).", empty_ok=True),
    Setting("DEVICE_POE_PORTS", "all copper ports", "sim", integer(0, 64),
            "PoE on the first this many copper ports (`0` for none)."),
    Setting("DEVICE_POE_CAPS", "35", "sim", integer(0, 255),
            "Their `poe_caps` bits (35: 802.3af, at and bt type 3; add 4 for passive 24 V, 8 for passthrough)."),
    Setting("DEVICE_POE_BUDGET", "400", "sim", integer(0, 10000), "The PoE budget in watts."),
    Setting("DEVICE_POE_CYCLE", "5", "sim", number(0), "Seconds a power cycle cuts a port's power."),
    Setting("DEVICE_STACK_UNITS", "1", "sim", integer(1, 4),
            "Experimental: `2`-`4` makes it report a stack of that many units, each with the port and PoE settings above "
            "(`docs/protocol.md`, \"Stacking\"; UniFi Network 10.6.109 made a switch stack of two simulated units, no "
            "hardware involved)."),
    # Catalyst backend
    Setting("CISCO_HOST", None, "cisco", host, "The Catalyst's management address.", required=True),
    Setting("CISCO_USER", None, "cisco", None, "Its login (privilege 15).", required=True),
    Setting("CISCO_PW", None, "cisco", None, "Its password. Keep it in an env file.", secret=True, required=True),
    Setting("CISCO_PORTS", None, "cisco", None,
            "Port map, UniFi port 1 first, e.g. `Gi1/0/1-24,Te1/1/3-4`.", required=True),
    Setting("CISCO_STACK", "0", "cisco", flag,
            "`1` presents the stack members named in `CISCO_PORTS` as one UniFi switch stack, a unit per member, each "
            "with its own port settings; aggregation is not translated (`docs/cisco.md`, \"Stacks\"; not proven on "
            "hardware)."),
    Setting("CISCO_MGIG_PORTS", None, "cisco", None,
            "The `TenGigabitEthernet` ports of `CISCO_PORTS` that are multigigabit copper, e.g. `Te1/0/37-48`: "
            "reported as 10G copper instead of SFP+ (`docs/cisco.md`; not proven on hardware).", empty_ok=True),
    Setting("CISCO_POE_PORTS", None, "cisco", None,
            "The ports of `CISCO_PORTS` that supply PoE, e.g. `Gi1/0/1-36,Te1/0/37-48`: the controller then turns "
            "their power on and off, power-cycles them and shows the watts IOS allocates to them. Unset: no PoE is "
            "reported and no `power inline` line is written (`docs/cisco.md`, \"PoE\"; not proven on hardware).",
            empty_ok=True),
    Setting("CISCO_APPLY", "0", "cisco", flag,
            "`1` applies the translated config; `0` only logs the commands it would send."),
    Setting("CISCO_SAVE", "0", "cisco", flag,
            "`1` runs `write memory` after every push IOS took without an error; `0` changes the running config "
            "only."),
    Setting("CISCO_UPLINK", None, "cisco", integer(0),
            "UniFi port number of the uplink (unset or `0`: the up port with the most learned MACs). DHCP snooping "
            "trusts only this port (or its port-channel) and stays off without it; 802.1X is not claimed without "
            "it (it never closes the uplink). Never power-cycled.",
            empty_ok=True),
    Setting("CISCO_REQUIRE_UPLINK", "1", "cisco", flag,
            "`1` stops the informs while the uplink is down (`CISCO_UPLINK`'s port, or every port without it), so "
            "the controller shows the switch disconnected, as a real one with its uplink unplugged; `0` keeps "
            "informing (a bench switch managed only out of band)."),
    Setting("CISCO_STP_MODE", "rapid-pvst", "cisco", choice("rapid-pvst", "mst"),
            "`mst` runs one tree with UniFi's RSTP switches (`docs/cisco.md`)."),
    Setting("CISCO_QOS_SOFTMAX", None, "cisco", None,
            "`100`-`1200` sets `qos queue-softmax-multiplier`, `default` resets it, unset leaves it alone; 1200 "
            "stops a 3850's microburst drops behind a 10G uplink (`docs/cisco.md`).", empty_ok=True),
    Setting("CISCO_RADIUS_VRF", None, "cisco", None,
            "The VRF the switch sends 802.1X's RADIUS requests from, e.g. `Mgmt-vrf` for a Catalyst managed through "
            "Gi0/0 (unset: the global routing table). The servers come from the controller (`docs/cisco.md`, "
            "\"802.1X\").", empty_ok=True),
    Setting("CISCO_RADIUS_SOURCE", None, "cisco", None,
            "The source interface of those requests, e.g. `GigabitEthernet0/0` (unset: IOS chooses).", empty_ok=True),
    Setting("CISCO_VERIFY_MIN", "10", "cisco", number(0),
            "Minutes between drift checks of the running config; `0` turns them off."),
    Setting("CISCO_STALE_MAX", "600", "cisco", integer(1),
            "Seconds of failed RESTCONF reads after which the agent stops informing (the controller shows the "
            "switch disconnected) and the health check fails, until a read works again (`docs/cisco.md`, "
            "\"Identity pinning\")."),
    Setting("CISCO_REPIN", "0", "cisco", flag,
            "`1` replaces the pinned TLS certificate and SSH host key with what the switch presents next, once per "
            "start (after replacing or resetting a switch); unset it afterwards."),
    Setting("CISCO_ALLOW_RELOAD", "0", "cisco", flag, "`1` lets the controller's Restart reload the switch."),
    Setting("CISCO_POWERCYCLE_BOUNCE", "0", "cisco", flag,
            "`1` turns a PoE power-cycle into a link bounce on a switch without PoE."),
    Setting("CISCO_POWERCYCLE_PAUSE", "5", "cisco", number(0),
            "Seconds a power-cycled port of `CISCO_POE_PORTS` stays without power, or a bounced port stays down."),
    # MikroTik backend
    Setting("ROUTEROS_HOST", None, "routeros", host, "The switch's management address.", required=True),
    Setting("ROUTEROS_PORT", "443", "routeros", integer(1, 65535), "The port of its HTTPS service (`www-ssl`)."),
    Setting("ROUTEROS_USER", None, "routeros", None, "Its login (`docs/routeros.md` has the group it needs).",
            required=True),
    Setting("ROUTEROS_PW", None, "routeros", None, "Its password. Keep it in an env file.", secret=True, required=True),
    Setting("ROUTEROS_PORTS", None, "routeros", port_list,
            "Port map, UniFi port 1 first, e.g. `ether1-24,sfp-sfpplus1-2`.", required=True),
    Setting("ROUTEROS_BRIDGE", "bridge", "routeros", None, "The bridge those ports are in."),
    Setting("ROUTEROS_APPLY", "0", "routeros", flag, "`1` applies the translated config; `0` only logs what differs."),
    Setting("ROUTEROS_UPLINK", None, "routeros", integer(0),
            "UniFi port number of the uplink (unset or `0`: the up port with the most learned MACs).", empty_ok=True),
    Setting("ROUTEROS_ROLLBACK", "60", "routeros", integer(30, 600),
            "Seconds after which the switch undoes a change the agent has not confirmed (`docs/routeros.md`, "
            "\"Applying\")."),
    Setting("ROUTEROS_ALLOW_REBOOT", "0", "routeros", flag,
            "`1` lets the controller's Restart restart the switch (its login needs the `reboot` policy)."),
    Setting("ROUTEROS_POE", "0", "routeros", integer(0, 10000),
            "The switch's PoE budget in watts, which turns PoE on in the controller; `0` leaves PoE alone. Written from "
            "MikroTik's manual and never run on a switch (`docs/routeros.md`, \"PoE\")."),
    Setting("ROUTEROS_REPIN", "0", "routeros", flag,
            "`1` replaces the pinned TLS certificate with what the switch presents next, once per start; unset it "
            "afterwards."),
    # Juniper backend
    Setting("JUNOS_HOST", None, "junos", host, "The switch's management address.", required=True),
    Setting("JUNOS_PORT", "22", "junos", integer(1, 65535), "The SSH port that answers NETCONF (22, or 830)."),
    Setting("JUNOS_USER", None, "junos", None, "Its login (`docs/junos.md` has the class it needs).", required=True),
    Setting("JUNOS_PW", None, "junos", None, "Its password. Keep it in an env file.", secret=True, required=True),
    Setting("JUNOS_PORTS", None, "junos", port_list,
            "Port map, UniFi port 1 first, e.g. `ge-0/0/0-23,xe-0/1/0-1`.", required=True),
    Setting("JUNOS_APPLY", "0", "junos", flag, "`1` applies the translated config; `0` only logs what differs."),
    Setting("JUNOS_UPLINK", None, "junos", integer(0),
            "UniFi port number of the uplink (unset or `0`: the up port with the most learned MACs).", empty_ok=True),
    Setting("JUNOS_ROLLBACK", "2", "junos", integer(1, 60),
            "Minutes after which Junos undoes a commit the agent has not confirmed (`docs/junos.md`, \"Applying\")."),
    Setting("JUNOS_REPIN", "0", "junos", flag,
            "`1` replaces the pinned SSH host key with what the switch presents next, once per start; unset it "
            "afterwards."),
    # SNMP backend (read-only)
    Setting("SNMP_HOST", None, "snmp", host, "The switch's management address.", required=True),
    Setting("SNMP_PORT", "161", "snmp", integer(1, 65535), "Its SNMP port."),
    Setting("SNMP_COMMUNITY", None, "snmp", None,
            "Its read-only SNMPv2c community. It travels in clear text; keep it in an env file.", secret=True,
            required=True),
    Setting("SNMP_PORTS", "auto", "snmp", index_list,
            "`auto` (every Ethernet interface, in the switch's order) or interface numbers (ifIndex), UniFi port 1 "
            "first, e.g. `1-24,49-52`. The agent logs the map it uses."),
    Setting("SNMP_UPLINK", None, "snmp", integer(0),
            "UniFi port number of the uplink (unset or `0`: the up port with the most learned MACs).", empty_ok=True),
]

BY_NAME = {s.name: s for s in SPEC}
SCOPES = {"all": "all", "real": "all but sim", "sim": "sim", "cisco": "cisco", "routeros": "routeros",
          "junos": "junos", "snmp": "snmp", "image": "health check"}


# --- checking ----------------------------------------------------------------------------------------------------

def _shown(setting, value):
    return "(hidden)" if setting.secret else repr(value)


def validate(env):
    """(errors, warnings): lists of one-line messages for the environment `env` (a mapping)."""
    errors, warnings = [], []
    backend = env.get("DEVICE_BACKEND", "sim")

    for name in sorted(env):
        if name.startswith(PREFIXES) and name not in BY_NAME:
            close = [s.name for s in SPEC if _close(name, s.name)]
            errors.append(f"{name}: not a setting of this agent" + (f" (did you mean {close[0]}?)" if close else ""))

    for s in SPEC:
        value = env.get(s.name)
        runs = s.scope in ("all", "image", backend) or (s.scope == "real" and backend != "sim")
        if value is None:
            if s.required and runs:
                errors.append(f"{s.name}: required with DEVICE_BACKEND={backend}")
            continue
        if not runs:
            warnings.append(f"{s.name}: ignored with DEVICE_BACKEND={backend}")
            continue
        if value == "":
            if not s.empty_ok:
                errors.append(f"{s.name}: set but empty; remove it to use the default"
                              + (f" ({s.default})" if s.default else ""))
            continue
        if value != value.strip():
            errors.append(f"{s.name}: {_shown(s, value)} has leading or trailing spaces")
            continue
        if s.check:
            try:
                s.check(value)
            except ValueError as exc:
                errors.append(f"{s.name}={_shown(s, value)}: {exc}")
    if errors:
        return errors, warnings

    # Checks that use the agent's own parsers, once every value above is well-formed (importing cisco reads some
    # of them at import time).
    if backend == "cisco":
        import cisco
        try:
            ports = cisco.expand_ports(env["CISCO_PORTS"])
        except ValueError as exc:
            errors.append(f"CISCO_PORTS={env['CISCO_PORTS']!r}: {exc}; expected e.g. Gi1/0/1-24,Te1/1/3-4")
            ports = None
        if ports and env.get("CISCO_STACK") == "1":
            import cisco_stack
            try:
                cisco_stack.unit_sizes(ports)
            except ValueError as exc:
                errors.append(str(exc))
        if ports and env.get("CISCO_MGIG_PORTS"):
            try:
                cisco.mgig_ports(env["CISCO_MGIG_PORTS"], ports)
            except ValueError as exc:
                errors.append(f"CISCO_MGIG_PORTS={env['CISCO_MGIG_PORTS']!r}: {exc}")
        if ports and env.get("CISCO_POE_PORTS"):
            try:
                cisco.poe_port_names(env["CISCO_POE_PORTS"], ports)
            except ValueError as exc:
                errors.append(f"CISCO_POE_PORTS={env['CISCO_POE_PORTS']!r}: {exc}")
        uplink = env.get("CISCO_UPLINK")
        if ports and uplink and int(uplink) > len(ports):
            errors.append(f"CISCO_UPLINK={uplink}: not a port in CISCO_PORTS (1-{len(ports)})")
        if env.get("CISCO_QOS_SOFTMAX"):
            try:
                cisco.qos_softmax(env["CISCO_QOS_SOFTMAX"])
            except ValueError as exc:
                errors.append(f"CISCO_QOS_SOFTMAX={env['CISCO_QOS_SOFTMAX']!r}: "
                              + (str(exc) if "IOS" in str(exc) else "must be 100-1200 or default"))
        off = {f for f in env.get("DEVICE_FEATURES_OFF", "").split(",") if f}
        if off - cisco.CiscoBackend.optional:
            errors.append(f"DEVICE_FEATURES_OFF: the Catalyst backend cannot withhold "
                          f"{', '.join(sorted(off - cisco.CiscoBackend.optional))}; it can withhold "
                          f"{', '.join(sorted(cisco.CiscoBackend.optional))}")
        if not (uplink and int(uplink)) and "dot1x" not in off:
            warnings.append("CISCO_UPLINK unset: 802.1X is not claimed (any port could be the uplink, which it must "
                            "never close)")
        import cisco_dot1x
        try:
            cisco_dot1x.settings(env.get("CISCO_RADIUS_VRF", ""), env.get("CISCO_RADIUS_SOURCE", ""))
        except ValueError as exc:
            errors.append(str(exc))
    if backend in ("routeros", "junos"):
        up, ports = ("ROUTEROS_UPLINK", "ROUTEROS_PORTS") if backend == "routeros" else ("JUNOS_UPLINK", "JUNOS_PORTS")
        count = len(portcfg.expand_ports(env[ports]))
        if int(env.get(up) or 0) > count:
            errors.append(f"{up}={env[up]}: not a port in {ports} (1-{count})")
    if backend in ("routeros", "junos", "snmp"):
        off = sorted({f for f in env.get("DEVICE_FEATURES_OFF", "").split(",") if f}
                     - ({"igmp-snooping"} if backend == "routeros" else set()))
        if off:
            errors.append(f"DEVICE_FEATURES_OFF: this backend cannot withhold {', '.join(off)}; it can withhold "
                          + ("igmp-snooping" if backend == "routeros" else "nothing"))
    if backend != "sim":
        import controller_api
        if env.get("CONTROLLER_URL"):
            try:
                controller_api.Controller.from_env(env)
            except (ValueError, OSError) as exc:   # ssl errors are OSErrors (a CONTROLLER_CA that is no PEM)
                errors.append(f"CONTROLLER_*: {exc}")
        else:
            stray = sorted(n for n in env if n.startswith("CONTROLLER_") and n in BY_NAME and env[n])
            if stray:
                warnings.append(f"{', '.join(stray)}: ignored without CONTROLLER_URL")
    if backend == "sim" and int(env.get("DEVICE_COPPER_PORTS", "24")) + int(env.get("DEVICE_SFP_PORTS", "2")) < 1:
        errors.append("DEVICE_COPPER_PORTS + DEVICE_SFP_PORTS: the switch needs at least one port")
    return errors, warnings


def _close(a, b):
    """Names one typo apart (a letter missing, extra, changed or two swapped), for the "did you mean" hint."""
    if abs(len(a) - len(b)) > 1:
        return False
    if len(a) == len(b):
        diff = [i for i in range(len(a)) if a[i] != b[i]]
        return len(diff) == 1 or (len(diff) == 2 and diff[1] == diff[0] + 1 and a[diff[0]] == b[diff[1]]
                                  and a[diff[1]] == b[diff[0]])
    short, long_ = sorted((a, b), key=len)
    return any(long_[:i] + long_[i + 1:] == short for i in range(len(long_)))


def check_state_dir(path):
    """None when the agent can keep its state in `path`, or why not."""
    try:
        os.makedirs(path, exist_ok=True)
        probe = os.path.join(path, ".write-test")
        with open(probe, "w") as fh:
            fh.write("ok")
        os.remove(probe)
    except OSError as exc:
        return (f"STATE_DIR={path!r}: not writable by uid {os.getuid()} ({exc.strerror}); mount a volume there "
                f"that this user can write")
    return None


def check_or_exit(env=None, out=sys.stderr):
    """Validate the environment; print every problem and exit EX_CONFIG when there is one."""
    env = os.environ if env is None else env
    errors, warnings = validate(env)
    if not errors:
        problem = check_state_dir(env.get("STATE_DIR", BY_NAME["STATE_DIR"].default))
        if problem:
            errors.append(problem)
    for w in warnings:
        print(f"settings: warning: {w}", file=out)
    if errors:
        for e in errors:
            print(f"settings: error: {e}", file=out)
        print(f"settings: {len(errors)} error(s); the agent did not start (docs/deploy.md, \"Settings\")", file=out)
        sys.exit(EX_CONFIG)


# --- the docs' table ---------------------------------------------------------------------------------------------

def markdown_table():
    """The settings table of docs/deploy.md (tools/env-table.py writes it there)."""
    rows = ["| Variable | Default | Backend | Meaning |", "|---|---|---|---|"]
    for s in SPEC:
        default = "required" if s.required else f"`{s.default}`" if s.default and " " not in s.default else \
            s.default or "unset"
        rows.append(f"| `{s.name}` | {default} | {SCOPES[s.scope]} | {s.doc} |")
    return "\n".join(rows) + "\n"
