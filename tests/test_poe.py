"""PoE on the Catalyst (agent/cisco_poe.py), offline. The `show power inline` fixture follows the layout of Cisco's
Catalyst 3850 command reference (IOS-XE 16.12) with made-up values; it is not from a switch."""
import json
import logging
import os
import tempfile
import time
import unittest
from unittest import mock

import asyncssh

from tests.util import fixture
from tests.test_cmdssh import Loop, _AnyLogin
from tests.test_drift import FakeIOS
from tests.test_seed import FakeController
from tests.test_telemetry import rc_for
import cisco
import cisco_drift as drift
import cisco_poe
import cisco_seed
import dragoman
import lifecycle
import seed
import settings

PORTS = "Gi1/0/1-4,Te2/0/47-48"
NAMES = cisco.expand_ports(PORTS)
G1, G2, G3, G4, T47, T48 = NAMES
ENV = {"DEVICE_BACKEND": "cisco", "DEVICE_MAC": "02:00:00:00:00:01", "CISCO_HOST": "127.0.0.1", "CISCO_USER": "u",
       "CISCO_PW": "p", "CISCO_PORTS": PORTS, "CISCO_POE_PORTS": PORTS, "CISCO_APPLY": "1", "CISCO_UPLINK": "6",
       "FIRST_PUSH": "apply"}
VLANS = "1    default    active\n"
OUTPUT = fixture("show_power_inline_stack.txt")


def cfg(**modes):
    """A controller config with switch.port.N.poe lines: cfg(p1="shutdown")."""
    return "".join(f"switch.port.{p[1:]}.poe={m}\n" for p, m in modes.items())


def render(text, poe=frozenset(NAMES)):
    return cisco.render(cisco.parse_cfg(text), NAMES, poe=poe)


def running(**blocks):
    return "".join(f"interface {NAMES[int(p[1:]) - 1]}\n" + "".join(f" {l}\n" for l in lines) + "!\n"
                   for p, lines in blocks.items())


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

    def backend(self, **env):
        with mock.patch.dict(os.environ, env):
            return cisco.CiscoBackend(self.dir.name, mac=ENV["DEVICE_MAC"])


class ParseTest(unittest.TestCase):
    def test_two_member_stack(self):
        ports, available = cisco_poe.parse_inline(OUTPUT)
        self.assertEqual(available, {1: 1440.0, 2: 720.0})
        self.assertEqual(set(ports), set(NAMES))
        got = {n: cisco_poe.status(r) for n, r in ports.items()}
        powered = {"poe_mode": "auto", "poe_enable": True, "poe_good": True, "poe_class": "Class 3",
                   "poe_power": "15.40"}
        dark = {"poe_mode": "auto", "poe_enable": False, "poe_good": False, "poe_class": "Unknown",
                "poe_power": "0.00"}
        self.assertEqual(got[G1], powered)
        self.assertEqual(got[G2], dark)                          # idle
        self.assertEqual(got[G3], dict(dark, poe_mode="off"))
        self.assertEqual(got[G4], dark)                          # faulty
        self.assertEqual(got[T47], dark)                         # denied: the 4.0 W shown is not drawn
        self.assertEqual(got[T48], dict(powered, poe_class="Class 4", poe_power="60.00"))   # static is auto
        self.assertEqual(ports[T47]["oper"], "power-deny")

    def test_budget_counts_only_the_members_with_poe_ports(self):
        _, available = cisco_poe.parse_inline(OUTPUT)
        self.assertEqual(cisco_poe.budget(available, [1, 2]), 2160)
        self.assertEqual(cisco_poe.budget(available, [2]), 720)
        self.assertEqual(cisco_poe.budget(available, []), 0)

    def test_refused_or_unreadable_output(self):
        for text in (None, "", "                  ^\n% Invalid input detected at '^' marker.\n",
                     "Module   Available     Used     Remaining\n1             n/a        n/a         n/a\n"):
            self.assertIsNone(cisco_poe.parse_inline(text), text)


class SettingsTest(unittest.TestCase):
    def test_subset_of_the_port_map(self):
        for value in ("", PORTS, "Gi1/0/1,Te2/0/48"):
            self.assertEqual(settings.validate(dict(ENV, CISCO_POE_PORTS=value))[0], [], value)
        for value, why in (("Gi1/0/5", "is not in CISCO_PORTS"), ("Gi1/0/4-1", "runs backwards"),
                           ("Po1", "bad port spec")):
            errors = settings.validate(dict(ENV, CISCO_POE_PORTS=value))[0]
            self.assertEqual(len(errors), 1, value)
            self.assertTrue(errors[0].startswith("CISCO_POE_PORTS="), errors[0])
            self.assertIn(why, errors[0])


class UnsetTest(Base):
    env = {k: v for k, v in ENV.items() if k != "CISCO_POE_PORTS"}

    def test_nothing_is_written_claimed_or_read(self):
        text = cfg(p1="shutdown", p2="auto", p3="passive24v")
        desired, notes = render(text, frozenset())
        self.assertEqual((desired, notes), cisco.render(cisco.parse_cfg(""), NAMES))
        self.assertFalse([l for block in desired.values() for l in block if "power inline" in l])
        b = self.backend()
        self.assertEqual((b.poe_ports(), b.poe_budget(), b.poe_status()), ({}, 0, {}))
        b.rc = mock.Mock(**{"get.side_effect": OSError("none")})
        sent = []

        async def show(cmds):
            sent.extend(cmds)
            return [""] * len(cmds)
        b._show = show
        b._stp_ports()
        self.assertTrue(sent)
        self.assertNotIn(cisco_poe.SHOW, sent)


class RenderDriftTest(unittest.TestCase):
    def diff(self, text, live, record=None, restoring=None):
        desired = render(text)[0]
        desired, _ = cisco_poe.settle(desired, drift.parse_running(live)[1], record or {}, restoring or {}, NAMES)
        found = drift.diff(desired, live, VLANS)
        return desired, [str(d) for d in found.get(G1, []) if "power inline" in d]

    def test_off_and_back_to_auto(self):
        self.assertIn("power inline never", render(cfg(p1="shutdown"))[0][G1])
        self.assertIn("power inline auto", render(cfg(p1="auto"))[0][G1])
        self.assertEqual(self.diff(cfg(p1="shutdown"), running(p1=[]))[1],
                         ["power inline: switch has the IOS default, wanted never"])
        record = {G1: ["power inline never"]}
        self.assertEqual(self.diff(cfg(p1="auto"), running(p1=["power inline never"]), record)[1],
                         ["power inline: switch has never, wanted the IOS default"])
        self.assertEqual(self.diff(cfg(p1="shutdown"), running(p1=["power inline never"]))[1], [])

    def test_a_missing_line_is_auto(self):
        self.assertEqual(self.diff(cfg(p1="auto"), running(p1=[]))[1], [])

    def test_hand_made_static_and_limit_satisfy_auto(self):
        for line in ("power inline static", "power inline static max 30000", "power inline auto max 15400"):
            desired, found = self.diff(cfg(p1="auto") + "switch.port.1.name=camera\n", running(p1=[line]))
            self.assertEqual(found, [], line)
            self.assertIn(line, desired[G1])
            # The block is pushed for another difference: the hand-made line is not typed again.
            live = running(p1=[line])
            base = drift.live_base(desired, live, VLANS, {})
            sent = cisco.commands(desired, base)
            self.assertIn(f"interface {G1}", sent)
            self.assertFalse([l for l in sent if "power inline" in l], sent)
        # UniFi's off does replace them.
        self.assertTrue(self.diff(cfg(p1="shutdown"), running(p1=["power inline static"]))[1])

    def test_a_hand_change_is_put_back(self):
        desired, found = self.diff(cfg(p1="auto"), running(p1=["power inline never"]), {G1: ["power inline auto"]})
        self.assertTrue(found)
        base = drift.repair_base(desired, {G1: found}, drift.parse_running(running(p1=["power inline never"]))[1])
        self.assertIn(" power inline auto", cisco.commands(desired, base))

    def test_a_port_the_agent_never_set_stays_off(self):
        desired, found = self.diff(cfg(p1="auto"), running(p1=["power inline never"]), {G1: ["no description"]})
        self.assertEqual(found, [])
        self.assertFalse([l for l in desired[G1] if "power inline" in l])

    def test_no_poe_key_writes_nothing(self):
        self.assertFalse([l for l in render("")[0][G1] if "power inline" in l])

    def test_passive_and_passthrough_are_refused(self):
        desired, notes = render(cfg(p1="passive24v", p2="passthrough"))
        self.assertFalse([l for n in (G1, G2) for l in desired[n] if "power inline" in l])
        self.assertEqual(len([n for n in notes if "PoE mode" in n and "refused" in n]), 2, notes)

    def test_other_power_inline_lines_do_not_set_the_mode(self):
        self.assertIsNone(cisco_poe.mode_line(["power inline police", "power inline port priority high"]))


class SeedTest(Base):
    env = dict(ENV, FIRST_PUSH="hold")

    def test_a_port_switched_off_by_hand_holds_and_seeds_off(self):
        b = self.backend()
        live = running(p1=["power inline never"], p2=[], p3=[], p4=[], p5=[], p6=[])
        b._read_running = lambda: (live, VLANS)
        controller = FakeController({"mac": ENV["DEVICE_MAC"], "_id": "d1", "adopted": True, "port_overrides": []})
        b.seeder = seed.Seeder(controller, ENV["DEVICE_MAC"])
        b._send = mock.Mock()
        text = cfg(**{f"p{i}": "auto" for i in range(1, 7)})
        self.assertEqual(b.apply(text), lifecycle.HELD)
        b._send.assert_not_called()
        self.assertTrue(b.first.held)
        overrides = {o["port_idx"]: o for o in controller.puts[0]["port_overrides"]}
        self.assertEqual(overrides[1]["poe_mode"], "off")

    def test_the_difference_is_blocking(self):
        found = drift.diff(render(cfg(p1="auto"))[0], running(p1=["power inline never"]), VLANS)
        self.assertTrue(any("power inline" in d for d in cisco_seed.blocking(found, {1})[G1]))

    def test_port_state(self):
        for lines, want in (([], "auto"), (["power inline never"], "off"), (["power inline static"], "auto"),
                            (["power inline auto max 15400"], "auto")):
            self.assertEqual(cisco_seed.port_state(lines, poe=True)[0]["poe"], want, lines)
        self.assertIsNone(cisco_seed.port_state(["power inline never"])[0]["poe"])

    def test_override_of_a_shut_port_and_of_a_port_without_poe(self):
        self.assertEqual(seed.override(seed.port_state(enabled=False, poe="off"), {})[0]["poe_mode"], "off")
        self.assertNotIn("poe_mode", seed.override(seed.port_state(), {1: "n1"})[0])


class InformTest(Base):
    def test_budget_and_power_used(self):
        b = self.backend()
        b.rc = b.tel.rc = rc_for()
        b.rc.replies["Cisco-IOS-XE-spanning-tree-oper:stp-details"] = {}
        b._macs = lambda: {}

        async def show(cmds):
            return [OUTPUT if c == cisco_poe.SHOW else "" for c in cmds]
        b._show = show
        state = {"authkey": "0" * 32, "cfgversion": "?", "adopted": True, "inform_url": "http://192.0.2.5/inform"}
        with mock.patch.object(dragoman, "STATE_DIR", self.dir.name):
            body = dragoman.payload(state, b, "192.0.2.10")
        self.assertEqual((body["total_max_power"], body["poe_power_used"]), (2160, "75.40"))
        row = body["port_table"][0]
        self.assertEqual((row["port_poe"], row["poe_caps"], row["poe_mode"], row["poe_class"]),
                         (True, 3, "auto", "Class 3"))
        self.assertNotIn("poe_voltage", row)
        self.assertNotIn("poe_current", row)
        # A read IOS refuses keeps the last answer.
        b._stp_t = 0

        async def refused(cmds):
            return ["% Invalid input detected at '^' marker."] * len(cmds)
        b._show = refused
        b._stp_ports()
        self.assertEqual(b.poe_budget(), 2160)
        self.assertEqual(b.poe_status()[1]["poe_power"], "15.40")


class FakeSwitch:
    """An IOS CLI that keeps each port's `power inline` line. `drop_after_never`: the session ends right after IOS
    took `never`. `refuse_restores`: this many restoring lines end their session without being taken."""

    def __init__(self):
        self.lines = {n: [] for n in NAMES}
        self.typed = []   # (session number, config line)
        self.sessions, self.drop_after_never, self.refuse_restores = 0, False, 0

    async def start(self):
        self.server = await asyncssh.listen(
            "127.0.0.1", 0, server_host_keys=[asyncssh.generate_private_key("ssh-ed25519")],
            process_factory=self.handle, encoding="utf-8", line_editor=False, server_factory=_AnyLogin)
        self.port = self.server.sockets[0].getsockname()[1]

    async def handle(self, process):
        self.sessions += 1
        session, mode, intf, buf = self.sessions, "", None, ""
        process.stdout.write("\r\nsw#")
        while ch := await process.stdin.read(1):
            if ch not in "\r\n":
                buf += ch
                continue
            line, buf, out = buf.strip(), "", ""
            if line.startswith("show running-config interface "):
                name = line.split()[-1]
                out = "\r\n".join(["Building configuration...", "!", f"interface {name}",
                                   *[f" {l}" for l in self.lines[name]], "end"])
            elif line == "configure terminal":
                mode = "(config)"
            elif line.startswith("interface "):
                mode, intf = "(config-if)", line.split()[1]
            elif line == "end":
                mode = ""
            elif line.startswith("power inline "):
                if line != "power inline never" and self.refuse_restores:
                    self.refuse_restores -= 1
                    process.exit(1)
                    return
                self.typed.append((session, line))
                self.lines[intf] = [] if line == "power inline auto" else [line]
                if line == "power inline never" and self.drop_after_never:
                    process.exit(1)
                    return
            process.stdout.write(line + "\r\n" + (out + "\r\n" if out else "") + f"sw{mode}#")


class PowerCycleTest(Base):
    def setUp(self):
        super().setUp()
        self.loop = Loop()
        self.addCleanup(self.loop.close)
        self.switch = FakeSwitch()
        self.loop.run(self.switch.start())
        self.addCleanup(self.loop.stop, self.switch.server)
        self.b = self.ready(self.backend())

    def ready(self, b):
        b.cmd.ssh_port = self.switch.port
        b.cmd.pause = b.cmd.restore_pause = 0.01
        b._poe, b._poe_available = cisco_poe.parse_inline(OUTPUT)
        b._rows = [{"port_idx": i, "is_uplink": i == 6, "enable": True} for i in range(1, 7)]
        return b

    def cycle(self, port=1):
        self.b.command({"cmd": "power-cycle", "port": port})

    def saved(self):
        try:
            with open(os.path.join(self.dir.name, "cisco-powercycle.json")) as fh:
                return json.load(fh)
        except FileNotFoundError:
            return {}

    def test_the_exact_line_is_restored_in_a_session_of_its_own(self):
        for line in ("power inline static max 30000", "power inline auto max 15400", None):
            self.switch.lines[G1], self.switch.typed = [line] if line else [], []
            self.cycle()
            (off, never), (on, restored) = self.switch.typed
            self.assertEqual((never, restored), ("power inline never", line or "power inline auto"))
            self.assertNotEqual(off, on)
            self.assertEqual(self.switch.lines[G1], [line] if line else [])
            self.assertEqual(self.saved(), {})

    def test_refusals(self):
        self.cycle(6)                                    # the uplink
        self.cycle(3)                                    # PoE off
        self.b.apply_enabled = False
        self.cycle()                                     # dry run
        self.b.apply_enabled = True
        rows, self.b._rows = self.b._rows, None
        self.cycle()                                     # no port table yet
        self.b._rows = rows
        self.b._poe = {}
        self.cycle()                                     # no PoE reading yet
        self.assertEqual((self.switch.sessions, self.switch.typed), (0, []))

    def test_off_on_the_switch_but_not_yet_in_the_reading(self):
        self.switch.lines[G1] = ["power inline never"]
        self.cycle()
        self.assertEqual(self.switch.typed, [])

    def test_a_session_dropped_between_off_and_on(self):
        self.switch.lines[G1] = ["power inline static"]
        self.switch.drop_after_never = True
        self.cycle()
        self.assertEqual(self.switch.lines[G1], ["power inline static"])
        self.assertEqual(self.saved(), {})

    def test_a_failed_restore_is_retried_and_survives_a_restart(self):
        self.switch.lines[G1] = ["power inline static"]
        self.switch.refuse_restores = 4
        self.cycle()
        self.assertEqual(self.switch.lines[G1], ["power inline never"])
        self.assertEqual(self.saved(), {G1: "power inline static"})
        sessions = self.switch.sessions
        self.cycle()                                     # refused while a restore is owed
        self.b.tick()                                    # not before the retry is due
        self.assertEqual(self.switch.sessions, sessions)
        b = self.ready(self.backend())                   # a restart
        b.tick()                                         # fails once more
        self.assertEqual(self.saved(), {G1: "power inline static"})
        b.cmd.restore_at = time.time() - 1
        b.tick()
        self.assertEqual(self.switch.lines[G1], ["power inline static"])
        self.assertEqual(self.saved(), {})

    def test_a_retry_leaves_a_powered_port_alone(self):
        self.b.cmd._save_restoring({G1: "power inline static"})
        self.b.tick()
        self.assertEqual((self.switch.typed, self.saved()), ([], {}))

    def test_the_drift_check_restores_the_marked_line(self):
        self.b.cmd._save_restoring({G1: "power inline static"})
        desired = self.b._settle_poe(render(cfg(p1="auto"))[0], running(p1=["power inline never"]), {})[0]
        self.assertIn("power inline static", desired[G1])

    def test_off_from_the_controller_ends_the_restoring(self):
        self.b.cmd._save_restoring({G1: "power inline static"})
        self.b._settle_poe(render(cfg(p1="shutdown"))[0], running(p1=["power inline never"]), {})
        self.assertEqual(self.saved(), {})

    def test_a_port_outside_the_poe_ports_keeps_the_bounce(self):
        b = self.ready(self.backend(CISCO_POE_PORTS="Gi1/0/1"))
        b.command({"cmd": "power-cycle", "port": 2})
        self.assertEqual(self.switch.sessions, 0)       # no bounce configured: only logged


class ApplyTest(Base):
    def test_the_applied_config_writes_the_port_block(self):
        b = self.backend()
        fake = FakeIOS(width=511)

        class Conn:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            async def create_process(self, **kw):
                return fake
        b._connect = lambda: Conn()
        b._read_running = lambda: (running(p1=[], p2=["power inline static"]), VLANS)
        b._stp_t = time.time()
        self.assertTrue(b.apply(cfg(p1="shutdown", p2="auto")))
        sent = [t.strip() for t in fake.typed]
        self.assertIn("power inline never", sent)
        self.assertNotIn("power inline static", sent)
        self.assertIn("power inline never", b._applied()[G1])
        self.assertEqual(b._stp_t, 0)


if __name__ == "__main__":
    unittest.main()
