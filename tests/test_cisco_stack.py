"""The Catalyst presented as a UniFi switch stack (CISCO_STACK=1; docs/cisco.md, "Stacks"), offline. The configs are
shaped like the one a controller sent two 48-port units (docs/protocol.md), the `show switch` and `show power inline`
answers follow Cisco's documented layouts; every value is made up."""
import json
import logging
import os
import re
import tempfile
import unittest
from unittest import mock

from tests.util import fixture  # noqa: F401  (puts agent/ on the path)
from tests.test_seed import FakeController
from tests.test_telemetry import rc_for
import cisco
import cisco_poe
import cisco_stack
import controller_api
import dragoman
import lifecycle
import seed
import settings

PORTS = ("Gi1/0/1-36,Te1/0/37-48,Te1/1/1-4,"
         "Gi2/0/1-36,Te2/0/37-48,Te2/1/1-4")
NAMES = cisco.expand_ports(PORTS)
N = 52
ENV = {"DEVICE_BACKEND": "cisco", "DEVICE_MAC": "02:00:00:00:00:01", "CISCO_HOST": "192.0.2.10", "CISCO_USER": "u",
       "CISCO_PW": "p", "CISCO_PORTS": PORTS, "CISCO_MGIG_PORTS": "Te1/0/37-48,Te2/0/37-48",
       "CISCO_POE_PORTS": "Gi1/0/1-36,Te1/0/37-48,Gi2/0/1-36,Te2/0/37-48", "CISCO_APPLY": "1", "CISCO_STACK": "1",
       "CISCO_UPLINK": "49", "FIRST_PUSH": "apply"}
VLANS = "1    default    active\n30   thirty    active\n40   forty    active\n"
# Each unit has its own VLAN indexes, {index: VLAN id}; unit 2's are in another order than unit 1's.
INDEXES = {1: {1: 1, 2: 30, 3: 40}, 2: {1: 1, 2: 40, 3: 30}}


def switch(second="Ready", mac="0200.0000.0002"):
    return ("Switch/Stack Mac Address : 0200.0000.0001 - Local Mac Address\n"
            "Mac persistency wait time: Indefinite\n"
            "                                             H/W   Current\n"
            "Switch#   Role    Mac Address     Priority Version  State\n"
            "------------------------------------------------------------\n"
            "*1       Active   0200.0000.0001     15     V07     Ready\n"
            + (f" 2       Standby  {mac}     14     V07     {second}\n" if second else ""))


INLINE = """Module   Available     Used     Remaining
          (Watts)     (Watts)    (Watts)
------   ---------   --------   ---------
1            715.0       15.4       699.6
2            350.0       30.0       320.0
Interface Admin  Oper       Power   Device              Class Max
                            (Watts)
--------- ------ ---------- ------- ------------------- ----- ----
Gi1/0/3   auto   on         15.4    Ieee PD             3     30.0
Gi2/0/3   auto   on         30.0    Ieee PD             4     30.0
"""


def config(ports=None, native=None, formed=True, units=(1, 2), extra=""):
    """A stack's system_cfg. `ports` {(unit, port): {key: value}} over the defaults, `native` {(unit, port): VLAN id}
    makes a port an access port."""
    ports, native = ports or {}, native or {}
    lines = ["resolv.host.1.name=lab-stack"] + (["stack.status=enabled"] if formed else [])
    for unit in units:
        p = f"stack.{unit}."
        lines += [p + "switch.jumboframes=disabled", p + "switch.stp.status=enabled",
                  p + "switch.stp.version=rstp", p + "switch.stp.priority=32768"]
        for index, vid in INDEXES[unit].items():
            lines += [f"{p}switch.vlan.{index}.id={vid}", f"{p}switch.vlan.{index}.status=enabled",
                      f"{p}switch.vlan.{index}.mode={'untagged' if vid == 1 else 'tagged'}"]
        for port in range(1, N + 1):
            keys = {"name": f"Port {port}", "opmode": "switch", **({"poe": "auto"} if port <= 48 else {}),
                    **ports.get((unit, port), {})}
            lines += [f"{p}switch.port.{port}.{k}={v}" for k, v in keys.items() if v is not None]
            if (unit, port) in native:
                lines += [f"{p}switch.vlan.{index}.port.{port}.mode="
                          f"{'untagged' if vid == native[unit, port] else 'disabled'}"
                          for index, vid in INDEXES[unit].items()]
    return "\n".join(lines) + "\n" + extra


def block(cmds, name):
    """The lines a command list types on one interface."""
    start = cmds.index(f"interface {name}")
    return [l.strip() for l in cmds[start + 1:cmds.index(" exit", start)]]


G1, G3, G5 = "GigabitEthernet1/0/1", "GigabitEthernet1/0/3", "GigabitEthernet1/0/5"
H1, H3, H5 = "GigabitEthernet2/0/1", "GigabitEthernet2/0/3", "GigabitEthernet2/0/5"


class Base(unittest.TestCase):
    env = ENV

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        patch = mock.patch.dict(os.environ, self.env)
        patch.start()
        self.addCleanup(patch.stop)
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)
        self.answers = {"show switch": switch(), "show vlan brief": VLANS, "show running-config": "",
                        cisco_poe.SHOW: INLINE}
        self.shown, self.pushed = [], []
        self.b = self.backend()

    def backend(self, **env):
        with mock.patch.dict(os.environ, env):
            b = cisco.CiscoBackend(self.dir.name, mac=ENV["DEVICE_MAC"])

        async def show(cmds):
            self.shown += cmds
            return [self.answers.get(c, "") for c in cmds]

        async def push(cmds, late=(), trust=()):
            self.pushed.append(cmds)
            return [], set(), None
        b._show, b._push = show, push
        b.rc = b.tel.rc = rc_for()
        b.rc.replies["Cisco-IOS-XE-spanning-tree-oper:stp-details"] = {}
        b._macs = lambda: {}
        return b

    def apply(self, text):
        self.pushed.clear()
        self.assertIs(self.b.apply(text), True)
        return self.pushed[-1] if self.pushed else []

    def inform(self):
        state = {"authkey": "0" * 32, "cfgversion": "?", "adopted": True, "inform_url": "http://192.0.2.5/inform"}
        with mock.patch.object(dragoman, "STATE_DIR", self.dir.name):
            return dragoman.payload(state, self.b, "192.0.2.20")


class UnitsTest(unittest.TestCase):
    def test_members_and_their_sizes(self):
        self.assertEqual(cisco_stack.unit_sizes(NAMES), [N, N])
        self.assertEqual(cisco_stack.unit_sizes(cisco.expand_ports("Gi1/0/1-2,Gi2/0/1,Gi3/0/1")), [2, 1, 1])

    def test_anything_else_stops_the_agent(self):
        for spec in ("Gi1/0/1-4", "Gi2/0/1,Gi3/0/1", "Gi1/0/1,Gi3/0/1", "Gi2/0/1,Gi1/0/1", "Gi1/0/1,Gi2/0/1,Gi1/0/2",
                     "Gi1/0/1,Gi2/0/1,Gi3/0/1,Gi4/0/1,Gi5/0/1"):
            env = dict(ENV, CISCO_PORTS=spec)
            for key in ("CISCO_MGIG_PORTS", "CISCO_POE_PORTS", "CISCO_UPLINK"):
                del env[key]
            errors = settings.validate(env)[0]
            self.assertEqual(len(errors), 1, spec)
            self.assertIn("CISCO_STACK=1", errors[0])
            self.assertEqual(settings.validate(dict(env, CISCO_STACK="0"))[0], [], spec)
        self.assertEqual(settings.validate(ENV)[0], [])

    def test_show_switch(self):
        read = cisco_stack.parse_switch(switch())
        self.assertEqual(read[2], {"mac": "02:00:00:00:00:02", "present": True})
        self.assertFalse(cisco_stack.parse_switch(switch("Removed"))[2]["present"])
        provisioned = switch(None) + " 2       Member   0000.0000.0000     0               Provisioned\n"
        self.assertFalse(cisco_stack.parse_switch(provisioned)[2]["present"])
        self.assertIsNone(cisco_stack.parse_switch("% Invalid input detected at '^' marker.\n"))


class InformTest(Base):
    def test_port_table_units_and_poe(self):
        self.b.table()
        msg = self.inform()
        self.assertEqual([(r["unit_id"], r["port_idx"]) for r in msg["port_table"]],
                         [(u, i) for u in (1, 2) for i in range(1, N + 1)])
        rows = {(r["unit_id"], r["port_idx"]): r for r in msg["port_table"]}
        for unit, watts in ((1, "15.40"), (2, "30.00")):
            self.assertEqual(rows[unit, 3]["poe_power"], watts)
            self.assertEqual(rows[unit, 37]["media"], "10GE")
            self.assertEqual(rows[unit, 49]["media"], "SFP+")
        one, two = msg["stack_table"]
        self.assertEqual((one["unit_id"], one["mac"], one["serial"]), (1, msg["mac"], msg["serial"]))
        self.assertEqual((two["unit_id"], two["mac"], two["serial"]), (2, "02:00:00:00:00:02", "020000000002"))
        self.assertEqual([(u["total_max_power"], u["poe_power_used"]) for u in (one, two)],
                         [(715, "15.40"), (350, "30.00")])
        self.assertEqual((msg["total_max_power"], msg["poe_power_used"]), (1065, "45.40"))
        switch_caps = msg["switch_caps"]
        self.assertEqual(switch_caps["max_stack_unit"], 4)
        self.assertNotIn("max_aggregate_sessions", switch_caps)
        self.assertNotIn("lacp", self.b.features)
        # The backend's own rows stay numbered through the stack.
        self.assertEqual([r["port_idx"] for r in self.b._rows], list(range(1, 2 * N + 1)))

    def test_lldp_neighbours_name_their_unit(self):
        self.b.table()
        self.b._sys_t = 2 ** 40
        self.b._lldp = [{"local_port_idx": N + 3, "local_port_name": f"Port {N + 3}", "port_id": "eth0"}]
        self.assertEqual(self.inform()["lldp_table"],
                         [{"unit_id": 2, "local_port_idx": 3, "local_port_name": "Port 3", "port_id": "eth0"}])
        self.assertEqual(self.b._lldp[0]["local_port_idx"], N + 3)

    def test_no_inform_until_every_member_has_been_listed(self):
        self.assertTrue(self.b.offline())
        self.answers["show switch"] = switch(None)
        self.b.table()
        self.assertTrue(self.b.offline())
        self.assertIn("member 2", self.b.problem())
        self.answers["show switch"], self.b._stp_t = switch(), 0
        self.b.table()
        self.assertFalse(self.b.offline())
        # The MAC is kept, so a restart while the member is away still has its identity.
        self.answers["show switch"] = switch("Removed", "0000.0000.0000")
        self.b = self.backend()
        self.b.table()
        self.assertFalse(self.b.offline())
        self.assertEqual(self.inform()["stack_table"][1]["mac"], "02:00:00:00:00:02")


class ApplyTest(Base):
    def test_a_captured_shape_writes_a_port_of_each_member(self):
        cmds = self.apply(config(native={(1, 5): 30, (2, 5): 40}, ports={(1, 5): {"poe": "shutdown"}}))
        self.assertIn("switchport access vlan 30", block(cmds, G5))
        self.assertIn("switchport access vlan 40", block(cmds, H5))
        self.assertIn("power inline never", block(cmds, G5))
        self.assertIn("power inline auto", block(cmds, H5))
        self.assertIn("hostname lab-stack", cmds)

    def test_each_unit_has_its_own_settings(self):
        cmds = self.apply(config({(1, 3): {"name": "first"}, (2, 3): {"name": "second", "status": "disabled"}}))
        self.assertIn("description first", block(cmds, G3))
        self.assertIn("no shutdown", block(cmds, G3))
        self.assertIn("description second", block(cmds, H3))
        self.assertIn("shutdown", block(cmds, H3))

    def test_vlans_are_matched_by_id_not_index(self):
        cfg = self.b._parse(config(native={(1, 5): 30, (2, 5): 30}))
        self.assertEqual(cisco.port_vlans(cfg, 5), (30, []))
        self.assertEqual(cisco.port_vlans(cfg, N + 5), (30, []))
        self.assertEqual(cisco.port_vlans(cfg, N + 6), (1, [30, 40]))

    def test_device_wide_settings_come_from_unit_1(self):
        text = config(extra="stack.2.switch.jumboframes=enabled\nstack.2.switch.vlan.2.igmp_snooping=true\n")
        cfg = self.b._parse(text)
        self.assertEqual(cfg["site"]["jumbo"], "disabled")
        notes = "\n".join(cfg["notes"])
        self.assertIn("unit 2 differs in device-wide settings (switch.jumboframes)", notes)
        self.assertIn("unit 2 differs in VLAN 40's igmp_snooping", notes)

    def test_multicast_router_ports_are_numbered_within_their_unit(self):
        text = config(extra="stack.1.switch.vlan.2.igmp_snooping=true\n"
                            "stack.2.switch.vlan.3.igmp_snooping=true\n"
                            "stack.2.switch.vlan.3.igmp_mroute_port.1=3\n")
        cmds = self.apply(text)
        self.assertIn("ip igmp snooping vlan 30 mrouter interface Gi2/0/3", cmds)

    def test_a_missing_poe_line_leaves_the_port_powered_as_it_is(self):
        cmds = self.apply(config({(2, 8): {"poe": None}}))
        self.assertFalse([l for l in block(cmds, "GigabitEthernet2/0/8") if "power inline" in l])

    def test_aggregated_ports_are_left_alone(self):
        lag = {"opmode": "aggregate", "lag": "1"}
        # The same lag number on both units must never make one channel, and a channel the agent made before is kept.
        self.b._write_record({"Port-channel1": ["switchport mode access"]})
        self.answers["show running-config"] = "interface Port-channel1\n switchport mode access\n!\n"
        cmds = self.apply(config({(1, 5): lag, (1, 6): lag, (2, 5): lag}))
        for name in (G5, "GigabitEthernet1/0/6", H5):
            self.assertNotIn(f"interface {name}", cmds)
        self.assertFalse([l for l in cmds if "channel" in l.lower() or "lacp" in l], cmds)
        self.assertNotIn("no policy-map unifi-egress-port5", cmds)
        self.assertIn(f"interface {H1}", cmds)
        self.assertIn("Port-channel1", self.b._applied())

    def test_an_aggregated_port_keeps_its_multicast_router_line_and_mirror_session(self):
        snooping = ("stack.1.switch.vlan.2.igmp_snooping=true\nstack.2.switch.vlan.3.igmp_snooping=true\n"
                    "stack.2.switch.vlan.3.igmp_mroute_port.1=5\nstack.2.switch.vlan.3.igmp_mroute_port.2=7\n")
        mirror = {"opmode": "mirror", "mirror_port": "9"}
        self.apply(config({(2, 5): mirror}, extra=snooping))
        session = N + 5
        self.answers["show running-config"] = (
            "ip igmp snooping vlan 30 mrouter interface Gi2/0/5\n"
            "ip igmp snooping vlan 30 mrouter interface Gi2/0/7\n"
            f"monitor session {session} source interface Gi2/0/9\n"
            f"monitor session {session} destination interface Gi2/0/5\n"
            f"interface {H5}\n!\ninterface GigabitEthernet2/0/7\n!\n")
        cmds = self.apply(config({(2, 5): {"opmode": "aggregate", "lag": "1"}}, extra=snooping))
        self.assertFalse([l for l in cmds if "Gi2/0/5" in l or H5 in l or f"monitor session {session}" in l], cmds)

    def test_a_channel_on_the_switch_is_left_alone(self):
        self.answers["show running-config"] = f"interface {H5}\n channel-group 3 mode active\n!\n"
        cmds = self.apply(config())
        self.assertNotIn(f"interface {H5}", cmds)
        self.assertNotIn(" no channel-group", cmds)
        self.assertIn(f"interface {G5}", cmds)
        self.b.first._held = False
        self.pushed.clear()
        self.b.verify()
        self.assertFalse([l for cmds in self.pushed for l in cmds if "channel" in l or l == f"interface {H5}"])

    def test_snooping_is_not_touched_when_the_uplink_is_left_alone(self):
        lag = {"opmode": "aggregate", "lag": "1"}
        cmds = self.apply(config({(1, 49): lag}, extra="stack.1.switch.dhcp_snoop.status=enabled\n"))
        self.assertFalse([l for l in cmds if "dhcp snooping" in l], cmds)

    def test_mirroring_stays_inside_a_unit(self):
        mirror = {"opmode": "mirror", "mirror_port": "9"}
        cmds = self.apply(config({(2, 10): mirror}))
        self.assertIn(f"monitor session {N + 10} source interface GigabitEthernet2/0/9 both", cmds)
        self.assertIn(f"monitor session {N + 10} destination interface GigabitEthernet2/0/10", cmds)
        # A source outside the destination's unit is refused.
        self.b = self.backend()
        os.remove(self.b.applied_file)
        text = config({(1, 10): {"opmode": "mirror", "mirror_port": str(N + 3)}})
        self.assertFalse([l for l in self.apply(text) if l.startswith("monitor session")])

    def test_a_destination_past_the_session_numbers_takes_a_spare_one(self):
        mirror = {"opmode": "mirror", "mirror_port": "9"}
        cmds = self.apply(config({(1, 16): mirror, (2, 14): mirror, (2, 20): mirror}))
        for session, name in ((16, "GigabitEthernet1/0/16"), (N + 14, "GigabitEthernet2/0/14"),
                              (65, "GigabitEthernet2/0/20")):   # 66 is unit 2 port 14's own
            self.assertIn(f"monitor session {session} destination interface {name}", cmds)


def session(number, destination, source="Gi2/0/9"):
    """A SPAN session as the running config shows it."""
    return (f"monitor session {number} source interface {source}\n"
            f"monitor session {number} destination interface {destination}\n")


MIRROR = {"opmode": "mirror", "mirror_port": "9"}
LAG = {"opmode": "aggregate", "lag": "1"}


class KeptSessionTest(Base):
    def monitor(self, cmds):
        return [l for l in cmds if "monitor session" in l]

    def built(self, cmds, number, destination):
        self.assertIn(f"monitor session {number} destination interface {destination}", cmds)

    def untouched(self, cmds, number):
        self.assertFalse([l for l in cmds if re.search(rf"monitor session {number}\b", l)], cmds)

    def echo(self, extra=""):
        """The running config after the last push: what was recorded, and `extra`."""
        lines = []
        for key, block_lines in self.b._applied().items():
            if key in ("monitor", "late"):
                continue
            if cisco.drift.is_interface(key):
                lines += [f"interface {key}"] + [f" {l}" for l in block_lines] + ["!"]
            else:
                lines += block_lines
        return "\n".join(lines) + "\n" + extra

    def test_a_mirror_does_not_take_the_number_of_a_kept_session(self):
        # (the kept session, its destination, the port the controller aggregates, the new destination, its number)
        for number, kept, port, new, want in ((66, "Gi2/0/20", (2, 20), (2, 21), 65),
                                              (66, "Gi2/0/14", (2, 14), (2, 21), 65),
                                              (1, "Gi2/0/5", (2, 5), (1, 1), 66)):
            with self.subTest(kept=kept):
                self.b = self.backend()
                self.answers["show running-config"] = session(number, kept)
                cmds = self.apply(config({port: LAG, new: MIRROR}))
                self.untouched(cmds, number)
                self.built(cmds, want, f"GigabitEthernet{new[0]}/0/{new[1]}")

    def test_a_missing_members_session_keeps_its_number(self):
        self.answers["show switch"] = switch()
        self.apply(config())
        self.answers["show switch"] = switch("Removed")
        self.answers["show running-config"] = session(1, "Gi2/0/5")
        cmds = self.apply(config({(1, 1): MIRROR}))
        self.untouched(cmds, 1)
        self.built(cmds, 66, G1)

    def test_settled_once_the_other_number_is_built(self):
        text = config({(2, 5): LAG, (1, 1): MIRROR})
        kept = session(1, "Gi2/0/5")
        self.answers["show running-config"] = kept
        self.built(self.apply(text), 66, G1)
        self.answers["show running-config"] = self.echo(kept + session(66, "Gi1/0/1", "Gi1/0/9"))
        self.assertEqual(self.apply(text), [])
        self.b.verify()
        self.assertEqual(self.pushed, [])

    def test_no_number_left(self):
        self.apply(config())
        self.answers["show switch"] = switch("Removed")
        self.answers["show running-config"] = "".join(session(n, "Gi2/0/5") for n in range(1, 67))
        logging.disable(logging.NOTSET)
        with self.assertLogs(level="INFO") as logs:
            cmds = self.apply(config({(1, 1): MIRROR}))
        self.assertEqual(self.monitor(cmds), [])
        self.assertIn("port 1: no SPAN session number left; mirror not translated", "\n".join(logs.output))

    def test_a_kept_session_the_agent_made_is_removed_once_unwanted(self):
        self.apply(config({(2, 5): MIRROR}))
        self.answers["show running-config"] = session(N + 5, "Gi2/0/5")
        for _ in range(2):
            self.assertEqual(self.monitor(self.apply(config({(2, 5): LAG}))), [])
            self.assertEqual(len(self.b._applied()["monitor"]), 2)
        self.assertIn(f"no monitor session {N + 5}", self.apply(config()))
        self.assertEqual(self.b._applied()["monitor"], [])

    def test_a_kept_session_made_by_hand_stays(self):
        self.answers["show running-config"] = session(N + 5, "Gi2/0/5")
        self.apply(config({(2, 5): LAG}))
        self.assertEqual(self.b._applied()["monitor"], [])
        self.assertEqual(self.monitor(self.apply(config())), [])

    def test_a_mirror_dropped_while_its_member_is_missing_goes_when_it_returns(self):
        shown = session(N + 5, "Gi2/0/5")
        for while_missing in (shown, ""):   # IOS may or may not show the absent member's session
            with self.subTest(shown=bool(while_missing)):
                self.answers["show switch"], self.answers["show running-config"] = switch(), ""
                self.b = self.backend()
                self.apply(config({(2, 5): MIRROR}))
                self.answers["show switch"] = switch("Removed")
                self.answers["show running-config"] = while_missing
                self.assertEqual(self.monitor(self.apply(config())), [])
                self.answers["show switch"], self.b._stp_t = switch(), 0
                self.answers["show running-config"] = shown
                self.b.table()
                self.pushed.clear()
                self.b.tick()
                self.assertIn(f"no monitor session {N + 5}", self.pushed[-1])


class GuardTest(Base):
    def test_no_command_without_a_formed_stack_of_every_unit(self):
        only_vlans = "".join(l for l in config().splitlines(True) if not l.startswith("stack.2.switch.port."))
        for text in (config(formed=False), config(units=(1,)), only_vlans, "switch.port.1.name=x\n"):
            self.b._cfg = config()
            self.assertIs(self.b.apply(text), True)
            self.assertIsNone(self.b._cfg)
            self.b._reapply = False
            self.b._blocked_changed()
        self.assertEqual((self.shown, self.pushed), ([], []))

    def test_nothing_is_written_until_show_switch_reads(self):
        self.answers["show switch"] = "% Invalid input detected at '^' marker."
        self.assertIsNone(self.b.apply(config()))
        self.assertEqual(self.pushed, [])


class MissingMemberTest(Base):
    def setUp(self):
        super().setUp()
        self.apply(config())
        self.answers["show switch"] = switch("Removed")

    def test_rows_stay_down_and_nothing_is_written_until_it_returns(self):
        cmds = self.apply(config({(1, 1): {"name": "a"}, (2, 1): {"name": "b"}}))
        self.assertIn(f"interface {G1}", cmds)
        self.assertFalse([l for l in cmds if "2/0/" in l or "2/1/" in l], cmds)
        self.b.table()
        msg = self.inform()
        self.assertEqual(len(msg["port_table"]), 2 * N)
        self.assertFalse(any(r["up"] for r in msg["port_table"] if r["unit_id"] == 2))
        self.assertEqual(msg["stack_table"][1]["total_max_power"], 0)
        self.answers["show switch"], self.b._stp_t = switch(), 0
        self.b.table()
        self.assertTrue(self.b._reapply)
        self.pushed.clear()
        self.b.tick()
        self.assertIn(f"interface {H1}", self.pushed[-1])

    def test_commands_for_its_ports_are_not_sent(self):
        self.apply(config())
        self.b.cmd.command = mock.Mock()
        with mock.patch.object(cisco, "dispatch") as sent:
            self.b.command({"cmd": "power-cycle", "port": 3, "unit_id": 2})
        sent.assert_not_called()

    def test_the_first_push_stays_held(self):
        self.b.first._held, self.b.first.policy = True, "hold"
        self.b._read_running()
        self.pushed.clear()
        with mock.patch.object(cisco.cisco_seed, "blocking", return_value={}):
            self.assertEqual(self.b.apply(config()), lifecycle.HELD)
        self.assertTrue(self.b.first.held)
        self.assertEqual(self.pushed, [])


class CommandTest(Base):
    def test_unit_id_picks_the_member(self):
        self.b.table()
        for reply, want in (({"port": 3, "unit_id": 2}, N + 3), ({"port": 3, "unit_id": 1}, 3), ({"port_idx": 3, "unit_id": 1}, 3)):
            with mock.patch.object(self.b.cmd, "power_cycle") as cycle:
                self.b.command({"cmd": "power-cycle", **reply})
            cycle.assert_called_once_with(want)
        for reply in ({"port": 3, "unit_id": 3}, {"port": N + 1}, {"port": 1, "unit_id": "x"}):
            with mock.patch.object(self.b.cmd, "power_cycle") as cycle:
                self.b.command({"cmd": "power-cycle", **reply})
            cycle.assert_not_called()

    def test_a_port_command_without_unit_id_sends_nothing(self):
        # No config applied, no port table read: unit 1 must not be assumed.
        for cmd, hook in (("power-cycle", "power_cycle"), ("port-recovery", "port_recovery"),
                          ("clear-counters", "clear_counters")):
            for reply in ({"port": 3}, {"port_idx": 3}, {"port": 3, "unit_id": None}):
                with mock.patch.object(self.b.cmd, hook) as sent:
                    self.b.command({"cmd": cmd, **reply})
                sent.assert_not_called()
            for unit, want in ((1, 3), (2, N + 3)):
                with mock.patch.object(self.b, "_missing_ports", return_value=frozenset()), \
                        mock.patch.object(self.b.cmd, hook) as sent:
                    self.b.command({"cmd": cmd, "port": 3, "unit_id": unit})
                sent.assert_called_once_with(want)
        self.assertEqual(self.pushed, [])


class OobController(FakeController):
    """Refuses the first write as a model with an out-of-band port does."""

    error = "PUT rest/device/d1: HTTP 400 api.err.OobPortNotSupported"

    def __init__(self, record):
        super().__init__(record)
        self.tries = []

    def update_device(self, device_id, fields):
        self.tries.append(fields)
        if "oob_port_config" not in fields:
            raise controller_api.APIError(self.error)
        super().update_device(device_id, fields)


class SeedTest(Base):
    env = dict(ENV, FIRST_PUSH="hold")

    def record(self, overrides=()):
        return {"mac": ENV["DEVICE_MAC"], "_id": "d1", "adopted": True, "port_overrides": list(overrides)}

    def test_the_same_port_number_on_both_units(self):
        self.answers["show running-config"] = (f"interface {G3}\n description one\n!\n"
                                               f"interface {H3}\n description two\n!\n")
        controller = FakeController(self.record([{"port_idx": 3, "name": "no unit"},
                                                 {"port_idx": 4, "unit_id": 2, "poe_mode": "off"}]))
        self.b.seeder = seed.Seeder(controller, ENV["DEVICE_MAC"])
        self.assertEqual(self.b.apply(config()), lifecycle.HELD)
        overrides = controller.puts[0]["port_overrides"]
        self.assertTrue(all("unit_id" in o for o in overrides if o.get("name") != "no unit"))
        found = {(o.get("unit_id"), o["port_idx"]): o.get("name") for o in overrides}
        self.assertEqual((found[1, 3], found[2, 3], found[None, 3]), ("one", "two", "no unit"))
        self.assertEqual(found[2, 4], None)
        self.assertEqual(self.pushed, [])

    def test_the_other_units_entry_is_not_touched(self):
        other = {"port_idx": 3, "unit_id": 2, "name": "keep"}
        merged, changed = seed.merged([other], {3: {"name": "mine"}}, lambda n: (1, n))
        self.assertEqual(merged, [{"port_idx": 3, "unit_id": 1, "name": "mine"}, other])
        self.assertEqual(changed, [3])

    def test_an_out_of_band_port_is_answered_once_with_an_empty_config(self):
        controller = OobController(self.record())
        done, _ = seed.Seeder(controller, ENV["DEVICE_MAC"]).seed({N + 3: seed.port_state(name="x")},
                                                                  place=self.b.place)
        self.assertEqual(done, ["ports 2/3"])
        self.assertEqual(len(controller.tries), 2)
        self.assertEqual(controller.puts[0]["oob_port_config"], [])
        for error, place in (("PUT rest/device/d1: HTTP 400 api.err.Invalid", self.b.place),
                             (OobController.error, None)):
            controller = OobController(self.record())
            controller.error = error
            with self.assertRaises(controller_api.APIError):
                seed.Seeder(controller, ENV["DEVICE_MAC"]).seed({3: seed.port_state(name="x")}, place=place)
            self.assertEqual(len(controller.tries), 1)


class OffTest(Base):
    env = dict(ENV, CISCO_STACK="0")

    def test_no_stack_fields_reads_or_numbering(self):
        self.b.table()
        msg = self.inform()
        self.assertNotIn("stack_table", msg)
        self.assertNotIn("unit_id", json.dumps(msg["port_table"]))
        self.assertNotIn("show switch", self.shown)
        self.assertIn("lacp", self.b.features)
        self.assertFalse(self.b.offline())


if __name__ == "__main__":
    unittest.main()
