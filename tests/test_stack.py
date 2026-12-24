"""The simulated switch as a stack of units (DEVICE_STACK_UNITS; docs/protocol.md, "Stacking")."""

import unittest
from unittest import mock

import tests.util  # noqa: F401  (puts agent/ on the path)
import backend
import capabilities
import dragoman
import settings
from tests import replay

STATE = {"authkey": "0" * 32, "cfgversion": "?", "adopted": True, "inform_url": "http://192.0.2.1/inform"}
NUM = dragoman.NUM_PORTS


def stack(units=2):
    with mock.patch.object(dragoman, "STACK_UNITS", units):
        return dragoman.Ports()


def inform(sim):
    return dragoman.payload(dict(STATE), sim, "192.0.2.10")


def row(msg, unit, idx):
    return next(r for r in msg["port_table"] if (r["unit_id"], r["port_idx"]) == (unit, idx))


class SingleUnitTest(unittest.TestCase):
    def test_no_stack_fields_or_claim(self):
        msg = inform(stack(1))
        for key in ("stack_unit", "stack_table", "stack_neighbor_table"):
            self.assertNotIn(key, msg)
        self.assertFalse(any("unit_id" in r for r in msg["port_table"]))
        switch = msg["switch_caps"]
        self.assertFalse(switch["feature_caps"] & capabilities.SW_STACKING)
        self.assertNotIn("stack_caps", switch)
        self.assertNotIn("max_stack_unit", switch)
        self.assertEqual(switch["max_aggregate_sessions"], NUM // 2)

    def test_stack_keys_are_ignored(self):
        sim = stack(1)
        sim.apply("stack.2.switch.port.1.poe=shutdown\n")
        self.assertEqual(set(sim.poe_mode.values()), {"auto"})
        self.assertEqual(len(sim.poe_mode), dragoman.POE_PORTS)


class TwoUnitTest(unittest.TestCase):
    def setUp(self):
        self.sim = stack()

    def test_inform(self):
        msg = inform(self.sim)
        self.assertEqual(msg["stack_unit"], 1)
        self.assertEqual(msg["stack_neighbor_table"], [])
        one, two = msg["stack_table"]
        self.assertEqual([(u["unit_id"], u["role"]) for u in (one, two)], [(1, "controller"), (2, "backup")])
        self.assertEqual((one["mac"], one["serial"]), (msg["mac"], msg["serial"]))
        self.assertTrue(int(two["mac"][:2], 16) & 2)             # locally administered
        for unit in (one, two):
            self.assertEqual(unit["version"], msg["version"])
            self.assertEqual(unit["serial"], unit["mac"].replace(":", "").upper())
            self.assertEqual(unit["total_max_power"], dragoman.POE_BUDGET)
        self.assertNotEqual(one["mac"], two["mac"])
        self.assertEqual(msg["total_max_power"], 2 * dragoman.POE_BUDGET)
        used = sum(float(u.get("poe_power_used", 0)) for u in msg["stack_table"])
        self.assertAlmostEqual(used, float(msg["poe_power_used"]), places=1)

    def test_every_unit_has_its_own_mac(self):
        table = inform(stack(4))["stack_table"]
        self.assertEqual(len({u["mac"] for u in table}), 4)
        self.assertEqual(len({u["serial"] for u in table}), 4)

    def test_port_idx_starts_at_1_on_each_unit(self):
        msg = inform(self.sim)
        self.assertEqual([(r["unit_id"], r["port_idx"]) for r in msg["port_table"]],
                         [(u, i) for u in (1, 2) for i in range(1, NUM + 1)])
        self.assertEqual([(r["unit_id"], r["port_idx"]) for r in msg["port_table"] if r["is_uplink"]], [(1, NUM)])
        for unit in (1, 2):
            self.assertEqual(row(msg, unit, NUM)["media"], "SFP+")
            self.assertTrue(row(msg, unit, 1)["port_poe"])

    def test_claim(self):
        switch = inform(self.sim)["switch_caps"]
        self.assertTrue(switch["feature_caps"] & capabilities.SW_STACKING)
        self.assertEqual((switch["stack_caps"], switch["max_stack_unit"]), (139042888, 4))
        self.assertEqual(switch["max_aggregate_sessions"], min(NUM // 2 * 2, 32))
        self.assertEqual(inform(stack(4))["switch_caps"]["max_aggregate_sessions"], 32)

    def test_stack_settings(self):
        self.assertEqual(dragoman.stack_settings({"switch.a": "1", "stack.status": "enabled", "stack.1.switch.a": "2",
                                                  "stack.2.switch.b": "3", "stack.3.switch.c": "4"}, 2),
                         {1: {"switch.a": "2"}, 2: {"switch.b": "3"}})

    def test_stack_2_settings_apply_to_unit_2_and_are_logged(self):
        with self.assertLogs("dragoman", "INFO") as logs:
            self.assertTrue(self.sim.apply("switch.port.1.poe=auto\nstack.status=enabled\n"
                                           "stack.2.switch.port.1.poe=shutdown\n"
                                           "stack.2.users.1.password=made-up-secret\n"))
        msg = inform(self.sim)
        self.assertEqual((row(msg, 1, 1)["poe_mode"], row(msg, 2, 1)["poe_mode"]), ("auto", "off"))
        text = "\n".join(logs.output)
        self.assertIn("stack unit 2: 2 settings; switch.port.1.poe=shutdown", text)
        self.assertIn("PoE port 2/1: auto -> off", text)
        self.assertNotIn("made-up-secret", text)

    def test_aggregate_across_units(self):
        self.sim.apply("switch.port.3.opmode=aggregate\nswitch.port.3.lag=1\n"
                       "stack.2.switch.port.4.opmode=aggregate\nstack.2.switch.port.4.lag=1\n")
        msg = inform(self.sim)
        self.assertEqual(row(msg, 1, 3)["aggregate_num_ports"], 2)
        self.assertEqual(row(msg, 2, 4)["aggregated_by"], 3)

    def test_command_with_and_without_unit_id(self):
        first, second = 1, NUM + 1
        self.sim.command({"cmd": "power-cycle", "port": 1})
        self.assertEqual(set(self.sim.cycling), {first})
        self.sim.cycling.clear()
        with self.assertLogs("dragoman", "INFO") as logs:
            self.sim.command({"cmd": "power-cycle", "port": 1, "unit_id": 2})
        self.assertEqual(set(self.sim.cycling), {second})
        self.assertIn("power-cycle port 2/1", logs.output[0])

    def test_command_for_a_port_the_stack_lacks(self):
        for extra in ({"port": 1, "unit_id": 3}, {"port": 1, "unit_id": "x"}, {"port": NUM + 1}):
            with self.assertLogs("dragoman", "INFO") as logs:
                self.sim.command({"cmd": "power-cycle", **extra})
            self.assertIn("no such port in the stack", logs.output[0])
        self.assertEqual(self.sim.cycling, {})

    def test_an_ordinary_switch_ignores_unit_id(self):
        sim = stack(1)
        sim.command({"cmd": "power-cycle", "port": 1, "unit_id": 2})
        self.assertEqual(set(sim.cycling), {1})
        self.assertFalse(hasattr(backend.Backend, "stack_port"))


class ReplayTest(unittest.TestCase):
    def test_every_inform_of_an_adoption_is_a_stack_inform(self):
        with mock.patch.object(dragoman, "STACK_UNITS", 2):
            r = replay.replay("adoption.jsonl", self)
        self.assertTrue(r.informs)
        for msg in r.informs:
            self.assertEqual([u["unit_id"] for u in msg["stack_table"]], [1, 2])
            self.assertEqual(len(msg["port_table"]), 2 * NUM)


class SettingTest(unittest.TestCase):
    def test_range_and_scope(self):
        env = {"DEVICE_MAC": "02:00:00:00:00:01"}
        self.assertEqual(settings.validate({**env, "DEVICE_STACK_UNITS": "2"}), ([], []))
        self.assertTrue(settings.validate({**env, "DEVICE_STACK_UNITS": "5"})[0])
        self.assertEqual(settings.BY_NAME["DEVICE_STACK_UNITS"].scope, "sim")


if __name__ == "__main__":
    unittest.main()
