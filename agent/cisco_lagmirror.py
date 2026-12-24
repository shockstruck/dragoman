"""Link aggregation and port mirroring for the Cisco backend (docs/cisco.md, "Aggregation and mirroring").

UniFi marks an aggregation as `switch.port.N.opmode=aggregate` with `switch.port.N.lag=<id>` on every member, and a
mirror as `switch.port.D.opmode=mirror` with `switch.port.D.mirror_port=<source>` on the destination port. This
module turns that into IOS lines and orders the commands so IOS accepts them; cisco.py calls it from render() and
commands(). Nothing here talks to the switch, and nothing imports cisco.py, so the simulated switch can use
`ports_from_text` and `annotate` too.
"""

import re

from cisco_num import ascii_int

MAX_CHANNEL = 128   # port-channel numbers on a 3850
MAX_SESSION = 66    # monitor session numbers
CHANNEL_RE = re.compile(r"Port-channel(\d+)$")
GROUP_RE = re.compile(r"channel-group (\d+) mode active$")
SESSION_RE = re.compile(r"monitor session (\d+) ")


def ports_from_text(text):
    """{port idx: {key: value}} for the switch.port.N.* lines of a system_cfg."""
    out = {}
    for line in text.splitlines():
        k, sep, v = line.partition("=")
        m = re.fullmatch(r"switch\.port\.(\d+)\.([\w.\-]+)", k.strip()) if sep else None
        if m:
            out.setdefault(int(m.group(1)), {})[m.group(2)] = v.strip()
    return out


def lags(ports):
    """{lag id: [member port idx, ...]} for every port UniFi put in an aggregation."""
    out = {}
    for idx, p in sorted(ports.items()):
        lag = ascii_int(p.get("lag", ""), 0, 10**6) if p.get("opmode") == "aggregate" else None
        if lag is not None:
            out.setdefault(lag, []).append(idx)
    return out


def plan(ports, port_names, stack=False, kept=frozenset()):
    """What to configure: members {port idx: lag id}, masters {lag id: port idx}, span {session: [lines]}, notes.
    The lowest member is the master: UniFi keeps the aggregation's VLAN and name settings on it, and the channel
    carries that configuration. A mirror's session number is its destination's UniFi port number, so a session
    keeps its number while others come and go. A stack's ports run past IOS's session numbers: there a destination
    above MAX_SESSION takes the highest number no mirror destination has. So does one whose number is in `kept`, the
    sessions a stack leaves as the switch has them, and no destination takes one of those."""
    members, masters, span, notes = {}, {}, {}, []
    for lag, idxs in lags(ports).items():
        if not 1 <= lag <= MAX_CHANNEL:
            notes.append(f"lag {lag}: port-channel numbers run 1-{MAX_CHANNEL}; not translated")
            continue
        masters[lag] = idxs[0]
        members.update({i: lag for i in idxs})
    taken = {dst for dst, p in ports.items() if p.get("opmode") == "mirror"}
    spare = (n for n in range(MAX_SESSION, 0, -1) if n not in taken and n not in kept)
    for dst, p in sorted(ports.items()):
        if p.get("opmode") != "mirror":
            continue
        src = ascii_int(p.get("mirror_port", ""), 0, 10**6) or 0
        if not 1 <= src <= len(port_names) or src == dst or (dst > MAX_SESSION and not stack):
            notes.append(f"port {dst}: mirror of port {p.get('mirror_port')!r} is not possible here; not translated")
            continue
        session = dst if dst <= MAX_SESSION and dst not in kept else next(spare, None)
        if session is None:
            notes.append(f"port {dst}: no SPAN session number left; mirror not translated")
            continue
        span[session] = [f"monitor session {session} source interface {port_names[src - 1]} both",
                         f"monitor session {session} destination interface {port_names[dst - 1]}"]
    return members, masters, span, notes


def channel_block(lag):
    return f"Port-channel{lag}"


def is_channel(block):
    return bool(CHANNEL_RE.match(block))


def leaving_lines(old, new):
    """A member's lines for a port that was in a channel and is not in that same one any more: IOS keeps the
    channel-group (and refuses a second one) until it is removed, so remove it first."""
    was = next((l for l in old or [] if GROUP_RE.match(l)), None)
    if was and was not in new:
        return ["no channel-group"] + new
    return new


def span_changes(new, old):
    """(commands that remove changed or gone sessions, commands that add the new and changed ones). A session
    whose source or destination changed is removed and built again: `source` lines add to a session, they do not
    replace."""
    def by_session(lines):
        out = {}
        for l in lines or []:
            out.setdefault(int(SESSION_RE.match(l).group(1)), []).append(l)
        return out
    n, o = by_session(new), by_session(old)
    off = [f"no monitor session {s}" for s in sorted(o) if n.get(s) != o[s]]
    on = [l for s in sorted(n) if n[s] != o.get(s) for l in n[s]]
    return off, on


def removed_channels(desired, applied):
    return [f"no interface {b}" for b in sorted(applied) if is_channel(b) and b not in desired]


def members_from_record(record, port_names):
    """{lag id: [port idx]} read back from the last applied config, so the port table can say which ports are
    bundled without keeping more state."""
    out = {}
    for idx, name in enumerate(port_names, start=1):
        for l in record.get(name, []):
            m = GROUP_RE.match(l)
            if m:
                out.setdefault(int(m.group(1)), []).append(idx)
    return out


def annotate(rows, by_lag, live=None):
    """Mark aggregated ports in a port table. Every member: `lag_member` and `lag_idx`; the lowest member (the
    master) `aggregate_num_ports`, each other member `aggregated_by` (the master's port number). These are what
    the controller's own web code reads; `lag_member` and `aggregate_num_ports` are also on a real UniFi switch's
    aggregate (an ECS Aggregation's inform, disunified's fixtures). With `live` ({lag: {"bundled": {port idx},
    "partner": system id or None}}, read from the switch) the master also carries `lacp_state` (each member's
    port, speed and whether LACP bundled it) and `partner_system_id` when a partner answered."""
    byidx = {r["port_idx"]: r for r in rows}
    for lag, idxs in by_lag.items():
        idxs = sorted(i for i in idxs if i in byidx)
        if not idxs:
            continue
        for i in idxs:
            byidx[i].update({"lag_member": True, "lag_idx": lag})
        master = byidx[idxs[0]]
        master["aggregate_num_ports"] = len(idxs)
        for i in idxs[1:]:
            byidx[i]["aggregated_by"] = idxs[0]
        state = (live or {}).get(lag)
        if state is not None:
            master["lacp_state"] = [{"active": i in state["bundled"], "member_port": i,
                                     "speed": byidx[i].get("speed", 0)} for i in idxs]
            if state.get("partner"):
                master["partner_system_id"] = state["partner"]
    return rows
