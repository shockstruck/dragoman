"""The first push after an adoption, and seeding the controller from the switch (docs/seed.md).

A newly adopted device has nothing in the controller but defaults, so the controller's first config says "every
port at its defaults": applied, it would strip the switch's VLANs, names and port settings. So, unless
FIRST_PUSH=apply, a backend that can read its switch holds that config: it applies a config only once it would
change nothing on the switch but harmless additions (the backend decides what is harmless). To get there, the
agent writes the switch's own port settings into the device record through the controller's API
(controller_api.py): the controller's next config then describes the switch as it is. Without API access the
operator sets the ports in the controller by hand; the hold ends by itself when they match.

This module is backend-neutral: a backend describes each port in the plain terms below (port_state) and says
which ports and device settings differ; this module turns that into the controller's override fields.

The override shapes (VLANs as native network + tagged_vlan_mgmt + excluded networks, and the web UI's combination
for a disabled port) follow disunified's internal/unifiapi/seed.go (MIT; see NOTICE), checked against a Network
10.6 controller (docs/seed.md).
"""

import json
import logging
import os

import controller_api

log = logging.getLogger("dragoman.seed")

ALL = "all"   # a trunk that carries every VLAN

# What the web UI writes for "Port State: Disabled" on Network 10.6 (docs/protocol.md, "Disabling a port"). The
# controller turns it into switch.port.N.status=disabled; a bare forward=disabled is stored as forward=all.
DISABLED = {"forward": "disabled", "port_security_enabled": True, "port_security_mac_address": [],
            "native_networkconf_id": "", "tagged_vlan_mgmt": "block_all"}

# The override keys a seed owns: set from the switch, or removed when the switch has nothing for them. Anything
# else in an override (PoE mode, 802.1X) is left as it is. The edge-port keys (loop protection, LLDP-MED, egress
# limit, voice network) are written only by a backend that reads them (port_state's None: not known).
OWNED = ("name", "forward", "native_networkconf_id", "tagged_vlan_mgmt", "excluded_networkconf_ids", "portconf_id",
         "port_security_enabled", "port_security_mac_address", "autoneg", "speed", "full_duplex", "stp_edge_state",
         "stp_bpdu_guard_enabled", "stp_port_mode", "isolation", "stormctrl_type", "stormctrl_bcast_enabled",
         "stormctrl_bcast_rate", "stormctrl_bcast_level", "stormctrl_mcast_enabled", "stormctrl_mcast_rate",
         "stormctrl_mcast_level")


def policy():
    value = os.environ.get("FIRST_PUSH", "hold")
    if value not in ("hold", "apply"):
        raise ValueError(f"FIRST_PUSH must be hold or apply, not {value!r}")
    return value


class FirstPush:
    """Whether the first push after an adoption is still held, kept in first-push.json across restarts. A state
    directory without the file is held only if nothing was ever applied from it (no applied record): an agent
    that ran before this existed keeps running."""

    def __init__(self, state_dir, has_record):
        self.policy = policy()
        self.path = os.path.join(state_dir, "first-push.json")
        try:
            with open(self.path) as fh:
                self._held = bool(json.load(fh)["held"])
        except (OSError, ValueError, KeyError, TypeError):
            self._held = not has_record

    @property
    def held(self):
        return self._held and self.policy == "hold"

    def _save(self):
        tmp = self.path + ".tmp"   # a stop mid-write keeps the previous state
        with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as fh:
            json.dump({"held": self._held}, fh)
        os.replace(tmp, self.path)

    def adopted(self):
        # Under FIRST_PUSH=apply nothing is held, and nothing is marked: switching to hold later must not hold an
        # agent that has been applying for months.
        self._held = self.policy == "hold"
        self._save()
        if self._held:
            log.info("first push: adopted; the controller's config is applied once it matches the switch")

    def release(self):
        self._held = False
        self._save()


def port_state(enabled=True, name=None, native=1, tagged=frozenset(), speed=None, full_duplex=True, edge="disabled",
               bpdu_guard=False, stp=True, isolation=False, storm=None, secure_macs=None, keepalive=None,
               lldpmed=None, egress_kbps=None, voice=None, poe=None):
    """A port as the switch runs it, in the terms seeding needs: `tagged` is a set of VLAN ids or ALL; `speed` a
    forced speed in Mbit/s (None: auto); `edge` "enabled" or "disabled"; `stp` False for a port that neither sends
    nor heeds BPDUs; `storm` {"type": "rate" or "level", "bcast": n, "mcast": n} or None; `secure_macs` the
    allowed MACs (aa:bb:..) or None. Edge-port settings, each None when the backend does not read it: `keepalive`
    and `lldpmed` booleans, `egress_kbps` the egress limit in kbit/s (0: none), `voice` the voice VLAN id (0: none,
    which must be tagged on the port). `poe` is the PoE mode, "auto" or "off" (None: no PoE port, or not read)."""
    return {"enabled": enabled, "name": name, "native": native, "tagged": tagged, "speed": speed,
            "full_duplex": full_duplex, "edge": edge, "bpdu_guard": bpdu_guard, "stp": stp, "isolation": isolation,
            "storm": storm, "secure_macs": secure_macs, "keepalive": keepalive, "lldpmed": lldpmed,
            "egress_kbps": egress_kbps, "voice": voice, "poe": poe}


def override(state, networks):
    """(override fields, None) for one port's state, or (None, why) when the controller cannot express it.
    `networks` maps VLAN id -> network record id."""
    fields = {"name": state["name"]} if state["name"] else {}
    if state.get("poe"):   # not in OWNED: a port whose PoE is not read keeps the mode set in the controller
        fields["poe_mode"] = state["poe"]
    if not state["enabled"]:
        return {**fields, **DISABLED}, None
    native, tagged = state["native"], state["tagged"]
    if native not in networks:
        return None, f"native VLAN {native} is not a network in the controller"
    # The forms a Network 10.6 controller stores (it rewrites customize + block_all as native, and Allow All on
    # the default network as all), so a second seed of the same port finds nothing to change.
    fields["native_networkconf_id"] = networks[native]
    if tagged == ALL:
        fields.update(forward="all" if native == 1 else "customize", tagged_vlan_mgmt="auto")
    elif not tagged:
        fields.update(forward="native", tagged_vlan_mgmt="block_all")
    else:
        fields["forward"] = "customize"
        unknown = sorted(v for v in tagged if v not in networks)
        if unknown:
            return None, f"tagged VLANs {','.join(map(str, unknown))} are not networks in the controller"
        excluded = [nid for vid, nid in sorted(networks.items()) if vid != native and vid not in tagged]
        if excluded:
            fields.update(tagged_vlan_mgmt="custom", excluded_networkconf_ids=excluded)
        else:   # nothing left out: "Allow All" in the UI
            fields.update(forward="all" if native == 1 else "customize", tagged_vlan_mgmt="auto")
    fields["autoneg"] = state["speed"] is None
    if state["speed"] is not None:
        fields.update(speed=state["speed"], full_duplex=bool(state["full_duplex"]))
    fields.update(stp_port_mode=bool(state["stp"]), stp_edge_state=state["edge"],
                  stp_bpdu_guard_enabled=bool(state["bpdu_guard"]), isolation=bool(state["isolation"]))
    storm = state["storm"]
    if storm:
        fields["stormctrl_type"] = storm["type"]
        unit = "rate" if storm["type"] == "rate" else "level"
        for kind in ("bcast", "mcast"):
            if storm.get(kind) is not None:
                fields[f"stormctrl_{kind}_enabled"] = True
                fields[f"stormctrl_{kind}_{unit}"] = storm[kind]
            else:
                fields[f"stormctrl_{kind}_enabled"] = False
    else:
        fields.update(stormctrl_bcast_enabled=False, stormctrl_mcast_enabled=False)
    macs = state["secure_macs"]
    fields.update(port_security_enabled=bool(macs), port_security_mac_address=list(macs or []))
    return edge_fields(fields, state, networks)


def edge_fields(fields, state, networks):
    """`fields` with the edge-port settings the state carries (keys missing from a state built before them count
    as not known): (fields, None), or (None, why)."""
    if state.get("keepalive") is not None:
        fields["port_keepalive_enabled"] = bool(state["keepalive"])
    if state.get("lldpmed") is not None:
        fields["lldpmed_enabled"] = bool(state["lldpmed"])
    kbps = state.get("egress_kbps")
    if kbps is not None:
        fields["egress_rate_limit_kbps_enabled"] = bool(kbps)
        if kbps:
            fields["egress_rate_limit_kbps"] = kbps
    voice = state.get("voice")
    if voice is not None:
        if voice and voice not in networks:
            return None, f"voice VLAN {voice} is not a network in the controller"
        fields["voice_networkconf_id"] = networks[voice] if voice else ""
    return fields, None


def merged(existing, seeds, place=None):
    """The full port_overrides list with `seeds` ({port idx: fields}) written over the keys a seed owns; other
    keys and other ports stay as they are. Returns (list, port idxs whose override changed). `place` (a stack's) gives
    (unit_id, port_idx) of a seed's port number: an override is then told apart by both, and written with both."""
    by_port = {}
    for o in existing or []:
        try:
            by_port[(int(o.get("unit_id") or 0) if place else 0, int(o["port_idx"]))] = dict(o)
        except (KeyError, TypeError, ValueError):
            continue
    changed = []
    for number, fields in sorted(seeds.items()):
        unit, idx = place(number) if place else (0, number)
        ident = {"port_idx": idx, "unit_id": unit} if place else {"port_idx": idx}
        old = by_port.get((unit, idx), ident)
        new = {k: v for k, v in old.items() if k not in OWNED}
        new.update(fields)
        new.update(ident)
        if new != old:
            by_port[(unit, idx)] = new
            changed.append(number)
    return [by_port[k] for k in sorted(by_port)], changed


class Seeder:
    """Writes port states and device settings into the device's record. One read-modify-write per call."""

    def __init__(self, controller, mac):
        self.c, self.mac = controller, mac.lower()
        self.written = {}   # what each port (and "device") was last seeded with: never written twice in a row

    def seed(self, ports, device=None, place=None):
        """`ports` {port idx: port_state}, `device` {"name": ..., "stp_priority": ...} (only what differs). Returns
        (what was written, as words for the log; empty when the record already said it), notes for what could not
        be expressed. `place` is a stack's (merged()). Raises controller_api.APIError."""
        rec = self.c.device(self.mac)
        if rec is None:
            raise LookupError(f"the controller has no device {self.mac} on its site")
        if not rec.get("_id") or not rec.get("adopted"):
            raise LookupError(f"device {self.mac} is not adopted in the controller yet")
        notes, seeds = [], {}
        nets = self.c.networks() if ports else {}
        label = (lambda n: "%d/%d" % place(n)) if place else str
        for idx, state in sorted(ports.items()):
            fields, why = override(state, nets)
            if fields is None:
                notes.append(f"port {label(idx)}: {why}; not seeded (create the network, or set the port by hand)")
            elif self.written.get(idx) == fields:
                # Seeded with exactly this already and still different: the difference is one seeding cannot
                # express (the notes say which). Writing it again would only make the controller send a new config.
                continue
            else:
                seeds[idx] = fields
        overrides, changed = merged(rec.get("port_overrides"), seeds, place)
        body, done = {}, []
        if changed:
            body["port_overrides"] = overrides
            done.append(f"ports {','.join(map(label, changed))}")
        for key, value in (device or {}).items():
            if value is not None and str(rec.get(key)) != str(value) and self.written.get(key) != value:
                body[key] = value
                done.append(f"{key} {value}")
        if body:
            try:
                self.c.update_device(rec["_id"], body)
            except controller_api.APIError as exc:
                # A stack's model may have an out-of-band port the agent does not claim (docs/protocol.md).
                if not place or "api.err.OobPortNotSupported" not in str(exc):
                    raise
                self.c.update_device(rec["_id"], {**body, "oob_port_config": []})
        self.written.update(seeds)
        self.written.update({k: body[k] for k in (device or {}) if k in body})
        return done, notes
