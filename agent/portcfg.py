"""UniFi's system_cfg as plain port settings, for backends that share polled.PolledBackend (docs/backends.md).

parse() turns the controller's text into a Config: per UniFi port a Port with the VLANs, name, state and spanning-tree
settings the backend should make the switch run. A backend reads its switch back into the same shape, so comparing,
holding the first push, repairing drift and seeding the controller need no code of their own per vendor. Pure
functions, no switch.
"""

import re
from typing import NamedTuple, Optional

from cisco_num import ascii_int
import seed

ALL = seed.ALL   # a trunk that carries every VLAN


class Port(NamedTuple):
    enabled: bool = True
    name: Optional[str] = None            # None: UniFi's default name, or no label on the switch
    native: Optional[int] = 1             # the untagged VLAN; None: untagged frames are dropped
    tagged: object = frozenset()          # VLAN ids, or ALL
    edge: str = "auto"                    # "enabled", "disabled" or "auto"
    guard: bool = False                   # BPDU guard
    stp: bool = True                      # False: the port takes no part in spanning tree
    lag: Optional[int] = None             # the aggregation it is in, UniFi's number
    loop: bool = False                    # loop protection
    odd: str = ""                         # what the switch does on this port that UniFi cannot express
    isolated: bool = False                # no traffic to other isolated ports
    storm: Optional[frozenset] = None     # storm control, as "broadcast level 5" or "unicast rate 100"; None: not the agent's
    poe: Optional[bool] = None            # None: no PoE there, or not the agent's
    speed: Optional[tuple] = None         # (Mbit/s, full duplex) it is held to; None: negotiated
    egress: int = 0                       # egress limit in kbit/s; 0: none
    mirror: Optional[int] = None          # the port whose traffic is copied to this one


class Config(NamedTuple):
    ports: dict                           # {UniFi port idx: Port}
    vlans: Optional[frozenset] = None     # VLAN ids that exist; None: the switch has no list of them
    stp: bool = True
    priority: Optional[int] = None        # bridge priority; None: leave it
    igmp: Optional[bool] = None           # IGMP snooping on; None: not known, or not the agent's
    other: tuple = ()                     # device-wide states on the switch that a push would change, in words
    tree: Optional[bool] = None           # `stp`, from a backend that also switches spanning tree off
    snoop: Optional[frozenset] = None     # (VLAN id, querier) of the VLANs with IGMP snooping; None: not known per VLAN


def clean_name(name):
    """A port name as a label: printable ASCII without the characters that quote or end a string on a switch's
    command line, at most 200 characters. None for UniFi's default names ("Port 3", "SFP+ 1") or nothing left."""
    s = re.sub(r"[^\x20-\x7e]|[\"\\?$;{}]", "", name or "")
    s = re.sub(r" +", " ", s).strip()[:200].rstrip()
    return None if not s or re.fullmatch(r"(Port|SFP\+?|SFP28) \d+", s) else s


def parse(text, count):
    """(Config, notes) of a system_cfg for a switch with ports 1..count. Notes say what the controller asked for and
    is not translated."""
    kv = {}
    for line in text.splitlines():
        k, sep, v = line.partition("=")
        if sep:
            kv[k.strip()] = v.strip()
    notes, vlans, raw = [], {}, {i: {} for i in range(1, count + 1)}
    for k in kv:
        m = re.fullmatch(r"switch\.vlan\.([0-9]+)\.id", k)
        if not m or kv.get(f"switch.vlan.{m[1]}.status", "enabled") != "enabled":
            continue
        vid = ascii_int(kv[k], 1, 4094)
        if vid is None:
            notes.append(f"VLAN {kv[k]!r}: not a VLAN id (1-4094); left out")
        else:
            vlans[m[1]] = (vid, kv.get(f"switch.vlan.{m[1]}.mode"))
    for k, v in kv.items():
        m = re.fullmatch(r"switch\.port\.([0-9]+)\.([\w.\-]+)", k)
        if m and int(m[1]) in raw:
            raw[int(m[1])][m[2]] = v
    ports = {}
    for idx, p in raw.items():
        native, tagged = None, set()
        for i, (vid, default) in vlans.items():
            mode = kv.get(f"switch.vlan.{i}.port.{idx}.mode", default)
            if mode == "untagged":
                native = vid
            elif mode == "tagged":
                tagged.add(vid)
        native = ascii_int(p.get("pvid"), 1, 4094) or native
        edge = p.get("stp.edge", "auto")
        ports[idx] = Port(
            enabled=p.get("status") != "disabled", name=clean_name(p.get("name")), native=native,
            tagged=frozenset(tagged - {native}), edge=edge if edge in ("enabled", "disabled") else "auto",
            guard=p.get("stp.bpdu_guard") == "enabled", stp=p.get("stp.port_mode", "enabled") != "disabled",
            lag=ascii_int(p.get("lag"), 1, 1000) if p.get("opmode") == "aggregate" else None,
            loop=p.get("keepalive") == "enabled", isolated=p.get("isolation") == "enabled",
            speed=(ascii_int(p["speed"], 1, 10 ** 6) or p["speed"], p.get("duplex") != "disabled")
            if p.get("autoneg") == "disabled" and p.get("speed") else None,
            egress=ascii_int(p.get("egress_rate_limit_kbps"), 1, 10 ** 8) or 0,
            mirror=ascii_int(p.get("mirror_port"), 1, 1000) or 0 if p.get("opmode") == "mirror" else None)
    prio = kv.get("switch.stp.priority")
    priority = ascii_int(prio, 0, 61440)
    if prio and (priority is None or priority % 4096):
        notes.append(f"stp priority {prio!r}: not a multiple of 4096 up to 61440; left as is")
        priority = None
    groups = {}
    for idx, p in ports.items():
        if p.lag:
            groups.setdefault(p.lag, []).append(idx)
    for lag, members in groups.items():   # UniFi keeps an aggregation's settings on its lowest port
        first = ports[members[0]]
        for idx in members:
            ports[idx] = ports[idx]._replace(native=first.native, tagged=first.tagged, edge=first.edge,
                                             guard=first.guard, stp=first.stp, lag=lag if len(members) > 1 else None)
        if len(members) == 1:
            notes.append(f"port {members[0]}: an aggregation of one port is an ordinary port")
    snooping = [(v, kv.get(f"switch.vlan.{i}.igmp_querier_status") == "true") for i, (v, _) in vlans.items()
                if kv.get(f"switch.vlan.{i}.igmp_snooping") == "true"]
    natives = {p.native for p in ports.values() if p.native}
    return Config(ports, frozenset(v for v, _ in vlans.values()) | natives,
                  kv.get("switch.stp.status") == "enabled", priority, bool(snooping), snoop=frozenset(snooping)), notes


def _unmoved(want, features, notes):
    """limit() for the settings the controller offers for every switch."""
    for idx, p in want.ports.items():
        if p.speed and "port-speed" not in features:
            notes.append(f"port {idx}: forced speed {p.speed[0]} is not translated; the port keeps the switch's setting")
            p = p._replace(speed=None)
        if p.mirror is not None and "mirror" not in features:
            notes.append(f"port {idx}: mirror is not translated")
            p = p._replace(mirror=None)
        want.ports[idx] = p


def limit(want, features, notes):
    """`want` without the settings a backend with these `features` does not have, noted where the controller asks for
    one: they then compare as equal and are never sent."""
    want = want._replace(ports=dict(want.ports))
    _unmoved(want, features, notes)
    for feature, field, off, words in (("lacp", "lag", None, "link aggregation"),
                                       ("egress-rate-limit", "egress", 0, "an egress rate limit"),
                                       ("loop-protection", "loop", False, "loop protection"),
                                       ("isolation", "isolated", False, "port isolation")):
        asked = [i for i, p in want.ports.items() if getattr(p, field) != off]
        if asked and feature not in features:
            notes.append(f"ports {asked}: {words} is not translated")
            want = want._replace(ports={i: p._replace(**{field: off}) for i, p in want.ports.items()})
    return want if "igmp-snooping" in features else want._replace(igmp=None, snoop=None)


def as_said(want, live, text, notes):
    """`want` with the switch's own VLANs or spanning-tree settings on each port where the system_cfg `text` says
    nothing about them, each noted: silence is no difference."""
    fields = []
    if not want.vlans:
        fields += ["native", "tagged"]
        notes.append("the controller's config names no VLANs, so the switch's are not compared")
    if not re.search(r"^\s*switch\.(port\.[0-9]+\.)?stp\.", text, re.M):
        fields += ["edge", "guard", "stp"]
        notes.append("the controller's config says nothing about spanning tree, so it is not compared")
    return want._replace(ports={i: p._replace(**{f: getattr(live.ports[i], f) for f in fields}) if i in live.ports else p
                                for i, p in want.ports.items()})


def _vlans(value):
    return value if value == ALL else ",".join(map(str, sorted(value))) or "none"


def diff(want, live):
    """[(where, words, harmless)] for every way `live` differs from `want`; where is a port idx or "switch". A
    difference is harmless when a push may make it on a switch in service without cutting anything off: a VLAN added,
    a trunk's list narrowed by VLANs that do not exist on the switch, or anything on a port that is off on both sides."""
    out = [("switch", w, False) for w in live.other]
    if live.vlans is not None and want.vlans - live.vlans:
        out.append(("switch", f"VLANs missing: {_vlans(want.vlans - live.vlans)}", True))
    if want.stp and not live.stp:
        out.append(("switch", "spanning tree is off", False))
    if want.tree is False and live.tree:
        out.append(("switch", "spanning tree is on, wanted off", False))
    if want.stp and want.priority is not None and live.priority is not None and want.priority != live.priority:
        out.append(("switch", f"bridge priority {live.priority}, wanted {want.priority}", False))
    if None not in (want.igmp, live.igmp) and want.igmp != live.igmp:
        out.append(("switch", f"IGMP snooping {'on' if live.igmp else 'off'}, wanted {'on' if want.igmp else 'off'}", False))
    if None not in (want.snoop, live.snoop) and want.snoop != live.snoop:
        def said(vlans):
            return ", ".join(f"{v}{' as querier' if q else ''}" for v, q in sorted(vlans)) or "none"
        out.append(("switch", f"IGMP snooping in VLANs {said(live.snoop)}, wanted {said(want.snoop)}", False))
    for idx, w in want.ports.items():
        have = live.ports.get(idx)
        if have is None:
            out.append((idx, "not found on the switch", False))
            continue
        off = not have.enabled and not w.enabled
        for field in Port._fields:
            a, b = getattr(have, field), getattr(w, field)
            if a == b:
                continue
            if field == "tagged":
                carried = live.vlans - {w.native} if a == ALL and live.vlans is not None else a
                safe = carried != ALL and not (carried - b if live.vlans is None else (carried - b) & live.vlans) \
                    and not (b - carried if a != ALL else ())
                out.append((idx, f"tagged VLANs {_vlans(a)}, wanted {_vlans(b)}", safe or off))
            elif field == "odd":
                out.append((idx, a, off))
            elif field == "storm":
                out.append((idx, f"storm control {', '.join(sorted(a or ())) or 'off'}, wanted {', '.join(sorted(b or ())) or 'off'}", off))
            else:
                out.append((idx, f"{field} {a}, wanted {b}", off))
    return out


def port_numbers(spec):
    """The ports in "1,3-5" as a frozenset of numbers. Raises ValueError for anything else."""
    out = set()
    for part in spec.split(",") if spec else ():
        m = re.fullmatch(r"([0-9]{1,2})(?:-([0-9]{1,2}))?", part)
        lo, hi = (int(m[1]), int(m[2] or m[1])) if m else (0, 0)
        if not 1 <= lo <= hi:
            raise ValueError("must be port numbers from 1, like 3,5-7")
        out.update(range(lo, hi + 1))
    return frozenset(out)


def protected(want, live, ports, setting):
    """What a push of `want` would change on `ports`, which `setting` says the agent must never change, in words."""
    changes = {}
    for idx, words, _ in diff(want, live):
        if idx in ports:
            changes.setdefault(idx, []).append(words)
    return [f"port {i} is in {setting} and would change ({'; '.join(w)})" for i, w in sorted(changes.items())]


def seed_state(port, features=()):
    """A Port as seed.port_state, for writing the switch's settings into the controller. Aggregation is not seeded."""
    storm, units = {}, set()
    for kind, unit, value in (x.split(" ") for x in port.storm or ()):
        units.add(unit)
        storm[kind[0] + "cast"] = float(value) if "." in value else int(value)
    speed, full = port.speed or (None, True)
    return seed.port_state(enabled=port.enabled, name=port.name, native=port.native, tagged=port.tagged,
                           edge=port.edge, bpdu_guard=port.guard, stp=port.stp, isolation=port.isolated,
                           speed=speed, full_duplex=full, storm={"type": units.pop(), **storm} if len(units) == 1 else None,
                           egress_kbps=port.egress if "egress-rate-limit" in features else None,
                           keepalive=port.loop if "loop-protection" in features else None)


def expand_ports(spec):
    """Interface names from "ether1-24,sfp-sfpplus1-2" or "ge-0/0/0-23,xe-0/1/0-3", UniFi port 1 first. Raises
    ValueError for anything else, a repeated name included."""
    out = []
    for part in spec.split(","):
        m = re.fullmatch(r"([A-Za-z][A-Za-z0-9_./:\-]*?)([0-9]{1,4})(?:-([0-9]{1,4}))?", part.strip())
        if not m:
            raise ValueError(f"{part.strip()!r} is not an interface or a range of them")
        first, last = int(m[2]), int(m[3] or m[2])
        if not first <= last < first + 128:
            raise ValueError(f"{part.strip()!r} is not a rising range of at most 128 ports")
        out += [f"{m[1]}{n}" for n in range(first, last + 1)]
    if len(set(out)) != len(out):
        raise ValueError("an interface is named twice")
    return out
