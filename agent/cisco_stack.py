"""A stacked Catalyst as a UniFi switch stack, CISCO_STACK=1 (docs/cisco.md, "Stacks"): the units in CISCO_PORTS,
the controller's per-unit config as one config numbered through the stack, and `show switch`. Pure functions.
"""

import itertools
import re

from cisco_num import ascii_int
from stack import stack_settings

SHOW_SWITCH = "show switch"
MAX_UNITS = 4
PER_PORT_RE = re.compile(r"switch\.port\.\d+\.|switch\.vlan\.\d+\.port\.")
PER_ITEM_RE = re.compile(r"switch\.(port|vlan)\.\d+\.")
MROUTE_RE = re.compile(r"(igmp_mroute_port|igmp_mroute_lag)\.\d+")
# Switch#, Role, Mac Address, Priority, H/W Version (blank for a provisioned member), State
SWITCH_RE = re.compile(r"\*?\s*(\d+)\s+(?:Active|Standby|Member)\s+([0-9a-fA-F]{4}\.[0-9a-fA-F]{4}\.[0-9a-fA-F]{4})"
                       r"\s+\d+\s+(?:(?:V\d+|\d+)\s+)?([A-Za-z].*)")


def unit_sizes(ports):
    """The number of ports of each stack member in CISCO_PORTS (expanded names), member 1 first. Members run from 1
    without a gap, 2 to 4 of them, each member's ports together and in order; anything else is a ValueError."""
    members = [int(re.search(r"(\d+)/\d+/\d+$", name).group(1)) for name in ports]
    groups = [(member, len(list(g))) for member, g in itertools.groupby(members)]
    found = [member for member, _ in groups]
    if not 2 <= len(found) <= MAX_UNITS or found != list(range(1, len(found) + 1)):
        raise ValueError(f"CISCO_STACK=1 needs the ports of stack members 1, 2 (up to {MAX_UNITS}), without a gap, "
                         f"each member's together and in order; CISCO_PORTS names members {', '.join(map(str, found))}")
    return [size for _, size in groups]


def _kv(text):
    out = {}
    for line in text.splitlines():
        key, sep, value = line.partition("=")
        if sep:
            out[key.strip()] = value.strip()
    return out


def refusal(system_cfg, units):
    """Why this config must not be applied to a stack of `units`, or None. Without a formed switch stack the
    controller sends a setting of unit 2 as unit 1's."""
    kv = _kv(system_cfg)
    if kv.get("stack.status") != "enabled":
        return "it has no stack.status=enabled, so the controller has formed no switch stack"
    for unit in range(1, units + 1):
        for what, prefix in (("port", f"stack.{unit}.switch.port."), ("VLAN", f"stack.{unit}.switch.vlan.")):
            if not any(k.startswith(prefix) for k in kv):
                return f"it has no {what} settings for unit {unit}"
    return None


def flatten(system_cfg, sizes):
    """(a stack's config as one switch's would read, with ports numbered through the stack; the ports UniFi
    aggregates, which are not translated; notes). VLANs are matched by id, as each unit has its own indexes."""
    kv, notes, aggregated = _kv(system_cfg), [], set()
    stray = [k for k in kv if PER_PORT_RE.match(k)]
    if stray:
        notes.append(f"stack: {len(stray)} port settings name no unit; ignored")
    units = stack_settings({k: v for k, v in kv.items() if k not in stray}, len(sizes))
    offset = {unit: sum(sizes[:unit - 1]) for unit in units}

    def device_wide(unit):
        return {k: v for k, v in units[unit].items() if k.startswith("switch.") and not PER_ITEM_RE.match(k)}

    first = device_wide(1)
    out = {k: v for k, v in units[1].items() if not PER_ITEM_RE.match(k)}
    for unit in list(units)[1:]:
        other = device_wide(unit)
        differs = sorted(k for k in first.keys() | other.keys() if first.get(k) != other.get(k))
        if differs:
            notes.append(f"stack: unit {unit} differs in device-wide settings ({', '.join(differs)}); unit 1's apply "
                         "to the whole stack")

    ports = {}   # port through the stack -> its switch.port.N.* keys
    for unit, settings in units.items():
        for key, value in settings.items():
            m = re.fullmatch(r"switch\.port\.(\d+)\.(.+)", key)
            if m and 1 <= int(m.group(1)) <= sizes[unit - 1]:
                ports.setdefault(offset[unit] + int(m.group(1)), {})[m.group(2)] = value
    for port, p in sorted(ports.items()):
        unit = next(u for u in reversed(list(units)) if port > offset[u])
        where = f"port {port} (unit {unit} port {port - offset[unit]})"
        if p.get("opmode") == "aggregate":
            aggregated.add(port)
            del p["opmode"]
            p.pop("lag", None)   # nothing may group ports by number across units (cisco_lagmirror.lags())
            notes.append(f"{where}: aggregated in UniFi; aggregation is not translated for a stack, so the port is "
                         "left as the switch has it")
        elif p.get("opmode") == "mirror":
            src = ascii_int(p.get("mirror_port"), 1, sizes[unit - 1])
            if src is None:
                notes.append(f"{where}: mirror source {p.get('mirror_port')!r} is not a port of its unit")
            p["mirror_port"] = str(offset[unit] + src) if src else "0"
    for port, p in ports.items():
        out.update({f"switch.port.{port}.{k}": v for k, v in p.items()})

    vlans = {unit: {} for unit in units}        # VLAN id -> (the unit's index, its keys)
    port_vlans = {unit: {} for unit in units}   # (index, port_idx) -> {"mode": ..., "voice": ...}
    for unit, settings in units.items():
        by_index = {}
        for key, value in settings.items():
            m = re.fullmatch(r"switch\.vlan\.(\d+)\.port\.(\d+)\.(\w+)", key)
            if m:
                port_vlans[unit].setdefault((int(m.group(1)), int(m.group(2))), {})[m.group(3)] = value
                continue
            m = re.fullmatch(r"switch\.vlan\.(\d+)\.(.+)", key)
            if m:
                by_index.setdefault(int(m.group(1)), {})[m.group(2)] = value
        for index, keys in sorted(by_index.items()):
            if keys.get("status", "enabled") == "enabled" and keys.get("id"):
                vid = ascii_int(keys["id"], 1, 4094)
                vlans[unit].setdefault(keys["id"] if vid is None else str(vid), (index, keys))

    merged, base = {}, {}
    for unit in units:
        for vid, (index, keys) in vlans[unit].items():
            if vid not in merged:
                used = set(merged.values())
                merged[vid] = index if index not in used else max(used) + 1
                base[vid] = keys
    for vid, m in merged.items():
        prefix = f"switch.vlan.{m}."
        out.update({prefix + k: v for k, v in base[vid].items() if not MROUTE_RE.fullmatch(k)})
        mroute = {"igmp_mroute_port": [], "igmp_mroute_lag": []}
        for unit in units:
            if vid not in vlans[unit]:
                continue
            index, keys = vlans[unit][vid]
            differs = sorted(k for k in base[vid].keys() | keys.keys()
                             if k not in ("id", "mode", "status") and not MROUTE_RE.fullmatch(k)
                             and base[vid].get(k) != keys.get(k))
            if differs:
                notes.append(f"stack: unit {unit} differs in VLAN {vid}'s {', '.join(differs)}; the first unit's "
                             "settings apply")
            for k, v in keys.items():
                found = MROUTE_RE.fullmatch(k)
                if not found:
                    continue
                kind, n = found.group(1), ascii_int(v, 1, 10**6)
                if kind == "igmp_mroute_port":
                    n = offset[unit] + n if n is not None and n <= sizes[unit - 1] else None
                    n = None if n in aggregated else n
                if n is not None and n not in mroute[kind]:
                    mroute[kind].append(n)
        for kind, values in mroute.items():
            out.update({f"{prefix}{kind}.{k}": str(v) for k, v in enumerate(values, start=1)})
        default = base[vid].get("mode")
        for unit, size in enumerate(sizes, start=1):
            index, keys = vlans[unit].get(vid, (None, {}))
            for idx in range(1, size + 1):
                own = port_vlans[unit].get((index, idx), {}) if index is not None else {}
                mode = own.get("mode", keys.get("mode"))
                if mode != default:
                    out[f"{prefix}port.{offset[unit] + idx}.mode"] = mode or "disabled"
                if own.get("voice"):
                    out[f"{prefix}port.{offset[unit] + idx}.voice"] = own["voice"]
    return "\n".join(f"{k}={v}" for k, v in out.items()), aggregated, notes


def left_sessions(lines, left, missing):
    """The numbers of the SPAN sessions in `lines` that are left alone: those with a destination among the `left`
    ports, and those naming a port of `missing`. Both sets hold IOS's long and short port names."""
    out = set()
    for line in lines:
        words = line.split()
        if missing & set(words) or (words[3] == "destination" and left & set(words)):
            out.add(int(words[2]))
    return frozenset(out)


def parse_switch(text):
    """`show switch` -> {member: {"mac": "aa:bb:..", "present": bool}}, or None when nothing reads as its table
    (IOS refused the command). The layout is the one in Cisco's documentation; not proven on hardware."""
    out = {}
    for line in (text or "").splitlines():
        m = SWITCH_RE.fullmatch(line.strip())
        if m:
            digits = m.group(2).replace(".", "").lower()
            mac = ":".join(digits[i:i + 2] for i in range(0, 12, 2))
            state = m.group(3).strip()
            out[int(m.group(1))] = {"mac": mac, "present": (state == "Ready" or state.startswith("HA sync"))
                                    and mac != "00:00:00:00:00:00"}
    return out or None
