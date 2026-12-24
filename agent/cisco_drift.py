"""Drift detection for the Catalyst backend (docs/cisco.md, "Drift").

The applied record (cisco-applied.json) says what the agent last pushed, not what the switch runs. Two things
make them differ: a reboot of a switch whose config was never saved, and a change made by hand. So:
  * reboot: the switch's uptime (current-time minus boot-time, both on the switch's clock, so a wrong clock does
    not matter) gives its boot moment on the agent's clock; a later boot moment means a reboot, and the controller's
    config is compared with what the switch now runs at once, without waiting for the next verification;
  * verification: every CISCO_VERIFY_MIN minutes the running config is read and compared, line family by line
    family, with what the controller's config renders to. IOS leaves defaults out (`speed auto`, `switchport
    access vlan 1`, priority 32768) and rewrites VLAN lists (`1,20-22`, `allowed vlan add`), so both sides are
    normalised first. Only blocks that differ are pushed again.
Only what the translator renders is compared: a line the agent never writes (`no cdp enable` on an uplink) is not
drift.

A new config from the controller is compared with the running config too (live_base): the record only says which
VLANs, port-channels and SPAN sessions the agent made itself, so that it removes those and leaves hand-made ones.
"""

import datetime
import json
import os
import re
import time

import cisco_multicast as multicast
import cisco_dot1x as dot1x
import cisco_l3
import cisco_objects
import cisco_portpolicy as policy
from cisco_session import vlan_ids, vlan_ranges

ALL_VLANS = frozenset(range(1, 4095))
DEFAULT = object()   # "the family is at its IOS default", whether written out or left away
BOOT_TOLERANCE = 120   # seconds; a 3850 takes far longer than this to reboot


def interval():
    """Seconds between verifications (CISCO_VERIFY_MIN, default 10 minutes; 0 turns it off)."""
    return int(float(os.environ.get("CISCO_VERIFY_MIN", "10")) * 60)


# Families of IOS lines that set one value: (key pattern, value pattern, IOS default or None). Proven on 16.12:
# the defaults here are left out of the running config; `spanning-tree mode` is always shown, even after
# `no spanning-tree mode`.
FAMILIES = [
    (r"description", r".+", None),
    (r"switchport mode", r"\S+", None),
    (r"switchport access vlan", r"\d+", "1"),
    (r"switchport trunk native vlan", r"\d+", "1"),
    (r"switchport trunk allowed vlan", r"(?!add |remove |except ).+", ALL_VLANS),
    (r"speed", r"\S+", "auto"),
    (r"duplex", r"\S+", "auto"),
    (r"spanning-tree mode", r"\S+", None),
    (r"spanning-tree vlan \S+ priority", r"\d+", "32768"),
    (r"spanning-tree mst \d+ priority", r"\d+", "32768"),
    (r"channel-group", r".+", None),
    (r"system mtu", r"\d+", "1500"),
    (r"switchport port-security maximum", r"\d+", "1"),
    (r"ip dhcp snooping vlan", r".+", None),
    (r"qos queue-softmax-multiplier", r"\d+", "100"),
    (r"switchport voice vlan", r"\S+", None),
    (r"keepalive", r"\d+", None),   # the running config is annotated with a port's default (cisco_edgeport.py)
    (r"power inline", r"never|(?:auto|static)(?: max \d+)?", "auto"),   # cisco_poe.py
]
VLAN_FAMILIES = {"switchport trunk allowed vlan", "ip dhcp snooping vlan"}   # values compared as VLAN sets
_FAM = [(re.compile(rf"(?P<key>{k})(?: (?P<val>{v}))?"), d) for k, v, d in FAMILIES]

# Lines that are on by IOS default: the running config shows only their "no" form, so a wanted "no" form must be
# shown. A VLAN's querier is on by default in that sense: it follows the global `ip igmp snooping querier`.
DEFAULT_ON = re.compile(r"ip igmp snooping vlan \d+(?: querier)?|ip dhcp snooping information option"
                        r"|lldp med-tlv-select (network-policy|location|inventory-management)")

# Set blocks: global lines reconciled one by one against the lines the switch has in the block's scope, so a line
# the controller drops is removed and one typed by hand in that scope goes too. "mrouter": static multicast router
# ports on the mapped ports and the agent's port-channels; "blocked": drop entries in the config's VLANs.
SET_BLOCKS = ("mrouter", "blocked")


def family(line):
    """(key, value, default) for a line in a known family; value None for the bare key (`no description`)."""
    for rx, default in _FAM:
        m = rx.fullmatch(line)
        if m:
            value = m.group("val")
            if value is not None and m.group("key") in VLAN_FAMILIES:
                value = vlan_set(value)
            return m.group("key"), value, default
    return None


def vlan_set(text):
    text = text.strip()
    if text == "all":
        return ALL_VLANS
    if text == "none":
        return frozenset()
    try:
        return frozenset(vlan_ids(text))
    except ValueError:
        return text


def _norm(value, default):
    return DEFAULT if value is None or value == default else value


def _show(value):
    if value is DEFAULT:
        return "the IOS default"
    if isinstance(value, frozenset):
        return ",".join(vlan_ranges(value)) or "none"
    return value


SPAN_RE = re.compile(r"(monitor session \d+ (?:source|destination) interface )(\S+)(?: both)?")
STORM_PCT_RE = re.compile(r"(storm-control \w+ level )(\d+(?:\.\d+)?)")
STORM_PPS_RE = re.compile(r"(storm-control \w+ level pps )(\S+)((?: \S+)?)")


def _pps(text):
    """A pps value as IOS shows it (2k, 1.5k, 1.2m, 1250) as a number of packets per second."""
    m = re.fullmatch(r"(\d+(?:\.\d+)?)([km]?)", text)
    if not m:
        return text
    return str(round(float(m.group(1)) * {"": 1, "k": 1000, "m": 1000000}[m.group(2)]))
SECURE_MAC_RE = re.compile(r"(no )?switchport port-security mac-address ([0-9a-fA-F:.]+)(?: vlan (\d+))?")


def canonical(lines):
    """Lines as IOS shows them where it rewrites what the agent typed (proven on 16.12): a SPAN line with the short
    interface name and without the default `both`; a storm-control percentage with two decimals and a pps rate as
    a plain number (IOS shows 2000 as 2k); a secure MAC in
    dotted form (0200.0000.0007), without `vlan N` for the port's native VLAN; a RADIUS `key` without its type,
    in clear (`key 0 s`, `key s` and `key 7 <s encoded>` are all `key s`)."""
    native = "1"
    for l in lines:
        m = re.fullmatch(r"\s*switchport trunk native vlan (\d+)", l)
        if m:
            native = m.group(1)
    out = []
    for l in lines:
        if l.strip().startswith("key "):
            out.append(dot1x.canonical_key(l.strip()))
            continue
        m = STORM_PPS_RE.fullmatch(l.strip())
        if m:   # IOS shortens round rates: pps 2000 -> pps 2k, 1500 -> 1.5k, 1000000 -> 1m (16.12)
            falling = f" {_pps(m.group(3).strip())}" if m.group(3) else ""
            out.append(f"{m.group(1)}{_pps(m.group(2))}{falling}")
            continue
        m = SPAN_RE.fullmatch(l.strip())
        if m:   # IOS shortens the interface name and leaves out the default direction
            name = re.sub(r"^TenGigabitEthernet", "Te", re.sub(r"^GigabitEthernet", "Gi", m.group(2)))
            out.append(f"{m.group(1)}{name}")
            continue
        m = STORM_PCT_RE.fullmatch(l.strip())
        if m:   # a percentage is shown with two decimals: level 10 -> level 10.00
            out.append(f"{m.group(1)}{float(m.group(2)):.2f}")
            continue
        m = SECURE_MAC_RE.fullmatch(l.strip())
        if m:
            hexd = re.sub(r"[^0-9a-f]", "", m.group(2).lower())
            mac = ".".join(hexd[i:i + 4] for i in range(0, 12, 4)) if len(hexd) == 12 else m.group(2)
            vlan = f" vlan {m.group(3)}" if m.group(3) and m.group(3) != native else ""
            l = f"{m.group(1) or ''}switchport port-security mac-address {mac}{vlan}"
        out.append(l)
    return out


class Diff(str):
    """One difference, as the text that is logged, carrying what it is about: `kind` is "value" (a line family
    with another value: `key`, and `have` / `want` with IOS defaults filled in, VLAN lists as sets), "missing" or
    "unwanted" (`line`), or "block" (the interface is not in the running config)."""

    def __new__(cls, text, kind, key=None, have=None, want=None, line=None):
        d = super().__new__(cls, text)
        d.kind, d.key, d.have, d.want, d.line = kind, key, have, want, line
        return d


def _value(value, default):
    return default if value is DEFAULT else value


def compare(want_lines, have_lines):
    """Differences between the lines the agent would send for a block and the lines the switch shows for it."""
    want_lines, have_lines = canonical(want_lines), canonical(have_lines)
    have = {}
    for l in have_lines:
        m = re.fullmatch(r"switchport trunk allowed vlan add (.+)", l)
        if m:   # IOS's own continuation of a long list
            key = "switchport trunk allowed vlan"
            have[key] = have.get(key, frozenset()) | vlan_set(m.group(1))
            continue
        f = family(l)
        if f and f[1] is not None:
            have[f[0]] = f[1]
    want, verbatim, absent = {}, [], []
    for l in want_lines:
        l = l.strip()
        if l in ("", "exit"):
            continue
        neg = l.startswith("no ")
        body = l[3:] if neg else l
        f = family(body)
        if f:
            want[f[0]] = (None if neg else f[1], f[2])   # later lines win, as IOS applies them in order
        elif neg:
            absent.append(body)
        else:
            verbatim.append(l)
    out = []
    for key, (value, default) in want.items():
        w, h = _norm(value, default), _norm(have.get(key), default)
        if w != h:
            out.append(Diff(f"{key}: switch has {_show(h)}, wanted {_show(w)}", "value", key=key,
                            have=_value(h, default), want=_value(w, default)))
    shown = set(have_lines)
    out += [Diff(f"missing: {l}", "missing", line=l) for l in verbatim
            if l not in shown and not (DEFAULT_ON.fullmatch(l) and f"no {l}" not in shown)]
    for body in absent:
        if DEFAULT_ON.fullmatch(body):   # off is shown as its `no` form; nothing shown means on
            if f"no {body}" not in shown:
                out.append(Diff(f"missing: no {body}", "missing", line=f"no {body}"))
            continue
        if f"no {body}" not in shown and any(h == body or h.startswith(body + " ") for h in have_lines):
            line = next(h for h in have_lines if h == body or h.startswith(body + " "))
            out.append(Diff(f"unwanted: {line}", "unwanted", line=line))
    return out


# Interface lines of the features whose key render() leaves out of the desired config when they are withheld
# (DEVICE_FEATURES_OFF, or routing on a switch managed in band): they stay on the switch as they are.
WITHHELD_LINES = (("acl", re.compile(r"ip access-group UNIFI-ACL in")),
                  ("@egress", re.compile(r"service-policy output unifi-egress-port\d+")),
                  (dot1x.BLOCK, re.compile(r"(authentication|dot1x|mab)\b.*")))


def withheld(desired):
    """A filter for a list of removal commands (`no <line>`): it drops those of a feature `desired` leaves out."""
    rxs = [rx for key, rx in WITHHELD_LINES if key not in desired]
    return lambda cmds: [c for c in cmds if not any(rx.fullmatch(c[3:].strip()) for rx in rxs)]


def leftovers(want_lines, have_lines, desired=None):
    """Port-policy lines the switch has that the agent would not write (storm control, isolation, port security
    left over from an earlier config or typed by hand), 802.1X lines likewise, and the agent's access groups,
    egress policies and relay servers, as the commands that remove them; none of a feature `desired` (the whole
    rendered config) leaves out as withheld. render() writes only the "on" form of these, so compare() alone never
    sees them."""
    have, want = [l.strip() for l in have_lines], [l.strip() for l in want_lines]
    keep = withheld(desired) if desired is not None else (lambda cmds: cmds)
    return keep(policy.undo(have, want, canonical) + dot1x.undo(have, want) + cisco_l3.undo(have_lines, want_lines))


def parse_running(text):
    """`show running-config` -> (top-level lines, {parent line: [child lines]}), children stripped."""
    top, sections, parent = [], {}, None
    for raw in text.splitlines():
        line = raw.rstrip()
        if not line or line.lstrip().startswith("!") or line in ("end", "Building configuration...") \
                or line.startswith("Current configuration"):
            continue
        if line[0] != " ":
            top.append(line)
            parent = line
            sections.setdefault(line, [])
        elif parent:
            sections[parent].append(line.strip())
    return top, sections


def parse_vlans(text):
    """VLAN ids from `show vlan brief` (in VTP server mode, the default, VLANs are not in the running config)."""
    return {int(m.group(1)) for m in re.finditer(r"^(\d+)\s+\S+\s+(?:active|act/|sus)", text, re.M)}


def is_interface(key):
    return bool(re.match(r"[A-Za-z][A-Za-z\-]*\d", key))


def diff(desired, running_text, vlan_text):
    """{block key: [differences]} for every block of the rendered config that the switch does not run."""
    top, sections = parse_running(running_text)
    vlans = parse_vlans(vlan_text)
    out = {}
    for key, lines in desired.items():
        if is_interface(key):
            have = sections.get(f"interface {key}", [])
            d = compare(lines, have) + [Diff(f"unwanted: {c[3:]}", "unwanted", line=c[3:])
                                        for c in leftovers(lines, have, desired)]
            if not any(l.startswith("channel-group ") for l in lines):
                # A port the controller does not aggregate: the block goes again, led by `no channel-group`
                # (lagmirror.leaving_lines), before a channel that goes is removed. Removing the channel first
                # makes IOS shut its members (seen on the 12XS).
                d += [Diff(f"unwanted: {h}", "unwanted", line=h) for h in have if h.startswith("channel-group ")]
            if f"interface {key}" not in sections:
                d = [Diff(f"interface {key} is not in the running config", "block")]
        elif key in SET_BLOCKS:
            have = set_lines(key, desired, top)
            d = [Diff(f"missing: {l}", "missing", line=l) for l in lines if l not in have]
            d += [Diff(f"unwanted: {l}", "unwanted", line=l) for l in have if l not in lines]
        elif key in cisco_objects.KEYS:
            d = cisco_objects.diff(lines, sections)
        else:
            d = _diff_top(lines, top, sections, vlans)
            if key == dot1x.BLOCK:   # the agent's own servers and group that the controller no longer names
                d += [Diff(f"unwanted: {l}", "unwanted", line=l) for l in dot1x.stale(lines, sections)]
        if d:
            out[key] = d
    return out


def set_lines(key, desired, top, record=None):
    """The switch's lines (`top`: the running config's top-level lines) in a set block's scope. The scope comes
    from `desired`, and from `record` (the last push) when given: their interface blocks (mapped ports and the
    agent's port-channels) for "mrouter", their VLANs (VLAN 1 and every `vlan N`) for "blocked". The record adds a
    port-channel or VLAN the agent made and the controller dropped: IOS keeps an mrouter line after `no interface
    Port-channelN` (16.12). Hand-made lines outside the scope are not the agent's to touch."""
    blocks = [desired] + ([record] if record else [])
    if key == "mrouter":
        names = {multicast.short_name(b) for d in blocks for b in d if is_interface(b)}
        return [l for l in top if (m := multicast.MROUTER_RE.fullmatch(l)) and m.group(2) in names]
    vids = {1} | {int(l.split()[1]) for d in blocks for l in d.get("global", []) if re.fullmatch(r"vlan \d+", l)}
    return [l for l in top if (m := multicast.DROP_RE.fullmatch(l)) and int(m.group(2)) in vids]


def set_changes(desired, applied):
    """(removals, additions) for the set blocks: `no <line>` for each line `applied` has and `desired` does not,
    each new line as it is. A block missing from `desired` (blocked clients not known yet) is left alone."""
    off, on = [], []
    for key in SET_BLOCKS:
        if key not in desired:
            continue
        want, have = desired[key], applied.get(key, [])
        off += [f"no {l}" for l in have if l not in want]
        on += [l for l in want if l not in have]
    return off, on


def _diff_top(lines, top, sections, vlans):
    """A block of global lines; indented lines belong to the sub-mode opened by the line before them."""
    out, plain, i = [], [], 0
    while i < len(lines):
        l = lines[i]
        kids = []
        while i + 1 < len(lines) and lines[i + 1][:1] == " ":
            kids.append(lines[i + 1])
            i += 1
        i += 1
        m = re.fullmatch(r"vlan (\d+)", l)
        if m:
            if int(m.group(1)) not in vlans:
                out.append(Diff(f"missing: {l}", "missing", line=l))
        elif re.fullmatch(r"no vlan \d+", l):
            if int(l.split()[2]) in vlans:
                out.append(Diff(f"unwanted: {l[3:]}", "unwanted", line=l[3:]))
        elif kids:
            if l not in sections:
                out.append(Diff(f"missing: {l}", "missing", line=l))
            else:
                out += [Diff(f"{l}: {d}", d.kind, key=d.key, have=d.have, want=d.want, line=d.line)
                        for d in compare(kids, sections[l])]
        else:
            plain.append(l)
    return compare(plain, top) + out


def repair_base(desired, drift, sections=None):
    """An applied record that makes commands() send exactly the drifted blocks. A drifted interface block gets the
    lines the switch shows for it (`sections`, from parse_running), so commands() removes policy lines the switch
    still has, and a failed repair keeps that record, so the next push removes them too. Other drifted blocks are
    left out; of the incremental "global" block only its drifted lines are left out."""
    base = {k: v for k, v in desired.items() if k not in drift}
    for k in drift:
        if is_interface(k) and sections is not None:
            base[k] = list(sections.get(f"interface {k}", []))
        elif k in SET_BLOCKS and sections is not None:
            base[k] = set_lines(k, desired, list(sections))   # top-level lines are the sections' keys
        elif k == dot1x.BLOCK and sections is not None:
            base[k] = dot1x.live_lines(sections)   # so block_commands() removes what is no longer wanted
        elif k in cisco_objects.KEYS and sections is not None:
            base[k] = cisco_objects.live(desired[k], [], sections)   # what the switch runs of it, made right
    if "global" in drift:
        gone = {d.split(": ", 1)[1] for d in drift["global"] if d.startswith("missing: ")}
        if gone and len(gone) == len(drift["global"]):
            base["global"] = [l for l in desired["global"] if l not in gone]
    return base


def live_base(desired, running_text, vlan_text, record, found=None):
    """An applied record that makes commands() turn the running config into `desired`: a block the switch already
    runs is recorded as desired (nothing is sent for it), a drifted one as repair_base() makes it. `found` is
    diff() of the same inputs, when the caller has it (or the part of it worth repairing). The live config cannot
    say who made what, so the record of the last push adds what only the agent may remove: VLANs, port-channels
    and SPAN sessions it created that `desired` no longer has and the switch still shows. Hand-made ones stay."""
    top, sections = parse_running(running_text)
    if found is None:
        found = diff(desired, running_text, vlan_text)
    base = repair_base(desired, found, sections)
    record = record or {}
    vlans = parse_vlans(vlan_text)
    # A VLAN under an SVI that stays is not removed: an SVI made by hand, or the agent's own while routing is
    # withheld (removed_svis() takes the agent's SVIs away only while it translates routing).
    svis = {int(k[len("interface Vlan"):]) for k in sections if re.fullmatch(r"interface Vlan\d+", k)}
    going = {int(k[4:]) for k in record if re.fullmatch(r"Vlan\d+", k) and k not in desired} \
        if "routing" in desired else set()
    ours = [l for l in record.get("global", []) if re.fullmatch(r"vlan \d+", l)
            and int(l.split()[1]) in vlans and l not in desired.get("global", [])
            and (int(l.split()[1]) not in svis or int(l.split()[1]) in going)]
    # IOS keeps a VLAN's IGMP lines after `no vlan N`: those of a VLAN the agent set and the controller dropped are
    # recorded as present, so cisco_multicast.igmp_undo() puts them back to the defaults.
    igmp = multicast.IGMP_RE.fullmatch
    keep = {m.group(2) for m in map(igmp, desired.get("global", [])) if m}
    # (Only while IGMP snooping is translated: withheld, render() leaves out "mrouter" and the switch's lines stay.)
    mine = {m.group(2) for m in map(igmp, record.get("global", [])) if m} - keep if "mrouter" in desired else set()
    ours += [l for l in top if (m := igmp(l)) and m.group(2) in mine]
    if ours:
        base["global"] = list(base.get("global", [])) + ours
    for block in record:
        if is_interface(block) and block not in desired and f"interface {block}" in sections:
            base[block] = list(sections[f"interface {block}"])   # a port-channel or SVI the agent made: removed
    for key in cisco_objects.KEYS:   # the objects of these keys that the agent made are removed when unwanted
        if key in desired:            # (a key render() left out is a withheld feature: left alone)
            base[key] = cisco_objects.live(desired[key], record.get(key, []), sections)
    base["monitor"] = _live_sessions(desired.get("monitor", []), record.get("monitor", []), top)
    for key in SET_BLOCKS:
        if key in desired:
            base[key] = set_lines(key, desired, top, record)
    return base


def _sessions(lines):
    out = {}
    for l in lines:
        m = re.match(r"monitor session (\d+) ", l)
        if m:
            out.setdefault(int(m.group(1)), []).append(l)
    return out


def _live_sessions(want_lines, record_lines, top):
    """The SPAN lines to record as present: a wanted session the switch runs as wanted is recorded as wanted;
    one it runs otherwise, or one the agent made that is no longer wanted, with the switch's lines, so
    span_changes() removes it (and rebuilds it if wanted). Sessions made by hand are left out: not touched."""
    want, ours, live = _sessions(want_lines), _sessions(record_lines), _sessions(top)
    out = []
    for n, lines in sorted(live.items()):
        if n in want and sorted(canonical(want[n])) == sorted(canonical(lines)):
            out += want[n]
        elif n in want or n in ours:
            out += lines
    return out


def merge_record(desired, base, failed):
    """The record after a push: `desired` for every block that went through, `base` (what was recorded before
    the push) for blocks with an error, so they are sent again next time. "top" covers every global block."""
    rec = dict(desired)
    keys = {k for k in failed if k != "top"}
    if "top" in failed:
        keys |= {k for k in set(desired) | set(base) if not is_interface(k)}
    for k in keys:
        if k in base:
            rec[k] = base[k]
        else:
            rec.pop(k, None)
    return rec


class BootWatch:
    """Remembers the switch's boot moment (on the agent's clock) across agent restarts, in cisco-boot.json."""

    def __init__(self, state_dir):
        self.path = os.path.join(state_dir, "cisco-boot.json")
        try:
            with open(self.path) as fh:
                self.boot = float(json.load(fh)["boot"])
        except (OSError, ValueError, KeyError, TypeError):
            self.boot = None

    def observe(self, uptime, now=None):
        """True when the switch has booted since the last observation."""
        boot = (now or time.time()) - uptime
        rebooted = self.boot is not None and boot > self.boot + BOOT_TOLERANCE
        if self.boot is None or abs(boot - self.boot) > BOOT_TOLERANCE:
            self.boot = boot
            tmp = self.path + ".tmp"   # a stop mid-write keeps the previous boot time
            with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as fh:
                json.dump({"boot": int(boot)}, fh)
            os.replace(tmp, self.path)
        return rebooted


def uptime(system_data):
    """Seconds since boot from device-system-data: current-time minus boot-time, both from the switch's clock."""
    def epoch(s):
        return datetime.datetime.fromisoformat(s).timestamp()
    return max(0, int(epoch(system_data["current-time"]) - epoch(system_data["boot-time"])))


class Repairs:
    """Remembers what each block's drift looked like when it was last pushed again. The same drift right after a
    clean re-push means IOS shows the line differently from how the agent writes it (or keeps refusing it), so
    pushing again would only repeat; the block is logged once and left until its desired lines change."""

    def __init__(self):
        self.last = {}    # block key -> (desired lines, drift) at the last re-push
        self.stuck = set()

    def filter(self, desired, drift):
        fresh, stuck = {}, {}
        for key, d in drift.items():
            mark = (tuple(desired.get(key, [])), tuple(d))
            if self.last.get(key) == mark:
                stuck[key] = d
            else:
                fresh[key] = d
        new_stuck = {k: d for k, d in stuck.items() if k not in self.stuck}
        self.stuck = set(stuck)
        self.last = {k: v for k, v in self.last.items() if k in drift}
        return fresh, new_stuck

    def known(self, desired, drift):
        """`drift` without the blocks that showed this same drift right after their last re-push (left alone)."""
        return {k: d for k, d in drift.items() if self.last.get(k) != (tuple(desired.get(k, [])), tuple(d))}

    def pushed(self, desired, drift):
        for key, d in drift.items():
            self.last[key] = (tuple(desired.get(key, [])), tuple(d))
