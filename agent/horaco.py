"""Horaco backend: a web-managed 2.5G switch with a Realtek RTL8372 or RTL8373, through its web pages (docs/horaco.md).
Many brands sell these switches with the same pages.

  read    port.cgi, port.cgi?page=stats, mac.cgi, vlan.cgi, trunk.cgi, info.cgi. Two generations of the pages exist:
          firmware V1.x lists the member ports of each VLAN, V200.x lists each port as access, trunk or hybrid
  write   only with HORACO_APPLY=1 and on the firmwares in TESTED: VLANs, the untagged VLAN of a port, port on or off;
          on those in horaco_more.SWITCHES what that module adds too
  safety  a change runs at once but survives a restart only when it is saved. Every form is read back before the next
          one is sent, and all is saved once everything reads back right; otherwise the old settings are written back.
          A change that cuts the agent off is undone by turning the switch off and on

HTTP only. The switch knows a login by a cookie that is the MD5 of user name and password.
"""

import hashlib
from html.parser import HTMLParser
import http.client
import json
import logging
import os
import re
import time
import urllib.parse

from cisco_lagmirror import annotate
import horaco_more as more
import polled
import portcfg
import webread
from polled import PolledBackend

log = logging.getLogger("dragoman.horaco")

TIMEOUT = 10
READ_EVERY = 30          # seconds between readings; the switch's CPU is an 8051
REFUSED = 600            # seconds without another try after a refused login
CONFIRM = 20             # seconds a written form has to read back; the port page takes up to 9 to show a change
CONFIRM_TREE = 90        # the same for a form after which spanning tree starts anew: 31 in the emulator
MAC_PAGES = 10           # pages of the MAC table read each time
MAX_VLANS = 32           # VLAN 1 included
STATS, VLANS, PVIDS = "port.cgi?page=stats", "vlan.cgi?page=static", "vlan.cgi?page=port_based"
TRUNKS, MACS, RESTART = "trunk.cgi?page=group", "mac.cgi?page=fwd_tbl", "reboot.cgi"
DELETE, SAVE = "vlan.cgi?page=getRmvVlanEntry", "save.cgi"
# (Device Model, Firmware Version, ports) that writing was tested on, in the emulator. An update file run there has no
# model name and shows the chip's, so the name the vendor gives that file is listed next to it.
# The HC-SWTGW218AS on V1.9.1 is the ZX file with that name stored.
TESTED = {("ZX-SWTGW218AS", "V1.9", 9), ("ZX-SWTG124AS", "V1.9", 6), ("ZX-SWTGW218AS", "V1.9.1", 9), ("RTL8373", "V1.9.1", 9),
          ("HC-SWTGW218AS", "V1.9.1", 9), ("HC-SWTGW218AS", "V200.1.16", 9), ("ZX310S-4T2XH", "V200.2.5", 6), ("RTL8372", "V200.2.5", 6)}
# What the Port Setting page shows, as the form's values. Switching a port on or off sends its speed along.
V1_SPEEDS = {"auto": 0, "10half": 1, "10full": 2, "100half": 3, "100full": 4, "1000full": 5, "2.5gfull": 6, "10gfull": 8}
ROLES = {"root", "designated", "alternate", "backup"}
DUPLEX = {"Auto": 2, "Full Duplex": 1, "Half Duplex": 0}
SPEEDS = {"Auto": 10, "10M": 0, "100M": 1, "1000M": 2, "2500M": 5, "5G": 6, "10G": 4}
FLOW = {"Off": 0, "On": 1}
FRAMES = {"All": 0, "Tag-only": 1, "Untag-only": 2}
COUNTERS = {"TxGoodPkt": "tx_packets", "TxBadPkt": "tx_errors", "RxGoodPkt": "rx_packets", "RxBadPkt": "rx_errors",
            "TxGoodBytes": "tx_bytes", "RxGoodBytes": "rx_bytes"}


class Page(HTMLParser):
    """The rows of a page's tables as lists of cell texts, and the names of the ticked boxes. The switch leaves out
    closing tags, so a cell ends where the next one starts."""

    def __init__(self, text):
        super().__init__()
        self.rows, self.checked, self._open = [], set(), False
        self.feed(text)
        self.close()
        self.rows = [[" ".join(c.split()) for c in r] for r in self.rows]

    def handle_starttag(self, tag, attrs):
        if tag == "tr":
            self.rows.append([])
            self._open = False
        elif tag in ("td", "th") and self.rows:
            self.rows[-1].append("")
            self._open = True
        elif tag == "input" and "checked" in dict(attrs):
            self.checked.add(dict(attrs).get("name"))

    def handle_endtag(self, tag):
        if tag in ("td", "th", "tr", "table"):
            self._open = False

    def handle_data(self, data):
        if self._open:
            self.rows[-1][-1] += data

    def under(self, *heads):
        """The rows below the last one that starts with `heads`. ValueError when there is none."""
        at = [i for i, r in enumerate(self.rows) if tuple(r[:len(heads)]) == heads]
        if not at:
            raise ValueError(f"no table {'/'.join(heads)} on the page: not a switch this backend knows")
        return self.rows[at[-1] + 1:]


def login_page(text):
    """Whether the switch answered with its login page, or with the script that leads there."""
    return bool(re.search(r"location\.replace\(\"/login\.cgi\"\)|name=\"Response\"", text))


def port_name(text):
    """The number of "Port 3", the name "Trunk1" for an aggregation, None for anything else."""
    m = re.fullmatch(r"Port (\d+)|(Trunk\d+)", text)
    return None if not m else int(m[1]) if m[1] else m[2]


def members(text):
    """{1, 2, 3, "Trunk1"} of "1-3,Trunk1"; the switch writes "-" for none."""
    out = set()
    for part in re.split(r"[,\s]+", text):
        m = re.fullmatch(r"(\d+)(?:-(\d+))?", part)
        if m:
            out |= set(range(int(m[1]), int(m[2] or m[1]) + 1))
        elif re.fullmatch(r"Trunk\d+", part):
            out.add(part)
        elif part not in ("", "-"):
            raise ValueError(f"{text!r} is not a list of ports or VLANs")
    return out


def on(word):
    """The switch's "Enable" and "Disable". Any other word is not guessed at."""
    if word not in ("Enable", "Disable"):
        raise ValueError(f"port state {word!r}: neither Enable nor Disable")
    return word == "Enable"


def count(text):
    """A counter: "123", or on V200.x "1-5", the upper and the lower 32 bits."""
    high, _, low = text.rpartition("-")
    return (int(high or 0) << 32) + int(low)


def speed(text):
    """(Mbit/s, full duplex) of "2500Full", "100Half", "10GFull", "2500M" or "10G"."""
    m = re.match(r"(\d+)(G?)", text)
    return (int(m[1]) * (1000 if m[2] else 1) if m else 0), "half" not in text.lower()


def groups_of(page):
    """{"Trunk1": (type, its ports, those of them that are bundled)} of the aggregations. The switch lists an aggregation in
    place of its bundled ports; one with LACP has none until the other end answers."""
    out = {}
    for r in page.rows:
        name = next((c for c in r[:2] if re.fullmatch(r"Trunk\d+", c)), None)   # V200.x: a box to tick comes first
        if name:
            kind, ports, bundled = r[r.index(name) + 1:r.index(name) + 4]
            out[name] = kind, members(ports), members(bundled)
    return out


def trunks(page):
    """{"Trunk1": its bundled ports} of the aggregations that have some."""
    return {name: bundled for name, (_, _, bundled) in groups_of(page).items() if bundled}


def cages(page):
    """The SFP+ ports: those with 10G, but neither 10M nor 5G, to choose from. Copper ports have one of the two."""
    out = set()
    for r in page.rows:
        offered = [set(re.split(r"[ /]", c)) for c in r[1:]]
        if any("10G" in o and not o & {"10M", "5G"} for o in offered):
            out |= {int(n) for n in re.findall(r"Port (\d+)", r[0])}
    return out


def ports_of(page):
    """{port number or aggregation: (enabled, Mbit/s, full duplex)} of the Port Setting page."""
    out = {}
    for r in page.rows:
        name = port_name(r[0]) if r else None
        if name is None or len(r) not in (6, 8):
            continue
        rate, full = speed(r[3] if len(r) == 6 else r[5])    # V200.x: duplex has its own columns
        out[name] = on(r[1]), rate, full if len(r) == 6 else r[3] != "Half Duplex"
    if not out:
        raise ValueError("no ports on the Port Setting page: not a switch this backend knows")
    return out


def stats_of(page):
    """{port number or aggregation: (link, counters)} of the statistics page."""
    head = next((r for r in page.rows if r[:3] == ["Port", "State", "Link Status"]), None)
    if not head:
        raise ValueError("no port statistics on the page: not a switch this backend knows")
    out = {}
    for r in page.rows:
        name = port_name(r[0]) if r else None
        if name is not None and len(r) == len(head):
            out[name] = r[2] == "Link Up", {COUNTERS[h]: count(v) for h, v in zip(head, r) if h in COUNTERS}
    return out


def macs_of(page):
    """{port number or aggregation: MAC table entries} of one page of the MAC table."""
    head = next((r for r in page.rows if "MAC Address" in r and "VLAN ID" in r), None)
    if not head:
        raise ValueError("no MAC table on the page: not a switch this backend knows")
    mac, vlan, kind, port = (head.index(h) for h in ("MAC Address", "VLAN ID", "Type", "Port"))
    out = {}
    for r in page.rows:
        if len(r) >= len(head) and re.fullmatch(r"(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}", r[mac]) and \
                r[kind].lower() == "dynamic":
            for p in members(r[port]):
                out.setdefault(p, []).append({"mac": r[mac].lower(), "vlan": int(r[vlan]), "static": False, "age": 0})
    return out


def more_macs(text, shown):
    """The form that asks for the page of the MAC table after page `shown`; None on the last one."""
    pages = re.search(r"/\s*(?:<[^>]*>\s*)*(\d+)(?:\s|<[^>]*>)*Pages", text)
    if pages:                                            # V200.x
        return {"pageidx": shown + 1, "cmd": "goto"} if shown < int(pages[1]) else None
    button = re.search(r"<input[^>]*\bid=\"?next\b[^>]*>", text)
    return {"cmd": "nextpage"} if button and "disabled" not in button[0] else None


def facts(page):
    """{"Device Model": "...", ...} of the system information page."""
    out = {}
    for r in page.rows:
        out.update((k.rstrip(":"), v) for k, v in zip(r[::2], r[1::2]) if port_name(k) is None)
    return out


def uptime(text):
    m = re.fullmatch(r"(\d+)\s*Days?\s*(\d+)\s*Hours?\s*(\d+)\s*Minutes?\s*(\d+)\s*Seconds?", text or "", re.I)
    return None if not m else ((int(m[1]) * 24 + int(m[2])) * 60 + int(m[3])) * 60 + int(m[4])


# --- the switch's configuration ------------------------------------------------------------------------------------

def member_vlans(static, pvids):
    """V1.x: ({port or aggregation: portcfg.Port}, VLAN ids) from each VLAN's member ports and each port's PVID."""
    plain, tagged, ids = {}, {}, set()
    for r in static.under("VLAN", "VLAN Name", "Member Ports", "Tagged Ports", "Untagged Ports"):
        if len(r) >= 5 and r[0].isdigit():
            ids.add(int(r[0]))
            for of, cell in ((tagged, r[3]), (plain, r[4])):
                for p in members(cell):
                    of.setdefault(p, set()).add(int(r[0]))
    out = {}
    for r in pvids.under("Port", "PVID", "Accepted Frame Type"):
        name = port_name(r[0]) if len(r) >= 3 else None
        if name is None:
            continue
        pvid, untagged, tags, odd = int(r[1]), plain.get(name, set()), tagged.get(name, set()), []
        if r[2] == "Tag-only":
            pvid = None
        elif pvid not in untagged:
            odd.append(f"its PVID {pvid} is not an untagged VLAN of the port")
        if untagged - {pvid}:
            odd.append(f"also untagged in VLAN {sorted(untagged - {pvid})}")
        if r[2] == "Untag-only" and tags:
            odd.append("accepts untagged frames only")
        out[name] = portcfg.Port(native=pvid, tagged=frozenset(tags - {pvid}), odd="; ".join(odd))
    return out, ids


def port_type(name, r):
    """V200.x: (type, native VLAN, tagged VLANs, untagged VLANs) of a port's row, as the page has them: a trunk's list
    has its native VLAN too."""
    kind = r[1].lower().replace(" ", "-")
    if kind == "access":
        return kind, int(r[2]), frozenset(), frozenset()
    if kind == "trunk":
        return kind, int(r[3]), frozenset(members(r[4])), frozenset()
    if not kind.startswith("hybrid"):
        raise ValueError(f"port {name}: VLAN type {r[1]!r} is not known")
    m = re.fullmatch(r"(?:Tagged VLAN: ?([\d,\s-]*))?(?:Untagged VLAN: ?([\d,\s-]*))?", r[4])
    if not m:
        raise ValueError(f"port {name}: {r[4]!r} is not a list of VLANs")
    return kind, int(r[3]), frozenset(members(m[1] or "")), frozenset(members(m[2] or ""))


def typed_vlans(static, ports):
    """V200.x: ({port or aggregation: portcfg.Port}, VLAN ids) from the list of VLANs and each port's type."""
    if "enable_vlan" not in static.checked:
        raise ValueError("VLANs are switched off on the switch (VLAN Manage), so they are not compared")
    ids = {int(r[2]) for r in static.under("Select", "No.", "VLAN ID") if len(r) >= 4 and r[2].isdigit()}
    out = {}
    for r in ports.under("Port", "Port vlan type", "Access VLAN", "Native VLAN"):
        name = port_name(r[0]) if len(r) >= 5 else None
        if name is None:
            continue
        (kind, native, tags, plain), odd = port_type(name, r), []
        if kind == "access":
            out[name] = portcfg.Port(native=native, odd="" if native in ids else f"its VLAN {native} does not exist")
            continue
        if kind == "trunk":
            plain = {native}
            if native not in tags:
                odd.append(f"its native VLAN {native} is not in its list of VLANs")
        elif native not in plain and "tag-only" not in kind.split(":"):
            odd.append(f"its native VLAN {native} is not an untagged VLAN of the port")
        if plain - {native}:
            odd.append(f"also untagged in VLAN {sorted(plain - {native})}")
        if "untag-only" in kind and tags:
            odd.append("accepts untagged frames only")
        if kind.endswith(":tag-only"):
            native = None
        out[name] = portcfg.Port(native=native, tagged=frozenset(tags - {native}), odd="; ".join(odd))
    return out, ids

def typed(pvids):
    """Whether the page of the ports' VLANs is that of V200.x."""
    return any(r[:2] == ["Port", "Port vlan type"] for r in pvids.rows)

def config(total, port, static, pvids, groups, managed=()):
    """The switch's configuration as a portcfg.Config. `managed`: the aggregations that are the agent's to set."""
    vlans, ids = (typed_vlans if typed(pvids) else member_vlans)(static, pvids)
    in_group, out = {p: name for name, ports in groups.items() for p in ports}, {}
    for i in range(1, total + 1):
        name = in_group.get(i, i)
        if name not in vlans or name not in port:
            raise ValueError(f"port {i} is missing on a page: not a switch this backend knows")
        p = vlans[name]._replace(enabled=port[name][0])
        out[i] = p if name == i or name in managed else p._replace(odd="; ".join(filter(None, (
            p.odd, f"in the link aggregation {name}, which the agent does not manage"))))
    return portcfg.Config(out, frozenset(ids))


def table(total, port, stats, macs, groups, sfp, tree=None):
    """The port table. The switch lists an aggregation in place of its ports: each of them gets its state, and the
    lowest one its counters and clients. `tree` {port: (role, state, path cost, edge)}."""
    in_group, rows = {p: name for name, ports in groups.items() for p in ports}, []
    for i in range(1, total + 1):
        name = in_group.get(i, i)
        if name not in port or name not in stats:
            raise ValueError(f"port {i} is missing on a page: not a switch this backend knows")
        (enabled, rate, full), (up, counters) = port[name], stats[name]
        first = name == i or i == min(groups[name])
        rows.append(polled.row(i, f"Port {i}", up, rate, i in sfp, full, enabled, macs.get(name, ()) if first else (),
                               counters if first else {}, **polled.stp_fields(*(tree or {}).get(i, (None, None, 0, False)), up)))
    return rows


# --- writing -------------------------------------------------------------------------------------------------------
#
# What a push may change is kept as one flat dict, so that two states compare field by field:
#   ("vlan", id): name
#   ("in", id, port): "U" or "T"                       V1.x: the port is an untagged or tagged member of the VLAN
#   ("pvid", port): (PVID, accepted frame type)        V1.x
#   ("type", port): (type, native VLAN, tagged, untagged)   V200.x
#   ("on", port): True or False
#   ("speed", port): the words of the Port Setting page; never changed, but sent along when a port is switched

def cells(page, static, pvids):
    """The dict above, from the Port Setting page and the two VLAN pages; without `pvids`, of the first alone."""
    out = {}
    for r in page.rows:
        name = port_name(r[0]) if r else None
        if name is not None and len(r) in (6, 8):
            out["on", name] = on(r[1])
            out["speed", name] = (r[2], r[4]) if len(r) == 6 else (r[2], r[4], r[6])
    if pvids is None:
        return out
    if typed(pvids):
        out.update({("vlan", int(r[2])): r[3] for r in static.under("Select", "No.", "VLAN ID")
                    if len(r) >= 4 and r[2].isdigit()})
        for r in pvids.under("Port", "Port vlan type", "Access VLAN", "Native VLAN"):
            name = port_name(r[0]) if len(r) >= 5 else None
            if name is not None:
                out["type", name] = port_type(name, r)
        return out
    for r in static.under("VLAN", "VLAN Name", "Member Ports", "Tagged Ports", "Untagged Ports"):
        if len(r) >= 5 and r[0].isdigit():
            out["vlan", int(r[0])] = r[1]
            out.update({("in", int(r[0]), p): how for how, cell in (("T", r[3]), ("U", r[4])) for p in members(cell)})
    for r in pvids.under("Port", "PVID", "Accepted Frame Type"):
        name = port_name(r[0]) if len(r) >= 3 else None
        if name is not None:
            out["pvid", name] = int(r[1]), r[2]
    return out


def vlans_in(state):
    """The VLAN ids that ports are in, or have as their untagged one."""
    out = {k[1] for k in state if k[0] == "in"} | {v[0] for k, v in state.items() if k[0] == "pvid"}
    for k, v in state.items():
        if k[0] == "type":
            out |= {v[1]} | v[2] | v[3]
    return out


def goal(want, live, now):
    """`now` as it has to be for the switch to run `want`: only what differs from `live` is touched. A VLAN the config
    does not name is deleted when its last port leaves it; one that was empty before stays."""
    out = dict(now)
    for v in want.vlans - {k[1] for k in now if k[0] == "vlan"}:
        out["vlan", v] = f"VLAN{v}"
    for i, w in want.ports.items():
        have = live.ports[i]
        out["on", i] = w.enabled
        if (w.native, w.tagged, w.odd) == (have.native, have.tagged, have.odd):
            continue
        if ("type", i) in now:
            if w.native is None:
                # The switch makes a port an untagged member of its native VLAN, unless that is one of its tagged ones.
                out["type", i] = "hybrid:tag-only", min(w.tagged), w.tagged, frozenset()
            elif w.tagged:
                out["type", i] = "trunk", w.native, w.tagged | {w.native}, frozenset()
            else:
                out["type", i] = "access", w.native, frozenset(), frozenset()
            continue
        for k in [k for k in out if k[0] == "in" and k[2] == i]:
            del out[k]
        out.update({("in", v, i): "T" for v in w.tagged})
        if w.native is None:
            out["pvid", i] = 1, "Tag-only"
        else:
            out["in", w.native, i] = "U"
            out["pvid", i] = w.native, "Untag-only" if now["pvid", i][1] == "Untag-only" and not w.tagged else "All"
    for v in vlans_in(now) - vlans_in(out) - want.vlans - {1}:
        out.pop(("vlan", v), None)
    return out


def vlan_form(state, vid, ports):
    """V1.x: one VLAN with all its ports. 0 untagged, 1 tagged, 2 not a member."""
    how = {"U": 0, "T": 1, None: 2}
    return VLANS, {"vid": vid, "name": state["vlan", vid],
                   **{f"vlanPort_{ports.number(i)}": how[state.get(("in", vid, i))] for i in ports.leads()}}


def type_form(kind, port, hybrid):
    """V200.x: one port with all its VLANs. `hybrid`: the firmware has hybrid ports, and names a field differently."""
    word, native, tagged, plain = kind
    form = {f"port{port - 1}": "on", "vlan_type": 0 if word == "access" else 1 if word == "trunk" else 2}
    if hybrid:
        form["accept_type"] = {"hybrid:tag-only": 1, "hybrid:untag-only": 2}.get(word, 0)
    if word == "access":
        return PVIDS, {**form, "vlan_access": native}
    form["vlan_native" if hybrid else "vlan_trunk"] = native
    end = "" if word == "trunk" else "_tag"
    return PVIDS, {**form, **{f"VLAN{v}{end}": "on" for v in sorted(tagged)}, **{f"VLAN{v}_untag": "on" for v in sorted(plain)}}


def state_form(state, port, ports):
    speed = state["speed", port]
    if len(speed) == 2:
        return "port.cgi", {"portid": ports.number(port), "state": int(state["on", port]), "speed_duplex": V1_SPEEDS[v1_speed(speed[0])],
                            "flow": FLOW[speed[1]], "submit": "   Apply   ", "cmd": "port"}
    return "port.cgi", {f"port{port - 1}": "on", "state": int(state["on", port]), "duplex": DUPLEX[speed[0]],
                        "speed": SPEEDS[speed[1]], "flowctrl": FLOW[speed[2]], "cmd": "port"}


def v1_speed(word):
    return word.replace(" ", "").lower()


def speed_known(speed):
    if len(speed) == 2:
        return v1_speed(speed[0]) in V1_SPEEDS and speed[1] in FLOW
    return speed[0] in DUPLEX and speed[1] in SPEEDS and speed[2] in FLOW


def steps(now, to, count, hybrid, again=(), bundled=None):
    """[(page, form, state after it)] from `now` to `to`. No port is without its untagged VLAN on the way: VLANs are made
    and widened first, then the ports move, then VLANs are narrowed and deleted. Ports go off before all that and on after
    it, so that none is on with VLANs meant for when it is off. The ports in `again` are switched even when they read right.
    `bundled` {port: aggregation} are those the switch lists as one."""
    out, state, ports = [], dict(now), more.Ports(count, bundled)

    def step(page, form):
        out.append((page, form, dict(state)))

    def switch(on):
        for i in ports.leads():
            if to["on", i] == on and (state["on", i] != on or i in again):
                state.update({("on", p): on for p in ports.together(i)})
                step(*state_form(state, i, ports))

    switch(False)
    more.first_steps(state, to, step, ports)
    ids = sorted(k[1] for k in to if k[0] == "vlan")
    old = any(k[0] == "pvid" for k in now)
    for v in ids:
        added = {k: how for k, how in to.items() if k[:2] == ("in", v) and k not in state}
        if added or state.get(("vlan", v)) != to["vlan", v]:
            state.update({("vlan", v): to["vlan", v], **added})
            step(*vlan_form(state, v, ports) if old else (VLANS, {"vid": v, "name": to["vlan", v]}))
    for i in ports.leads():
        if state.get(("pvid", i)) != to.get(("pvid", i)):
            vid, frames = to["pvid", i]
            state.update({("pvid", p): (vid, frames) for p in ports.together(i)})
            step(PVIDS, {"ports": ports.number(i), "pvid": vid, "vlan_accept_frame_type": FRAMES[frames]})
        if state.get(("type", i)) != to.get(("type", i)):
            state["type", i] = to["type", i]
            step(*type_form(to["type", i], i, hybrid))
    for v in sorted(k[1] for k in state if k[0] == "vlan"):
        have, final = ({k: how for k, how in s.items() if k[:2] == ("in", v)} for s in (state, to))
        if have != final:
            for k in have:
                del state[k]
            state.update(final)
            step(*vlan_form(state, v, ports))
        if v not in ids:              # V1.9.1 deletes a VLAN only when no port is in it
            del state["vlan", v]
            step(DELETE, {f"remove_{v}": "on", **({"Delete": "    Delete    "} if old else {})})
    more.last_steps(state, to, step, ports, state_form)
    switch(True)
    return out


def said(text):
    """What the switch says when it refuses a form; empty when it says nothing."""
    m = re.search(r"alertmsg=([^']*)'|id='tipinfo'[^>]*>([^<]*)<", text)
    return (m[1] or m[2] or "").strip() if m else ""


def words(key, have, want):
    """A setting that is `have` and not `want`, for the log."""
    def shown(value):
        if value is None or key[0] != "type":
            return "none" if value is None else str(value)
        kind, native, tagged, plain = value
        return f"{kind}, native {native}, tagged {sorted(tagged)}, untagged {sorted(plain)}"
    what = {"vlan": "VLAN {}", "in": "VLAN {} on port {}", "pvid": "PVID of port {}", "type": "VLANs of port {}",
            "on": "port {} on", "speed": "speed of port {}", **more.WORDS}[key[0]].format(*key[1:])
    return f"{what}: {shown(have)}, not {shown(want)}"


class Web:
    def __init__(self, host, port, user, password):
        self.host, self.port, self.user, self.password = host, port, user, password
        self.token = hashlib.md5((user + password).encode(), usedforsecurity=False).hexdigest()
        self.refused = None          # when the switch last refused the login

    def _request(self, path, form=None, timeout=TIMEOUT):
        conn = http.client.HTTPConnection(self.host, self.port, timeout=timeout)
        headers = {"Cookie": f"admin={self.token}", "Referer": f"http://{self.host}/"}   # some answer 404 without one
        if form is not None:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        try:
            conn.request("GET" if form is None else "POST", f"/{path}",
                         None if form is None else urllib.parse.urlencode(form), headers)
            r = conn.getresponse()
            body = webread.read(r).decode("utf-8", "replace")
        except http.client.HTTPException as exc:
            raise OSError(f"{path}: {type(exc).__name__}") from None
        finally:
            conn.close()
        if r.status != 200:
            raise OSError(f"{path}: HTTP {r.status}")
        return body

    def get(self, path, form=None):
        """A page's text, after a login if the switch asks for one."""
        if self.refused is not None and time.monotonic() - self.refused < REFUSED:
            raise PermissionError(f"{self.host} refused the login; tried again {REFUSED // 60} minutes after that")
        body = self._request(path, form)
        if not login_page(body):
            return body
        # V1.x answers a wrong password as it does a right one: only the next page tells. The pages are read in English.
        self._request("login.cgi", {"username": self.user, "password": self.password, "language": "EN",
                                    "Response": self.token})
        body = self._request(path, form)
        if login_page(body):
            self.refused = time.monotonic()
            raise PermissionError(f"{self.host} refused the login (HORACO_USER, HORACO_PW)")
        self.refused = None
        return body

    def send(self, path, form, timeout=TIMEOUT):
        """The answer to a form that changes something. It is sent once: a switch that asks for a login has restarted or
        let somebody else in, so what it runs has to be read first. ValueError when it refuses the form."""
        body = self._request(path, form, timeout)
        if login_page(body):
            raise OSError(f"{path}: the switch ended the login")
        if said(body):
            raise ValueError(f"{path}: the switch says {said(body)!r}")
        return body


class Changed(Exception):
    """A setting the agent did not touch is not what it was."""


class HoracoBackend(PolledBackend):
    label, docs = "horaco", "docs/horaco.md"
    read_every = READ_EVERY
    # What horaco_more adds is taken away again once the switch turns out to be another one (_known()).
    features = frozenset({"device-ssh", "vlan-access", "vlan-tagging"}) | more.FEATURES
    optional = frozenset({"lacp", "isolation", "storm-control", "egress-rate-limit", "igmp-snooping"})

    def __init__(self, state_dir, mac=None):
        self.read_only = os.environ.get("HORACO_READ_ONLY", "0") == "1"
        super().__init__(state_dir, mac, os.environ["HORACO_HOST"], [], int(os.environ.get("HORACO_UPLINK", "0") or 0),
                         os.environ.get("HORACO_APPLY", "0") == "1" and not self.read_only, False, "")
        self.protect = portcfg.port_numbers(os.environ.get("HORACO_PROTECT", ""))
        self.web = Web(self.host, int(os.environ.get("HORACO_PORT", "80")), os.environ["HORACO_USER"],
                       os.environ["HORACO_PW"])
        self._sfp, self._cut = set(), False
        self._now, self._links, self._groups, self._members, self._hybrid = {}, set(), {}, {}, False   # as read_config() found them
        self._undo_first = None      # (state before, what the agent wrote, the config) of a push that is not undone yet
        self._last = set()           # what the last form was to change
        self._cut_off = None         # the config during which the agent lost the switch
        self._told = None
        self._unsaved = False
        self._more, self._bundled, self._static = None, {}, {}      # whether it is one of more.SWITCHES
        self._offers = os.path.join(state_dir, "horaco-offers.json")
        self.allow_reboot = os.environ.get("HORACO_ALLOW_REBOOT", "0") == "1" and not self.read_only
        if self.read_only:
            self.features = frozenset({"device-ssh"})
        else:
            self.limits.update(more.LIMITS, max_vlan_count=MAX_VLANS)
            if os.environ.get("HORACO_STP", "0") != "1":
                self.features -= more.TREE

    # --- read ---------------------------------------------------------------------------------------------------
    def _page(self, path):
        return Page(self.web.get(path))

    def _known(self, about):
        """Writing is for the switches it was tested on. On any other one HORACO_APPLY=1 turns into read-only."""
        what = about.get("Device Model"), about.get("Firmware Version"), len(self.ports)
        self._more = what in more.SWITCHES
        if not self._more:
            self.features -= more.FEATURES
            self.limits.pop("max_mirror_sessions", None)
        if self.apply_enabled and what in TESTED:
            self._hold_if_new()
        if what in TESTED or self.read_only or what == self._told:
            return
        self._told = what
        if self.apply_enabled:
            log.info("horaco: READ-ONLY in spite of HORACO_APPLY=1: writing is not tested on a %s with firmware %s and %d ports "
                     "(%s, \"Which switches it writes to\")", *what, self.docs)
            self.read_only, self.apply_enabled, self.features = True, False, frozenset({"device-ssh"})
        else:
            log.info("horaco: a dry run only: writing is not tested on a %s with firmware %s and %d ports", *what)

    def _hold_if_new(self):
        """Hold the next config, as after an adoption, when this version offers the controller more than the last one that ran:
        what the controller then sends for it are defaults, which must not replace what the switch has."""
        try:
            with open(self._offers) as fh:
                before = set(json.load(fh))
        except (OSError, ValueError):                     # up to 0.18.0 nothing was written down
            before = {"device-ssh", "vlan-access", "vlan-tagging"}
        if before == self.features:
            return
        new = sorted(self.features - before - more.TREE)      # HORACO_STP=1 asked for those
        if new and self.first.policy == "hold" and not self.first.held:
            log.info("horaco: new for the controller: %s. Its config is held until it matches %s", ", ".join(new), self.host)
            self.first.forgotten()
        with open(self._offers, "w") as fh:
            json.dump(sorted(self.features), fh)

    def _ports(self):
        """(Port Setting page, the aggregations with their bundled ports). The number of ports comes from the switch."""
        page, listed = self._page("port.cgi"), self._page(TRUNKS)
        port, groups, self._members = ports_of(page), trunks(listed), {n: m for n, (_, m, _) in groups_of(listed).items()}
        self._static = {n: m for n, (kind, m, _) in groups_of(listed).items() if kind != "LACP" or "lacp" not in self.features}
        self._sfp |= cages(page)
        if not self.ports:
            total = max({p for p in port if isinstance(p, int)} | {p for g in groups.values() for p in g})
            for name, ports in (("HORACO_UPLINK", {self.uplink or 0}), ("HORACO_PROTECT", self.protect)):
                if max(ports, default=0) > total:
                    raise ValueError(f"{name}={max(ports)}: the switch has {total} ports")
            about = facts(self._page("info.cgi"))
            log.info("horaco: %s is a %s on firmware %s with %d ports, SFP+: %s", self.host, about.get("Device Model"),
                     about.get("Firmware Version"), total, sorted(self._sfp) or "none")
            self.ports = [f"port{i}" for i in range(1, total + 1)]
            self._known(about)
        return page, groups

    def _macs(self):
        out, form = {}, None
        for shown in range(1, MAC_PAGES + 1):
            text = self.web.get(MACS, form)
            for port, entries in macs_of(Page(text)).items():
                out.setdefault(port, []).extend(entries)
            form = more_macs(text, shown)
            if not form:
                break
        if form and not self._cut:
            log.info("horaco: the MAC table of %s has more than %d pages; the clients on the others are not shown",
                     self.host, MAC_PAGES)
        self._cut = bool(form)
        return out

    def read_state(self):
        page, groups = self._ports()
        about = facts(self._page("info.cgi"))
        self._known(about)           # its firmware may have been updated
        tree, system = self._tree(groups) if self._more else ({}, {})
        rows = table(len(self.ports), ports_of(page), stats_of(self._page(STATS)), self._macs(), groups, self._sfp, tree)
        annotate(rows, {int(name[5:]): sorted(ports) for name, ports in self._members.items()})
        up = uptime(about.get("Sys Uptime"))
        return rows, {**system, **({} if up is None else {"uptime": up})}, [], {}

    def _tree(self, groups):
        """({port: (role, state, path cost, edge)}, system()) of the spanning tree, both empty while it is off."""
        about = facts(self._page(more.BRIDGE))
        if about.get("Spanning Tree Status") != "Enable":
            return {}, {}
        out = {}
        for i, r in more.tree_rows(self._page(more.EDGE), len(self.ports), {p: n for n, ps in groups.items() for p in ps}).items():
            role = r[2].lower()
            out[i] = role if role in ROLES else None, r[1].lower(), int(r[4]) if r[4].isdigit() else 0, r[9] == "True"
        system = {}
        if about.get("Root Port", "-") != "-" and re.fullmatch(r"(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}", about.get("Root MAC Address", "")):
            system["root_switch"] = about["Root MAC Address"].lower()
        return out, system

    def read_config(self):
        page, groups = self._ports()
        static, text = self._page(VLANS), self.web.get(PVIDS)
        pvids = Page(text)
        if not self.read_only:
            self._known(facts(self._page("info.cgi")))
            self._links = {p for p, (up, _) in stats_of(self._page(STATS)).items() if up}
        setting = self._more and not self.read_only
        out = config(len(self.ports), ports_of(page), static, pvids, groups, set(self._members) - set(self._static) if setting else ())
        self._now, self._groups, self._hybrid = cells(page, static, pvids), self._members, 'name="vlan_native"' in text
        if setting:
            self._groups = self._static
            self._now = self._read_cells()
            out = more.show_speed(more.show(out, self._now, self._sfp), self._now)
        return out

    def _read_cells(self):
        if not self._more or self.read_only:
            return cells(self._page("port.cgi"), self._page(VLANS), self._page(PVIDS))
        groups = groups_of(self._page(TRUNKS))
        self._bundled = {p: name for name, (_, _, ports) in groups.items() for p in ports}
        pages = {}
        for path in dict.fromkeys(p for f, paths in more.PAGES.items() if f in self.features for p in paths):
            text = self.web.get(path)
            pages[path] = text, Page(text)
        return {**more.expand(cells(self._page("port.cgi"), self._page(VLANS), self._page(PVIDS)), self._bundled),
                **more.cells(pages, groups, self._bundled, len(self.ports), self.features)}

    def fit(self, want, notes):
        """The switch has no port names and no BPDU guard, and its spanning tree is not read: not compared."""
        if self._more and not self.read_only:
            return more.fit(want, self._cfg or "", self.features, self._sfp, notes)
        ports = {i: p._replace(name=None, edge="auto", guard=False, stp=True) for i, p in want.ports.items()}
        return want._replace(priority=None, ports=ports)

    # --- write --------------------------------------------------------------------------------------------------
    def _reconcile(self, drift=False):
        if not self.ports:   # the number of ports comes from the switch
            try:
                self.read_config()
            except polled.ERRORS as exc:
                log.info("horaco: cannot read %s (%s)", self.host, exc)
                return None
        result = super()._reconcile(drift)
        return self._save() if result is True and self._unsaved else result

    def refused(self, want, live):
        """Why `want` must not be sent, in words; empty when it may be."""
        out, up = [], self.uplink
        if not up:
            out.append("HORACO_UPLINK is not set, and the agent writes only when it knows the uplink for sure")
        elif up not in self._links:
            out.append(f"port {up} (HORACO_UPLINK) has no link, so it is not the port that leads to the agent")
        else:
            if not want.ports[up].enabled:
                out.append(f"port {up} is the uplink and would be disabled")
            if want.ports[up].native != live.ports[up].native:
                out.append(f"port {up} is the uplink and its untagged VLAN would change from {live.ports[up].native} to "
                           f"{want.ports[up].native}")
        out += portcfg.protected(want, live, self.protect, "HORACO_PROTECT")
        if self._more:
            out += more.refused(want, live, self._now, up)
        if self._groups:
            out.append(f"ports {sorted(p for g in self._groups.values() for p in g)} are in a link aggregation: take them "
                       "out on the switch first")
        lag = [i for i, p in portcfg.parse(self._cfg or "", len(self.ports))[0].ports.items() if p.lag]
        if lag and "lacp" not in self.features:
            out.append(f"ports {lag} would be in a link aggregation, which the agent does not set")
        bare = [i for i, p in want.ports.items() if p.native is None and not p.tagged]
        if bare:
            out.append(f"ports {bare} would have no VLAN at all")
        tag_only = [i for i, p in want.ports.items() if p.native is None and p.tagged]
        if tag_only and ("type", tag_only[0]) in self._now and not self._hybrid:
            out.append(f"ports {tag_only}: this firmware has no port without an untagged VLAN")
        if len(want.vlans | {k[1] for k in self._now if k[0] == "vlan"}) > MAX_VLANS:
            out.append(f"more than {MAX_VLANS} VLANs, with those on the switch")
        names = sorted(k[1] for k, name in self._now.items() if k[0] == "vlan" and "\ufffd" in name)
        if names:                    # V1.x takes the name with every change of a VLAN
            out.append(f"the names of VLANs {names} are not UTF-8, and would be damaged: rename them on the switch first")
        if not out:
            switched = [i for i, p in want.ports.items() if (p.enabled, p.speed) != (live.ports[i].enabled, live.ports[i].speed)
                        and not speed_known(self._now["speed", i])]
            if switched:
                out.append(f"ports {switched}: their speed setting is not one the agent knows, and switching them would "
                           "change it")
        if want == self._cut_off:
            out.append("the agent lost the switch while it wrote this config, and the switch came back with its old settings. "
                       "Change the config in UniFi, or restart the agent to try it again")
        return out

    def _steps(self, now, to, again=()):
        return steps(now, to, len(self.ports), self._hybrid, again, self._bundled)

    def _goal(self, want, live, now):
        out = goal(want, live, now)
        if self._more:
            more.goal(want, live, now, out, self._sfp)
        return out

    def rehearse(self, want, live):
        for page, form, _ in self._steps(self._now, self._goal(want, live, self._now)):
            log.info("translator: dry run: would send %s %s", page, urllib.parse.urlencode(form))

    def push(self, want, live):
        no = self.refused(want, live)
        if no:
            log.info("translator: NOT SENT to %s: %s", self.host, "; ".join(no))
            return False
        before = self._read_cells()
        if before != self._now:      # somebody is using its web page
            return self._compare_again("changed since it was compared")
        todo = self._steps(before, self._goal(want, live, before))
        log.info("translator: %d forms for %s", len(todo), self.host)
        mine, why = {}, ""
        try:
            self._send(before, todo, mine)
            left = portcfg.diff(want, self.read_config())
            why = "; ".join(f"{w}: {t}" for w, t, _ in left)
        except (*polled.ERRORS, Changed) as exc:
            why = str(exc)
        if not why:
            self._unsaved = True
            return True
        log.info("translator: NOT CONFIRMED on %s (%s); writing the old settings back", self.host, why)
        self._undo_first = before, mine, want
        try:
            return self._undo()
        except (*polled.ERRORS, Changed) as exc:
            log.info("WARNING: the old settings of %s are not confirmed (%s). Nothing was saved: turning the switch off and "
                     "on brings them back", self.host, exc)
            return None

    def _compare_again(self, why):
        log.info("translator: the settings of %s %s; nothing more is sent before they are compared again", self.host, why)
        self._said, self._repair_t = None, 0
        return None

    def _send(self, now, todo, mine):
        """Send each form and wait until the switch reads back as it should. `mine` collects what was written, as
        {key: [values]}, before the form goes out."""
        for page, form, after in todo:
            self._last = {k for k in now.keys() | after.keys() if now.get(k) != after.get(k)}
            for k in self._last:
                mine.setdefault(k, []).append(after.get(k))
            log.info("  %s %s", page, urllib.parse.urlencode(form))
            stops = more.stops_forwarding(page, after)
            if stops:
                log.info("translator: spanning tree starts on %s: it may pass nothing on for half a minute", self.host)
            try:
                self.web.send(page, form)
            except OSError:
                if not stops:        # no answer gets through; what the switch runs is read below
                    raise
            self._confirm(page, now, after, CONFIRM_TREE if stops else CONFIRM)
            now = after

    def _port_shows(self, after):
        """Whether the Port Setting page has what the last form changed."""
        have = more.expand(cells(self._page("port.cgi"), Page(""), None), self._bundled)
        return all(have.get(k) == after.get(k) for k in self._last)

    def _confirm(self, page, now, after, seconds):
        """Until the switch runs `after`. Raises Changed at once for a setting the form was not about."""
        end, left = time.monotonic() + seconds, ""
        while True:
            try:
                if page == "port.cgi" and time.monotonic() < end and not self._port_shows(after):
                    time.sleep(1)        # the only page that is late, and the switch's CPU is slow: not all of them each time
                    continue
                have = self._read_cells()
                if have == after:
                    return
                wrong = sorted((k for k in have.keys() | after.keys() if have.get(k) != after.get(k)), key=str)
                other = [k for k in wrong if now.get(k) == after.get(k)]
                left = "; ".join(words(k, have.get(k), after.get(k)) for k in wrong)
                if other:
                    raise Changed(left)
            except polled.ERRORS as exc:
                left = str(exc)
            if time.monotonic() >= end:
                raise OSError(left)
            time.sleep(1)

    def _undo(self):
        """Write back what the agent changed, and only that. False once the switch runs its old settings, None when
        somebody else changed some too. Raises one of ERRORS or Changed when that is not known."""
        before, mine, _ = self._undo_first
        now, last = self._read_cells(), self._last
        to = dict(now)
        for k, values in mine.items():
            # A value that is neither the old one nor one the agent wrote is somebody else's, unless the last form went wrong.
            if now.get(k) in (before.get(k), *values) or k in last:
                to.pop(k, None)
                if k in before:
                    to[k] = before[k]
        for v in vlans_in(to) - {k[1] for k in to if k[0] == "vlan"}:
            if ("vlan", v) in now:    # somebody else put a port in a VLAN the agent made
                to["vlan", v] = now["vlan", v]
        switched = {k[1] for k in mine if k[0] == "on"}   # the port page may still show the old state
        self._send(now, self._steps(now, to, switched), {})
        self._undo_first = None
        if to != before:
            return self._compare_again("were changed by somebody else too, and those changes are left alone")
        log.info("translator: %s runs its settings from before the change again", self.host)
        return False

    def unsettled(self):
        """A push that was cut off is undone before anything is compared."""
        if not self._undo_first:
            return False
        before, _, want = self._undo_first
        if self._read_cells() == before:
            log.info("translator: %s is back with its old settings", self.host)
            # Most likely it was turned off and on after a lockout. Sent again, the config would lock the agent out again.
            self._undo_first, self._cut_off = None, want
            return False
        try:
            self._undo()
        except Changed as exc:
            log.info("translator: %s: %s", self.host, exc)
        return self._undo_first is not None

    # --- commands -----------------------------------------------------------------------------------------------
    def clear_counters(self, port):
        if not self._more or not self.apply_enabled:
            log.info("clear-counters: not done (%s)", "a dry run, or read-only" if self._more else "not tested on this switch")
        elif port is not None:
            log.info("clear-counters port %d: not done, the switch clears only all ports at once", port)
        else:
            self.web.get(STATS)                       # logs in if need be
            self.web.send(STATS, {"submit": "   Clear   ", "cmd": "stats"})
            log.info("clear-counters: all ports")

    def reboot(self, reply):
        if not self.allow_reboot or not self._more:
            log.info("restart requested: not done (%s)", "not tested on this switch" if self.allow_reboot else "HORACO_ALLOW_REBOOT=0")
            return False
        self.web.get("info.cgi")
        try:
            self.web.send(RESTART, {"cmd": "reboot"})
        except OSError as exc:                        # it may restart before it answers
            log.info("restart requested: no answer (%s)", exc)
        log.info("restart requested: %s is restarting", self.host)
        return True

    def _save(self):
        """To flash. None when it did not work: tried again, and until then a restart brings the old settings back."""
        try:
            done = "Successfully Saved" in self.web.send(SAVE, {"cmd": "save"}, 3 * TIMEOUT)
        except polled.ERRORS as exc:
            log.info("translator: saving on %s failed (%s)", self.host, exc)
            return None
        if not done:
            log.info("WARNING: %s runs the new settings but did not save them", self.host)
            return None
        self._unsaved = False
        log.info("translator: saved on %s", self.host)
        return True
