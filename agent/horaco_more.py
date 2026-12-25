"""What the Horaco backend sets beyond VLANs and ports on or off, on the firmwares in SWITCHES (docs/horaco.md, "What it sets"):
port speed, link aggregation, isolation, mirroring, storm control, egress limits, IGMP snooping and spanning tree.

As in horaco.py the switch's settings are one flat dict, compared field by field. Its keys here:
  ("lag", port): "Trunk1", "Trunk2" or None              ("storm", kind, port): kbit/s, 0 for none; kinds as on the page
  ("reach", port): the ports it may send to              ("egress", port): kbit/s, 0 for none
  ("mirror",): None or (direction, to port, from ports)  ("igmp",): True or False
  ("loop",): (function, interval, recover time)          ("bridge",): (version, priority, max age, hello, delay)
  ("edge", port): (path cost, priority, point to point, edge)
Once the ports of an aggregation are bundled, the switch lists the aggregation in their place. The dict always has the ports.
"""

import re

import portcfg

# (Device Model, Firmware Version, ports). Tested on the vendor's file for the ZX, with either name stored in it.
SWITCHES = {("HC-SWTGW218AS", "V1.9.1", 9), ("ZX-SWTGW218AS", "V1.9.1", 9)}
TREE = frozenset({"stp", "stp-auto-edge"})             # HORACO_STP=1
FEATURES = frozenset({"port-speed", "lacp", "isolation", "mirror", "storm-control", "storm-control-percent",
                      "egress-rate-limit", "igmp-snooping"}) | TREE
LIMITS = {"max_aggregate_sessions": 2, "max_mirror_sessions": 1}
GROUP_MAX = 4                                          # ports in one aggregation

TRUNK, UNTRUNK = "trunk.cgi?page=group", "trunk.cgi?page=group_remove"
REACH, MIRROR, UNMIRROR = "port.cgi?page=isolation", "port.cgi?page=mirroring", "port.cgi?page=delete_mirror"
STORM, IGMP, SNOOP = "fwd.cgi?page=storm_ctrl", "igmp.cgi?page=dump", "igmp.cgi?page=enable_igmp"
EGRESS, LIMIT = "port.cgi?page=bw_ctrl", "port.cgi?page=bwctrl"        # the page, and what its form is sent to
LOOP, BRIDGE, EDGE = "loop.cgi", "loop.cgi?page=stp_global", "loop.cgi?page=stp_port"
PAGES = {"isolation": (REACH,), "mirror": (MIRROR,), "storm-control": (STORM,), "egress-rate-limit": (EGRESS,),
         "igmp-snooping": (IGMP,), "stp": (LOOP, BRIDGE, EDGE)}

KINDS = {"broadcast": 3, "known multicast": 2, "unknown unicast": 0, "unknown multicast": 1}   # in the order of the page's columns
DIRECTIONS = {"Rx": 1, "Tx": 2, "BOTH": 3}
OFF, TREE_ON = "0", "3"                                # the Loop function page: off, 1 loop detection, 3 spanning tree
# Switching spanning tree on or off puts these back in what runs. Saved, the old ones stay until a form replaces them.
NEW_BRIDGE, NEW_EDGE = (1, 32768, 20, 2, 15), (0, 128, "auto", False)
APPLY = "   Apply   "
FORCED = {(10, False): "10half", (10, True): "10full", (100, False): "100half", (100, True): "100full", (1000, True): "1000full",
          (2500, True): "2.5gfull", (10000, True): "10gfull"}
COPPER, SFP = set(FORCED) - {(10000, True)}, {(100, True), (1000, True), (2500, True), (10000, True)}


def levels(bcast, mcast, ucast):
    """Storm control limits in percent as portcfg.Port.storm."""
    return frozenset(f"{kind} level {v:g}" for kind, v in (("broadcast", bcast), ("multicast", mcast), ("unicast", ucast)) if v)


def percents(storm):
    """(broadcast, multicast, unknown unicast) of portcfg.Port.storm, 0 for no limit."""
    said = {x.split(" ")[0]: float(x.split(" ")[2]) for x in storm}
    return tuple(said.get(kind, 0) for kind in ("broadcast", "multicast", "unicast"))


def line_rate(port, sfp):
    return 10_000_000 if port in sfp else 2_500_000


# --- reading -------------------------------------------------------------------------------------------------------

def _rows(page, width):
    """{"Port 3" or "Trunk1": its row} of the table that shows the settings."""
    out = {r[0]: r for r in page.rows if len(r) == width and re.fullmatch(r"Port \d+|Trunk\d+", r[0])}
    if not out:
        raise ValueError("no ports on a settings page: not a switch this backend knows")
    return out


def _numbers(text, bundled):
    """{4, 5, 6} of "4,Trunk1"."""
    out = set()
    for part in re.split(r"[,\s]+", text):
        m = re.fullmatch(r"(\d+)(?:-(\d+))?", part)
        if m:
            out |= set(range(int(m[1]), int(m[2] or m[1]) + 1))
        elif part in bundled.values():
            out |= {p for p, name in bundled.items() if name == part}
        elif part not in ("", "-"):
            raise ValueError(f"{text!r} is not a list of ports")
    return frozenset(out)


def _rate(text):
    if text in ("Off", "Unlimited"):
        return 0
    if not text.isdigit():
        raise ValueError(f"{text!r} is not a rate")
    return int(text)


def _field(text, name):
    """The value of an input, or the selected option of a select."""
    m = re.search(rf'<input[^>]*\bname="{name}"[^>]*\bvalue="(\d+)"', text)
    if not m:
        m = re.search(rf'<select[^>]*\bname="{name}"[^>]*>(?:(?!</select>).)*?<option value="(\d+)"\s+selected', text, re.S)
    if not m:
        raise ValueError(f"no {name} on a settings page: not a switch this backend knows")
    return m[1]


def tree_rows(page, count, bundled):
    """{port: its row} of the Spanning Tree Port Setting page."""
    rows = _rows(page, 10)
    return {i: rows[bundled.get(i, f"Port {i}")] for i in range(1, count + 1)}


def _edge(r):
    if not {r[6], r[8]} <= {"True", "False", "Auto"}:
        raise ValueError(f"{r[0]}: {r[6]!r}, {r[8]!r} are not known on the spanning tree page")
    # The page shows a point-to-point setting of Auto as True after the first form.
    return 0 if r[3] == "Auto" else int(r[3]), int(r[5]), "false" if r[6] == "False" else "auto", r[8] == "True"


def expand(state, bundled):
    """`state` of horaco.cells() with the ports in place of the aggregations they are bundled in, and one spelling of a speed."""
    out = {}
    for k, v in state.items():
        ports = [k[-1]]
        if isinstance(k[-1], str):
            ports = [p for p, name in bundled.items() if name == k[-1]]
            if not ports:
                raise ValueError(f"{k[-1]} is not on the Trunk page")
        if k[0] == "speed":
            v = v[0].replace(" ", "").lower(), v[1]
        out.update({(*k[:-1], p): v for p in ports})
    return out


def cells(pages, groups, bundled, count, features):
    """The settings above. `pages` {path: (text, Page)} has the pages of `features` (PAGES)."""
    ports, out = range(1, count + 1), {}

    def each(path, width):
        rows = _rows(pages[path][1], width)
        missing = [i for i in ports if bundled.get(i, f"Port {i}") not in rows]
        if missing:
            raise ValueError(f"ports {missing} are missing on {path}")
        return {i: rows[bundled.get(i, f"Port {i}")] for i in ports}
    if "lacp" in features:
        out.update({("lag", i): next((g for g, (_, members, _) in groups.items() if i in members), None) for i in ports})
    if "isolation" in features:
        out.update({("reach", i): _numbers(r[1], bundled) for i, r in each(REACH, 2).items()})
    if "mirror" in features:
        r = pages[MIRROR][1].rows[-1]
        if len(r) != 3 or r[0] not in (*DIRECTIONS, "Disable"):
            raise ValueError(f"{r} is not a mirror setting")
        out["mirror",] = None if r[0] == "Disable" else (r[0], int(r[1]), _numbers(r[2], bundled))
    if "storm-control" in features:
        for i, r in each(STORM, 5).items():
            out.update({("storm", kind, i): _rate(v) for kind, v in zip(KINDS, r[1:])})
    if "egress-rate-limit" in features:
        out.update({("egress", i): _rate(r[2]) for i, r in each(EGRESS, 3).items()})
    if "igmp-snooping" in features:
        if 'name="enable_igmp"' not in pages[IGMP][0]:
            raise ValueError("no IGMP setting on the page: not a switch this backend knows")
        out["igmp",] = "enable_igmp" in pages[IGMP][1].checked
    if "stp" in features:
        loop, bridge = pages[LOOP][0], pages[BRIDGE][0]
        out["loop",] = _field(loop, "func_type"), int(_field(loop, "interval_time")), int(_field(loop, "recover_time"))
        out["bridge",] = tuple(int(_field(bridge, f)) for f in ("version", "priority", "maxage", "hello", "delay"))
        out.update({("edge", i): _edge(r) for i, r in tree_rows(pages[EDGE][1], count, bundled).items()})
    return out


def _group(state, port):
    """The ports of the aggregation `port` is in, itself included."""
    name = state.get(("lag", port))
    return frozenset({port} if name is None else {k[1] for k, v in state.items() if k[0] == "lag" and v == name})


def _reach(isolated, every, port, state):
    return every - (isolated - _group(state, port)) if port in isolated else every


def show(config, state, sfp):
    """A portcfg.Config with these settings, as far as `state` has them."""
    every, ports = frozenset(config.ports), {}
    isolated = frozenset(i for i in every if every - {i} - state.get(("reach", i), every))
    mirror, tree = state.get(("mirror",)), state["loop",][0] == TREE_ON if ("loop",) in state else None
    for i, p in config.ports.items():
        odd = [p.odd] if p.odd else []
        if state.get(("lag", i)):
            p = p._replace(lag=min(_group(state, i)))
        if i in isolated:
            p = p._replace(isolated=True)
            if state["reach", i] | {i} != _reach(isolated, every, i, state):
                odd.append(f"it may send to ports {sorted(state['reach', i])} only")
        if mirror and mirror[1] == i:
            source = min(mirror[2], default=0)
            p = p._replace(mirror=source)
            if mirror[0] != "BOTH" or mirror[2] != _group(state, source):
                odd.append(f"it gets a copy of ports {sorted(mirror[2])}, {mirror[0]}")
        if ("storm", "broadcast", i) in state:
            bcast, known, ucast, mcast = (state["storm", kind, i] for kind in KINDS)
            p = p._replace(storm=levels(*(round(v * 100 / line_rate(i, sfp), 4) for v in (bcast, mcast, ucast))))
            if known != mcast:
                odd.append(f"known multicast is limited to {known or 'no'} kbit/s and unknown to {mcast or 'no'}")
        p = p._replace(egress=state.get(("egress", i), 0))
        if tree and state["edge", i][3]:
            p = p._replace(edge="enabled")
        ports[i] = p._replace(odd="; ".join(odd))
    return config._replace(ports=ports, stp=tree is not False, tree=tree, igmp=state.get(("igmp",)),
                           priority=state["bridge",][1] if tree else None)


def show_speed(config, state):
    words = {word: speed for speed, word in FORCED.items()}
    return config._replace(ports={i: p._replace(speed=words.get(state["speed", i][0])) for i, p in config.ports.items()})


# --- what a config becomes here ------------------------------------------------------------------------------------

def asked_storm(text, port, sfp, notes):
    """Port.storm of a port's stormctrl keys in the system_cfg `text`, as the switch can hold it: whole kbit/s."""
    said = dict(re.findall(rf"^\s*switch\.port\.{port}\.stormctrl\.(\w+)=(.*?)\s*$", text, re.M))
    if said.get("status") != "enabled":
        return frozenset()
    if said.get("type", "rate") != "level":
        notes.append(f"port {port}: storm control in packets per second is not translated; set it as a percentage")
        return frozenset()
    out = []
    for kind in ("bcast", "mcast", "ucast"):
        raw = said.get(kind)
        ok = raw is not None and re.fullmatch(r"[0-9]{1,3}(\.[0-9]{1,4})?", raw) and float(raw) <= 100
        if raw is not None and not ok:
            notes.append(f"port {port}: storm control {kind} {raw!r} is not a percentage; left out")
        rate = kbps(float(raw), port, sfp) if ok and float(raw) < 100 else 0             # 100% is no limit
        out.append(round(rate * 100 / line_rate(port, sfp), 4))
    return levels(*out)


def fit(want, text, features, sfp, notes):
    """`want`, parsed from the system_cfg `text`, as this switch can run it, each difference with a note."""
    ports, groups = dict(want.ports), {}
    for i, p in ports.items():
        if p.lag:
            groups.setdefault(p.lag, []).append(i)
    for members in groups.values():          # an aggregation has the settings of its lowest port
        first = ports[members[0]]
        if first.egress:
            notes.append(f"ports {members}: no egress limit in a link aggregation; left out")
        for i in members:
            ports[i] = first._replace(lag=members[0], egress=0)
    together = {i: members[0] for members in groups.values() for i in members}
    isolated = {i for i, p in ports.items() if p.isolated}
    if len({together.get(i, i) for i in isolated}) == 1:
        notes.append(f"port {min(isolated)}: isolation keeps isolated ports apart, and there is only one; nothing to set")
        isolated = set()
    for i, p in ports.items():
        if p.speed and p.speed not in (SFP if i in sfp else COPPER):
            notes.append(f"port {i}: {p.speed[0]} Mbit/s {'full' if p.speed[1] else 'half'} duplex is not a speed of this port; "
                         "it negotiates")
            p = p._replace(speed=None)
        if p.egress:
            rate = p.egress // 16 * 16 if p.egress < line_rate(i, sfp) else 0        # the line rate reads back as no limit
            if rate != p.egress:
                notes.append(f"port {i}: egress limit {p.egress} kbit/s is set as {rate or 'none'}")
            p = p._replace(egress=rate)
        if p.mirror:
            p = p._replace(mirror=together.get(p.mirror, p.mirror))
        if "storm-control" in features:
            p = p._replace(storm=asked_storm(text, together.get(i, i), sfp, notes if together.get(i, i) == i else []))
        tree = "stp" in features and want.stp
        if tree and not p.stp:
            notes.append(f"port {i}: this switch has no spanning tree setting for one port; it takes part")
        ports[i] = p._replace(isolated=i in isolated, guard=False, stp=True, name=None,
                              edge="enabled" if tree and p.edge == "enabled" else "auto")
    if "stp" not in features:
        return want._replace(ports=ports, stp=False, priority=None)
    return want._replace(ports=ports, tree=want.stp, priority=want.priority if want.stp else None)


def kbps(percent, port, sfp):
    return max(1, round(percent * line_rate(port, sfp) / 100)) if percent else 0


def refused(want, live, state, uplink):
    """Why `want` must not be sent, in words."""
    out, groups = [], {}
    for i, p in want.ports.items():
        if p.lag:
            groups.setdefault(p.lag, []).append(i)
    if len(groups) > LIMITS["max_aggregate_sessions"]:
        out.append(f"{len(groups)} link aggregations: the switch has {LIMITS['max_aggregate_sessions']}")
    out += [f"ports {m} in one link aggregation: the switch takes {GROUP_MAX}" for m in groups.values() if len(m) > GROUP_MAX]
    copies = {i: p.mirror for i, p in want.ports.items() if p.mirror is not None}
    if len(copies) > 1:
        out.append(f"ports {sorted(copies)} would be mirror ports: the switch has one")
    for to, source in copies.items():
        if source not in want.ports or source == to:
            out.append(f"port {to} would mirror port {source}, which is not another port of this switch")
        if want.ports[to].lag:
            out.append(f"port {to} would be a mirror port in a link aggregation")
        if to == uplink:
            out.append(f"port {to} is the uplink and would become a mirror port")
    if uplink:
        def members(config):
            lag = config.ports[uplink].lag
            return {i for i, p in config.ports.items() if lag and p.lag == lag}
        if members(want) != members(live):
            out.append(f"port {uplink} is the uplink and its link aggregation would change")
        if want.ports[uplink].speed != live.ports[uplink].speed:
            out.append(f"port {uplink} is the uplink and its speed would change")
    return out


def goal(want, live, now, out, sfp):
    """Puts what `want` asks for beyond VLANs into `out`, a copy of `now`. Only what differs from `live` is touched."""
    if ("lag", 1) in now:
        names = {}
        for lead in sorted({p.lag for p in want.ports.values() if p.lag}):
            had = [now["lag", i] for i, p in want.ports.items() if p.lag == lead and now["lag", i]]
            names[lead] = next((n for n in had if n not in names.values()), None)
        for lead in names:
            names[lead] = names[lead] or next(n for n in ("Trunk1", "Trunk2") if n not in names.values())
        out.update({("lag", i): names.get(p.lag) for i, p in want.ports.items()})
    every, isolated = frozenset(want.ports), frozenset(i for i, p in want.ports.items() if p.isolated)
    was = frozenset(i for i, p in live.ports.items() if p.isolated)
    copy = next(((i, p.mirror) for i, p in want.ports.items() if p.mirror is not None), None)
    if ("mirror",) in now and any(w.mirror != live.ports[i].mirror or live.ports[i].mirror is not None and live.ports[i].odd
                                  for i, w in want.ports.items()):
        out["mirror",] = copy and ("BOTH", copy[0], _group(out, copy[1]))
    for i, w in want.ports.items():
        have = live.ports[i]
        if ("reach", i) in now and (isolated != was or have.odd or w.lag != have.lag):
            out["reach", i] = _reach(isolated, every, i, out)
        if ("storm", "broadcast", i) in now and (w.storm != have.storm or have.odd):
            bcast, mcast, ucast = (kbps(v, i, sfp) for v in percents(w.storm))
            out.update({("storm", kind, i): v for kind, v in zip(KINDS, (bcast, mcast, ucast, mcast))})
        if ("egress", i) in now:
            out["egress", i] = w.egress
        if w.speed != have.speed:
            out["speed", i] = FORCED[w.speed] if w.speed else "auto", now["speed", i][1]
    if ("igmp",) in now:
        out["igmp",] = bool(want.igmp)
    if ("loop",) not in now:
        return
    on = now["loop",][0] == TREE_ON
    if want.stp and want.priority is not None:
        out["bridge",] = (now["bridge",] if on else NEW_BRIDGE)[:1] + (want.priority,) + (now["bridge",] if on else NEW_BRIDGE)[2:]
    elif want.stp != on:
        out["bridge",] = NEW_BRIDGE
    if want.stp or on:
        out.update({("edge", i): (now["edge", i] if on and want.stp else NEW_EDGE)[:3] + (want.stp and w.edge == "enabled",)
                    for i, w in want.ports.items()})
    if want.stp != on:
        out["loop",] = (TREE_ON if want.stp else OFF, *now["loop",][1:])


# --- the forms -----------------------------------------------------------------------------------------------------

class Ports:
    """How the forms name the ports: one by one, or by the aggregation they are bundled in. `count` is 9: the switch numbers the
    aggregations 10 and 11, after its ports 0 to 8 and one it does not have."""

    def __init__(self, count, bundled=None):
        self.count, self.bundled = count, dict(bundled or {})

    def number(self, port):
        name = self.bundled.get(port)
        return port - 1 if name is None else self.count + int(name[5:])

    def name(self, port):
        return self.bundled.get(port, f"Port {port}")

    def together(self, port):
        """The ports a form for `port` changes."""
        name = self.bundled.get(port)
        return [port] if name is None else sorted(p for p, n in self.bundled.items() if n == name)

    def leads(self, ports=None):
        """One port for each thing the switch lists."""
        return [i for i in ports or range(1, self.count + 1) if i == self.together(i)[0]]

    def names(self, ports):
        return [self.name(i) for i in self.leads(sorted(ports))]


def reach_form(port, reach, ports):
    return REACH, [("port", ports.name(port)), *(("isolationlist", n) for n in ports.names(reach)), ("cmd", "portisolation")]


def mirror_form(mirror, ports):
    if mirror is None:
        return UNMIRROR, {"cmd": "del_mirror"}
    direction, to, source = mirror
    return MIRROR, [("mirror_direction", DIRECTIONS[direction]), ("mirroring_port", to - 1),
                    *(("mirrored_port", n) for n in ports.names(source)), ("cmd", "mirror")]


def storm_form(kind, port, rate, ports):
    return STORM, {"storm_filter": KINDS[kind], "portid": ports.name(port), "action": int(bool(rate)), **({"rate": rate} if rate else {}),
                   "cmd": "storm"}


def egress_form(port, rate, ports):
    return LIMIT, {"portid": ports.number(port), "type": 1, "state": int(bool(rate)), **({"rate": rate} if rate else {}), "submit": APPLY,
                   "cmd": "bandwidthcontrol"}


def group_form(name, members):
    return TRUNK, [("id", int(name[5:])), ("trunk_type", 1), *(("ports", i - 1) for i in sorted(members)), ("cmd", "trunk")]


def ungroup_form(name):
    return UNTRUNK, {f"remove_{int(name[5:]) - 1}": "on", "Remove": "    Delete    ", "cmd": "group_remove"}


def loop_form(loop):
    return LOOP, {"func_type": loop[0], "interval_time": loop[1], "recover_time": loop[2], "cmd": "loop"}


def bridge_form(bridge):
    return BRIDGE, {**dict(zip(("version", "priority", "maxage", "hello", "delay"), bridge)), "cmd": "stp"}


def edge_form(port, edge, ports):
    cost, priority, p2p, on = edge
    return EDGE, {"portid": ports.number(port), "cost": cost, "priority": priority, "p2p": p2p, "edge": "true" if on else "false",
                  "submit": APPLY, "cmd": "stp_port"}


def _groups(state):
    out = {}
    for k, v in state.items():
        if k[0] == "lag" and v:
            out.setdefault(v, set()).add(k[1])
    return out


def first_steps(state, to, step, ports):
    """Before the VLANs: aggregations that change are taken apart (a refused form for one deletes it), and a mirror and egress limits
    that an aggregation cannot have go."""
    for name, members in sorted(_groups(state).items()):
        if _groups(to).get(name) != members:
            state.update({("lag", i): None for i in members})
            step(*ungroup_form(name))
            for i in members:
                ports.bundled.pop(i, None)
    if state.get(("mirror",)) and to["mirror",] is None:
        state["mirror",] = None
        step(*mirror_form(None, ports))
    _each(state, to, "egress", lambda i, v: egress_form(i, v, ports), step, ports, lambda v: not v)


def _each(state, to, what, form, step, ports, when=lambda v: True):
    for i in ports.leads():
        v = to.get((what, i))
        if (what, i) in state and state[what, i] != v and when(v):
            state.update({(what, p): v for p in ports.together(i)})
            step(*form(i, v))


def last_steps(state, to, step, ports, state_form):
    """After the VLANs. Spanning tree is last: the switch passes nothing on for half a minute when it starts."""
    _each(state, to, "speed", lambda i, v: state_form(state, i, ports), step, ports)
    _each(state, to, "egress", lambda i, v: egress_form(i, v, ports), step, ports)
    for i in ports.leads():
        for kind in KINDS:
            v = to.get(("storm", kind, i))
            if ("storm", kind, i) in state and state["storm", kind, i] != v:
                state.update({("storm", kind, p): v for p in ports.together(i)})
                step(*storm_form(kind, i, v, ports))
    _each(state, to, "reach", lambda i, v: reach_form(i, v, ports), step, ports)
    if state.get(("igmp",)) != to.get(("igmp",)):
        state["igmp",] = to["igmp",]
        step(SNOOP, {"enable_igmp": "on"} if to["igmp",] else {})
    if state.get(("mirror",)) != to.get(("mirror",)):
        state["mirror",] = to["mirror",]
        step(*mirror_form(to["mirror",], ports))
    for name, members in sorted(_groups(to).items()):
        if _groups(state).get(name) != members:
            state.update({("lag", i): name for i in members})
            step(*group_form(name, members))
    if ("loop",) not in state:
        return
    if state["loop",] != to["loop",]:
        had = dict(state)
        if TREE_ON in (state["loop",][0], to["loop",][0]):
            state["bridge",] = NEW_BRIDGE
            state.update({k: NEW_EDGE for k in state if k[0] == "edge"})
        state["loop",] = to["loop",]
        step(*loop_form(to["loop",]))
        if had["loop",][0] == TREE_ON:           # or they would be back after a restart
            if had["bridge",] != NEW_BRIDGE:
                step(*bridge_form(NEW_BRIDGE))
            for i in ports.leads():
                if had["edge", i] != NEW_EDGE:
                    step(*edge_form(i, NEW_EDGE, ports))
    if state["bridge",] != to["bridge",]:
        state["bridge",] = to["bridge",]
        step(*bridge_form(to["bridge",]))
    _each(state, to, "edge", lambda i, v: edge_form(i, v, ports), step, ports)


def stops_forwarding(page, after):
    """Whether the switch passes nothing on for a while after this form, the agent's own connection included."""
    return page in (LOOP, BRIDGE) and after["loop",][0] == TREE_ON


WORDS = {"lag": "link aggregation of port {}", "reach": "ports that port {} may send to", "mirror": "mirroring", "storm": "{} limit of port {}",
         "egress": "egress limit of port {}", "igmp": "IGMP snooping", "loop": "loop function", "bridge": "spanning tree",
         "edge": "spanning tree of port {}"}
