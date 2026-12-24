"""The contract between the agent and a switch backend (README.md, docs/protocol.md "Backends").

The agent (dragoman.py) speaks UniFi's protocol; a backend drives one switch. Five exist: the simulated switch
(dragoman.Ports), a Cisco Catalyst (cisco.CiscoBackend), MikroTik RouterOS (routeros.RouterOSBackend), Juniper Junos
(junos.JunosBackend) and read-only SNMP (snmp.SnmpBackend); the last three share polled.PolledBackend. A new one subclasses Backend or PolledBackend,
implements the abstract methods, and overrides whichever of the others its hardware can do. A method left at its default here claims nothing and does nothing, and says so in the log.

What the controller is told the switch can do comes from the backend alone:

  features       capabilities.FEATURES names the backend honours; the inform's fw_caps / switch_caps bits are
                 computed from them (capabilities()), so the controller offers only those settings
  limits         switch_caps counts (max_aggregate_sessions, max_mirror_sessions, max_vlan_count)
  poe_ports()    which ports have PoE and what kinds (poe_caps); a port not named here reports no PoE, and the
                 controller then offers no PoE mode or power cycle on it (power-cycle is refused with
                 api.err.InvalidTargetPort)
  poe_budget()   the PoE budget in watts (the inform's total_max_power)

Controller commands ({"_type": "cmd", ...}) reach command(), which calls the hook named in COMMANDS. The ones no
controller sends to the model a switch is presented as, or that need hardware the backend never claims, are in
NOT_OFFERED with the reason, and are logged as such if they ever arrive.
"""

import abc
import logging

import capabilities

log = logging.getLogger("dragoman")

# The device commands a switch receives (docs/protocol.md, "One-off messages"): cmd -> (hook, what it takes from the
# command: None, "port" or "mac", extra arguments). Network 10.6.109's device manager has these switch commands (its command classes, read from the
# application, and the same names in 11.2.51): clear-switch-port-counters, clear-switch-counters and
# clear-all-switch-counters (the device gets clear-counters / clear-all-counters), port-recovery, power-cycle,
# rps-port-recovery, set-port-locate / unset-port-locate; set-locate / unset-locate are device-wide.
COMMANDS = {
    "set-locate": ("locate", None, (True,)),
    "unset-locate": ("locate", None, (False,)),
    "power-cycle": ("power_cycle", "port", ()),
    "port-recovery": ("port_recovery", "port", ()),
    "clear-counters": ("clear_counters", "port", ()),
    "clear-all-counters": ("clear_counters", None, (None,)),
    # A client's Block or Unblock, at the next inform; every setparam also carries the whole list (blocked_sta()).
    "block-sta": ("block_client", "mac", (True,)),
    "unblock-sta": ("block_client", "mac", (False,)),
}

# Commands that never reach a switch presented as a USW, or that need a capability no backend claims.
NOT_OFFERED = {
    "cable-test": "no UniFi controller has a cable test (none in Network 10.6.109 or 11.2.51)",
    # Sent only to a device claiming Etherlighting with per-port locate: {"cmd": "set-port-locate", "ports":
    # [{"0515FF": [5]}]} (a colour and its ports), and "unset-port-locate" with no port. Claiming that would offer
    # Etherlighting's LED settings, which no backend honours.
    "set-port-locate": "per-port locate needs Etherlighting (etherlight_caps PORT_LOCATE), never claimed",
    "unset-port-locate": "per-port locate needs Etherlighting (etherlight_caps PORT_LOCATE), never claimed",
    "rps-port-recovery": "for a redundant power supply port (hw_caps RPS), never claimed",
    "speed-test": "a gateway command (usg2_caps), never sent to a switch",
    "ping-test": "a gateway command (usg2_caps), never sent to a switch",
    "build-ssh-session": "the UI's debug terminal is a WebRTC session (fw_caps UTERM), never claimed",
    "get-sdp-offer": "the UI's debug terminal is a WebRTC session (fw_caps UTERM), never claimed",
    "ssh-sdp-answer": "the UI's debug terminal is a WebRTC session (fw_caps UTERM), never claimed",
    "close-ssh-session": "the UI's debug terminal is a WebRTC session (fw_caps UTERM), never claimed",
    "show-lcm-tracker": "for a touch screen (hw_caps LCM), never claimed",
    "hide-lcm-tracker": "for a touch screen (hw_caps LCM), never claimed",
    "set-etherlight-mode": "Etherlighting, never claimed",
    "send-crashlog": "the agent keeps no crash logs, traces or recovery files to upload",
    "send-trace": "the agent keeps no crash logs, traces or recovery files to upload",
    "send-recovery": "the agent keeps no crash logs, traces or recovery files to upload",
}

# UniFi's port PoE modes as system_cfg spells them (switch.port.N.poe=...) and as the port table reports them.
# Network 10.6.109 writes off as "shutdown" and passive 24 V as "passive24v" (port override poe_mode "pasv24").
POE_MODES = {"auto": "auto", "shutdown": "off", "passive24v": "pasv24", "passthrough": "passthrough"}
# poe_caps bits (port_table[].poe_caps; unifi-emu's catalog, NOTICE) and the mode each makes possible.
POE_8023AF, POE_8023AT, POE_PASV24, POE_PASSTHROUGH = 1, 2, 4, 8
POE_8023BT_TYPE3, POE_8023BT_TYPE4 = 32, 64
POE_MODE_NEEDS = {"pasv24": POE_PASV24, "passthrough": POE_PASSTHROUGH}


def poe_modes(system_cfg_kv, ports):
    """{port: mode} from a parsed system_cfg for the given PoE ports, modes as POE_MODES names them ("off" for
    shutdown). A port with no poe line gets "auto": the controller writes one for every PoE port it knows."""
    out = {}
    for p in ports:
        raw = system_cfg_kv.get(f"switch.port.{p}.poe", "auto")
        out[p] = POE_MODES.get(raw, raw)
    return out


def port_arg(reply):
    """The port of a command: "port" as the device receives it, "port_idx" as the UI posts it to the controller."""
    value = reply.get("port", reply.get("port_idx"))
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def dispatch(target, reply):
    """Run one controller command on `target` (a Backend, or a helper object with the same hook names). Never
    raises: a failed command must not stop the informs."""
    cmd = reply.get("cmd")
    if cmd in NOT_OFFERED:
        log.info("cmd %s: not supported (%s)", cmd, NOT_OFFERED[cmd])
        return
    if cmd not in COMMANDS:
        log.info("cmd %s: not supported by this agent", cmd)
        return
    hook, takes, extra = COMMANDS[cmd]
    args = extra
    if takes == "port":
        port = port_arg(reply)
        if port is None:
            log.info("cmd %s: no port in the command; ignored", cmd)
            return
        # A stack (the simulated switch's experiment) also takes the command's unit_id.
        stack_port = getattr(target, "stack_port", None)
        if stack_port:
            port = stack_port(port, reply.get("unit_id"))
            if port is None:
                log.info("cmd %s: no such port in the stack; ignored", cmd)
                return
        args = (port,) + extra
    elif takes == "mac":
        if not isinstance(reply.get("mac"), str):
            log.info("cmd %s: no mac in the command; ignored", cmd)
            return
        args = (reply["mac"],) + extra
    try:
        getattr(target, hook)(*args)
    except Exception as exc:
        log.info("cmd %s failed: %s", cmd, exc)


class Backend(abc.ABC):
    """One switch behind the agent. Called from the agent's single inform loop, except adopt_guard() and shell,
    which the SSH server calls from its own thread."""

    features = frozenset()     # capabilities.FEATURES names this backend honours
    @property
    def offers(self):
        """What the controller is offered: the features, and in a backend that has it as a setting, "poe"."""
        return self.features

    optional = None            # features an operator may withhold (DEVICE_FEATURES_OFF); None: any of them
    limits = {}                # switch_caps counts; 0 or absent leaves a count out
    table_stale = False        # True while table() repeats an old reading (rates then repeat instead of reading 0)
    shell = None               # an async callable(process) giving an SSH login the switch's CLI, or None

    # --- read side: called on every inform --------------------------------------------------------------------
    @abc.abstractmethod
    def tick(self):
        """Housekeeping between informs (drift checks, retries). Must not raise."""

    @abc.abstractmethod
    def table(self):
        """The port table: one dict per UniFi port, port_idx 1 first, with the fields a UniFi switch reports
        (up, enable, speed, media, speed_caps, counters, mac_table, STP state, ...). PoE fields are added by the
        agent from poe_status(); a backend leaves them out."""

    def system(self):
        """{"uptime", "cpu", "mem_total", "mem_used"} as far as the switch reports them; what is missing is
        not sent, so the controller shows no figure for it."""
        return {}

    def lldp(self):
        """LLDP neighbours as the inform's lldp_table (chassis_id, local_port_idx, port_id, ...)."""
        return []

    def environment(self):
        """Top-level inform fields read from the switch (general_temperature, has_fan, overheating, ...); a None
        value drops the agent's made-up field. {} keeps them."""
        return {}

    # --- write side ---------------------------------------------------------------------------------------------
    @abc.abstractmethod
    def apply(self, system_cfg):
        """Make the switch run the controller's system_cfg text. True when it does; False when the switch refused
        part of it; None when the push broke off. The agent reports the config's cfgversion only after True, and
        retries otherwise (lifecycle.ConfigApply). A backend with PoE applies the switch.port.N.poe lines here,
        through apply_poe()."""

    def adopted(self):
        """A new adoption: forget anything tied to the previous controller's config."""

    def forgotten(self):
        """The controller forgot the device: its config is no longer kept on the switch (drift repair), which stays
        as it is."""

    def problem(self):
        """Why the agent cannot do its job for this switch right now (unreachable, identity refused), or None. The
        heartbeat carries it and the image's health check fails on it (healthcheck.py)."""
        return None

    def offline(self):
        """True while the switch has been unreachable for so long that its last reading would be a lie: the agent
        then stops informing, and the controller shows the device disconnected, as it would a real one."""
        return False

    def cut_off(self):
        """Why the switch has no way to reach the controller although the agent reaches it (its uplink is down), or
        None. The agent then stops informing, as a real switch with its uplink unplugged would go silent. This is
        not a problem(): the agent is doing its job, and the health check stays good."""
        return None

    def adopt_guard(self, login, url=None):
        """Why an adoption must be refused, or None to allow it. `login` is "factory" or "site" (SSH set-adopt) or
        "inform" (a key in mgmt_cfg); `url` is the inform URL the adoption leaves the agent on."""
        return None

    def reboot(self, reply):
        """The controller's Restart. True when the switch is restarting, False when the backend refused, None when
        there is nothing to restart (the agent then only restarts its reported uptime)."""
        return None

    def withhold(self, names):
        """Stop claiming these features (DEVICE_FEATURES_OFF): the controller then sends nothing for them, and a
        backend leaves the switch's own setting for them alone. Raises ValueError for a feature the backend does
        not claim or cannot leave alone (`optional`)."""
        names = set(names)
        # What the backend honours, even a claim it already dropped because its settings rule it out.
        claims = self.features | type(self).features
        if "igmp-snooping" in names and "igmp-snooping-advanced" in claims:   # the advanced keys need the basic ones
            names.add("igmp-snooping-advanced")
        allowed = claims if self.optional is None else claims & self.optional
        bad = sorted(names - allowed)
        if bad:
            raise ValueError(f"DEVICE_FEATURES_OFF: {', '.join(bad)} cannot be withheld by this backend; it can "
                             f"withhold {', '.join(sorted(allowed)) or 'nothing'}")
        self.features = frozenset(self.features - names)

    # --- controller commands -----------------------------------------------------------------------------------
    def capabilities(self):
        """The inform's capability fields, from features and limits only (capabilities.py)."""
        return capabilities.inform_fields(self.features, **self.limits)

    def command(self, reply):
        """A {"_type": "cmd"} message; runs the hook COMMANDS names for it."""
        dispatch(self, reply)

    def locate(self, on):
        """Light (or stop) the switch's locate LED. The agent reports `locating` itself either way."""
        log.info("locate %s: this switch has no locate LED the agent can drive", "on" if on else "off")

    def power_cycle(self, port):
        """Cut a port's PoE for a moment and restore it. The controller sends it only for a PoE port that powers a
        device (poe_ports(), poe_status())."""
        log.info("power-cycle port %d: no PoE on this switch", port)

    def port_recovery(self, port):
        """Re-enable a port the switch disabled itself (BPDU guard, loop protection): the UI's Re-enable."""
        log.info("port-recovery port %d: not supported by this backend", port)

    def clear_counters(self, port):
        """Zero one port's counters, or every port's when port is None (the UI's Reset Stats)."""
        log.info("clear counters %s: not supported by this backend", port if port is not None else "(all)")

    # --- blocked clients ------------------------------------------------------------------------------------------
    def blocked_sta(self, text, apply=True):
        """The controller's blocked clients, newline-joined MACs, from every setparam. `apply` is False when a config
        comes with it, which will carry the list anyway. Default: blocking is not enforced (and not claimed)."""

    def block_client(self, mac, on):
        """One client blocked (on) or unblocked at the controller (block-sta / unblock-sta)."""
        log.info("%s %s: this backend does not block clients", "block" if on else "unblock", mac)

    # --- PoE ----------------------------------------------------------------------------------------------------
    def poe_ports(self):
        """{port_idx: poe_caps} for every port that can supply PoE (POE_* bits: 802.3af/at/bt, passive 24 V,
        passthrough). {} for a switch without PoE: no port then reports any."""
        return {}

    def poe_budget(self):
        """The power the switch can supply over PoE, in watts (total_max_power); 0 without PoE."""
        return 0

    def poe_status(self):
        """{port_idx: readings} for the PoE ports: poe_mode ("auto", "off", "pasv24", "passthrough"), poe_enable
        (power on the pair now), poe_good (a powered device is drawing), poe_class ("Class 4" or "Unknown"),
        poe_power (W), poe_voltage (V) and poe_current (mA), the last three as decimal strings."""
        return {}

    def set_poe_mode(self, port, mode):
        """Set one PoE port's mode ("auto", "off", "pasv24", "passthrough"); True when the switch took it."""
        log.info("PoE mode %s on port %d: no PoE on this switch", mode, port)
        return False

    def apply_poe(self, cfg_kv):
        """Apply the PoE lines of a parsed system_cfg ({key: value}) through set_poe_mode(), for each port whose
        mode differs from what poe_status() reports. A mode the port cannot do (passive 24 V or passthrough
        without its poe_caps bit) is refused and logged. True when every port runs its mode."""
        caps = self.poe_ports()
        if not caps:
            return True
        running = {p: s.get("poe_mode") for p, s in self.poe_status().items()}
        ok = True
        for port, mode in poe_modes(cfg_kv, caps).items():
            if running.get(port) == mode:
                continue
            need = POE_MODE_NEEDS.get(mode)
            if mode not in POE_MODES.values() or (need and not caps[port] & need):
                log.info("PoE mode %s on port %d: this port cannot do it (poe_caps %d); left as it was", mode, port,
                         caps[port])
                ok = False
            elif not self.set_poe_mode(port, mode):
                ok = False
        return ok


def poe_fields(backend, rows):
    """Overlay the PoE fields on a port table from the backend's PoE hooks; returns the total power drawn (W)."""
    caps = backend.poe_ports()
    status = backend.poe_status() if caps else {}
    used = 0.0
    for row in rows:
        idx = row["port_idx"]
        if idx in caps:
            row.update({"port_poe": True, "poe_caps": caps[idx]})
            row.update(status.get(idx, {}))
            used += float(row.get("poe_power") or 0)
        else:
            for k in ("poe_mode", "poe_enable", "poe_good", "poe_class", "poe_power", "poe_voltage", "poe_current"):
                row.pop(k, None)
            row.update({"port_poe": False, "poe_caps": 0})
    return used
