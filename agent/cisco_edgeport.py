"""Edge-port features for the Catalyst backend: voice VLAN, LLDP-MED, egress rate limit and loop protection
(docs/cisco.md, "Edge ports"). Pure functions over the parsed system_cfg, plus the parsing of one show command.

UniFi key (system_cfg)                          IOS-XE (3850, 16.12)
switch.vlan.<slot>.port.N.voice=enabled         switchport voice vlan <id>, on an access port only (below)
switch.port.N.lldpmed.opmode=enabled|disabled   lldp med-tlv-select network-policy|location|inventory-management,
                                                or their `no` forms
switch.port.N.lldpmed.topology_notify           logged only: an SNMP notification, and the agent runs no SNMP
switch.port.N.egress_rate_limit_kbps=<kbps>     policy-map unifi-egress-port<N> (class-default, shape average
                                                <kbps x 1000>) and service-policy output on the port
switch.port.N.keepalive=enabled|disabled        keepalive 10 / no keepalive, and errdisable recovery cause loopback
                                                while any port has it

Voice VLAN. The controller sends it only beside the same VLAN tagged on the port (it clears the voice network of a
port whose tagged VLANs are blocked). IOS refuses an LLDP-MED network policy on a trunk ("Command rejected: Network
Policy is not supported on a trunk port") and supports `switchport voice vlan` only on an access port, where it
puts the voice VLAN in the port's LLDP-MED network policy (and CDP). So a port whose only tagged VLAN is its voice
VLAN becomes an access port in its native VLAN with that voice VLAN: the same frames pass (native untagged, voice
tagged) and the phone is told its VLAN. A port that tags more than the voice VLAN stays a trunk that carries it,
and the voice VLAN is not advertised (logged). So does an aggregation member or a port with a MAC filter (a secure
MAC on an access port binds to one VLAN, which would drop the phone's voice traffic). IOS turns portfast on when
`switchport voice vlan` is typed on a port without it; the spanning-tree lines come after it and state portfast
outright, so the port ends as UniFi's edge setting says.

Keepalive. A 3850's built-in copper ports run keepalive by default (`show interfaces`: "Keepalive set (10 sec)",
nothing in the running config); its uplink module ports (Gi1/1/x, Te1/1/x) and a 3850-12XS's ports do not
("Keepalive not set"), and on those `keepalive` shows as `keepalive 10`. The running config alone cannot tell the
two apart, so the backend reads `show interfaces | include line protocol|Keepalive` with the running config and
annotate_running() writes the implied `keepalive <n>` into each port that runs one by default. A port IOS finds
looped (its keepalive frame comes back) is err-disabled with cause loopback, reported as UniFi's loop protection
(error_disabled_reason 1, cisco_portstate.py), re-enabled by the controller's Re-enable (cisco_cmd.py) or by IOS
after its recovery interval.
"""

import re

VOICE_RE = re.compile(r"switch\.vlan\.(\d+)\.port\.(\d+)\.voice")
MED_TLVS = ("network-policy", "location", "inventory-management")
EGRESS_MIN, EGRESS_MAX = 64, 9999999   # kbit/s: the controller's own limits (its API refuses anything else)
EGRESS_PREFIX = "unifi-egress-port"
KEEPALIVE_PERIOD = 10                   # seconds; IOS's default, written out as `keepalive 10`
LOOP_RECOVERY = "errdisable recovery cause loopback"
KEEPALIVE_SHOW = "show interfaces | include line protocol|Keepalive"

# IOS refuses a second output policy on a port without a "%": "Policy map unifi-egress-port7 is already attached".
ERROR_RE = re.compile(r"^Policy map \S+ is already attached")


def parse_voice(kv, vlans, ports):
    """Adds "voice" (the VLAN id) to each port in `ports` (parse_cfg's) that has a voice VLAN. `vlans` is parse_cfg's
    UniFi index -> {"id": ...} map of enabled VLANs."""
    for k, v in kv.items():
        m = VOICE_RE.fullmatch(k)
        if m and v == "enabled" and int(m.group(1)) in vlans:
            ports.setdefault(int(m.group(2)), {})["voice"] = int(vlans[int(m.group(1))]["id"])


def voice_access(p, idx, native, tagged, aggregated, notes):
    """The voice VLAN if port idx becomes an access port with a voice VLAN, else None (notes say why not)."""
    voice = p.get("voice")
    if voice is None or native is None:
        return None
    why = None
    if aggregated:
        why = "it is in an aggregation"
    elif p.get("port-security") == "enabled":
        why = "it has a MAC filter (a secure MAC on an access port binds to one VLAN)"
    elif voice not in tagged:
        why = "the voice VLAN is not tagged on it" if voice != native else "the voice VLAN is its native VLAN"
    elif set(tagged) != {voice}:
        why = "it tags other VLANs too, and IOS advertises a voice VLAN only on an access port"
    if why:
        notes.append(f"port {idx}: voice VLAN {voice} carried tagged but not advertised: {why}")
        return None
    return voice


def voice_lines(native, voice):
    """The switchport lines of an access port in `native` with voice VLAN `voice` (vlan_lines' access form)."""
    return ["switchport mode access", "switchport nonegotiate", f"switchport access vlan {native}",
            "no switchport trunk native vlan", "no switchport trunk allowed vlan", f"switchport voice vlan {voice}"]


def egress_kbps(p, idx, notes):
    raw = p.get("egress_rate_limit_kbps")
    if raw is None:
        return None
    try:
        kbps = int(raw)
    except ValueError:
        kbps = -1
    if not EGRESS_MIN <= kbps <= EGRESS_MAX:
        notes.append(f"port {idx}: egress rate limit {raw!r} kbit/s is out of range ({EGRESS_MIN}-{EGRESS_MAX}); "
                     "not limited")
        return None
    return kbps


def policy_name(idx):
    return f"{EGRESS_PREFIX}{idx}"


def port_lines(p, idx, notes):
    """Interface lines for one physical port: LLDP-MED, keepalive, the egress policy. A key the controller did not
    send (a device that claims none of these) leaves its lines out, so the switch's setting stays as it is."""
    lines = []
    med = p.get("lldpmed.opmode")
    if med in ("enabled", "disabled"):
        neg = "" if med == "enabled" else "no "
        lines += [f"{neg}lldp med-tlv-select {t}" for t in MED_TLVS]
    if p.get("lldpmed.topology_notify") == "enabled":
        notes.append(f"port {idx}: LLDP-MED topology change notification not translated (an SNMP notification; "
                     "the agent runs no SNMP)")
    ka = p.get("keepalive")
    if ka in ("enabled", "disabled"):
        lines.append(f"keepalive {KEEPALIVE_PERIOD}" if ka == "enabled" else "no keepalive")
    if egress_kbps(p, idx, notes) is not None:
        lines.append(f"service-policy output {policy_name(idx)}")
    return lines


def egress_block(cfg, nports, skip=frozenset()):
    """The "@egress" block: for every mapped port either its shaping policy or `no policy-map` for its name, so
    the block states the switch's policies outright and a limit that goes is removed without a record. IOS takes
    `no policy-map` for a missing map silently, and for a map in use it detaches it too; a map attached to a port
    can be changed in place (proven on 16.12). The controller's off form is no key at all. A port of `skip` is left
    out altogether, so its policy stays."""
    out, notes = [], []
    for idx in range(1, nports + 1):
        if idx in skip:
            continue
        kbps = egress_kbps(cfg["ports"].get(idx, {}), idx, notes)
        if kbps is None:
            out.append(f"no policy-map {policy_name(idx)}")
        else:
            out += [f"policy-map {policy_name(idx)}", " class class-default", f"  shape average {kbps * 1000}",
                    "  exit", " exit"]
    return out


def global_lines(cfg, nports):
    """IOS's recovery of loop-detected ports, on while any mapped port has keepalive (as BPDU guard's recovery is
    with BPDU guard); nothing when the controller sends no keepalive keys."""
    ports = [cfg["ports"].get(i, {}) for i in range(1, nports + 1)]
    if not any("keepalive" in p for p in ports):
        return []
    return [LOOP_RECOVERY if any(p.get("keepalive") == "enabled" for p in ports) else f"no {LOOP_RECOVERY}"]


# --- keepalive defaults ------------------------------------------------------------------------------------------
_IF_RE = re.compile(r"^(\S+) is .*line protocol is ")
_KA_RE = re.compile(r"^\s+Keepalive set \((\d+) sec\)")


def parse_keepalive(text):
    """`show interfaces | include line protocol|Keepalive` -> {interface: keepalive period, or None when not
    set}. Interfaces whose keepalive line is missing are left out."""
    out, name = {}, None
    for line in (text or "").splitlines():
        m = _IF_RE.match(line)
        if m:
            name = m.group(1)
            continue
        if name and line.strip().startswith("Keepalive"):
            k = _KA_RE.match(line)
            out[name] = int(k.group(1)) if k else None
            name = None
    return out


def annotate_running(running, keepalive_text):
    """The running config with `keepalive <n>` written into every interface that runs a keepalive which the running
    config leaves out (its default), so that the config says what the port does. Unchanged when the show command
    was refused or not read."""
    live = parse_keepalive(keepalive_text)
    if not live:
        return running
    out, current, has = [], None, False

    def close():
        if current and not has and live.get(current):
            out.append(f" keepalive {live[current]}")

    for line in running.splitlines():
        if line[:1] not in (" ", ""):   # a top-level line ("!" included) ends the interface before it
            close()
            m = re.fullmatch(r"interface (\S+)", line.rstrip())
            current, has = (m.group(1) if m else None), False
        elif current and re.fullmatch(r"\s+(no )?keepalive( \d+)?", line.rstrip()):
            has = True
        out.append(line)
    close()
    return "\n".join(out) + ("\n" if running.endswith("\n") else "")


# --- the switch's state, for seeding the controller (cisco_seed.py) ----------------------------------------------
def port_state(lines, rates=None):
    """{"keepalive", "egress_kbps", "lldpmed", "voice"} for one interface's running-config lines (annotated): what
    seed.port_state takes. egress_kbps is the shaping rate of the agent's own policy on the port, from `rates`
    (policies(): policy name -> kbit/s); a policy of another name is not UniFi's."""
    out = {"keepalive": False, "egress_kbps": None, "lldpmed": True, "voice": None}
    for l in (x.strip() for x in lines):
        if re.fullmatch(r"keepalive( \d+)?", l):
            out["keepalive"] = not l.endswith(" 0")
        elif l.startswith("no lldp med-tlv-select "):
            out["lldpmed"] = False
        m = re.fullmatch(r"switchport voice vlan (\d+)", l)
        if m:
            out["voice"] = int(m.group(1))
        m = re.fullmatch(r"service-policy output (\S+)", l)
        if m and rates and m.group(1) in rates:
            out["egress_kbps"] = rates[m.group(1)]
    return out


def policies(sections):
    """{policy name: kbit/s} for the agent's shaping policies in the running config (parse_running's sections)."""
    out = {}
    for head, kids in sections.items():
        m = re.fullmatch(rf"policy-map ({EGRESS_PREFIX}\d+)", head)
        if not m:
            continue
        for k in kids:
            s = re.fullmatch(r"shape average (\d+)", k.strip())
            if s and int(s.group(1)) % 1000 == 0:
                out[m.group(1)] = int(s.group(1)) // 1000
    return out
