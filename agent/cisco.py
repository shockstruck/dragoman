"""Cisco backend for the agent: a real Catalyst behind the UniFi controller (docs/cisco.md).

The agent keeps speaking UniFi's inform protocol; this backend supplies the truth behind it:
  * read: port state, counters, MAC table, LLDP, uptime, CPU, temperature and modules over RESTCONF, spanning-tree
    state, port alerts and 802.1X sessions over SSH (cisco_telemetry.py, cisco_stp.py, cisco_portstate.py,
    cisco_dot1x.py);
  * write: UniFi's system_cfg translated to IOS-XE commands, compared with the running config, and the difference
    sent over SSH, running config only unless CISCO_SAVE=1 (saving is the operator's choice); a reboot or a hand
    change is found and put back (cisco_drift.py). The first config after an adoption is held until it matches
    the switch, and the controller is seeded from the switch to get there (cisco_seed.py, seed.py).

The agent reads from the running config how it reaches the switch (cisco_mgmt.py): out of band (Gi0/0 in
Mgmt-vrf, never in the port map) nothing it writes is on that path; in band it does not route and keeps SSH and
HTTPS to the management address open in its ACL; an SVI or `ip routing` it did not make is never rewritten or
removed. Settings the translator does not handle yet are logged, not guessed. With CISCO_APPLY=0 it only logs the
commands it would send. The switch's TLS certificate and SSH host key are pinned on first use (pin.py).
"""

import asyncio
import base64
import json
import logging
import os
import re
import socket
import time
import urllib.parse
import urllib.request

import asyncssh

from backend import COMMANDS, Backend, dispatch, port_arg
import cisco_drift as drift
import cisco_seed
import controller_api
import seed
import cisco_session as session
import cisco_stp
import cisco_portpolicy as policy
import cisco_lagmirror as lagmirror
import cisco_site
import cisco_multicast as multicast
import blocklist
import cisco_edgeport as edgeport
import cisco_dot1x as dot1x
import cisco_l3
from cisco_num import ascii_int
import cisco_acl
import cisco_mgmt
import cisco_objects
import cisco_telemetry
import cisco_cmd
import cisco_poe
import cisco_stack
import pin
import cisco_portstate
import lifecycle
from stack import Stacked

log = logging.getLogger("dragoman.cisco")

GE_CAPS, SFP_CAPS = 1048623, 1048928   # what a real US24PRO reports for a gigabit and an SFP+ port
MGIG_CAPS = 1049064   # multigigabit copper: 100M, 1G, 2.5G, 5G, 10G full duplex and autonegotiation; no 10M
MAX_AGGREGATES = 32


def ios_error(line):
    """An output line that means IOS refused a command; known harmless notices are not errors."""
    line = line.strip()
    return (session.is_error(line) or bool(policy.ERROR_RE.match(line) or edgeport.ERROR_RE.match(line))) \
        and not cisco_stp.BENIGN.match(line)


def expand_ports(spec):
    """'Gi1/0/1-24,Te1/1/3-4' -> ['GigabitEthernet1/0/1', ..., 'TenGigabitEthernet1/1/4']."""
    full = {"Gi": "GigabitEthernet", "Te": "TenGigabitEthernet"}
    out = []
    for part in spec.split(","):
        m = re.fullmatch(r"(Gi|Te)(\d+/\d+/)(\d+)(?:-(\d+))?", part.strip())
        if not m:
            raise ValueError(f"bad port spec {part!r}")
        kind, prefix, a, b = m.group(1), m.group(2), int(m.group(3)), int(m.group(4) or m.group(3))
        out += [f"{full[kind]}{prefix}{n}" for n in range(a, b + 1)]
    return out


def _named(spec):
    """The names of an optional port spec; [] when it is unset."""
    named = []
    for part in spec.split(",") if spec else ():
        expanded = expand_ports(part)
        if not expanded:
            raise ValueError(f"bad port spec {part!r}: the range runs backwards")
        named += expanded
    return named


def mgig_ports(spec, ports):
    """CISCO_MGIG_PORTS as a set of names, each a TenGigabitEthernet port of `ports` (CISCO_PORTS)."""
    named = _named(spec)
    for name in named:
        if not name.startswith("TenGigabitEthernet"):
            raise ValueError(f"{name} is not a TenGigabitEthernet port")
        if name not in ports:
            raise ValueError(f"{name} is not in CISCO_PORTS")
    return frozenset(named)


def poe_port_names(spec, ports):
    """CISCO_POE_PORTS as a set of names, each a port of `ports` (CISCO_PORTS)."""
    named = _named(spec)
    for name in named:
        if name not in ports:
            raise ValueError(f"{name} is not in CISCO_PORTS")
    return frozenset(named)


def parse_cfg(text):
    """The parts of UniFi's system_cfg the translator understands."""
    kv = {}
    for line in text.splitlines():
        k, sep, v = line.partition("=")
        if sep:
            kv[k.strip()] = v.strip()
    vlans = {}   # UniFi vlan index -> {"id": int, "mode": default membership}
    for k, v in kv.items():
        m = re.fullmatch(r"switch\.vlan\.(\d+)\.(id|mode|status)", k)
        if m:
            vlans.setdefault(int(m.group(1)), {})[m.group(2)] = v
    vlans = {i: d for i, d in vlans.items() if d.get("status", "enabled") == "enabled" and d.get("id")}
    notes = []
    for i, d in list(vlans.items()):
        vid = ascii_int(d["id"], 1, 4094)
        if vid is None:
            notes.append(f"VLAN {d['id']!r}: not a VLAN id (1-4094); left out")
            del vlans[i]
        else:
            d["id"] = str(vid)
    ports = {}
    for k, v in kv.items():
        m = re.fullmatch(r"switch\.port\.(\d+)\.([\w.\-]+)", k)
        if m:
            ports.setdefault(int(m.group(1)), {})[m.group(2)] = v
        m = re.fullmatch(r"switch\.vlan\.(\d+)\.port\.(\d+)\.mode", k)
        if m:
            ports.setdefault(int(m.group(2)), {}).setdefault("vlan_modes", {})[int(m.group(1))] = v
    edgeport.parse_voice(kv, vlans, ports)
    return {"notes": notes, "vlans": vlans, "ports": ports, "site": cisco_site.parse(kv, vlans), "dot1x": dot1x.parse(kv),
            "multicast": multicast.parse(kv, vlans), "l3": cisco_l3.parse(kv), "acl": cisco_acl.parse(kv),
            "qos": sorted({m.group(1) for m in map(re.compile(r"switch\.qos\.(\d+)\.mode").fullmatch, kv) if m}),
            "stp_status": kv.get("switch.stp.status"), "stp_version": kv.get("switch.stp.version"),
            "stp_priority": kv.get("switch.stp.priority"), "hostname": kv.get("resolv.host.1.name")}


def port_vlans(cfg, idx):
    """(native vlan id or None, sorted tagged vlan ids) for UniFi port idx."""
    p = cfg["ports"].get(idx, {})
    modes = p.get("vlan_modes", {})
    native, tagged = None, []
    for vi, d in cfg["vlans"].items():
        mode = modes.get(vi, d.get("mode"))
        if mode == "untagged":
            native = int(d["id"])
        elif mode == "tagged":
            tagged.append(int(d["id"]))
    pvid = ascii_int(p.get("pvid"), 1, 4094)
    if pvid:
        native = pvid
    return native, sorted(set(tagged) - {native})


def description(name):
    """A UniFi port name as an IOS description: printable ASCII only, no "?" (typed on a vty it calls up IOS's
    help instead, so the line's echo never arrives and the push stops), runs of spaces collapsed, at most 200
    characters (IOS's limit). None when nothing is left or the name is UniFi's default ("Port 3", "SFP+ 1")."""
    s = re.sub(r"[^\x20-\x7e]|\?", "", name or "")
    s = re.sub(r" +", " ", s).strip()[:200].rstrip()
    if not s or re.fullmatch(r"(Port|SFP\+?|SFP28) \d+", s):
        return None
    return s


def vlan_lines(native, tagged):
    """The switchport lines for a port (or port-channel) with this native VLAN and tagged set."""
    if not tagged:
        # Clear the trunk lines too, so a port that was a trunk reads as a plain access port.
        return ["switchport mode access", "switchport nonegotiate", f"switchport access vlan {native}",
                "no switchport trunk native vlan", "no switchport trunk allowed vlan"]
    allowed = ",".join(str(v) for v in sorted(set(tagged) | {native}))
    # nonegotiate: no Cisco DTP frames toward UniFi switches, which do not speak it.
    return ["switchport mode trunk", "switchport nonegotiate", "no switchport access vlan",
            f"switchport trunk native vlan {native}", f"switchport trunk allowed vlan {allowed}"]


def qos_softmax(value=None):
    """CISCO_QOS_SOFTMAX: None (unset: the switch's own setting is left alone), 0 ("default": IOS's default, 100)
    or a multiplier 100-1200. A 10G uplink into 1G ports drops microbursts with the default (docs/cisco.md)."""
    v = (os.environ.get("CISCO_QOS_SOFTMAX", "") if value is None else value).strip().lower()
    if v == "":
        return None
    if v in ("default", "off"):
        return 0
    n = int(v)
    if not 100 <= n <= 1200:
        raise ValueError(f"CISCO_QOS_SOFTMAX {n}: IOS takes 100-1200")
    return n


# The parsed port keys of each optional edge-port feature (cisco_edgeport.py), dropped when it is withheld.
WITHHELD_PORT_KEYS = {"lldp-med": ("lldpmed.opmode", "lldpmed.topology_notify", "voice"),
                      "loop-protection": ("keepalive",), "egress-rate-limit": ("egress_rate_limit_kbps",)}


def render(cfg, port_names, stp_mode="rapid-pvst", uplink=None, softmax=None, blocked=None, own_macs=frozenset(),
           radius=(None, None), features=None, keep_open=(), hand_svis=frozenset(), hand_routing=False,
           poe=frozenset()):
    """Desired IOS config as blocks: "global" (sent line by line), "@stp", "@egress" and "@dot1x" (global blocks
    sent whole when they change), one block per mapped interface, a "Port-channelN" block per aggregation, "late"
    (global lines sent after the interfaces), "monitor" (SPAN lines) and the set blocks "mrouter" and "blocked"
    (drift.SET_BLOCKS: reconciled line by line against what the switch has in their scope). `uplink` is the UniFi
    index of the uplink port (CISCO_UPLINK), which DHCP snooping trusts and 802.1X never closes (without it no port
    gets 802.1X: any port could be the way up). `blocked` is the
    controller's blocked clients (None: not known yet, the switch's drop entries are left alone) and `own_macs` the
    switch's own addresses in IOS's dotted form, which are never dropped. `radius` is (CISCO_RADIUS_VRF,
    CISCO_RADIUS_SOURCE). `features` is what the backend claims (None: all): the translator of an optional feature
    the operator withholds is skipped, and its blocks left out, so nothing is written or removed for it.
    `keep_open` (the management addresses of a switch managed in band), `hand_svis` and `hand_routing` (an SVI or
    `ip routing` the agent did not make) come from the running config (cisco_mgmt.py). `poe` names the ports whose
    PoE the controller sets (CISCO_POE_PORTS, cisco_poe.py). cfg["left"] (a stack only) holds the ports that are left
    as the switch has them, with no block and no line of their own; cfg["missing"] those of an absent stack member;
    cfg["kept"] the numbers of the SPAN sessions left as they are, which no mirror takes.
    Returns (blocks, notes); commands() turns two of these into the IOS commands between them."""
    out, notes = {}, list(cfg.get("notes", []))
    claimed = (lambda name: True) if features is None else features.__contains__
    # Port keys of the withheld edge-port features (the controller sends the voice line even without the LLDP-MED
    # claim, so it is dropped here, not left to the controller).
    drop = {k for f, keys in WITHHELD_PORT_KEYS.items() if not claimed(f) for k in keys}
    if drop:
        cfg = dict(cfg, ports={i: {k: v for k, v in p.items() if k not in drop} for i, p in cfg["ports"].items()})
    if not claimed("dot1x"):
        cfg = dict(cfg, dot1x=None)
    left, missing = cfg.get("left", frozenset()), cfg.get("missing", frozenset())
    wanted = cfg["ports"]
    if left:
        wanted = {i: p for i, p in wanted.items() if not (p.get("opmode") == "mirror" and (
            i in left or ascii_int(p.get("mirror_port"), 1, len(port_names)) in missing))}
        if uplink in left and cfg["site"]["dhcp_snoop"] is not None:
            # Snooping without the trust line on the uplink would drop every DHCP offer.
            cfg = dict(cfg, site=dict(cfg["site"], dhcp_snoop=None))
            notes.append("DHCP snooping left as the switch has it: the uplink port is left alone")
    member_of, masters, span, lag_notes = lagmirror.plan(wanted, port_names, stack="left" in cfg,
                                                    kept=cfg.get("kept", frozenset()))
    notes += lag_notes
    g = ["lldp run"]   # UniFi draws its topology from LLDP; IOS-XE has it off by default
    if softmax:   # qos_softmax(): None leaves the switch's buffer setting alone
        g.append(f"qos queue-softmax-multiplier {softmax}")
    elif softmax == 0:   # IOS refuses the bare "no" form (Incomplete command); 100 is its default and not shown
        g.append("qos queue-softmax-multiplier 100")
    svis, l3_blocks, l3_vlans, l3_notes = (cisco_l3.render(cfg["l3"], description, hand_svis, hand_routing)
                                           if claimed("l3-routing") else ({}, {}, set(), []))
    notes += l3_notes
    for vid in sorted({int(d["id"]) for d in cfg["vlans"].values()} | l3_vlans):
        if vid != 1:
            g += [f"vlan {vid}"]   # a routed network's VLAN, even if no port carries it
    acl_block, acl_notes = cisco_acl.render(cfg["acl"], keep_open=keep_open) if claimed("acl-ip") else (None, [])
    notes += acl_notes
    if cfg["qos"]:
        notes.append(f"QoS profiles {', '.join(cfg['qos'])} not translated (docs/cisco.md, \"QoS\")")
    g += policy.global_lines(cfg)
    ifnames = dict(enumerate(port_names, start=1))
    ifnames.update({-lag: lagmirror.channel_block(lag) for lag in masters})
    trusted = None
    uplinks = {uplink}
    if uplink in member_of:   # an aggregated uplink: IOS keeps the trust state of a channel on the channel
        lag = member_of[uplink]
        trusted = {port_names[i - 1] for i, l in member_of.items() if l == lag} | {lagmirror.channel_block(lag)}
        uplinks = {i for i, l in member_of.items() if l == lag}
    site_g, late, site_if, site_notes = cisco_site.site_lines(cfg, ifnames, uplink, trusted)
    g += site_g + edgeport.global_lines(cfg, len(port_names))
    notes += site_notes
    if claimed("igmp-snooping"):   # withheld: no IGMP line and no "mrouter" block, so the switch's own are kept
        mc_g, out["mrouter"] = multicast.render(cfg, port_names, member_of, masters, notes)
        g += mc_g
        if left:
            skip = {multicast.short_name(port_names[i - 1]) for i in left}
            out["mrouter"] = [l for l in out["mrouter"] if l.split()[-1] not in skip]
    out["global"] = g
    if blocked is not None:
        vids = {int(d["id"]) for d in cfg["vlans"].values()} | {1}
        out["blocked"] = multicast.blocked_lines(blocked, vids, own_macs, notes)
    guarded = any(cisco_stp.bpdu_guard(cfg["ports"].get(i, {})) for i in range(1, len(port_names) + 1))
    out["@stp"] = cisco_stp.global_block(cfg, stp_mode, guarded, notes)
    if claimed("egress-rate-limit"):
        out["@egress"] = edgeport.egress_block(cfg, len(port_names), left)   # policy-maps before the ports that use them
    auth = dot1x.checked(cfg.get("dot1x"), {int(d["id"]) for d in cfg["vlans"].values()}, notes)
    mab = False
    for idx, ifname in enumerate(port_names, start=1):
        if idx in left:
            continue
        p = cfg["ports"].get(idx, {})
        lines = []
        desc = description(p.get("name"))
        lines.append(f"description {desc}" if desc else "no description")
        # An aggregation member takes the VLAN setup of its master, the same lines the channel carries.
        lag = member_of.get(idx)
        master = cfg["ports"].get(masters[lag], {}) if lag else p
        native, tagged = port_vlans(cfg, masters[lag] if lag else idx)
        voice = edgeport.voice_access(p, idx, native, tagged, bool(lag), notes)
        if native is None:
            # IOS has no trunk without a native VLAN; the port's VLAN and spanning-tree lines stay as they are
            # (portfast written to a port of unknown mode could be a trunk's, which IOS takes but ignores).
            notes.append(f"port {idx}: no untagged VLAN in UniFi (native None); VLANs and spanning tree left as is")
        elif voice:   # native untagged and only the voice VLAN tagged: an access port with a voice VLAN
            lines += edgeport.voice_lines(native, voice)
            lines += cisco_stp.port_lines(master, False)
        else:
            lines += vlan_lines(native, tagged) + (["no switchport voice vlan"] if claimed("lldp-med") else [])
            lines += cisco_stp.port_lines(master, bool(tagged))
        lines += cisco_site.port_lines(p) + site_if.get(ifname, [])
        if ifname.startswith("GigabitEthernet"):
            if p.get("autoneg") == "disabled" and p.get("speed"):
                if p["speed"] in ("10", "100", "1000"):
                    lines += [f"speed {p['speed']}", "duplex full" if p.get("duplex") == "enabled" else "duplex half"]
                else:
                    notes.append(f"port {idx}: speed {p['speed']} not possible on {ifname}; left on auto")
                    lines += ["speed auto", "duplex auto"]
            else:
                lines += ["speed auto", "duplex auto"]
        elif p.get("autoneg") == "disabled" and p.get("speed"):
            notes.append(f"port {idx}: speed {p['speed']} not translated on {ifname}; the switch's setting is left alone")
        if ifname in poe:
            lines += cisco_poe.port_lines(p, idx, ifname, notes)
        pl, pn = policy.port_lines(p, idx, native, tagged)
        lines += pl + edgeport.port_lines(p, idx, notes) + cisco_acl.port_lines(acl_block)
        notes += pn
        # No 802.1X on a channel member or a SPAN destination (IOS does not support it there), nor on the uplink:
        # the switch above runs no supplicant, so closing the uplink would cut off every port behind it.
        why_not = ("an aggregated port" if lag else "a mirror destination" if p.get("opmode") == "mirror"
                   else "the uplink (CISCO_UPLINK)" if idx in uplinks else
                   "a switch with no uplink set (CISCO_UPLINK)" if uplink is None else
                   "a port whose VLANs are left as is" if native is None else None)
        al = dot1x.port_lines(auth, p, idx, native is not None and not tagged, notes, why_not)
        mab = mab or "mab" in al
        lines += al
        if lag:
            lines.append(f"channel-group {lag} mode active")   # last: the channel must already exist and match
        elif p.get("opmode", "switch") not in ("switch", "mirror"):
            notes.append(f"port {idx}: opmode {p['opmode']} not translated yet")
        out[ifname] = lines
    for lag, master in masters.items():
        # Spanning tree runs on the channel, not on its members, so the channel carries the master's STP lines.
        native, tagged = port_vlans(cfg, master)
        block = lagmirror.channel_block(lag)
        out[block] = (vlan_lines(native, tagged) + cisco_stp.port_lines(cfg["ports"].get(master, {}), bool(tagged))
                      if native is not None else []) + site_if.get(block, []) + cisco_acl.port_lines(acl_block)
    if claimed("dot1x"):
        out["@dot1x"] = dot1x.global_block(auth, notes, *radius, mab=mab)
    out.update(svis)
    out.update(l3_blocks)
    if acl_block is not None:
        out["acl"] = acl_block
    out["late"] = late   # DHCP snooping starts only once its trusted port is set
    out["monitor"] = [l for session in sorted(span) for l in span[session]]
    return out, notes


def commands(desired, applied):
    """IOS commands that turn `applied` (the last config we pushed) into `desired`; only changed blocks.
    The order matters:
      * policy lines that went away are removed first, while the VLANs they name still exist on the port;
      * global lines, then "@" blocks (sent whole: the MST region and the RADIUS servers are sub-modes; the
        agent's servers, group and authorization line that went away are removed after them);
      * a changed SPAN session is removed before it is rebuilt (a second `source` line adds, not replaces);
      * a port-channel is built before its members join, and members leave before the channel goes;
      * access lists are written before an interface names them and removed after; routes, DHCP pools and
        `ip routing` follow the SVIs, and a removed SVI goes after its routes (cisco_objects.py);
      * "late" global lines follow the interfaces (DHCP snooping needs its trusted port first); they are sent
        whole when any of them changes, as `ip dhcp snooping vlan` adds to a list and needs its clearing line;
      * set blocks (multicast router ports, blocked clients): lines that went are removed first, before the VLAN
        or port-channel they name goes; new ones are added once the interfaces and channels are written."""
    cmds = []
    set_off, set_on = drift.set_changes(desired, applied)
    cmds += set_off
    # A key render() left out (its feature withheld) changes nothing, whatever the record holds.
    obj = {key: cisco_objects.changes(desired[key], applied.get(key, [])) if key in desired else ([], [])
           for key in cisco_objects.KEYS}
    early = obj["acl"][0] + obj["isolation"][0]
    removals = obj["routing"][1] + obj["dhcp-pools"][1]
    objects_late = (obj["routing"][0] + obj["dhcp-pools"][0] + [l for l in removals if l != "no ip routing"]
                    + (cisco_l3.removed_svis(desired, applied) if "routing" in desired else [])
                    + [l for l in removals if l == "no ip routing"]
                    + obj["acl"][1] + obj["isolation"][1])
    keep = drift.withheld(desired)   # the lines of a withheld feature stay, whatever the record says
    for ifname, lines in desired.items():
        gone = keep(policy.undo(applied.get(ifname), lines, drift.canonical) + dot1x.undo(applied.get(ifname), lines)
                    + cisco_l3.undo(applied.get(ifname), lines)) if drift.is_interface(ifname) else []
        if gone:
            cmds += [f"interface {ifname}"] + [f" {l}" for l in gone] + [" exit"]
    old_vlans = {l for l in applied.get("global", []) if l.startswith("vlan ")}
    new_vlans = {l for l in desired["global"] if l.startswith("vlan ")}
    if desired["global"] != applied.get("global"):
        cmds += multicast.querier_sequence([l for l in desired["global"] if l not in applied.get("global", [])],
                                           desired["global"])
        if "mrouter" in desired:   # IGMP snooping withheld: the switch's IGMP lines stay
            cmds += multicast.igmp_undo(applied.get("global", []), desired["global"])
        # Not the VLAN of an SVI that stays (the agent's own while routing is withheld: removed_svis() leaves it).
        stays = {b[4:] for b in applied if cisco_l3.SVI_RE.match(b) and (b in desired or "routing" not in desired)}
        cmds += [f"no {l}" for l in sorted(old_vlans - new_vlans) if l.split()[1] not in stays]
    for key, lines in desired.items():
        if key.startswith("@") and lines != applied.get(key):
            cmds += dot1x.block_commands(lines, applied.get(key)) if key == dot1x.BLOCK else lines
    span_off, span_on = lagmirror.span_changes(desired.get("monitor"), applied.get("monitor"))
    cmds += span_off + early
    blocks = [b for b in desired if drift.is_interface(b)]
    for ifname in sorted(blocks, key=lambda b: not lagmirror.is_channel(b)):
        lines = desired[ifname]
        if lines != applied.get(ifname):
            # A PoE mode line the port already has is not typed again: a hand-made one stays untouched.
            lines = [l for l in lines if not (cisco_poe.MODE_RE.fullmatch(l) and l in applied.get(ifname, []))]
            lines = lagmirror.leaving_lines(applied.get(ifname), lines)
            cmds += [f"interface {ifname}"] + [f" {l}" for l in lines] + [" exit"]
    cmds += objects_late
    cmds += lagmirror.removed_channels(desired, applied)
    cmds += set_on
    if desired.get("late", []) != applied.get("late", []):
        cmds += desired.get("late", [])
    return cmds + span_on


def _sessions(lines):
    """{number: its lines} of the SPAN session lines among `lines`."""
    out = {}
    for line in lines:
        m = lagmirror.SESSION_RE.match(line)
        if m:
            out.setdefault(int(m.group(1)), []).append(line)
    return out


def split_late(cmds, late):
    """(lines before the late block, the late block, lines after it) of a command list from commands()."""
    n = len(late)
    if n:
        for i in range(len(cmds) - n, -1, -1):
            if cmds[i:i + n] == list(late):
                return cmds[:i], cmds[i:i + n], cmds[i + n:]
    return cmds, [], []


HELD_RECHECK = 60   # seconds between checks of a held first push
HELD_RELOG = 3600   # an unchanged HOLDING block is logged again after this many seconds
# RESTCONF reads failing for this long: the last port table is still reported, but its byte rates no longer repeat
# (they read as idle, so the controller's graphs show the gap) and a warning is logged (CISCO_STALE_MAX).
STALE_MAX = int(os.environ.get("CISCO_STALE_MAX", "600"))


def same_controller(url, inform_url):
    """True when two inform URLs reach the same controller: same port, and host names that resolve to a common
    address ("controller" and the controller's own address both name it)."""
    try:
        a, b = urllib.parse.urlsplit(url or ""), urllib.parse.urlsplit(inform_url or "")
        if not a.hostname or not b.hostname or (a.port or 8080) != (b.port or 8080):
            return False
        addrs = [{i[4][0] for i in socket.getaddrinfo(u.hostname, None)} for u in (a, b)]
    except (OSError, ValueError):
        return False
    return bool(addrs[0] & addrs[1])


class Restconf:
    def __init__(self, host, user, password, pins):
        self.base = f"https://{host}/restconf/data/"
        self.auth = "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()
        # A self-signed certificate, pinned on first use (pin.py): checked before the password is sent.
        self.opener = urllib.request.build_opener(pins.https_handler())

    def get(self, path):
        req = urllib.request.Request(self.base + path, headers={
            "Authorization": self.auth, "Accept": "application/yang-data+json"})
        with self.opener.open(req, timeout=20) as r:
            body = r.read()
        # A model with nothing to report (no transceivers fitted) answers 204 with an empty body.
        return json.loads(body) if body.strip() else {}


def _int(v):
    return cisco_telemetry._int(v)


def mbps(speed_bps):
    s = int(speed_bps or 0)
    steps = ((10_000_000_000, 10000), (5_000_000_000, 5000), (2_500_000_000, 2500), (1_000_000_000, 1000),
             (100_000_000, 100))
    return next((rate for floor, rate in steps if s >= floor), 10 if s else 0)


class CiscoBackend(Stacked, Backend):
    # What the translator honours (capabilities.py); each is in docs/cisco.md with its IOS form. Partly: storm
    # control (unknown unicast is logged, not sent), port security (an empty MAC list leaves the port open),
    # advanced IGMP snooping (flood unknown multicast is logged, not sent) and LLDP-MED (the voice VLAN is advertised
    # only on a port that tags nothing else; topology notification is SNMP and logged). Not claimed: MAC ACL rules
    # (a 3850 matches them against non-IP frames only) and QoS profiles (docs/cisco.md).
    features = frozenset({
        "device-ssh", "stp", "stp-bpdu-guard", "stp-auto-edge", "storm-control", "storm-control-percent",
        "isolation", "port-security", "lacp", "jumbo", "dhcp-snooping", "igmp-snooping", "igmp-snooping-advanced",
        "vlan-access", "vlan-tagging", "overheating", "lldp-med", "egress-rate-limit", "loop-protection", "dot1x",
        "l3-routing", "acl-ip"})
    # Features an operator may withhold (DEVICE_FEATURES_OFF): render() then skips their translators, so the switch's
    # own setting for them is left alone (docs/cisco.md, "Withheld features").
    optional = frozenset({"lldp-med", "egress-rate-limit", "loop-protection", "dot1x", "l3-routing", "acl-ip",
                          "igmp-snooping", "igmp-snooping-advanced"})
    # The record keys of each optional feature's blocks: kept as they were while the feature is withheld, so the
    # agent still knows what it made when the feature is claimed again (_write_record).
    RECORD_KEYS = {"dot1x": (dot1x.BLOCK,), "egress-rate-limit": ("@egress",), "acl-ip": ("acl",),
                   "l3-routing": ("routing", "dhcp-pools", "isolation"), "igmp-snooping": ("mrouter",)}

    def __init__(self, state_dir, mac=None):
        self.host = os.environ["CISCO_HOST"]
        self.user = os.environ["CISCO_USER"]
        self.password = os.environ["CISCO_PW"]
        self.ports = expand_ports(os.environ["CISCO_PORTS"])
        self.mgig = mgig_ports(os.environ.get("CISCO_MGIG_PORTS", ""), self.ports)
        self.poe = poe_port_names(os.environ.get("CISCO_POE_PORTS", ""), self.ports)
        # CISCO_STACK=1: one UniFi stack, a unit per stack member (cisco_stack.py).
        self.stack = os.environ.get("CISCO_STACK", "0") == "1"
        self.unit_sizes = cisco_stack.unit_sizes(self.ports) if self.stack else [len(self.ports)]
        self.stack_units = len(self.unit_sizes)
        self.stack_file = os.path.join(state_dir, "cisco-stack.json")   # the members' MACs, from `show switch`
        self._unit_macs = self._load_unit_macs() if self.stack else {}
        self._present, self._channeled, self._left_used = None, frozenset(), frozenset()
        self._left = frozenset()   # every port the last render left alone, aggregated ones too
        self._sessions, self._kept_used = {}, frozenset()   # the switch's SPAN lines; the numbers the last render kept
        self._notes = []   # the last render's
        self._poe, self._poe_available, self._poe_failed = {}, {}, False   # the last `show power inline`
        self.apply_enabled = os.environ.get("CISCO_APPLY", "0") == "1"
        self.require_uplink = os.environ.get("CISCO_REQUIRE_UPLINK", "1") == "1"
        self.uplink = int(os.environ.get("CISCO_UPLINK", "0") or 0) or None   # UniFi port number, or None
        if self.uplink is not None and not 1 <= self.uplink <= len(self.ports):
            log.info("CISCO_UPLINK=%d is not a port in CISCO_PORTS (1-%d); ignored: no uplink is fixed and DHCP "
                     "snooping stays off", self.uplink, len(self.ports))
            self.uplink = None
        if self.uplink is None:
            # Any port could be the way up, and 802.1X on it would cut off every port behind it: not offered.
            self.features = self.features - {"dot1x"}
            log.info("802.1X not claimed: no uplink set (CISCO_UPLINK)")
        # How the agent reaches the switch, and the SVIs and `ip routing` it did not make: read from the running
        # config (cisco_mgmt.py) before the first render and with every later read. None until read.
        self.mgmt, self._hand, self._rendered_mgmt = None, (frozenset(), False), None
        # A channel takes at least two ports; one SPAN session is all the agent was proven with.
        # Layer 3 as a USW Pro Aggregation claims it (64 routed networks, 256 routes): far inside a 3850's limits.
        self.limits = {"max_aggregate_sessions": min(len(self.ports) // 2, lagmirror.MAX_CHANNEL, MAX_AGGREGATES),
                       "max_mirror_sessions": 1, "max_vlan_count": 1000, "max_l3_intf": 64,
                       "max_static_routes": 256, "max_custom_ip_acls": cisco_acl.MAX_RULES}
        if self.stack:
            self.features = self.features - {"lacp"}   # aggregation is not translated for a stack
        self.save = os.environ.get("CISCO_SAVE", "0") == "1"
        self.ssh_timeout = 15   # seconds to wait for any answer from the switch's CLI
        self.boot = drift.BootWatch(state_dir)
        self.repairs = drift.Repairs()
        self.verify_every = drift.interval()
        self._verify_t, self._clean, self._reapply, self._cfg = 0, None, False, None
        self.stp_mode = cisco_stp.valid_mode(cisco_stp.MODE)
        self.softmax = qos_softmax()   # a bad value refuses to start, like CISCO_STP_MODE
        self.radius = dot1x.settings()   # (CISCO_RADIUS_VRF, CISCO_RADIUS_SOURCE); a bad name refuses to start
        self._auth, self._parsed = None, (None, None)   # authorized ports (show authentication sessions); parse cache
        self._stp, self._stp_t = {}, 0
        self.pins = pin.Pins(state_dir)   # the switch's TLS certificate and SSH host key, trusted on first use
        self.rc = Restconf(self.host, self.user, self.password, self.pins)
        self.applied_file = os.path.join(state_dir, "cisco-applied.json")
        self.blocklist = blocklist.Blocklist(state_dir)   # the controller's blocked clients (blocked_sta)
        self._own = None   # the switch's own MAC addresses, read once when a client is blocked
        self._sys, self._sys_t, self._lldp = {}, 0, []
        self._lags = lagmirror.members_from_record(self._applied(), self.ports)
        self._rows, self.table_stale, self._mac_last, self._mac_failed = None, False, {}, False
        self._stale_since = 0
        self._psu = {}
        self.portstate = cisco_portstate.PortState()
        self.tel = cisco_telemetry.Telemetry(self.rc)
        # locate, power-cycle, reload, console
        self.cmd = cisco_cmd.Commands(self, os.path.join(state_dir, "cisco-powercycle.json"))
        self.first = seed.FirstPush(state_dir, os.path.exists(self.applied_file))
        api = controller_api.Controller.from_env()
        self.seeder = seed.Seeder(api, mac) if api and mac else None
        self._held_seen, self._held_t, self._held_logged, self._seed_notes = None, 0, 0, None
        log.info("cisco backend: %s, %d ports mapped, apply %s, spanning tree %s, first push %s%s", self.host,
                 len(self.ports), "ON" if self.apply_enabled else "off (dry run)", self.stp_mode,
                 "HELD until it matches the switch" if self.first.held else self.first.policy,
                 (f", seeding {api.describe()}" if self.seeder else "")
                 + ("" if self.softmax is None else f", qos softmax {self.softmax or 'default'}"))

    # --- read side -------------------------------------------------------------------------------------
    def tick(self):
        # Between informs, not inside one: the main loop does not catch exceptions from tick().
        self.cmd.tick()
        try:
            cfg = self._cfg   # read once: an adoption on the SSH thread clears it
            if self.first.held:
                # The held config is checked again once a minute: the switch or the controller may have changed.
                if cfg and time.time() - self._held_t >= HELD_RECHECK:
                    self._reconcile(self._render(cfg)[0])
            elif self._reapply and cfg:
                # Retried each tick while the session breaks (the switch may still be coming up); lines IOS refuses
                # are left to the next verification.
                self._reapply = self.apply(cfg) is None
            elif self.verify_every and cfg and time.time() - self._verify_t >= self.verify_every:
                self.verify()
        except Exception as exc:
            log.info("drift check failed: %s", exc)

    def table(self):
        try:
            ifs = self.tel.interfaces()
        except Exception as exc:
            now = time.time()
            self._stale_since = self._stale_since or now
            if now - self._stale_since < STALE_MAX:
                log.info("restconf read failed (%s); reporting the last port table", exc)
                self.table_stale = True   # rates.py repeats the last rates instead of reading this as idle
            else:
                # The last table may be hours old: the agent stops informing (offline()), so the controller shows
                # the switch disconnected instead of its ports and clients as they once were.
                if self.table_stale:
                    log.info("WARNING: restconf reads of %s have failed for %d s (%s): not informing until a read "
                             "works, so the controller shows the switch disconnected (a refused TLS pin needs "
                             "CISCO_REPIN=1)", self.host, int(now - self._stale_since), exc)
                self.table_stale = False
            return self._rows or []
        if self._stale_since:
            log.info("restconf reads of %s work again after %d s%s", self.host, int(time.time() - self._stale_since),
                     "; informing again" if time.time() - self._stale_since >= STALE_MAX else "")
        self._stale_since, self.table_stale = 0, False
        macs = self._macs()
        stp = self._stp_ports()
        applied = self._applied()   # the oper model has no edge leaf: fall back to the portfast we configured
        modules = self.tel.transceivers()
        missing = self._missing_ports()   # an absent stack member's ports keep their rows, down
        rows = []
        for idx, name in enumerate(self.ports, start=1):
            i = None if idx in missing else ifs.get(name)
            s = i["stats"] if i else {}
            up = bool(i and i["up"])
            mgig = name in self.mgig
            sfp = name.startswith("TenGigabitEthernet") and not mgig
            mt = [] if idx in missing else macs.get(name, [])
            cap = lambda k: _int(s.get(k))
            rows.append({
                "port_idx": idx, "name": name, "enable": i["admin_up"] if i else True, "up": up,
                "media": "10GE" if mgig else "SFP+" if sfp else "GE",
                # The negotiated speed; the interface's nominal one only when the negotiation is not reported.
                "speed": ((i["speed"] or mbps(i["speed_bps"])) if up else 0) if i else 0,
                "full_duplex": i["full_duplex"] if i else True, "autoneg": not sfp,
                "speed_caps": MGIG_CAPS if mgig else SFP_CAPS if sfp else GE_CAPS,
                "port_caps": 0, "is_uplink": False, "flowctrl_rx": bool(i and i["flowctrl"]),
                "flowctrl_tx": bool(i and i["flowctrl"]), "jumbo": bool(i and i["mtu"] > 1500),
                **self._dot1x_fields(idx, name, applied),
                "link_down_count": self.tel.links.update(name, up, i["last_change"], i["flaps"]) if i else 0,
                "rx_bytes": cap("in-octets"), "tx_bytes": cap("out-octets"),
                "rx_packets": cap("in-unicast-pkts") + cap("in-broadcast-pkts") + cap("in-multicast-pkts"),
                "tx_packets": cap("out-unicast-pkts") + cap("out-broadcast-pkts") + cap("out-multicast-pkts"),
                "rx_broadcast": cap("in-broadcast-pkts"), "tx_broadcast": cap("out-broadcast-pkts"),
                "rx_multicast": cap("in-multicast-pkts"), "tx_multicast": cap("out-multicast-pkts"),
                "rx_dropped": cap("in-discards"), "tx_dropped": cap("out-discards"),
                "rx_errors": cap("in-errors"), "tx_errors": cap("out-errors"),
                **self.portstate.port_fields(name),   # anomalies, error_disabled (once a minute, CLI)
                **cisco_stp.port_fields(stp.get(name), up, any(l.startswith("spanning-tree portfast")
                                                                for l in applied.get(name, []))),
                "stp_state_change_count": [{"change_count": 0, "mst": 0}],
                "mac_table": mt, "mac_table_count": len(mt),
                # A cage with no module reports sfp_found false; a module's identity and DOM come from the switch.
                **({} if mgig else modules.get(name) or ({"sfp_found": False} if sfp else {})),
            })
        # The uplink (the port toward the gateway, whose speed UniFi shows for the device): CISCO_UPLINK names the
        # UniFi port; otherwise the up port that has learned the most MAC addresses, i.e. the one facing the network.
        fixed = self.uplink or 0
        live = [r for r in rows if r["up"]]
        up = next((r for r in rows if r["port_idx"] == fixed), None) if fixed else \
            max(live, key=lambda r: r["mac_table_count"], default=None)
        if up:
            up["is_uplink"] = True
        # Channels as IOS reports them (members, bundled, LACP partner); the applied record until the first read.
        groups = self.portstate.lag_groups(self.ports)
        if self.stack:
            pass   # aggregation is not claimed, and a channel across members has no form in a stack's port table
        elif groups is None:
            lagmirror.annotate(rows, self._lags)
        else:
            lagmirror.annotate(rows, {g: v["members"] for g, v in groups.items()}, groups)
        self._rows = rows
        return rows

    def offline(self):
        return bool(self._stale_since) and time.time() - self._stale_since >= STALE_MAX or bool(self._unknown_members())

    def cut_off(self):
        """The switch is managed out of band, so the agent still reaches it when its uplink is unplugged; a real
        UniFi switch would go silent then. With CISCO_UPLINK set, cut off means that port is down; without it, that
        no port is up. Judged from the last port table, so a freshly started agent informs once. Off with
        CISCO_REQUIRE_UPLINK=0, for a bench switch with nothing cabled."""
        rows = self._rows
        if not rows or not self.require_uplink:
            return None
        if self.uplink:
            row = next((r for r in rows if r["port_idx"] == self.uplink), None)
            if row is not None and not row["up"]:
                return f"uplink port {self.uplink} ({row['name']}) is down"
            return None
        if not any(r["up"] for r in rows):
            return "no port is up"
        return None

    def problem(self):
        refused = self.pins.refused()
        if refused:
            return f"pin REFUSED: {', '.join(refused)} (docs/cisco.md, \"Identity pinning\")"
        if self._unknown_members():
            return (f"stack: `show switch` on {self.host} has not listed member "
                    f"{', '.join(map(str, self._unknown_members()))}: not informing")
        if self.offline():
            return f"{self.host} unreachable for {int(time.time() - self._stale_since)} s: not informing"
        return None

    def _stp_ports(self):
        """The once-a-minute read: per-port spanning-tree state (the oper model if the switch fills it in, else
        `show spanning-tree`) and, in the same SSH session, the port alerts and channel state (cisco_portstate.py)
        and, with PoE ports, their power (cisco_poe.py). A failed read keeps the last one."""
        if time.time() - self._stp_t < 60:
            return self._stp
        self._stp_t = time.time()
        try:
            oper = cisco_stp.parse_oper(self.rc.get("Cisco-IOS-XE-spanning-tree-oper:stp-details"))
        except (OSError, ValueError):   # 404, or 204 with no body: the model is empty on this platform
            oper = {}
        cmds = ([] if oper else ["show spanning-tree"]) + cisco_portstate.SHOWS + [dot1x.SESSIONS]
        cmds += [cisco_poe.SHOW] if self.poe else []
        cmds += [cisco_stack.SHOW_SWITCH] if self.stack else []
        try:
            outputs = dict(zip(cmds, asyncio.run(self._show(cmds))))
        except Exception as exc:
            log.info("spanning tree and port state read failed (%s); keeping the last reading", exc)
            outputs = {}
        if oper:
            self._stp = oper
        elif "show spanning-tree" in outputs:
            self._stp = cisco_stp.parse_show(outputs["show spanning-tree"])
        self.portstate.update(outputs)
        if cisco_stack.SHOW_SWITCH in outputs:
            self._observe_members(outputs[cisco_stack.SHOW_SWITCH])
        if cisco_poe.SHOW in outputs:
            self._read_poe(outputs[cisco_poe.SHOW])
        if not cisco_portstate.refused(outputs.get(dot1x.SESSIONS)):
            self._auth = {cisco_portstate.long_name(k): v
                          for k, v in dot1x.parse_sessions(outputs[dot1x.SESSIONS]).items()}
        return self._stp

    def _read_poe(self, text):
        read = cisco_poe.parse_inline(text)
        if read:
            self._poe, self._poe_available = read
        elif not self._poe_failed:
            log.info("`%s` on %s could not be read; keeping the last PoE reading", cisco_poe.SHOW, self.host)
        self._poe_failed = not read

    # --- PoE (backend.Backend's hooks) ---
    def poe_ports(self):
        return {idx: cisco_poe.CAPS for idx, name in enumerate(self.ports, start=1) if name in self.poe}

    def poe_budget(self):
        members = cisco_cmd.members(self.poe)
        if self.stack:
            members = [m for m in members if m in (self._present or ())]
        return cisco_poe.budget(self._poe_available, members)

    def poe_status(self):
        missing = self._missing_ports()
        return {idx: cisco_poe.status(self._poe[name]) for idx, name in enumerate(self.ports, start=1)
                if name in self.poe and name in self._poe and idx not in missing}

    # --- the stack (CISCO_STACK=1) ---
    def unit_mac(self, unit):
        return self._unit_macs[unit]

    def unit_poe_budget(self, unit):
        here = unit in cisco_cmd.members(self.poe) and unit in (self._present or ())
        return cisco_poe.budget(self._poe_available, [unit] if here else [])

    def stack_port(self, port, unit_id):
        flat = super().stack_port(port, unit_id)
        if flat is not None and flat in self._missing_ports():
            log.info("stack: member %d is missing; nothing is sent for its ports", self.place(flat)[0])
            return None
        return flat

    def missing_names(self):
        return {self.ports[i - 1] for i in self._missing_ports()}

    def _missing_ports(self):
        """The ports of stack members `show switch` does not show as ready (all of them before the first read)."""
        if not self.stack:
            return frozenset()
        present = self._present or ()
        return frozenset(i for i in range(1, len(self.ports) + 1) if self.place(i)[0] not in present)

    def _unknown_members(self):
        """The members with no identity to report yet: every one until `show switch` has been read, then those it
        has never listed. Unit 1 reports the device's own."""
        if not self.stack:
            return []
        return [u for u in range(1, self.stack_units + 1)
                if self._present is None or (u > 1 and u not in self._unit_macs)]

    def _load_unit_macs(self):
        try:
            with open(self.stack_file) as fh:
                return {int(k): str(v) for k, v in json.load(fh).items()}
        except (OSError, ValueError, AttributeError):
            return {}

    def _observe_members(self, text):
        """Which members are there, and their MACs, from `show switch`. An unreadable answer keeps the last one."""
        read = cisco_stack.parse_switch(text)
        if read is None:
            log.info("stack: `%s` on %s could not be read", cisco_stack.SHOW_SWITCH, self.host)
            return
        units = range(1, self.stack_units + 1)
        present = frozenset(u for u in units if u in read and read[u]["present"])
        if present != self._present:
            gone = [u for u in units if u not in present]
            log.info("stack: %s", f"member {', '.join(map(str, gone))} missing: its ports are reported down and "
                     "nothing is written for them" if gone else "every member is there")
            if self._present is not None and present - self._present:
                self._reapply = True   # a member is back: compare its ports now
            self._present = present
        macs = {**self._unit_macs, **{u: read[u]["mac"] for u in present}}
        if macs != self._unit_macs:
            self._unit_macs = macs
            tmp = self.stack_file + ".tmp"
            with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as fh:
                json.dump(macs, fh)
            os.replace(tmp, self.stack_file)

    def _observe_channels(self, running):
        """The ports the switch itself has in a port-channel. Without aggregation in UniFi's stack there is no way to
        ask for that, so they are left as they are rather than taken out of the channel."""
        sections = drift.parse_running(running)[1]
        channeled = frozenset(i for i, name in enumerate(self.ports, start=1)
                              if any(l.startswith("channel-group ") for l in sections.get(f"interface {name}", [])))
        if channeled - self._channeled:
            log.info("stack: %s in a port-channel on the switch; left as they are (aggregation is not translated for "
                     "a stack)", ", ".join(self.ports[i - 1] for i in sorted(channeled)))
        self._channeled = channeled

    def _left_sessions(self, lines):
        """The numbers of the SPAN sessions in `lines` that a stack leaves alone (cisco_stack.left_sessions)."""
        left = {self.ports[i - 1] for i in self._left}
        missing = self.missing_names()
        return cisco_stack.left_sessions(lines, left | {multicast.short_name(n) for n in left},
                                         missing | {multicast.short_name(n) for n in missing})

    def _kept_sessions(self):
        """The numbers of the sessions being left alone: the switch's, and the applied record's for one the switch
        does not show (an absent member's)."""
        sessions = {**_sessions(self._applied().get("monitor", [])), **self._sessions}
        return self._left_sessions([l for lines in sessions.values() for l in lines])

    def _untouched(self, base):
        """`base` without what commands() would remove of a stack's left-alone ports: port-channels, their and the
        ports' multicast router lines, mirror sessions onto them, and those of an absent member."""
        base = {k: v for k, v in base.items() if not lagmirror.is_channel(k)}
        if "mrouter" in base:
            skip = {multicast.short_name(self.ports[i - 1]) for i in self._left}
            base["mrouter"] = [l for l in base["mrouter"]
                               if l.split()[-1] not in skip and not l.split()[-1].startswith("Po")]
        if "monitor" in base:
            drop = self._left_sessions(base["monitor"])
            base["monitor"] = [l for l in base["monitor"] if int(l.split()[2]) not in drop]
        return base

    def _parse(self, system_cfg):
        """parse_cfg(), for a stack after numbering the units' settings through it."""
        if not self.stack:
            return parse_cfg(system_cfg)
        flat, aggregated, notes = cisco_stack.flatten(system_cfg, self.unit_sizes)
        cfg = parse_cfg(flat)
        cfg["notes"] = notes + cfg["notes"]
        cfg["left"] = frozenset(aggregated)
        return cfg

    def _dot1x_fields(self, idx, name, applied):
        """dot1x_mode / dot1x_status of a port, from the controller's config, the lines applied to the port and the
        last `show authentication sessions`."""
        text = self._cfg
        if text is None:
            return dot1x.port_fields(None, {}, [], None)
        if self._parsed[0] is not text:
            self._parsed = (text, self._parse(text))
        cfg = self._parsed[1]
        authorized = None if self._auth is None else self._auth.get(name, False)
        return dot1x.port_fields(cfg.get("dot1x"), cfg["ports"].get(idx, {}), applied.get(name), authorized)

    def _macs(self):
        """Dynamic MAC entries per interface from the switch's MAC table. A failed read hands back the last good
        table: an empty one would make every client look gone and, when it returns, newly connected (mactimes.py).
        The table has no learn time; the agent's tracker adds `uptime`."""
        out = {}
        try:
            data = self.rc.get("Cisco-IOS-XE-matm-oper:matm-oper-data")
            for table in data.get("Cisco-IOS-XE-matm-oper:matm-oper-data", {}).get("matm-table", []):
                for e in table.get("matm-mac-entry", []):
                    # The MAC table names ports short ("Gi1/0/11"); the interface list names them long.
                    port = re.sub(r"^Gi(?=\d)", "GigabitEthernet", re.sub(r"^Te(?=\d)", "TenGigabitEthernet", e.get("port", "")))
                    m = re.fullmatch(r"Po(?:rt-channel)?(\d+)", port)
                    if m and self._lags.get(int(m.group(1))):   # a channel's MACs count for its master port
                        port = self.ports[min(self._lags[int(m.group(1))]) - 1]
                    if "dynamic" in str(e.get("mat-addr-type", "")).lower():
                        out.setdefault(port, []).append({"mac": e.get("mac", "").lower(), "vlan": int(table.get("vlan-id-number", 0) or 0),
                                                         "static": False, "age": 0})
        except Exception as exc:
            if not self._mac_failed:
                log.info("MAC table read failed (%s); reporting the last one until it reads again", exc)
            self._mac_failed = True
            return self._mac_last
        self._mac_last, self._mac_failed = out, False
        return out

    def environment(self):
        """Temperature and fan fields for the inform's top level (cached 30 s). Before the first successful read
        nothing is claimed: no sensor, no fan."""
        env = self.tel.environment()
        out = {"has_temperature": env.get("has_temperature", False), "has_fan": env.get("has_fan", False),
               "overheating": env.get("overheating", False),
               "general_temperature": env.get("general_temperature"),   # None drops the made-up value
               "fan_level": None}   # a 3850 reports no fan speed, so none is shown (docs/cisco.md)
        for name, state in env.get("psus", []):
            if self._psu.get(name) not in (None, state):
                log.info("%s: %s -> %s", name, self._psu[name], state)
            self._psu[name] = state
        return out

    def lldp(self):
        """LLDP neighbours as a UniFi switch reports them (lldp_table); UniFi draws its topology from the
        neighbour's chassis MAC. Refreshed with system() once a minute."""
        self.system()
        return self._lldp

    def _read_lldp(self):
        out = []
        try:
            d = self.rc.get("Cisco-IOS-XE-lldp-oper:lldp-entries")
            for intf in d.get("Cisco-IOS-XE-lldp-oper:lldp-entries", {}).get("lldp-intf-details", []):
                if intf.get("if-name") not in self.ports:
                    continue
                idx = self.ports.index(intf["if-name"]) + 1
                for n in intf.get("lldp-neighbor-details", []):
                    mac = n.get("chassis-id", "").replace(".", "")
                    if n.get("chassis-id-type") != "chassis-mac" or len(mac) != 12:
                        continue
                    out.append({"chassis_id": ":".join(mac[i:i + 2] for i in range(0, 12, 2)).upper(),
                                "is_wired": True, "local_port_idx": idx, "local_port_name": f"Port {idx}",
                                "port_descr": n.get("port-desc", ""), "port_id": n.get("port-id", "")})
        except Exception:
            pass
        return out

    def system(self):
        """Uptime, CPU and memory from the Catalyst, cached for a minute (best effort)."""
        if time.time() - self._sys_t < 60:
            return self._sys
        self._lldp = self._read_lldp()
        sys = {}
        try:
            d = self.rc.get("Cisco-IOS-XE-device-hardware-oper:device-hardware-data/device-hardware/device-system-data")
            d = d.get("Cisco-IOS-XE-device-hardware-oper:device-system-data", {})
            if d.get("boot-time") and d.get("current-time"):
                # Both times come from the switch's clock, which may be wrong; their difference is not.
                sys["uptime"] = drift.uptime(d)
                if self.boot.observe(sys["uptime"]):
                    self._rebooted(sys["uptime"])
        except Exception:
            pass
        try:
            c = self.rc.get("Cisco-IOS-XE-process-cpu-oper:cpu-usage/cpu-utilization")
            sys["cpu"] = str(c.get("Cisco-IOS-XE-process-cpu-oper:cpu-utilization", {}).get("five-seconds", ""))
        except Exception:
            pass
        try:
            m = self.rc.get("Cisco-IOS-XE-memory-oper:memory-statistics")
            for st in m.get("Cisco-IOS-XE-memory-oper:memory-statistics", {}).get("memory-statistic", []):
                if st.get("name") == "Processor":
                    sys["mem_total"], sys["mem_used"] = int(st["total-memory"]), int(st["used-memory"])
        except Exception:
            pass
        self._sys, self._sys_t = sys, time.time()
        return sys

    # --- write side ------------------------------------------------------------------------------------
    def _applied(self):
        try:
            with open(self.applied_file) as fh:
                return json.load(fh)
        except (OSError, ValueError):
            return {}

    def _render(self, system_cfg):
        mgmt = self._rendered_mgmt = self.mgmt
        # Not read yet: no routing (as if withheld: nothing written or removed), the ACL keeps CISCO_HOST open.
        features = self.features if mgmt is not None else self.features - {"l3-routing"}
        keep_open = mgmt.keep_open if mgmt is not None else tuple(sorted(cisco_mgmt.addresses(self.host)))
        blocked = self.blocklist.macs if self.blocklist.known else None
        own = frozenset()
        if blocked:
            own = self._own_macs()
            if own is None:
                log.info("translator: the switch's own addresses could not be read; blocked clients left as they "
                         "are on the switch until they can")
                blocked, own = None, frozenset()
        cfg = self._parse(system_cfg)
        if self.stack:
            self._left_used = self._channeled | self._missing_ports()
            cfg["left"] |= self._left_used
            cfg["missing"] = self._missing_ports()
            self._left = cfg["left"]
            cfg["kept"] = self._kept_used = self._kept_sessions()
        out, self._notes = render(cfg, self.ports, self.stp_mode, self.uplink, self.softmax, blocked, own,
                                  self.radius, features, keep_open, *self._hand, poe=self.poe)
        return out, self._notes

    def _own_macs(self):
        """The MAC addresses of the switch's own interfaces (ports, VLAN interfaces, management), as IOS writes them;
        a blocked client with one of them is not dropped. Read once; None when the switch cannot be read."""
        if self._own is None:
            try:
                out = asyncio.run(self._show(["show interfaces | include address is"]))[0]
            except (session.SessionError, OSError, asyncssh.Error) as exc:
                log.info("translator: cannot read the interface addresses of %s (%s)", self.host, exc)
                return None
            found = set(re.findall(r"address is ([0-9a-f]{4}\.[0-9a-f]{4}\.[0-9a-f]{4})", out))
            found |= set(re.findall(r"\(bia ([0-9a-f]{4}\.[0-9a-f]{4}\.[0-9a-f]{4})\)", out))
            if not found:
                log.info("translator: no interface addresses in the answer of %s", self.host)
                return None
            self._own = frozenset(found)
        return self._own

    def blocked_sta(self, text, apply=True):
        """The controller's blocked clients from a setparam (dragoman.py). A changed list is pushed at once with
        the last config unless `apply` is False (a config that comes with it is about to be applied anyway)."""
        if self.blocklist.replace(text) and apply:
            self._blocked_changed()

    def _blocked_changed(self):
        if self._cfg and not self.first.held:
            self._reconcile(self._render(self._cfg)[0])

    def apply(self, system_cfg):
        """Push what the switch's running config lacks of the controller's config. Returns what _send returns,
        True when nothing was sent, or None when the switch could not be read (nothing was sent)."""
        why = cisco_stack.refusal(system_cfg, self.stack_units) if self.stack else None
        if why:
            # Acknowledged, never applied; no drift check or reapply pushes anything until a usable config comes.
            self._cfg = self.cmd.last_cfg = None
            self._reapply = False
            log.info("stack: config not applied: %s. The switch keeps what it runs", why)
            return True
        self._cfg = self.cmd.last_cfg = system_cfg
        live = None
        # How the switch is managed, and which stack members are there, decide what may be written: read first.
        if self.mgmt is None or (self.stack and self._present is None):
            try:
                live = self._read_running()
            except (session.SessionError, OSError, asyncssh.Error) as exc:
                log.info("translator: cannot read the running config of %s (%s)", self.host, exc)
        desired, notes = self._render(system_cfg)
        for n in notes:
            log.info("translator: %s", n)
        return self._reconcile(desired, live)

    def _read_running(self):
        """(show running-config, show vlan brief): in VTP server mode VLANs are not in the running config. The
        running config gets the keepalive each port runs by default written in (cisco_edgeport.annotate_running):
        the built-in copper ports of a 3850 run one without showing it."""
        cmds = ["show running-config", "show vlan brief", edgeport.KEEPALIVE_SHOW]
        outputs = asyncio.run(self._show(cmds + ([cisco_stack.SHOW_SWITCH] if self.stack else [])))
        running, vlans, keepalive = outputs[:3]
        self._observe(running)
        if self.stack:
            self._sessions = _sessions(drift.parse_running(running)[0])
            self._observe_members(outputs[3])
            self._observe_channels(running)
        return edgeport.annotate_running(running, keepalive), vlans

    def _observe(self, running):
        """How the switch is managed and what of its layer 3 the agent did not make, from a running config read
        (cisco_mgmt.py). A switch not managed out of band is not offered routing: `ip routing` would make IOS ignore
        the `ip default-gateway` the agent may depend on."""
        mgmt = cisco_mgmt.find(running, self.host)
        if mgmt != self.mgmt:
            log.info("management: %s", mgmt.describe(self.host))
            if not mgmt.routing_ok and "l3-routing" in self.features:
                self.features = self.features - {"l3-routing"}
                log.info("WARNING: layer 3 routing no longer claimed: %s, and `ip routing` would make IOS ignore "
                         "its `ip default-gateway`; manage it through its management port and restart the agent to route on it "
                         "(docs/cisco.md, \"Management\")", self.host)
            self.mgmt = mgmt
        self._hand = cisco_mgmt.hand_made(running, self._applied())

    def _reconcile(self, desired, live=None, record=None):
        """Compare `desired` with the running config (`live`, as (running, vlans), or read now) and push the
        difference; a held first push goes to _held instead. `record` replaces the applied record (the release of a
        held first push passes {}: nothing the earlier adoption made is removed)."""
        try:
            running, vlans = live or self._read_running()
        except (session.SessionError, OSError, asyncssh.Error) as exc:
            running = vlans = None
            log.info("translator: cannot read the running config of %s (%s)", self.host, exc)
        if running is not None and self.stack and self._present is None:
            return None   # which members are there is unknown: nothing is written
        stale = self.stack and (self._channeled | self._missing_ports() != self._left_used
                                or self._kept_sessions() != self._kept_used)
        if running is not None and (self._rendered_mgmt is None or stale) and self._cfg:
            logged = self._notes
            desired, notes = self._render(self._cfg)   # rendered before the switch could be read: now it is known
            for n in notes:
                if n not in logged:
                    log.info("translator: %s", n)
        if running is not None:
            desired, notes = self._settle_poe(desired, running, self._applied() if record is None else record)
            for n in notes:
                log.info("translator: %s", n)
        if self.first.held:
            return self._held(desired, running, vlans)
        if record is None:
            record = self._applied()
        if running is None:
            if self.apply_enabled:
                return None   # the push would need the same session; the next drift check or reapply tries again
            base = record     # dry run: show what the record says would change
        else:
            found = drift.diff(desired, running, vlans)
            if self.apply_enabled:   # a dry run pushed nothing, so no drift is known to come back after a push
                found = self.repairs.known(desired, found)
            base = drift.live_base(desired, running, vlans, record, found)
        if self.stack:
            base = self._untouched(base)
        cmds = commands(desired, base)
        if not cmds:
            log.info("translator: nothing to change on %s", self.host)
            if self.apply_enabled and record != desired:
                self._write_record(desired)   # the switch runs it already
            return True
        log.info("translator: %d command lines for %s%s", len(cmds), self.host, "" if self.apply_enabled else " (dry run)")
        for c in cmds:
            log.info("  %s", c)
        if not self.apply_enabled:
            return True
        return self._send(desired, cmds, base)

    def _settle_poe(self, desired, running, record):
        """cisco_poe.settle() against the running config; a port the controller turns off is no longer restored."""
        if not self.poe:
            return desired, []
        held = self.first.held   # a held push seeds `off` instead of skipping the port
        if not held:
            for name in [n for n in self.cmd.restoring if cisco_poe.NEVER in desired.get(n, [])]:
                self.cmd.restored(name)
        sections = drift.parse_running(running)[1]
        return cisco_poe.settle(desired, sections, record, self.cmd.restoring, self.poe, guard=not held)

    def _held(self, desired, running, vlans):
        """The first config after an adoption: applied only when every difference from the running config is
        harmless (cisco_seed.harmless); otherwise nothing is sent, and the switch's own settings for what differs
        are written into the controller, whose next config then matches. Returns lifecycle.HELD while held, so the
        cfgversion is not reported as applied and the controller shows the device as Provisioning."""
        self._held_t = time.time()
        if running is None:
            return None
        switch_vlans = drift.parse_vlans(vlans)
        if 1 not in switch_vlans:
            # Every Catalyst has VLAN 1: `show vlan brief` was cut short or not understood, and with no VLANs a
            # trunk narrowing would read as harmless.
            log.info("first push: `show vlan brief` on %s lists no VLAN 1; held, checked again in %d s", self.host,
                     HELD_RECHECK)
            return lifecycle.HELD
        found = drift.diff(desired, running, vlans)
        bad = cisco_seed.blocking(found, switch_vlans)
        if not bad and self._missing_ports():
            if self._held_t - self._held_logged >= HELD_RELOG:
                self._held_logged = self._held_t
                log.info("first push: HOLDING: a stack member is missing, so its ports cannot be compared")
            return lifecycle.HELD
        if not bad:
            self.first.release()
            self._held_seen = self._seed_notes = None
            n = sum(map(len, found.values()))
            log.info("first push: the controller's config matches %s (harmless differences: %d); applying from now "
                     "on", self.host, n)
            # Pushed against the live config alone: the applied record from an earlier adoption would add removals
            # (VLANs, port-channels and SPAN sessions it made) that the check above never saw.
            return self._reconcile(desired, (running, vlans), record={})
        named = any(l.startswith("hostname ") for l in desired["global"])
        ports, device, notes = cisco_seed.plan(bad, running, self.ports, self.stp_mode, named, self.poe)
        seen = sorted((k, tuple(v)) for k, v in bad.items())
        if seen != self._held_seen or self._held_t - self._held_logged >= HELD_RELOG:
            again = seen == self._held_seen
            self._held_seen, self._held_logged = seen, self._held_t
            log.info("first push: %s the controller's config: it would change %s on %s, and a newly adopted "
                     "device's config is only the controller's defaults. Nothing is sent.",
                     "STILL HOLDING" if again else "HOLDING", ", ".join(sorted(bad)), self.host)
            for key, ds in sorted(bad.items()):
                for d in ds:
                    log.info("first push: %s: %s", key, d)
            for n in notes:
                log.info("first push: %s", n)
            if not self.seeder:
                log.info("first push: no controller API (CONTROLLER_URL): set these in the controller to match the "
                         "switch, or set FIRST_PUSH=apply to let the controller's config through")
        if self.seeder and (ports or device):
            try:
                done, seed_notes = self.seeder.seed(ports, device, place=self.place if self.stack else None)
            except (controller_api.APIError, LookupError) as exc:
                log.info("first push: seeding the controller failed (%s); tried again in %d s", exc, HELD_RECHECK)
                return lifecycle.HELD
            if seed_notes != self._seed_notes:   # the same notes every minute say nothing new
                self._seed_notes = seed_notes
                for n in seed_notes:
                    log.info("first push: %s", n)
            if done:
                log.info("first push: wrote the switch's settings into the controller: %s", "; ".join(done))
        return lifecycle.HELD

    def _write_record(self, record):
        record = self._keep_withheld(record, self._applied())
        tmp = self.applied_file + ".tmp"   # a stop mid-write keeps the previous record
        with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as fh:
            json.dump(record, fh, indent=1)
        os.replace(tmp, self.applied_file)
        self._lags = lagmirror.members_from_record(record, self.ports)

    def _keep_withheld(self, record, old):
        """The new record, with the old record's blocks of each feature not claimed now (withheld, or routing on a
        switch not managed out of band): render() left them out, the switch still runs them, and the agent must
        still know they are its own when the feature is claimed again. A kept SVI keeps its `vlan N` line."""
        record = dict(record)
        if self.stack:   # the blocks of left-alone ports and channels are still the agent's own
            record.update({k: v for k, v in old.items()
                           if (k in self.ports or lagmirror.is_channel(k)) and k not in record})
            # So are the sessions it made that are left alone, to be removed once they are not.
            kept = self._kept_sessions() - _sessions(record.get("monitor", [])).keys()
            record["monitor"] = record.get("monitor", []) + [
                l for n, lines in _sessions(old.get("monitor", [])).items() if n in kept for l in lines]
        for feature, keys in self.RECORD_KEYS.items():
            if feature in self.features:
                continue
            for k in keys:
                if k in old and k not in record:
                    record[k] = old[k]
            if feature == "l3-routing":
                for k in old:
                    if cisco_l3.SVI_RE.match(k) and k not in record:
                        record[k] = old[k]
                        line = f"vlan {k[4:]}"
                        if line in old.get("global", []) and line not in record.get("global", []):
                            record["global"] = list(record.get("global", [])) + [line]
        return record

    def adopted(self):
        """The agent was just adopted (dragoman.py): hold the controller's first config (seed.py). The config
        kept from an earlier adoption is dropped: the switch usually runs it, so checked against the switch it
        would release the hold before the new controller's own (default) config arrives."""
        self._cfg = None
        self.first.adopted()
        self._held_seen, self._held_t, self._held_logged, self._seed_notes = None, 0, 0, None
        if self.seeder:
            self.seeder.written.clear()

    def _send(self, desired, cmds, base):
        """Push cmds. Blocks that went through are recorded as desired; a block with an IOS error keeps its
        `base` record, so it is sent again next time. Returns True, False (IOS refused lines) or None (the session
        broke off; nothing is recorded)."""
        # DHCP snooping starts only if the port it trusts is trusted: a refused or skipped trust line holds back
        # the late block (it stays unrecorded and goes again with the next push).
        trust = {k for k, v in desired.items() if drift.is_interface(k) and "ip dhcp snooping trust" in v}
        try:
            results, failed, saved = asyncio.run(self._push(cmds, desired.get("late", []), trust))
        except (session.SessionError, OSError, asyncssh.Error) as exc:
            log.info("translator: push to %s broke off (%s); nothing recorded as applied, sent again later", self.host, exc)
            return None
        for r in results:
            for e in r.errors(ios_error):
                log.info("IOS: %s  <- %s", e, r.cmd.strip())
        self._write_record(drift.merge_record(desired, base, failed))
        if self.poe:
            self._stp_t = 0   # the push may have changed a port's PoE: read it at the next inform
        if failed:
            log.info("translator: IOS refused lines in %s; those blocks are sent again next time",
                     ", ".join(sorted(failed)))
        else:
            log.info("translator: applied to %s (%s)", self.host, {None: "running config only", True: "saved",
                                                                    False: "save FAILED"}[saved])
        return not failed

    def _rebooted(self, uptime):
        own = self.cmd.reloaded_at
        if own is not None and self.boot.boot >= own - drift.BOOT_TOLERANCE:
            # A reload the agent ran itself (cisco_cmd.py): it compares and pushes once the switch answers, so this
            # boot needs nothing more. Any other boot, even one followed by a push
            # (the startup apply, a drift repair), means the switch runs its startup config.
            self.cmd.reloaded_at = None
            log.info("drift: %s booted %d s ago from the agent's own reload", self.host, uptime)
            return
        log.info("drift: %s booted %d s ago; it runs its startup config now, so the controller's config is compared "
                 "with it and the difference pushed", self.host, uptime)
        self._reapply = True

    def verify(self):
        """Compare the running config with what the controller's config renders to; push the blocks that differ."""
        self._verify_t = time.time()
        if self.first.held:
            return
        running, vlans = self._read_running()   # first: it may change how the config renders (cisco_mgmt.py)
        if self.stack and self._present is None:
            return
        desired = self._settle_poe(self._render(self._cfg)[0], running, self._applied())[0]
        found = drift.diff(desired, running, vlans)
        sections = drift.parse_running(running)[1]
        fresh, stuck = self.repairs.filter(desired, found)
        for key, d in stuck.items():
            log.info("drift: %s still differs (%s); %s", key, "; ".join(d),
                     "the push did not change what IOS shows, left until the controller's config changes"
                     if self.apply_enabled else "unchanged (dry run)")
        if not found:
            if self._clean is not True:
                log.info("drift: %s runs the controller's config", self.host)
            self._clean = True
            return
        self._clean = False
        if not fresh:
            return
        for key, d in fresh.items():
            for line in d:
                log.info("drift on %s: %s", key, line)
        base = drift.repair_base(desired, fresh, sections)
        cmds = commands(desired, base)
        log.info("drift: %d command lines put it back%s", len(cmds), "" if self.apply_enabled else " (dry run)")
        for c in cmds:
            log.info("  %s", c)
        if not (self.apply_enabled and cmds) or self._send(desired, cmds, base) is not None:
            self.repairs.pushed(desired, fresh)   # a broken session is tried again at the next check

    def _connect(self):
        # connect_timeout: an unreachable switch fails the read in seconds, not after the system's TCP timeout.
        return self.pins.ssh(self.host, 22, username=self.user, password=self.password, client_keys=None,
                             connect_timeout=self.ssh_timeout)

    async def _open(self, conn):
        proc = await conn.create_process(term_type="vt100", term_size=(511, 50))
        sess = session.Session(proc, self.ssh_timeout)
        await sess.start()
        await sess.run("terminal length 0")
        return sess

    async def _show(self, cmds):
        async with self._connect() as conn:
            sess = await self._open(conn)
            out = [(await sess.run(c, timeout=60)).output for c in cmds]
            sess.proc.stdin.write("exit\n")
            return out

    async def _push(self, cmds, late=(), trust=()):
        """Send cmds in one configuration session. `late` (the late block, if cmds hold it) is sent only when no
        block in `trust` failed before it; otherwise it is skipped and reported failed as "late"."""
        head, gated, tail = split_late(cmds, late)
        async with self._connect() as conn:
            sess = await self._open(conn)
            if (await sess.run("configure terminal")).mode != "config":
                raise session.SessionError("configure terminal did not enter configuration mode")
            results, failed = await session.push(sess, head, ios_error)
            if gated and failed & set(trust):
                log.info("translator: DHCP snooping not started: the trusted port's block (%s) failed",
                         ", ".join(sorted(failed & set(trust))))
                failed.add("late")
                gated = []
            for part in (gated, tail):
                if part:
                    r, f = await session.push(sess, part, ios_error)
                    results += r
                    failed |= {"late" if part is gated and k == "top" else k for k in f}
            if (await sess.run("end")).mode is not None:
                raise session.SessionError("end did not leave configuration mode")
            saved = None
            if self.save and not failed:
                r = await sess.run("write memory", timeout=120)
                saved = "[OK]" in r.output
            sess.proc.stdin.write("exit\n")
            return results, failed, saved

    def adopt_guard(self, login, url=None):
        """Why an adoption is refused, or None. `login` is how it came: "factory" or "site" (SSH set-adopt) or
        "inform" (the key in mgmt_cfg); `url` is the inform URL the adoption leaves the agent on. With applying on,
        an adoption with the public factory login would hand the Catalyst to whichever controller ran it, and any
        new adoption brings the controller's default port settings. Either is let through only when it keeps the
        agent on its own controller (the same address and port as INFORM_URL) and the first push is held: that
        controller's config then reaches the switch only once it matches the switch (seed.py)."""
        if login not in ("factory", "inform") or not self.apply_enabled:
            return None
        if self.first.policy == "hold" and same_controller(url, os.environ.get("INFORM_URL", "")):
            return None
        how = "factory login" if login == "factory" else "adoption over inform"
        return (f"{how} while CISCO_APPLY=1 for another controller than INFORM_URL, or with FIRST_PUSH=apply; set "
                "CISCO_APPLY=0 to adopt this switch, restore its port settings in the controller, then turn "
                "applying back on")

    def command(self, reply):
        # Client blocking is the backend's own; the other commands are cisco_cmd's (same hooks, backend.dispatch).
        cmd = reply.get("cmd")
        if self.stack and COMMANDS.get(cmd, (None, None))[1] == "port" and port_arg(reply) is not None:
            if reply.get("unit_id") is None:   # assuming unit 1 could act on the wrong member's device
                log.info("cmd %s: no unit_id, so the stack member is unknown; ignored", cmd)
                return
            port = self.stack_port(port_arg(reply), reply.get("unit_id"))
            if port is None:
                log.info("cmd %s: no such port in the stack; ignored", cmd)
                return
            reply = dict(reply, port=port)   # cisco_cmd numbers ports through the stack
        dispatch(self if reply.get("cmd") in ("block-sta", "unblock-sta") else self.cmd, reply)

    def block_client(self, mac, on):
        # The only timely signal for a Block or Unblock when no config is due; the next setparam's blocked_sta then
        # says the same.
        if self.blocklist.block(mac, on):
            self._blocked_changed()

    def reboot(self, reply):
        return self.cmd.reboot(reply)

    async def shell(self, process):
        await self.cmd.console(process)
