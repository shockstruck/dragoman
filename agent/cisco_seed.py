"""The Catalyst side of the first-push hold and of seeding the controller (seed.py, docs/seed.md).

While the first push after an adoption is held, cisco.py compares the controller's config with the running config
(cisco_drift.diff). The config goes through only when every difference is harmless (harmless()): LLDP on, a VLAN
created, `switchport nonegotiate`, or a trunk's allowed list narrowed to the VLANs the switch actually has. For
the ports and device settings that differ otherwise, the switch's own state is read from its running config
(port_state(), device_state()) and written into the controller (seed.Seeder). Site-wide settings (jumbo frames,
DHCP snooping, IGMP, the spanning-tree mode) belong to every switch of the site and are never seeded: they keep
the push held until the operator decides. The controller's blocked clients are not a new device's defaults but the
site's own decision, so their drop entries never hold the push.
"""

import re

import cisco_drift as drift
import cisco_multicast as multicast
import cisco_edgeport as edgeport
import seed

RESERVED_VLANS = frozenset(range(1002, 1006))   # IOS's FDDI and Token Ring VLANs: listed, never carry traffic
HARMLESS_MISSING = re.compile(r"lldp run|switchport nonegotiate|vlan \d+|errdisable recovery cause (bpduguard|loopback)"
                              r"|no ip dhcp snooping information option")


def harmless(d, switch_vlans):
    """True for a difference that a push may make on a switch carrying traffic: it adds LLDP, a VLAN,
    `nonegotiate` (no DTP; every port gets an explicit mode), the recovery of BPDU-guarded or loop-detected ports
    (it acts only on a port that is already err-disabled), or turns off DHCP option 82 under snooping (a plain DHCP
    server rejects requests that carry it), or narrows a trunk's allowed list by VLANs that do not exist on the
    switch, so nothing on that trunk loses its VLAN."""
    if d.kind in ("missing", "unwanted") and multicast.DROP_RE.fullmatch(d.line or ""):
        return True   # blocked clients: the site's list, not the defaults of a newly adopted device
    if d.kind == "missing":
        return bool(HARMLESS_MISSING.fullmatch(d.line))
    if d.kind == "value" and d.key == "qos queue-softmax-multiplier":
        return True   # the operator's buffer policy (CISCO_QOS_SOFTMAX), not a controller setting; no traffic stops
    if d.kind == "value" and d.key == "switchport trunk allowed vlan":
        have, want = d.have, d.want
        if isinstance(have, frozenset) and isinstance(want, frozenset):
            return want <= have and not (have - want) & (frozenset(switch_vlans) - RESERVED_VLANS)
    return False


def blocking(found, switch_vlans):
    """{block: differences} of `found` (cisco_drift.diff) that are not harmless."""
    out = {}
    for key, ds in found.items():
        bad = [d for d in ds if not harmless(d, switch_vlans)]
        if bad:
            out[key] = bad
    return out


STORM_RE = re.compile(r"storm-control (broadcast|multicast|unicast) level (pps )?(\S+)(?: \S+)?")
PORTFAST_RE = re.compile(r"spanning-tree portfast(?: edge)?( trunk)?")


def port_state(lines, rates=None, poe=False):
    """(seed.port_state, notes) for one interface as `show running-config` shows it (IOS leaves defaults out; the
    keepalive a port runs by default is written in, cisco_edgeport.annotate_running). `rates` are the agent's
    egress policies (cisco_edgeport.policies). `poe`: the port is one of CISCO_POE_PORTS, so its mode is read."""
    notes = []
    mode, access, native, allowed = None, 1, 1, drift.ALL_VLANS
    desc, shut, speed, duplex = None, False, None, None
    portfast, guard, bpdufilter, protected = False, False, False, False
    storm, macs, portsec = {}, [], False
    powered = True
    for line in lines:
        l = line.strip()
        f = drift.family(l)
        if f and f[1] is not None:
            key, value = f[0], f[1]
            if key == "switchport mode":
                mode = value
            elif key == "switchport access vlan":
                access = int(value)
            elif key == "switchport trunk native vlan":
                native = int(value)
            elif key == "switchport trunk allowed vlan":
                allowed = value
            elif key == "description":
                desc = value
            elif key == "speed" and value.isdigit():
                speed = int(value)
            elif key == "duplex":
                duplex = value
            elif key == "power inline":
                powered = value != "never"
            continue
        m = re.fullmatch(r"switchport trunk allowed vlan add (.+)", l)
        if m:
            allowed = frozenset(allowed) | drift.vlan_set(m.group(1))
            continue
        m = PORTFAST_RE.fullmatch(l)
        if m:
            portfast = "trunk" if m.group(1) else "access"
            continue
        m = STORM_RE.fullmatch(l)
        if m:
            kind, pps, value = m.groups()
            value = drift._pps(value) if pps else value
            storm[kind] = ("rate" if pps else "level", float(value))
            continue
        m = drift.SECURE_MAC_RE.fullmatch(l)
        if m and not m.group(1):
            hexd = re.sub(r"[^0-9a-f]", "", m.group(2).lower())
            mac = ":".join(hexd[i:i + 2] for i in range(0, 12, 2))
            if len(hexd) == 12 and mac not in macs:
                macs.append(mac)
            continue
        if l == "shutdown":
            shut = True
        elif l == "spanning-tree bpduguard enable":
            guard = True
        elif l == "spanning-tree bpdufilter enable":
            bpdufilter = True
        elif l == "switchport protected":
            protected = True
        elif l == "switchport port-security":
            portsec = True
        elif l.startswith("switchport port-security mac-address sticky"):
            notes.append("sticky secure MACs cannot be expressed in UniFi")
        elif l.startswith("channel-group "):
            notes.append(f"in an EtherChannel ({l}); aggregation is not seeded")
        elif l.startswith("service-policy output ") and not (rates and l.split()[2] in rates):
            notes.append(f"{l}: a service policy UniFi has no setting for")
    edge = edgeport.port_state(lines, rates)
    voice = edge["voice"] or 0
    if mode == "trunk":
        tagged = seed.ALL if allowed == drift.ALL_VLANS else frozenset(allowed) - {native}
        if isinstance(allowed, frozenset) and native not in allowed:
            notes.append(f"trunk does not carry its native VLAN {native}; UniFi always does")
        elif not tagged:
            notes.append("trunk carrying only its native VLAN; UniFi makes that an access port")
        if voice:
            notes.append(f"voice VLAN {voice} on a trunk, where IOS does not support it; not seeded")
            voice = 0
    else:
        if mode != "access":
            notes.append(f"no switchport mode (DTP {mode or 'dynamic'}); seeded as an access port in VLAN {access}")
        native, tagged = access, frozenset()
        if voice == access:
            voice = 0
        if voice:   # UniFi's voice VLAN is a tagged VLAN of the port
            tagged = frozenset({voice})
    if "unicast" in storm:
        notes.append("unicast storm control has no UniFi equivalent (UniFi's limits unknown unicast)")
    kinds = {t for t, _ in (storm[k] for k in ("broadcast", "multicast") if k in storm)}
    if len(kinds) > 1:
        notes.append("storm control mixes pps and percent; UniFi has one type per port, not seeded")
        storm_state = None
    elif kinds:
        def num(v):
            return int(v) if v == int(v) else v
        storm_state = {"type": kinds.pop(), "bcast": num(storm["broadcast"][1]) if "broadcast" in storm else None,
                       "mcast": num(storm["multicast"][1]) if "multicast" in storm else None}
    else:
        storm_state = None
    if portsec and not macs:
        notes.append("port security without fixed MACs cannot be expressed (UniFi reads an empty list as disabled)")
    if speed is not None and duplex not in ("full", "half"):
        notes.append(f"forced speed {speed} with duplex {duplex or 'auto'}; UniFi forces both")
    stp_edge = "enabled" if portfast == ("trunk" if mode == "trunk" else "access") else "disabled"
    return seed.port_state(
        enabled=not shut, name=desc, native=native, tagged=tagged, speed=speed, full_duplex=duplex != "half",
        edge=stp_edge, bpdu_guard=guard and not bpdufilter, stp=not bpdufilter, isolation=protected,
        storm=storm_state, secure_macs=macs if portsec and macs else None, keepalive=edge["keepalive"],
        lldpmed=edge["lldpmed"], egress_kbps=edge["egress_kbps"] or 0, voice=voice,
        poe=("auto" if powered else "off") if poe else None), notes


def device_state(top, stp_mode):
    """{"name": hostname, "stp_priority": bridge priority} from the running config's top-level lines. The priority
    is None when VLANs run different ones: UniFi has one per device, and seeding any of them would have a later push
    set it on every VLAN (and perhaps give up root where the switch is root)."""
    out = {"name": None, "stp_priority": 32768}
    prio = r"spanning-tree mst 0 priority (\d+)" if stp_mode == "mst" else r"spanning-tree vlan (\S+) priority (\d+)"
    found = set()
    for l in top:
        m = re.fullmatch(r"hostname (\S+)", l)
        if m:
            out["name"] = m.group(1)
        m = re.fullmatch(prio, l)
        if m:
            found.add(int(m.group(m.lastindex)))
    if len(found) == 1:
        out["stp_priority"] = found.pop()
    elif found:
        out["stp_priority"] = None
    return out


def plan(found, running_text, port_names, stp_mode, named=True, poe=frozenset()):
    """What to write into the controller for the blocking differences `found`: ({port idx: port_state},
    {device setting: value}, notes). Blocks that seeding cannot reach are named in the notes. `named` is False when
    the controller's config names no device (no resolv.host.1.name): the switch's hostname is then written too.
    `poe` names the PoE ports (CISCO_POE_PORTS)."""
    top, sections = drift.parse_running(running_text)
    ports, device, notes = {}, {}, []
    if not named and device_state(top, stp_mode)["name"]:
        device["name"] = device_state(top, stp_mode)["name"]
    rates = edgeport.policies(sections)
    for idx, name in enumerate(port_names, start=1):
        if name in found:
            state, n = port_state(sections.get(f"interface {name}", []), rates, name in poe)
            ports[idx] = state
            notes += [f"port {idx} ({name}): {x}" for x in n]
    live = device_state(top, stp_mode)
    mixed = False
    for key, ds in found.items():
        if key in port_names:
            continue
        rest = []
        for d in ds:
            if key == "global" and d.kind == "missing" and d.line.startswith("hostname ") and live["name"]:
                device["name"] = live["name"]
            elif key == "@stp" and d.kind == "value" and d.key.endswith(" priority") and live["stp_priority"]:
                device["stp_priority"] = live["stp_priority"]
            elif key == "@stp" and d.kind == "value" and d.key.endswith(" priority"):
                rest.append(d)
                mixed = True
            else:
                rest.append(d)
        if rest:
            notes.append(f"{key}: {'; '.join(rest)} (not seeded: a site setting or not translated back)")
    if mixed:
        notes.append("@stp: the switch runs different priorities per VLAN and UniFi has one per device, so none is "
                     "seeded (set them alike on the switch, or set the priority in the controller)")
    return ports, device, notes
