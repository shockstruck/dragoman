"""What an EdgeSwitch has to be sent to run a config (docs/edgeswitch.md, "What it sets"). Pure functions, no switch.

A State is a port ("0/5"), a port-channel ("3/1"), the spanning tree of the whole switch (BRIDGE), or its IGMP snooping: as a whole
(SNOOPING) and of a VLAN ("vlan 20"), as the `show` commands have it. goal() says what each should be, steps() the commands from one set of states to another: the same function makes a change and
takes it back.

A port keeps its mode where that mode can do what is wanted, and is put in general mode, which can do everything, where it cannot.
The VLANs of ports in an aggregation are those of its port-channel. VLANs are sent one per command, which every firmware takes.
"""

from typing import NamedTuple, Optional

import cliwrite
import portcfg

MAX_VID, MAX_VLANS, MAX_MEMBERS = 4093, 255, 8
BRIDGE, SNOOPING, VLAN = "bridge", "snooping", "vlan"
SPEEDS = {10: "10", 100: "100", 1000: "1000", 10000: "10G", 40000: "40G"}
GROUP = 0                       # the protected ports group that UniFi's port isolation uses
ACCEPT = {"all": "all", "tagged": "vlanonly", "untagged": "admituntaggedonly"}
EDGE = {"enabled": ["spanning-tree edgeport"], "auto": ["no spanning-tree edgeport", "spanning-tree auto-edge"],
        "disabled": ["no spanning-tree edgeport", "no spanning-tree auto-edge"]}


class State(NamedTuple):
    mode: str = "general"           # "general", "access", "trunk"; or BRIDGE, SNOOPING, VLAN
    pvid: int = 1                   # general mode: pvid to accept
    plain: frozenset = frozenset()  # untagged VLANs
    tagged: frozenset = frozenset()
    forbidden: frozenset = frozenset()
    accept: str = "all"             # one of ACCEPT, or what the switch said if it is none
    enabled: bool = True            # for BRIDGE: spanning tree is on; for SNOOPING and VLAN: so is that
    name: str = ""
    access: int = 1                 # access mode
    native: int = 1                 # trunk mode: native, allowed (VLANs, or portcfg.ALL) and tag_native
    allowed: object = portcfg.ALL
    tag_native: bool = False
    stp: bool = True                # takes part in spanning tree
    edge: str = "auto"              # one of EDGE
    lag: str = ""                   # the port-channel it is in
    lacp: bool = True
    static: bool = False            # a port-channel without LACP
    poe: str = ""                   # "auto", "shutdown", "passive24v"; empty: no PoE, or not the agent's
    priority: Optional[int] = None  # BRIDGE only
    protected: bool = False         # port isolation
    storm: frozenset = frozenset()  # as portcfg.Port has it
    speed: str = ""                 # what it is held to, "10000 full"; empty: negotiated
    shape: int = 0                  # egress limit in percent of the line rate, 0: none
    line: int = 0                   # that rate in Mbit/s

    def settled(self):
        """The part to compare: a name may come back shortened, forbidden VLANs change nothing by themselves, the VLANs of another
        mode than the port's do nothing, and neither do those of a port in an aggregation. A speed that does not go back must not
        keep the agent from everything else."""
        out = self._replace(forbidden=frozenset(), name="", speed="", line=0)
        if self.lag:
            return out._replace(mode="", stp=True, edge="auto", protected=False, **NO_GENERAL, **NO_ACCESS, **NO_TRUNK)
        return out._replace(lacp=True, **{} if self.mode == "general" else NO_GENERAL, **{} if self.mode == "access" else NO_ACCESS,
                            **{} if self.mode == "trunk" else NO_TRUNK)

    def vlans(self):
        """The VLANs it uses."""
        if self.mode == "access":
            return frozenset({self.access})
        if self.mode == "trunk":
            return frozenset({self.native}) | (frozenset() if self.allowed == portcfg.ALL else self.allowed)
        return self.plain | self.tagged | ({self.pvid} if self.mode == "general" else set())


NO_GENERAL = {"pvid": 1, "plain": frozenset(), "tagged": frozenset(), "accept": "all"}
NO_ACCESS = {"access": 1}
NO_TRUNK = {"native": 1, "allowed": portcfg.ALL, "tag_native": False}

dump, same, digest = cliwrite.dump, cliwrite.same, cliwrite.digest


def load(data):
    return cliwrite.load(data, State)


def members(states):
    """{port-channel: its ports}, those with none left out."""
    out = {}
    for port, s in states.items():
        if s.lag:
            out.setdefault(s.lag, []).append(port)
    return out


def assign(groups, now):
    """{UniFi's aggregation: port-channel} for `groups` {UniFi's aggregation: its ports}: the one that has the most of the ports
    already, else the first empty one. One that finds none is left out."""
    have, out = members(now), {}
    for lag, ports in sorted(groups.items(), key=lambda g: -max((len(set(g[1]) & set(m)) for m in have.values()), default=0)):
        free = [c for c in now if c.startswith("3/") and c not in out.values()]
        best = max((c for c in free if set(ports) & set(have.get(c, ()))), key=lambda c: len(set(ports) & set(have[c])), default=None) \
            or next((c for c in sorted(free, key=lambda c: int(c[2:])) if c not in have), None)
        if best:
            out[lag] = best
    return out


def vlans_differ(want, live):
    """Whether a port's VLANs have to be changed; both are portcfg.Port."""
    return (want.native, want.tagged) != (live.native, live.tagged) or bool(live.odd)


def percent(kbps, line):
    """An egress limit as the switch has it, in whole percents of the `line` rate in Mbit/s. 0: none."""
    share = max(1, round(kbps / (line * 10))) if kbps and line else 0
    return share if share < 100 else 0


def with_vlans(s, native, tagged, every):
    """State `s` with these VLANs; `every` are the VLANs of the switch, those about to be made included."""
    if s.mode == "access" and native and not tagged:
        return s._replace(access=native)
    if s.mode == "trunk" and native and not s.tag_native:
        allowed = tagged | {native}
        return s._replace(native=native, allowed=portcfg.ALL if s.allowed == portcfg.ALL and allowed == every else allowed)
    plain = frozenset({native} if native else ())
    if s.mode != "general":          # a new general mode: nothing in it is known, so all of it is set
        return s._replace(mode="general", pvid=native or 1, plain=plain, tagged=tagged, accept="all" if native else "tagged",
                          forbidden=every - plain - tagged)
    accept = "tagged" if native is None else "all" if s.accept not in ACCEPT or s.accept == "tagged" or tagged and s.accept == "untagged" \
        else s.accept
    return s._replace(pvid=native or s.pvid, plain=plain, tagged=tagged, accept=accept,
                      forbidden=(s.forbidden | s.plain | s.tagged) - plain - tagged)


def goal(mapped, want, live, now):
    """{name: State} with `want` on the mapped ports and the port-channels they are in; everything else stays as it is."""
    out, every, had, done = dict(now), frozenset(want.vlans | (live.vlans or frozenset())), members(now), set()
    for idx, port in enumerate(mapped, start=1):
        w, l, s = want.ports[idx], live.ports[idx], now[port]
        channel = f"3/{w.lag}" if w.lag else ""
        poe = s.poe if w.poe is None or not s.poe or w.poe == (s.poe != "shutdown") else "auto" if w.poe else "shutdown"
        s = s._replace(enabled=w.enabled, name=w.name or s.name, lag=channel, lacp=s.lacp or bool(channel), poe=poe,
                       storm=s.storm if w.storm is None else w.storm, speed=f"{w.speed[0]} {'full' if w.speed[1] else 'half'}" if w.speed else "",
                       shape=percent(w.egress, s.line))
        if channel:
            out[port] = s
            if channel in done:      # UniFi gives every port of an aggregation the same settings
                continue
            done.add(channel)
            carrier, c = channel, now[channel]
            if channel not in had:
                c = c._replace(static=False, enabled=True)
        else:
            carrier, c = port, s
        # The settings of a port-channel that was empty, or of a port that comes out of one, are not in `live`.
        if vlans_differ(w, l) or now[port].lag != channel and (not channel or channel not in had):
            c = with_vlans(c, w.native, frozenset(w.tagged), every)
        out[carrier] = c._replace(stp=w.stp, edge=w.edge, protected=w.isolated)
    if BRIDGE in now:
        b = now[BRIDGE]
        out[BRIDGE] = b._replace(enabled=b.enabled or want.stp, priority=b.priority if want.priority is None else want.priority)
    if SNOOPING in now and want.snoop is not None:
        on = {v for v, _ in want.snoop}
        out[SNOOPING] = now[SNOOPING]._replace(enabled=now[SNOOPING].enabled or bool(on))
        out.update({f"vlan {v}": State(VLAN, enabled=v in on) for v in every})
    return out


def _general(a, b, every):
    """The commands for general mode; `every` for a port whose settings are not known: each VLAN is then set."""
    out, was, will = [], a.plain | a.tagged, b.plain | b.tagged
    if b.accept != a.accept or every:
        out.append(f"vlan acceptframe {ACCEPT[b.accept]}")
    for v in sorted(will):
        # Tagging is a setting of its own, which outlives the membership: it is set before the port joins.
        if v in b.tagged and (v not in a.tagged or every):
            out.append(f"vlan tagging {v}")
        elif v in b.plain and (v not in a.plain or every):
            out.append(f"no vlan tagging {v}")
        if v not in was or every:
            out.append(f"vlan participation include {v}")
    if b.pvid != a.pvid or every:
        out.append(f"vlan pvid {b.pvid}")
    for v in sorted((was | a.forbidden | every) - will):
        if v in b.forbidden and (v not in a.forbidden or every):
            out.append(f"vlan participation exclude {v}")
        elif v not in b.forbidden:
            out.append(f"vlan participation auto {v}")
        if v in a.tagged:
            out.append(f"no vlan tagging {v}")
    return out


def _vlans(a, b, every):
    fresh = bool(every) or a.mode != b.mode
    out = [f"switchport mode {b.mode}"] if fresh else []
    if b.mode == "general":
        return out + _general(a, b, every or (a.plain | a.tagged | a.forbidden | b.plain | b.tagged | b.forbidden if fresh else frozenset()))
    if b.mode == "access":
        return out + ([f"switchport access vlan {b.access}"] if fresh or a.access != b.access else [])
    if fresh or a.native != b.native:
        out.append(f"switchport trunk native vlan {b.native}")
    if fresh or a.allowed != b.allowed:
        out.append("switchport trunk allowed vlan " + (b.allowed if b.allowed == portcfg.ALL else ",".join(map(str, sorted(b.allowed)))))
    return out


def port_steps(a, b, every=frozenset()):
    """The commands in `interface` that turn State a into b. The port goes off first and on last, and it is in its new
    untagged VLAN before it leaves the old one. `every` as in _general(): for an interface whose own settings were not in use."""
    out = []
    if a.enabled and not b.enabled:
        out.append("shutdown")
    if a.lag and a.lag != b.lag:
        out.append(f"deleteport {a.lag}")
    if b.name != a.name:
        out.append(f"description '{b.name}'")
    if a.static != b.static:
        out.append("port-channel static" if b.static else "no port-channel static")
    if not b.lag:                    # in an aggregation the port-channel's settings count
        if every or a.settled()[:6] != b.settled()[:6] or a.settled()[8:12] != b.settled()[8:12]:
            out += _vlans(a, b, every)
        if b.stp != a.stp or every:
            out.append("spanning-tree port mode" if b.stp else "no spanning-tree port mode")
        if b.edge != a.edge or every:
            out += EDGE[b.edge]
        if b.protected != a.protected or every:
            out.append(f"{'' if b.protected else 'no '}switchport protected {GROUP}")
    kinds = {x.split()[0] for x in b.storm}
    out += [f"no storm-control {x.rpartition(' ')[0]}" for x in sorted(a.storm - b.storm) if x.split()[0] not in kinds]
    out += [f"storm-control {x}" for x in sorted(b.storm - a.storm)]
    if b.shape != a.shape:
        out.append(f"traffic-shape {b.shape}" if b.shape else "no traffic-shape")
    if b.speed != a.speed:
        mbps, _, duplex = b.speed.partition(" ")
        out.append(f"speed {SPEEDS[int(mbps)]} {duplex}-duplex" if b.speed else "auto-negotiate")
    if a.lacp != b.lacp:
        out.append("port lacpmode" if b.lacp else "no port lacpmode")
    if b.lag and a.lag != b.lag:
        out.append(f"addport {b.lag}")
    if b.poe != a.poe and b.poe:
        out.append(f"poe opmode {b.poe}")
    if b.enabled and not a.enabled:
        out.append("no shutdown")
    return out


def steps(now, to, make=(), drop=(), known=frozenset()):
    """Every command from `now` to `to`, with the VLANs to make before and to delete after. `known` are the VLANs of the
    switch. Port-channels come before the ports that join them."""
    def database(commands):
        return ["vlan database", *commands, "exit"] if commands else []
    every = known | frozenset(make) | {v for s in (*now.values(), *to.values()) for v in s.vlans() | s.forbidden}
    was, body = members(now), []
    if BRIDGE in to and to[BRIDGE] != now[BRIDGE]:
        a, b = now[BRIDGE], to[BRIDGE]
        if a.enabled != b.enabled:
            body.append("spanning-tree" if b.enabled else "no spanning-tree")
        if a.priority != b.priority:
            body.append(f"spanning-tree mst priority 0 {b.priority}")
    if SNOOPING in to and to[SNOOPING] != now[SNOOPING]:
        body.append("set igmp" if to[SNOOPING].enabled else "no set igmp")
    snoop = [f"{'' if s.enabled else 'no '}set igmp {name[5:]}" for name, s in to.items()
             if s.mode == VLAN and s.enabled != now.get(name, State(VLAN, enabled=False)).enabled]
    will = members(to)
    for port in sorted(to, key=lambda p: not p.startswith("3/")):        # stable: the ports stay in the switch's order
        if to[port].mode in (BRIDGE, SNOOPING, VLAN):
            continue
        a, b = now[port], to[port]
        fresh = a.lag and not b.lag or port in will and port not in was
        if mine := port_steps(a, b, every if fresh else frozenset()):
            body += [f"interface lag {port[2:]}" if port.startswith("3/") else f"interface {port}", *mine, "exit"]
    return database([f"vlan {v}" for v in sorted(make)] + snoop) + (["configure", *body, "exit"] if body else []) + \
        database([f"no vlan {v}" for v in sorted(drop)])


def _uplink(mapped, want, live, now, uplink, up, management):
    if not uplink:
        return ["EDGESWITCH_UPLINK is not set, and the agent writes only when it knows the uplink for sure"]
    if uplink not in up:
        return [f"port {uplink} (EDGESWITCH_UPLINK) has no link, so it is not the port that leads to the agent"]
    w, l, out = want.ports[uplink], live.ports[uplink], []
    if not w.enabled:
        out.append(f"port {uplink} is the uplink and would be disabled")
    if w.native != l.native:
        out.append(f"port {uplink} is the uplink and its untagged VLAN would change from {l.native} to {w.native}")
    lost = set() if portcfg.ALL in (w.tagged, l.tagged) else (l.tagged - w.tagged) & {management or v for v in l.tagged}
    if lost:
        out.append(f"port {uplink} is the uplink and would lose the tagged VLANs {sorted(lost)}, "
                   + ("which the switch is managed in" if management else "one of which may be the management VLAN"))
    def beside(config):
        return {i for i, p in config.ports.items() if p.lag and p.lag == config.ports[uplink].lag}
    if beside(want) != beside(live):
        out.append(f"port {uplink} is the uplink and its link aggregation would change: do that on the switch")
    s = now.get(now[mapped[uplink - 1]].lag or mapped[uplink - 1]) if mapped[uplink - 1] in now else None
    if s and not out and vlans_differ(w, l) and \
            with_vlans(s, w.native, frozenset(w.tagged), frozenset(want.vlans | (live.vlans or frozenset()))).mode != s.mode:
        out.append(f"port {uplink} is the uplink and would have to leave {s.mode} mode: do that on the switch")
    if w.stp != l.stp:
        out.append(f"port {uplink} is the uplink and its spanning tree would be switched {'on' if w.stp else 'off'}")
    return out


def refusals(mapped, want, live, now, uplink, up, management):
    """Why `want` must not be sent, in words. `up` are the UniFi ports with a link, `management` the VLAN of the switch's own
    address, None when it is not known."""
    out = _uplink(mapped, want, live, now, uplink, up, management)
    if live.vlans is None:
        return out + ["the switch does not list its VLANs (`show vlan brief`)"]
    beyond = sorted(v for v in want.vlans if v > MAX_VID)
    if beyond:
        out.append(f"VLANs {beyond}: the switch goes up to {MAX_VID}")
    if len(want.vlans | live.vlans) > MAX_VLANS:
        out.append(f"more than {MAX_VLANS} VLANs, with those on the switch")
    have, groups = members(now), {}
    for idx, port in enumerate(mapped, start=1):
        w, l, s = want.ports[idx], live.ports[idx], now.get(port)
        if w.lag:
            groups.setdefault(w.lag, []).append(port)
        if s is None:
            out.append(f"port {idx} ({port}) is not on the switch")
        elif w.native is None and not w.tagged:
            out.append(f"port {idx} would have no VLAN at all")
        elif l.odd.startswith("a special"):
            out.append(f"port {idx} ({port}) is {l.odd}, which the agent does not change: map the other ports with EDGESWITCH_PORTS")
    for lag, ports in groups.items():
        channel, joins = f"3/{lag}", set(ports)
        if channel not in now:
            out.append(f"ports {ports}: the switch has no port-channel left for this link aggregation")
        elif len(ports) > MAX_MEMBERS:
            out.append(f"ports {ports}: at most {MAX_MEMBERS} ports fit in a link aggregation")
        elif now[channel].static and channel in have and joins - set(have[channel]):
            out.append(f"ports {ports}: {channel} is a static link aggregation, and UniFi's use LACP: change it on the switch")
    for channel, ports in have.items():
        idxs = [i for i, p in enumerate(mapped, start=1) if p in ports]
        if set(ports) - set(mapped) and any(want.ports[i] != live.ports[i] for i in idxs):
            out.append(f"{channel} also has ports that are not mapped ({', '.join(sorted(set(ports) - set(mapped)))}), so it is not changed")
    return out
