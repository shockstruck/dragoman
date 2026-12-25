"""Backend for a Ubiquiti EdgeSwitch over its SSH command line (docs/edgeswitch.md).

  read    ports, traffic, clients, spanning tree, LLDP neighbours, with nothing but `show` commands (Cli)
  write   only with EDGESWITCH_APPLY=1: VLANs, names, ports on or off, spanning tree, aggregations, and PoE with EDGESWITCH_POE
          (Writer; edgeswitch_plan.py makes the commands).
          A change is read back over a new login, and saved only when it is right; otherwise it is taken back

The parsers are pure functions of the command output, written from recorded output of firmware 1.7, 1.8 and 1.12
and from Ubiquiti's command reference.
"""

import logging
import os
import re
import time

import backend
import clishell
import edgeswitch_plan as plan
import polled
import portcfg
from cisco_lagmirror import annotate
from cisco_num import ascii_int
from clishell import CliError
from cliwrite import CliWriteBackend

log = logging.getLogger("dragoman.edgeswitch")

PORT = r"0/\d+"                     # slot 0 has the ports; 3/N are aggregations, 4/N and 5/N the switch itself
LAG = r"3/\d+"
COPPER_10G = {"media": "10GE", "speed_caps": 1049071}
ROLES = {"root": "root", "master": "root", "designated": "designated", "alternate": "alternate", "backup": "backup"}
STATES = {"forwarding": "forwarding", "learning": "learning", "discarding": "discarding"}
PORTS, DESCRIPTIONS, STATUS, LAGS, SWITCHPORT = ("show port all", "show interfaces description", "show interfaces status all",
                                                 "show port-channel all", "show interfaces switchport")
COUNTERS, MACS, STP, LLDP = ("show interface counters", "show mac-addr-table", "show spanning-tree mst port summary 0 all",
                             "show lldp remote-device all")
STP_ACTIVE, ENVIRONMENT = "show spanning-tree", "show environment"     # 1.12.2 refuses STP, but answers STP_ACTIVE
STATE = (PORTS, DESCRIPTIONS, STATUS, LAGS, COUNTERS, MACS, STP, STP_ACTIVE, LLDP, ENVIRONMENT, "show sysinfo", "show version")
VLANS, NETWORK = "show vlan brief", "show network"
CONFIG = (PORTS, SWITCHPORT, DESCRIPTIONS, STATUS, LAGS, STP, STP_ACTIVE, VLANS)
STP_SUMMARY, STP_PORT = "show spanning-tree summary", "show spanning-tree interface detailed"
POE_PORTS, POE_STATUS = "show poe port all", "show poe status all"
OPTICS_INFO, OPTICS = "show fiber-ports optics-info all", "show fiber-ports optics all"
STORM, CPU = "show storm-control all", "show process cpu"
SNOOP, SNOOP_VLAN = "show igmpsnooping", "show igmpsnooping {}"
SNOOP_MAX = 64                       # VLANs: each is asked for on its own, every minute
KINDS = {"bcast": "broadcast", "mcast": "multicast", "ucast": "unicast"}
KEY_WAIT = 3                         # seconds to see whether an answer of one key was enough
SHAPE = "show interfaces cos-queue"   # of one port
POE_OFF = 5                          # seconds without power in a power cycle
NAME_MAX = 64
NO_CHANNEL = 1000                    # added to UniFi's number of an aggregation the switch has no port-channel for


class Cli(clishell.Cli):
    allowed = re.compile(r"show [a-z0-9\-/ ]+|enable|terminal length 0")
    prompt = re.compile(r"(?:^|\n)\*?(\([^\n]{1,120}?\)) ?([>#])[ \t]*$")
    pager = re.compile(r"--More-- or \(q\)uit[^\n\r]*")
    refused = re.compile(r"^\s*(% ?\w|Command not found|Incomplete command|Ambiguous command|An invalid|Error\b)", re.I | re.M)
    no_pager, enable_setting, docs = "terminal length 0", "EDGESWITCH_ENABLE_PW", "docs/edgeswitch.md"


class Writer(Cli):
    """The session that changes the switch. Its prompt also names the mode: "(host) (Interface 0/3)#"."""
    allowed = re.compile(r"terminal length 0|enable|configure|vlan database|exit|interface (?:0/|lag )\d+|(?:no )?vlan \d+|(?:no )?shutdown"
                         r"|switchport mode (?:general|access|trunk)|switchport (?:access|trunk native) vlan \d+"
                         r"|switchport trunk allowed vlan (?:all|\d+(?:,\d+)*)|(?:addport|deleteport) 3/\d+|(?:no )?port lacpmode"
                         r"|(?:no )?port-channel static|(?:no )?spanning-tree(?: port mode| edgeport| auto-edge)?"
                         r"|spanning-tree mst priority 0 \d+|poe opmode (?:auto|shutdown)"
                         r"|speed (?:10|100|1000|10G|40G) (?:full|half)-duplex|auto-negotiate|traffic-shape \d+|no traffic-shape"
                         r"|(?:no )?switchport protected 0|(?:no )?set igmp(?: \d+)?|clear counters(?: 0/\d+)?|reload"
                         r"|storm-control (?:broad|multi|uni)cast (?:level|rate) \d+|no storm-control (?:broad|multi|uni)cast (?:level|rate)"
                         r"|(?:no )?vlan tagging \d+|vlan pvid \d+|vlan participation (?:include|exclude|auto) \d+"
                         r"|vlan acceptframe (?:all|vlanonly|admituntaggedonly)"
                         r"|description '[^\x00-\x1f'\"\\?!|]{1,%d}'|write memory confirm" % NAME_MAX)

    def _prompt(self, text):
        m = self.prompt.search(text)
        return m if m and (self.host is None or m[1].strip() == self.host or m[1].startswith(self.host + " (")) else None

    async def run(self, command):
        """As usual, but `reload` and `clear counters` may ask first. Yes to that, and no to saving, which is a setting of the agent."""
        if command != "reload" and not command.startswith("clear counters"):
            return await super().run(command)
        self._send(command)
        sure, echo, patience, waits = False, command, self.timeout, False
        while True:
            def answer(text):
                rest = text[text.find(echo) + len(echo):] if echo in text else ""
                return re.search(r"([^\n]*)\((?:y/n|yes/no)\)[ ?:]*$", rest, re.I) or self._prompt(rest)
            self.timeout = KEY_WAIT if waits else patience
            try:
                hit, text = await self._until(answer)
            except ConnectionError as exc:
                if waits and not self.proc.stdout.at_eof():      # one key was not enough: it wants Enter too
                    waits = False
                    self.proc.stdin.write("\n")
                    continue
                if sure and command == "reload":
                    return ""
                raise exc
            finally:
                self.timeout = patience
            if hit.re is self.prompt:
                out = text[text.find(echo) + len(echo):]
                if (no := self.refused.search(out[:400])):
                    raise CliError(f"{command}: {out[no.start():].strip().splitlines()[0][:100]}")
                return out[:self.prompt.search(out).start()].strip("\n")
            saving = re.search(r"\bsave", hit[1], re.I)
            sure, echo = sure or not saving, ""
            self.proc.stdin.write("n" if saving else "y")
            waits = True     # an Enter it did not want would answer the next question


def clean(text):
    return clishell.clean(text, Cli.pager)


def expand(spec):
    """Ports of a list like "0/1-16", UniFi port 1 first. Raises ValueError."""
    out = clishell.expand(spec)
    if wrong := [p for p in out if not re.fullmatch(PORT, p)]:
        raise ValueError(f"{wrong[0]!r} is not a port such as 0/1")
    return out


# --- reading the output ---------------------------------------------------------------------------------------------

def table(text):
    """The rows of a table as {heading: cell}, the heading in lower case. The line of dashes under the headings says where
    each column starts; headings of two lines are joined ("physical status"). A heading may be wider than its dashes, so a
    word belongs to the column it starts in. A "Name..... value" line above the headings is not one of them."""
    out, spans, heads, above = [], [], [], []
    for line in text.splitlines():
        if re.fullmatch(r"-{3,}(?: +-{3,})+ *", line):
            starts = [m.start() for m in re.finditer(r"-+", line)]
            spans = list(zip(starts, starts[1:] + [None]))
            words = [(m.start(), m[0].lower()) for h in above for m in re.finditer(r"\S+", h)]
            heads = [" ".join(w for at, w in words if a <= at and (b is None or at < b)) for a, b in spans]
        elif not line.strip():
            spans, above = [], []
        elif not spans and re.search(r"\.{4,} ", line):
            above = []
        elif spans:
            out.append(dict(zip(heads, (line[a:b].strip() for a, b in spans))))
        else:
            above.append(line)
    return out


def ports(text):
    """{port: state} from `show port all`, in the switch's order."""
    out = {}
    for r in table(text):
        if not re.fullmatch(PORT, r.get("intf", "")):
            continue
        if not {"admin mode", "physical status", "link status"} <= set(r):
            raise CliError("show port all: not the columns this backend knows")
        speed = re.match(r"(\d+(?:\.\d+)?)(G?) (Full|Half)", r["physical status"], re.I)
        out[r["intf"]] = {"enabled": r["admin mode"].lower().startswith("enable"), "up": r["link status"].lower() == "up",
                          "speed": int(float(speed[1]) * (1000 if speed[2] else 1)) if speed else 0,
                          "full": not speed or speed[3].lower() == "full", "type": r.get("type", "")}
    if not out:
        raise CliError("show port all: no ports in the answer")
    return out


def names(descriptions, status):
    """{port: name}. `show interfaces status` cuts a name at 28 characters, so it only fills in for the other."""
    out = {r["port"]: r.get("name", "") for r in table(status) if "port" in r}
    return {**out, **{r["interface"]: r["description"] for r in table(descriptions) if {"interface", "description"} <= set(r)}}


def cages(found, version, status):
    """The ports that are SFP or SFP+ cages. The switch does not say so, but its model does; for a model not known here,
    the kind of module in the port."""
    m = re.search(r"^Machine Model\.+ *(\S+)", version, re.M)
    model = m[1].upper() if m else ""
    if model in ("ES-16-XG", "ES-12F"):
        return {p for p in found if int(p[2:]) <= 12}
    if m := re.match(r"E[SP]-S?(8|16|24|48)\b", model):    # ES-24-250W: 24 copper ports, then the cages
        return {p for p in found if int(p[2:]) > int(m[1])}
    media = {r["port"]: r.get("media type", "") for r in table(status) if "port" in r}
    return {p for p in found if re.search(r"SFP|FX|SX|LX|SR|LR|DAC", media.get(p, ""))}


def lags(text):
    """{aggregation: member ports} from `show port-channel all`. A member after the first has a line of its own."""
    out, lag = {}, None
    for r in table(text):
        first = r.get("log. intf", "")
        lag = first if re.fullmatch(LAG, first) else lag
        if lag and re.fullmatch(PORT, r.get("mbr ports", "")):
            out.setdefault(lag, []).append(r["mbr ports"])
    return out


def counters(text):
    """{port: counters}. Two tables, received and sent; it has no errors or drops."""
    out, heads = {}, []
    for line in text.splitlines():
        f = line.split()
        if f[:1] == ["Port"]:
            heads = [h.lower() for h in f]
        elif heads and f and re.fullmatch(PORT, f[0]):
            row = {h: int(v) for h, v in zip(heads[1:], f[1:]) if v.isdigit()}
            for way, ours in (("in", "rx"), ("out", "tx")):
                if f"{way}octets" not in row:
                    continue
                kinds = {k: row[f"{way}{k}pkts"] for k in ("ucast", "mcast", "bcast") if f"{way}{k}pkts" in row}
                got = {f"{ours}_bytes": row[f"{way}octets"], f"{ours}_multicast": kinds.get("mcast"),
                       f"{ours}_broadcast": kinds.get("bcast"),
                       f"{ours}_packets": sum(kinds.values()) if len(kinds) == 3 else None}
                out.setdefault(f[0], {}).update({k: v for k, v in got.items() if v is not None})
    return out


def macs(text, shown):
    """{port: MAC table entries}, without the switch's own addresses. `shown` is {aggregation: the port to show it on}."""
    out = {}
    for r in table(text):
        address, where, vid = r.get("mac address", ""), r.get("interface", ""), r.get("vlan id", "")
        kind, port = r.get("status", "").lower(), shown.get(where, where)
        if re.fullmatch(r"(?:[0-9A-F]{2}:){5}[0-9A-F]{2}", address, re.I) and re.fullmatch(PORT, port) and vid.isdigit() \
                and kind not in ("management", "self"):
            out.setdefault(port, []).append({"mac": address.lower(), "vlan": int(vid), "age": 0, "static": kind == "static"})
    return out


def spanning(summary, active):
    """{port: (takes part, role or None, state or None)} from `show spanning-tree mst port summary 0 all`, and for the ports
    it does not have from `show spanning-tree`, which lists only the active ones, instance 0 first."""
    out = {}
    for r in table(summary) + table(active):
        if "interface" in r:
            role, state = r.get("port role", r.get("role", "")), r.get("stp state", r.get("state", ""))
            out.setdefault(r["interface"], (r.get("stp mode", "").lower() != "disabled", ROLES.get(role.lower()),
                                            STATES.get(state.lower())))
    return out


def environment(text):
    """The inform's temperature (the hottest sensor's) and fan fields from `show environment`; only what it has."""
    out, temps = {}, [int(r["temp (c)"]) for r in table(text) if r.get("temp (c)", "").isdigit()]
    if temps:
        out.update(has_temperature=True, general_temperature=max(temps))
    if any("duty level" in r for r in table(text)):
        out["has_fan"] = True
        if m := re.search(r"^Fan Duty Level: *(\d+)%", text, re.M):
            out["fan_level"] = int(m[1])
    return out


def neighbours(text, mapped):
    """The inform's lldp_table: the neighbours that name themselves by a MAC."""
    out = []
    for r in table(text):
        port, chassis = r.get("local interface", ""), r.get("chassis id", "")
        if port in mapped and re.fullmatch(r"(?:[0-9A-F]{2}:){5}[0-9A-F]{2}", chassis, re.I):
            idx = mapped.index(port) + 1
            out.append({"chassis_id": chassis.upper(), "is_wired": True, "local_port_idx": idx,
                        "local_port_name": f"Port {idx}", "port_descr": "", "port_id": r.get("port id", "")})
    return out


def uptime(text):
    m = re.search(r"^System Up Time\.+ *(.*)", text, re.M)
    size = {"day": 86400, "hr": 3600, "min": 60, "sec": 1}
    return m and sum(int(n) * size[u] for n, u in re.findall(r"(\d+) (day|hr|min|sec)", m[1])) or None


def _ids(spec):
    """VLAN ids of "1,10,50-51", or portcfg.ALL."""
    if spec.strip().lower() == "all":
        return portcfg.ALL
    out = set()
    for a, b in re.findall(r"(\d+)(?:-(\d+))?", spec):
        out |= set(range(int(a), int(b or a) + 1))
    return portcfg.ALL if len(out) >= 4092 else out


def _switchport(text):
    """[(port, {heading: value})] of `show interfaces switchport`, the headings in lower case."""
    out = []
    for block in re.split(r"^Port: *", text, flags=re.M)[1:]:
        port, _, body = block.partition("\n")
        said, key = {}, None
        for line in body.splitlines():
            head, colon, value = line.partition(":")
            if colon:
                key = head.strip().lower()
                said[key] = value.strip()
            elif key and line.strip():       # a long list goes on on the next line
                said[key] += line.strip()
        out.append((port.strip(), said))
    return out


ONLY_TAGGED = re.compile(r"vlan only|only tagged|^tagged", re.I)


def _yes(text):
    return text.strip().lower() in ("true", "enable", "enabled")


def facts(text):
    """{heading: value} of "Heading...... value" lines, the first of each, headings in lower case."""
    out = {}
    for m in re.finditer(r"^([^\n.]+?)\.{2,} *(.*)$", text, re.M):
        out.setdefault(m[1].strip().lower(), m[2].strip())
    return out


def tree(text):
    """(takes part, edge) of a port from `show spanning-tree interface detailed`, None when it does not say."""
    said = facts(text)
    if not {"port mode", "edge port", "auto edge"} <= set(said):
        return None
    return _yes(said["port mode"]), "enabled" if _yes(said["edge port"]) else "auto" if _yes(said["auto edge"]) else "disabled"


def bridge(summary, active):
    """The spanning tree of the switch as a plan.State, None when it is not known. Without the summary, `show spanning-tree` says it."""
    said = facts(summary).get("spanning tree adminmode")
    if said is None and re.match(r"(r|m)?stp$", facts(active).get("spanning tree protocol", ""), re.I):
        said = "enabled"
    prio = re.search(r"^Bridge Priority\.+ *(\d+)", active, re.M)
    return plan.State(plan.BRIDGE, enabled=_yes(said), priority=int(prio[1]) if prio else None) if said else None


def storms(text):
    """{port: storm control as portcfg.Port has it} from `show storm-control all`: a level in percent, or packets per second."""
    out = {}
    for r in table(text):
        if not re.fullmatch(PORT, r.get("intf", "")) or not {"bcast mode", "bcast level"} <= set(r):
            continue
        on = set()
        for ours, name in KINDS.items():
            m = re.match(r"(\d+)(?:\.\d+)? *(%|percent)?", r.get(f"{ours} level", ""))
            if m and r.get(f"{ours} mode", "").lower().startswith("enable"):
                on.add(f"{name} {'level' if m[2] else 'rate'} {m[1]}")
        out[r["intf"]] = frozenset(on)
    return out


def held(mode):
    """The speed a port is held to, as plan.State has it, from the Physical Mode of `show port all`: "Auto", "Auto D", "10G Full"."""
    m = re.match(r"(\d+)(G?) (Full|Half)", mode, re.I)
    return f"{int(m[1]) * (1000 if m[2] else 1)} {m[3].lower()}" if m else ""


def shaping(text):
    """The egress limit in percent from `show interfaces cos-queue` of a port; None when it does not say, or in another unit."""
    m = re.fullmatch(r"(\d{1,3}) *(%|percent)?", facts(text).get("interface shaping rate", ""), re.I)
    return int(m[1]) if m and int(m[1]) <= 100 else None


def load(text):
    """The inform's CPU and memory from `show process cpu`: the last five seconds, and bytes."""
    out = {}
    if m := re.search(r"^ *Total CPU Utilization +([\d.]+)%", text, re.M | re.I):
        out["cpu"] = m[1]
    free, used = (re.search(rf"^ *{word} +(\d+) *$", text, re.M | re.I) for word in ("free", "alloc"))
    if free and used:
        out.update(mem_total=int(free[1]) + int(used[1]), mem_used=int(used[1]))
    return out


def poe_modes(text):
    """{port: "auto", "shutdown" or "passive24v"} from `show poe port all`."""
    out = {}
    for r in table(text):
        mode = re.sub(r"[^a-z0-9]", "", r.get("op mode", "").lower())
        if re.fullmatch(PORT, r.get("intf", "")) and mode:
            out[r["intf"]] = "shutdown" if mode in ("shutdown", "off", "disable", "disabled") else "auto" if mode == "auto" else "passive24v"
    return out


def poe_readings(text):
    """{port: the inform's PoE readings} from `show poe status all`."""
    out = {}
    for r in table(text):
        if not re.fullmatch(PORT, r.get("intf", "")):
            continue
        watts, volts, amps = (r.get(k, "") if re.fullmatch(r"[\d.]+", r.get(k, "")) else "0.00"
                              for k in ("consumed(w)", "voltage(v)", "current(ma)"))
        on, kind = float(watts) > 0, re.search(r"\d", r.get("class", ""))
        out[r["intf"]] = {"poe_enable": on, "poe_good": on, "poe_class": f"Class {kind[0]}" if kind else "Unknown", "poe_power": watts,
                          "poe_voltage": volts, "poe_current": amps}
    return out


def optics(info, readings):
    """{port: the inform's sfp_* fields} of the modules in the cages, from `show fiber-ports optics-info all` and `show fiber-ports
    optics all`. A module without diagnostics (a DAC cable) reads N/A."""
    out = {}
    # Of the four lines of headings only the last is needed, and the words of the others are not above their columns.
    for r in table(re.sub(r"\A.*?^(?=Port )", "", info, flags=re.S | re.M)):
        if re.fullmatch(PORT, r.get("port", "")):
            out[r["port"]] = {"sfp_found": True, "sfp_vendor": r.get("vendor name", ""), "sfp_part": r.get("part number", r.get("part number [mbps]", "")),
                              "sfp_serial": r.get("serial number", ""), "sfp_rev": r.get("rev", ""),
                              "sfp_compliance": r.get("compliance", "").replace("Base", "BASE")}
    for r in table(readings):
        if r.get("port") in out:
            for ours, theirs in (("temperature", "temp [c]"), ("voltage", "voltage [volt]"), ("current", "current [ma]"),
                                 ("txpower", "output power [dbm]"), ("rxpower", "input power [dbm]")):
                if re.fullmatch(r"-?\d+(\.\d+)?", r.get(theirs, "")):
                    out[r["port"]][f"sfp_{ours}"] = float(r[theirs])
    return out


def channels(text):
    """{port-channel: static} from `show port-channel all`, the empty ones too."""
    return {r["log. intf"]: r.get("type", "").lower().startswith("sta") for r in table(text) if re.fullmatch(LAG, r.get("log. intf", ""))}


def states(text, found, named, lag_text="", port_text="", trees=None, poe=None, storm=None, shape=None):
    """{port or port-channel: plan.State}, for the outputs of `show interfaces switchport`, ports(), names(), `show port-channel
    all`, `show port all`, {port: tree()}, poe_modes(), storms() and {port:
    shaping()}."""
    static, lag_of = channels(lag_text), {p: lag for lag, ps in lags(lag_text).items() for p in ps}
    raw = {r["intf"]: r for r in table(port_text) if "intf" in r}
    def ids(said, name):
        return frozenset() if (got := _ids(said.get(f"general mode {name} vlans", ""))) == portcfg.ALL else frozenset(got)
    out = {}
    for port, said in _switchport(text):
        if port not in found and port not in static:
            continue
        frames = said.get("general mode acceptable frame type", "")
        accept = "tagged" if ONLY_TAGGED.search(frames) else "untagged" if re.search("untagged", frames, re.I) else \
            "all" if re.match("admit all", frames, re.I) else frames

        def vid(name):
            m = re.match(r"\d+", said.get(name, ""))
            return int(m[0]) if m else 1
        allowed = _ids(said.get("trunking mode vlans enabled", "all"))
        stp, edge = (trees or {}).get(port) or (True, "auto")
        out[port] = plan.State(
            said.get("vlan membership mode", "").split(" ")[0].lower().replace("trunking", "trunk"),
            vid("general mode pvid"), ids(said, "untagged"), ids(said, "tagged"), ids(said, "forbidden"), accept,
            found[port]["enabled"] if port in found else _yes(raw.get(port, {}).get("admin mode", "enable")),
            named.get(port, "") if port in found else "", vid("access mode vlan"), vid("trunking mode native vlan"),
            allowed if allowed == portcfg.ALL else frozenset(allowed), _yes(said.get("trunking mode native vlan tagging", "")), stp, edge,
            lag_of.get(port, ""), port not in found or _yes(raw.get(port, {}).get("lacp mode", "enable")), static.get(port, False),
            (poe or {}).get(port, ""), None, _yes(said.get("protected port", "")), (storm or {}).get(port, frozenset()),
            held(raw.get(port, {}).get("physical mode", "")), (shape or {}).get(port) or 0, _line(found.get(port)))
    return out


def _line(port):
    """The rate in Mbit/s an egress limit is a share of: the link's. Without one it is taken for a gigabit: worked out for more, the
    limit would be far too low on a slower link until it is compared again."""
    return 0 if port is None else port["speed"] if port["up"] and port["speed"] else 1000


def switchport(text):
    """{port: (native VLAN or None, tagged VLANs or ALL, what UniFi cannot express)} from `show interfaces switchport`."""
    out = {}
    for port, said in _switchport(text):
        def vid(name):
            m = re.match(r"\d+", said.get(name, ""))
            if not m:
                raise CliError(f"show interfaces switchport: port {port} has no {name!r}")
            return int(m[0])
        mode, odd = said.get("vlan membership mode", "").lower(), ""
        if mode.startswith("access"):
            native, tagged = vid("access mode vlan"), set()
        elif mode.startswith("trunk"):
            native, tagged = vid("trunking mode native vlan"), _ids(said.get("trunking mode vlans enabled", ""))
            if said.get("trunking mode native vlan tagging", "").lower().startswith("enable"):
                odd = f"the native VLAN {native} is sent tagged"
        elif mode.startswith("general"):
            pvid, plain = vid("general mode pvid"), _ids(said.get("general mode untagged vlans", ""))
            tagged = _ids(said.get("general mode tagged vlans", ""))
            only_tagged = ONLY_TAGGED.search(said.get("general mode acceptable frame type", ""))
            native = pvid if not only_tagged and pvid in plain else None
            if more := plain - {native}:
                odd = f"sends VLANs {','.join(map(str, sorted(more)))} untagged" + \
                    (" besides its native one" if native else ", but takes no untagged frames")
        else:
            raise CliError(f"show interfaces switchport: port {port} is in the unknown mode {mode!r}")
        out[port] = (native, tagged if tagged == portcfg.ALL else frozenset(tagged - {native}), odd)
    if not out:
        raise CliError("show interfaces switchport: no ports in the answer")
    return out


def vlans(text):
    """The VLAN ids of `show vlan brief`; None when it was refused."""
    return frozenset(int(r["vlan id"]) for r in table(text) if r.get("vlan id", "").isdigit()) or None


# --- meaning --------------------------------------------------------------------------------------------------------

def running(mapped, found, now, switched, ids, storm):
    """The switch's settings as a portcfg.Config for writing, from states() and switchport(): a port in an aggregation has the
    VLANs and the spanning tree of its port-channel, and a trunk that carries every VLAN carries those that exist. `storm`: whether storm control is known."""
    out = {}
    for idx, name in enumerate(mapped, start=1):
        if name not in found or name not in now:
            out[idx] = portcfg.Port(odd="not found on the switch")
            continue
        s, kind = now[name], found[name]["type"]
        carrier = s.lag if s.lag in switched else name
        native, tagged, odd = switched[carrier]
        if tagged == portcfg.ALL and ids is not None:
            tagged = frozenset(ids - {native})
        if kind and "mbr" not in kind.lower():
            odd = f"a special port ({kind})"
        out[idx] = portcfg.Port(enabled=s.enabled, name=portcfg.clean_name(s.name), native=native, tagged=tagged, edge=now[carrier].edge,
                                stp=now[carrier].stp, lag=int(s.lag[2:]) if s.lag else None, poe=s.poe != "shutdown" if s.poe else None,
                                isolated=now[carrier].protected, storm=s.storm if storm else None,
                                speed=(int(s.speed.split()[0]), s.speed.endswith("full")) if s.speed else None, egress=s.shape * s.line * 10,
                                odd=odd)
    b = now.get(plan.BRIDGE)
    whole = plan.SNOOPING in now
    return portcfg.Config(out, ids, stp=b.enabled if b else True, priority=b.priority if b else None, snoop=frozenset(
        (int(name[5:]), False) for name, s in now.items() if s.mode == plan.VLAN and s.enabled and now[plan.SNOOPING].enabled) if whole else None)


def config(mapped, found, named, members, trees, switched, ids):
    """The switch's settings as a portcfg.Config, for the read-only mode."""
    lag_of, out = {p: lag for lag, ps in members.items() for p in ps}, {}
    for idx, name in enumerate(mapped, start=1):
        if name not in found or name not in switched:
            out[idx] = portcfg.Port(odd="not found on the switch")
            continue
        i, (native, tagged, odd) = found[name], switched[name]
        if name in lag_of or "mbr" in i["type"].lower():
            odd = f"in link aggregation {lag_of.get(name, '')}".strip()
        elif i["type"]:
            odd = f"a special port ({i['type']})"
        out[idx] = portcfg.Port(enabled=i["enabled"], name=portcfg.clean_name(named.get(name)), native=native, tagged=tagged,
                                stp=trees.get(name, (True,))[0], odd=odd)
    return portcfg.Config(out, ids)


def rows(mapped, found, named, sfp, count, table_, trees, model, modules):
    out = []
    for idx, name in enumerate(mapped, start=1):
        i = found.get(name)
        if i is None:
            out.append(polled.row(idx, name, False, 0, False, enable=False))
            continue
        _, role, state = trees.get(name, (True, None, None))
        more = COPPER_10G if name not in sfp and "ES-16-XG" in model else {}
        if name in sfp:
            more = modules.get(name, {})
        out.append(polled.row(idx, named.get(name) or name, i["up"], i["speed"], name in sfp, i["full"], i["enabled"],
                              table_.get(name, []), count.get(name),
                              **polled.stp_fields(role if state else None, state, 0, False, i["up"]), **more))
    return out


class EdgeSwitchBackend(CliWriteBackend):
    label, docs = "edgeswitch", "docs/edgeswitch.md"
    cli = Cli
    prefix, writer, plan, save_command = "EDGESWITCH", Writer, plan, "write memory confirm"
    features = frozenset({"device-ssh", "vlan-access", "vlan-tagging", "stp", "stp-auto-edge", "lacp", "isolation",
                          "storm-control", "storm-control-percent", "igmp-snooping", "port-speed", "egress-rate-limit"})
    optional = frozenset({"igmp-snooping"})

    def __init__(self, state_dir, mac=None):
        spec = os.environ.get("EDGESWITCH_PORTS", "auto")
        super().__init__(state_dir, mac, os.environ["EDGESWITCH_HOST"], [] if spec == "auto" else expand(spec),
                         os.environ.get("EDGESWITCH_UPLINK"), os.environ.get("EDGESWITCH_REPIN"), "EDGESWITCH_REPIN",
                         (int(os.environ.get("EDGESWITCH_PORT", "22")), os.environ["EDGESWITCH_USER"],
                          os.environ["EDGESWITCH_PW"], os.environ.get("EDGESWITCH_ENABLE_PW", "")),
                         read_only=os.environ.get("EDGESWITCH_READ_ONLY", "0"), apply=os.environ.get("EDGESWITCH_APPLY", "0"),
                         protect=os.environ.get("EDGESWITCH_PROTECT", ""), save=os.environ.get("EDGESWITCH_SAVE", "1"))
        self._management = None      # the VLAN of the switch's own address, as read_config() found it
        self.poe = os.environ.get("EDGESWITCH_POE", "0") == "1"
        self.allow_reboot = os.environ.get("EDGESWITCH_ALLOW_REBOOT", "0") == "1" and self.apply_enabled
        self._poe, self._budget = {}, 0      # {UniFi port: readings}, watts
        self._ids = frozenset()              # the VLANs of the switch
        self._mute = self._told_mute = set()     # interfaces whose spanning tree is not known, and those the log named
        self._channels = None                # the port-channels of the switch, empty ones too
        if not self.read_only:
            self.limits.update(max_vlan_count=plan.MAX_VLANS, max_aggregate_sessions=6)
            self.hold_if_new({"device-ssh", "vlan-access", "vlan-tagging"})

    @property
    def offers(self):
        return self.features | ({"poe"} if self.poe else set())

    def _map(self, found):
        """The port map of "auto", made once and logged so it can be checked."""
        if not self.ports:
            self.ports = list(found)
            log.info("edgeswitch: UniFi ports 1 to %d are %s", len(self.ports), ", ".join(self.ports))
        self._check_map()

    def read_state(self):
        a = self._get(STATE + (OPTICS_INFO, OPTICS, CPU) + (POE_PORTS, POE_STATUS) * self.poe, STATE[:1])
        found = ports(a[PORTS])
        self._map(found)
        if self.poe:
            modes, drawn = poe_modes(a[POE_PORTS]), poe_readings(a[POE_STATUS])
            self._poe = {i: {"poe_mode": {"shutdown": "off", "passive24v": "pasv24"}.get(modes[p], "auto"), **drawn.get(p, {})}
                         for i, p in enumerate(self.ports, start=1) if p in modes}
            m = re.search(r"^Machine Model\.+ *\S*?-(\d+)W", a["show version"], re.M)
            self._budget = int(m[1]) if m else 0
        shown = {}                       # an aggregation's clients are shown on its first port that is up
        for lag, members in lags(a[LAGS]).items():
            here = [p for p in members if p in self.ports and p in found]
            if here:
                shown[lag] = next((p for p in here if found[p]["up"]), here[0])
        up = uptime(a["show sysinfo"])
        trees = spanning(a[STP], a[STP_ACTIVE])
        trees.update({p: trees[lag] for lag, members in lags(a[LAGS]).items() if lag in trees for p in members})
        out = rows(self.ports, found, names(a[DESCRIPTIONS], a[STATUS]), cages(found, a["show version"], a[STATUS]),
                   counters(a[COUNTERS]), macs(a[MACS], shown), trees, a["show version"].upper(),
                   optics(a[OPTICS_INFO], a[OPTICS]))
        annotate(out, {int(lag[2:]): [self.ports.index(p) + 1 for p in members if p in self.ports]
                       for lag, members in lags(a[LAGS]).items()})
        return out, \
            {**({} if up is None else {"uptime": up}), **load(a[CPU])}, neighbours(a[LLDP], self.ports), environment(a[ENVIRONMENT])

    def read_config(self):
        if self.read_only:
            a = self._get(CONFIG, CONFIG[:2])
            found = ports(a[PORTS])
            self._map(found)
            return config(self.ports, found, names(a[DESCRIPTIONS], a[STATUS]), lags(a[LAGS]), spanning(a[STP], a[STP_ACTIVE]),
                          switchport(a[SWITCHPORT]), vlans(a[VLANS]))
        if self._channels is None:           # the spanning tree is asked for one interface at a time, so they are needed first
            a = self._get((PORTS, LAGS, VLANS), (PORTS,))
            self._ids = vlans(a[VLANS]) or frozenset()
            self._map(ports(a[PORTS]))
            self._channels = tuple(channels(a[LAGS]))
        each = {p: f"{STP_PORT} {p}" for p in (*self.ports, *self._channels)} if "stp" in self.features else {}
        snooping = "igmp-snooping" in self.features
        shapes = {p: f"{SHAPE} {p}" for p in self.ports} if "egress-rate-limit" in self.features else {}
        a = self._get((PORTS, SWITCHPORT, DESCRIPTIONS, STATUS, LAGS, VLANS, NETWORK, STP_SUMMARY, STP_ACTIVE) + (POE_PORTS,) * self.poe
                      + (STORM,) * ("storm-control" in self.features) + (SNOOP,) * snooping + tuple(shapes.values())
                      + tuple(SNOOP_VLAN.format(v) for v in sorted(self._ids)) * snooping + tuple(each.values()), CONFIG[:2])
        found, named = ports(a[PORTS]), names(a[DESCRIPTIONS], a[STATUS])
        self._map(found)
        trees, whole = {p: tree(a[c]) for p, c in each.items()}, bridge(a[STP_SUMMARY], a[STP_ACTIVE])
        if each:
            self._mute = {p for p in each if trees[p] is None}
            if whole is None or not set(self.ports) - self._mute:
                log.info("edgeswitch: %s does not say how its spanning tree is set; the controller is not offered it. Not understood: %s",
                         self.host, " and ".join([f"{STP_SUMMARY!r}, {STP_ACTIVE!r}"] * (whole is None)
                                                 + [f"{STP_PORT!r} of every port"] * (not set(self.ports) - self._mute)))
                self.features -= {"stp", "stp-auto-edge"}
                trees, whole = {}, None
            elif self._mute and self._mute != self._told_mute:
                log.info("edgeswitch: %s does not say how the spanning tree of %s is set; left as it is", self.host,
                         ", ".join(p for p in each if p in self._mute))
            self._told_mute = self._mute
        shape = {p: shaping(a[c]) for p, c in shapes.items() if p in found}
        if None in shape.values():
            self._withdraw({"egress-rate-limit"}, shapes[next(p for p, s in shape.items() if s is None)])
            shape = {}
        self._now = states(a[SWITCHPORT], found, named, a[LAGS], a[PORTS], trees, poe_modes(a.get(POE_PORTS, "")),
                           storms(a.get(STORM, "")), shape)
        if whole and "stp" in self.features:
            self._now[plan.BRIDGE] = whole
        self._channels = tuple(channels(a[LAGS]))
        self._up = {i for i, p in enumerate(self.ports, start=1) if p in found and found[p]["up"]}
        m = re.search(r"^Management VLAN ID\.+ *(\d+)", a[NETWORK], re.M)
        self._management = int(m[1]) if m else None
        if "storm-control" in self.features and not storms(a[STORM]):
            self._withdraw({"storm-control", "storm-control-percent"}, STORM)
        ids = vlans(a[VLANS])
        self._ids = ids or frozenset()
        if snooping:
            self._read_snooping(a)
        return running(self.ports, found, self._now, switchport(a[SWITCHPORT]), ids, "storm-control" in self.features)

    def _withdraw(self, features, command):
        """Stop offering what the switch does not say how it is set: nothing could be read back, so nothing is changed."""
        log.info("edgeswitch: %s: %r is not understood; the controller is not offered %s", self.host, command, ", ".join(sorted(features)))
        self.features -= features

    def _read_snooping(self, a):
        """IGMP snooping of the switch and of each VLAN, into self._now. `a` has the answers for the VLANs known before."""
        more = [SNOOP_VLAN.format(v) for v in sorted(self._ids) if SNOOP_VLAN.format(v) not in a]
        if more and len(self._ids) <= SNOOP_MAX:
            a = {**a, **self._get(more, ())}
        whole = facts(a[SNOOP]).get("admin mode")
        each = {v: facts(a.get(SNOOP_VLAN.format(v), "")).get("igmp snooping admin mode") for v in sorted(self._ids)}
        bad = next((SNOOP_VLAN.format(v) for v, said in each.items() if said is None), None)
        if whole is None or bad:
            return self._withdraw({"igmp-snooping"}, bad if whole else SNOOP)
        self._now[plan.SNOOPING] = plan.State(plan.SNOOPING, enabled=_yes(whole))
        self._now.update({f"vlan {v}": plan.State(plan.VLAN, enabled=_yes(said)) for v, said in each.items()})

    def fit(self, want, notes):
        """What the switch does instead of what it cannot do, or does not say: BPDU guard, and in the read-only mode edge ports and the
        bridge priority. A port without a name in UniFi keeps the switch's."""
        if self.read_only:
            return want._replace(ports={i: p._replace(edge="auto", guard=False) for i, p in want.ports.items()}, priority=None)
        whole, fitted, asked, storm = self._now.get(plan.BRIDGE), {}, self._asked_poe(notes), self._asked_storm(notes)
        queriers = sorted(v for v, q in want.snoop or () if q)
        if queriers:
            notes.append(f"VLANs {queriers}: the switch is not made an IGMP querier")
        if want.snoop is not None:
            want = want._replace(igmp=None, snoop=frozenset((v, False) for v, _ in want.snoop))
        groups = {}
        for i, p in want.ports.items():
            if p.lag:
                groups.setdefault(p.lag, []).append(self.ports[i - 1])
        channel = plan.assign(groups, self._now)
        up = self._now.get(self.ports[self.uplink - 1]) if self.uplink else None
        # The uplink, and what is in an aggregation with it
        lifeline = {p for p, s in self._now.items() if up and (s is up or s.lag and s.lag == up.lag)}
        for i, p in want.ports.items():
            s = self._now.get(self.ports[i - 1])
            name = re.sub(r"['!|]", "", p.name or "")[:NAME_MAX].strip()
            has = portcfg.clean_name(s.name) if s else None
            own = self._now.get(s.lag) or s if s else plan.State()
            p = p._replace(guard=False, name=name if name and (i, name) not in self._cut_names else has,
                           lag=int(channel[p.lag][2:]) if p.lag in channel else NO_CHANNEL + p.lag if p.lag else None,
                           storm=storm.get(i, frozenset()) if "storm-control" in self.features else None,
                           poe=asked.get(i, s.poe != "shutdown" if s and s.poe else None))
            if s:
                p = p._replace(speed=self._speed(i, p, s, self.ports[i - 1] in lifeline, notes), egress=self._egress(i, p, s, notes))
            if not whole:
                p = p._replace(stp=True, edge="auto")
            elif s and (s.lag or self.ports[i - 1]) in self._mute:
                p = p._replace(stp=own.stp, edge=own.edge)
            elif not p.stp:          # UniFi says nothing about the edge of such a port
                p = p._replace(edge=own.edge)
            fitted[i] = p
        return want._replace(ports=fitted, priority=want.priority if whole and whole.priority is not None else None)

    def _steps(self, now, to, make=(), drop=()):
        return plan.steps(now, to, make, drop, self._ids)

    def cannot(self, want, live):
        return plan.refusals(self.ports, want, live, self._now, self.uplink, self._up, self._management)

    @staticmethod
    def _speed(i, p, s, lifeline, notes):
        """The speed to hold port i to, None to negotiate it. A wrong one takes the link down, so the uplink keeps its own."""
        has = (int(s.speed.split()[0]), s.speed.endswith("full")) if s.speed else None
        if p.speed == has:
            return has
        words = f"{p.speed[0]} Mbit/s {'full' if p.speed[1] else 'half'} duplex" if p.speed else "automatic"
        if lifeline:
            notes.append(f"port {i}: speed {words} is NOT set, as this is the uplink and a wrong one would cut the agent off: set it on the switch")
            return has
        if p.speed and p.speed[0] not in plan.SPEEDS:
            notes.append(f"port {i}: speed {words} is not one the switch has; left as it is")
            return has
        if p.speed:
            notes.append(f"port {i}: WARNING: held to {words}. The link goes down if the module, the cable or the other end cannot do it")
        return p.speed

    def _egress(self, i, p, s, notes):
        """The egress limit of port i in kbit/s that the switch can have: a whole percent of the line rate."""
        if not p.egress or "egress-rate-limit" not in self.features:
            return 0
        if i not in self._up and s.shape and s.shape in {plan.percent(p.egress, line) for line in plan.SPEEDS}:
            return s.shape * s.line * 10          # worked out for the link it had
        gets = plan.percent(p.egress, s.line) * s.line * 10
        if gets != p.egress:
            notes.append(f"port {i}: egress limit {p.egress} kbit/s is set as {f'{gets} kbit/s' if gets else 'none'}: the switch has whole percents of "
                         f"the line rate, {s.line} Mbit/s, only")
        return gets

    def _asked_storm(self, notes):
        """{UniFi port: its storm control} as the controller's config has it."""
        kv = dict(line.strip().split("=", 1) for line in (self._cfg or "").splitlines() if "=" in line)
        out = {}
        for i in range(1, len(self.ports) + 1):
            said = {k: kv.get(f"switch.port.{i}.stormctrl.{k}") for k in ("status", "type", *KINDS)}
            if said["status"] != "enabled":
                continue
            unit, on = said["type"], set()
            for key, name in KINDS.items():
                value = ascii_int(said[key], 0, 100 if unit == "level" else 33554431)
                if said[key] and (value is None or unit not in ("level", "rate")):
                    notes.append(f"port {i}: storm control {key} {unit} {said[key]!r} is not one the switch has; left out")
                elif said[key]:
                    on.add(f"{name} {unit} {value}")
            out[i] = frozenset(on)
        return out

    # --- the controller's buttons -------------------------------------------------------------------------------
    def clear_counters(self, port):
        if not self.apply_enabled:
            log.info("clear-counters: not done (a dry run)")
        elif port is None or 1 <= port <= len(self.ports):
            self._send(["clear counters" + (f" {self.ports[port - 1]}" if port else "")])
            log.info("clear-counters: %s", f"port {port}" if port else "every port")

    def reboot(self, reply):
        if not self.allow_reboot:
            log.info("restart requested: not done (EDGESWITCH_ALLOW_REBOOT=0, or a dry run)")
            return False
        if "goal" in self._note:
            log.info("restart requested: not done, as a change is not finished")
            return False
        self._send(["reload"])
        log.info("restart requested: %s is restarting, with the settings it saved last", self.host)
        return True

    # --- PoE (EDGESWITCH_POE) -------------------------------------------------------------------------------------
    def _asked_poe(self, notes):
        """{UniFi port: power on or off} as the controller's config has it. Passive 24 V is not the agent's to switch on: it can
        damage a device that does not expect it. A port that has it keeps it until it is switched off."""
        kv = dict(line.strip().split("=", 1) for line in (self._cfg or "").splitlines() if "=" in line)
        here = {i for i, p in enumerate(self.ports, start=1) if p in self._now and self._now[p].poe}
        out = {}
        for i, mode in backend.poe_modes(kv, [i for i in here if f"switch.port.{i}.poe" in kv]).items():
            if mode in ("auto", "off"):
                out[i] = mode == "auto"
            else:
                notes.append(f"port {i}: PoE {mode} is not set by the agent: set it on the switch")
        return out

    def poe_ports(self):
        return {i: backend.POE_8023AF | backend.POE_8023AT | (backend.POE_PASV24 if r["poe_mode"] == "pasv24" else 0)
                for i, r in self._poe.items()}

    def poe_budget(self):
        return self._budget if self._poe else 0

    def poe_status(self):
        return self._poe

    def power_cycle(self, port):
        name = self.ports[port - 1] if 0 < port <= len(self.ports) else None
        s, why = self._now.get(name), None
        if not self.apply_enabled or self.first.held or "goal" in self._note:
            why = "a dry run, or a change is not finished"
        elif port == self.uplink or port in self.protect:
            why = "it is the uplink, or in EDGESWITCH_PROTECT"
        elif not s or s.poe != "auto":
            why = "its PoE is not on auto"
        if why:
            log.info("power-cycle port %d: not done: %s", port, why)
            return
        try:
            self._send(["configure", f"interface {name}", "poe opmode shutdown", "exit", "exit"])
            time.sleep(POE_OFF)
        except polled.ERRORS as exc:
            log.info("power-cycle port %d: %s", port, exc)
        for wait in (0, 2, 10):
            time.sleep(wait)
            try:
                self._send(["configure", f"interface {name}", "poe opmode auto", "exit", "exit"])
                log.info("power-cycle port %d: power off for %d s", port, POE_OFF)
                return
            except polled.ERRORS as exc:
                log.info("power-cycle port %d: %s", port, exc)
        log.info("WARNING: port %d may be without PoE; the agent switches it back on when it next compares the settings", port)
