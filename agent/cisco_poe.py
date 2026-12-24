"""PoE on a Catalyst (docs/cisco.md, "PoE"): `show power inline`, UniFi's switch.port.N.poe and a port's
`power inline` line, as pure functions. Only the ports of CISCO_POE_PORTS are read or written. The output layout is
the one in Cisco's command reference; not proven on hardware.
"""

import re

from backend import POE_8023AF, POE_8023AT, POE_MODES
from cisco_portstate import long_name, refused

SHOW = "show power inline"
CAPS = POE_8023AF | POE_8023AT   # Cisco's UPOE is not 802.3bt, so no bt bit
AUTO, NEVER = "power inline auto", "power inline never"
# The lines that set a port's PoE mode; `power inline police`, `... port priority` and the like are not among them.
MODE_RE = re.compile(r"power inline (?:never|(?:auto|static)(?: max \d+)?)")

_WATTS = r"(?:\d+(?:\.\d+)?|n/a)"
MEMBER_RE = re.compile(rf"(\d+)\s+({_WATTS})\s+{_WATTS}\s+(?:-?\d+(?:\.\d+)?|n/a)")
# Interface, Admin, Oper, Power, Device (may be empty or hold spaces), Class, Max
PORT_RE = re.compile(rf"((?:Gi|Te|Tw|Fi)\d+/\d+/\d+)\s+(auto|static|off)\s+(\S+)\s+(\d+(?:\.\d+)?)\s+"
                     rf"(?:.*\s)?(n/a|\d+)\s+{_WATTS}")


def parse_inline(text):
    """`show power inline` -> ({long name: {admin, oper, watts, class}}, {stack member: available watts}), or None
    when IOS refused the command or nothing in the answer reads as its tables."""
    if refused(text):
        return None
    ports, available = {}, {}
    for line in text.splitlines():
        line = line.strip()
        if m := PORT_RE.fullmatch(line):
            name, admin, oper, watts, klass = m.groups()
            ports[long_name(name)] = {"admin": admin, "oper": oper, "watts": float(watts),
                                      "class": None if klass == "n/a" else int(klass)}
        elif (m := MEMBER_RE.fullmatch(line)) and m.group(2) != "n/a":
            available[int(m.group(1))] = float(m.group(2))
    return (ports, available) if ports else None


def status(reading):
    """One port's reading as backend.Backend.poe_status() reports it. `watts` is what IOS allocates to the device,
    and counts only while power is on. The command gives no voltage or current, so none is reported."""
    on = reading["oper"] == "on"
    return {"poe_mode": "off" if reading["admin"] == "off" else "auto", "poe_enable": on, "poe_good": on,
            "poe_class": "Unknown" if reading["class"] is None else f"Class {reading['class']}",
            "poe_power": f"{reading['watts'] if on else 0:.2f}"}


def budget(available, members):
    """Whole watts the given stack members can supply over PoE."""
    return int(sum(available.get(m, 0) for m in members))


def port_lines(port, idx, ifname, notes):
    """The `power inline` line for UniFi's switch.port.N.poe. No key writes nothing: the port is left as it is."""
    raw = port.get("poe")
    if raw is None:
        return []
    mode = POE_MODES.get(raw)
    if mode == "off":
        return [NEVER]
    if mode == "auto":
        return [AUTO]
    notes.append(f"port {idx}: PoE mode {mode or raw} refused on {ifname} (802.3af/at only); left as it was")
    return []


def mode_line(lines):
    """The PoE mode line among a port's running-config lines, or None: IOS leaves the default (auto) out."""
    return next((l.strip() for l in lines if MODE_RE.fullmatch(l.strip())), None)


def running_line(text, ifname):
    """The mode line that puts a port back as `show running-config interface` shows it (the default written out),
    or None when the answer is not that port's config."""
    if not re.search(rf"(?m)^interface {re.escape(ifname)}\s*$", text):
        return None
    return mode_line(text.splitlines()) or AUTO


def settle(desired, sections, record, restoring, names, guard=True):
    """(`desired` fitted to what the switch runs, notes). Where the controller says auto for a port of `names`:
      * a port this agent's power-cycle left off (`restoring`, {name: line}) gets the line it had;
      * a hand-made `static` line or `auto` with a limit already is auto, and stays;
      * with `guard`, a port at `never` for which `record` (the last push) holds no mode line stays off: the agent
        never set its PoE, so the switch's operator did."""
    out, notes = dict(desired), []
    for name in sorted(names):
        block = desired.get(name, [])
        if AUTO not in block:
            continue
        have = mode_line(sections.get(f"interface {name}", []))
        if have == NEVER and name in restoring:
            line = restoring[name]
        elif have and have != NEVER:
            line = have
        elif have == NEVER and guard and not mode_line(record.get(name, [])):
            line = None
            notes.append(f"{name}: PoE is off on the switch and the agent never set it; left off (set the port to Off "
                         f"in UniFi, or turn it on at the switch)")
        else:
            continue
        out[name] = [line if l == AUTO else l for l in block if l != AUTO or line]
    return out, notes
