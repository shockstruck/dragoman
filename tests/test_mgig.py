import os
import tempfile
import unittest
from unittest import mock

from tests.test_telemetry import load, rc_for
import cisco
import cisco_telemetry as tel
import settings

PORTS = "Gi1/0/1-36,Te1/0/37-48,Te1/1/1-4"
MGIG = "Te1/0/37-48"
ENV = {"DEVICE_BACKEND": "cisco", "DEVICE_MAC": "02:00:00:00:00:01", "CISCO_HOST": "192.0.2.1", "CISCO_USER": "u",
       "CISCO_PW": "p", "CISCO_PORTS": PORTS}
# The telemetry fixtures' ports: two gigabit, an empty cage, a DAC and another empty cage.
FIXTURE_PORTS = "Gi1/0/1,Gi1/0/11,Te1/1/1,Te1/1/3-4"


def backend(ports, mgig=None, rc=None):
    env = {"CISCO_HOST": "192.0.2.1", "CISCO_USER": "u", "CISCO_PW": "p", "CISCO_PORTS": ports}
    if mgig is not None:
        env["CISCO_MGIG_PORTS"] = mgig
    with mock.patch.dict(os.environ, env), tempfile.TemporaryDirectory() as d:
        b = cisco.CiscoBackend(d)
    b.rc = b.tel.rc = rc or rc_for()
    b._macs = lambda: {}
    b._stp_ports = lambda: {}
    return b


def described(row):
    return (row["media"], row["speed_caps"], row["autoneg"], sorted(k for k in row if k.startswith("sfp_")))


class PortTableTest(unittest.TestCase):
    def test_unset_reports_the_telemetry_fixtures_as_before(self):
        dac = ["sfp_compliance", "sfp_found", "sfp_part", "sfp_rev", "sfp_serial", "sfp_vendor"]
        gigabit, cage = ("GE", 1048623, True, []), ("SFP+", 1048928, False, ["sfp_found"])
        for mgig in (None, ""):
            rows = backend(FIXTURE_PORTS, mgig).table()
            self.assertEqual([described(r) for r in rows],
                             [gigabit, gigabit, cage, ("SFP+", 1048928, False, dac), cage])

    def test_named_ports_are_10g_copper(self):
        rows = backend(PORTS, MGIG).table()
        for row in rows[36:48]:
            self.assertEqual(described(row), ("10GE", 1049064, True, []), row["name"])
        for row in rows[48:52]:
            self.assertEqual(described(row)[:3], ("SFP+", 1048928, False), row["name"])
            self.assertIn("sfp_found", row)
        self.assertEqual({r["media"] for r in rows[:36]}, {"GE"})

    def test_network_module_ports_of_a_stack_stay_sfp_plus(self):
        for module in ("1-4", "1-8"):   # C3850-NM-4-10G, C3850-NM-8-10G
            ports = f"Te1/0/37-48,Te1/1/{module},Te2/0/37-48,Te2/1/{module}"
            rows = backend(ports, "Te1/0/37-48,Te2/0/37-48").table()
            got = {(("/1/" in r["name"]), r["media"], r["speed_caps"]) for r in rows}
            self.assertEqual(got, {(False, "10GE", 1049064), (True, "SFP+", 1048928)}, module)

    def test_a_named_port_drops_a_module_the_switch_reports_for_it(self):
        row = backend(FIXTURE_PORTS, "Te1/1/3").table()[3]
        self.assertEqual(described(row), ("10GE", 1049064, True, []))


def linked_row(negotiated, speed_bps):
    rc = rc_for()
    data = load("telemetry_interfaces.json")
    rc.replies[tel.IF_PATH] = data
    items = data["Cisco-IOS-XE-interfaces-oper:interface"]
    item = next(i for i in items if i["name"] == "TenGigabitEthernet1/1/3")
    item.update(name="TenGigabitEthernet1/0/37", speed=str(speed_bps))
    item["ether-state"]["negotiated-port-speed"] = negotiated
    return backend("Te1/0/37", "Te1/0/37", rc).table()[0]


class LinkSpeedTest(unittest.TestCase):
    def test_mbps(self):
        for bps, rate in ((10_000_000, 10), (100_000_000, 100), (1_000_000_000, 1000), (2_500_000_000, 2500),
                          (5_000_000_000, 5000), (10_000_000_000, 10000), (0, 0), (None, 0)):
            self.assertEqual(cisco.mbps(bps), rate, bps)

    def test_the_nominal_speed_is_used_without_a_negotiated_one(self):
        for bps, rate in ((2_500_000_000, 2500), (5_000_000_000, 5000)):
            row = linked_row("speed-unknown", bps)
            self.assertEqual((row["media"], row["up"], row["speed"]), ("10GE", True, rate))

    def test_a_negotiated_speed_wins(self):
        self.assertEqual(linked_row("speed-1gb", 5_000_000_000)["speed"], 1000)


class SettingsTest(unittest.TestCase):
    def errors(self, mgig):
        return settings.validate(dict(ENV, CISCO_MGIG_PORTS=mgig))[0]

    def test_good(self):
        for mgig in ("", MGIG, "Te1/0/37,Te1/0/40-48"):
            self.assertEqual(self.errors(mgig), [], mgig)

    def test_refused_at_start(self):
        for mgig, why in (("Te2/0/37", "is not in CISCO_PORTS"), ("Te1/0/37-49", "is not in CISCO_PORTS"),
                          ("Gi1/0/1", "is not a TenGigabitEthernet port"), ("Tw1/0/37", "bad port spec"),
                          ("Te1/0/37,", "bad port spec"), ("Te1/0/48-37", "runs backwards")):
            errs = self.errors(mgig)
            self.assertEqual(len(errs), 1, mgig)
            self.assertTrue(errs[0].startswith("CISCO_MGIG_PORTS="), errs[0])
            self.assertIn(why, errs[0])
            with self.assertRaisesRegex(ValueError, why):
                backend(PORTS, mgig)


class ForcedSpeedTest(unittest.TestCase):
    def test_noted_and_not_written(self):
        ports = cisco.expand_ports("Te1/0/37-38")
        text = "switch.port.1.autoneg=disabled\nswitch.port.1.speed=2500\nswitch.port.1.duplex=enabled\n"
        desired, notes = cisco.render(cisco.parse_cfg(text), ports)
        self.assertFalse([l for l in desired[ports[0]] if l.startswith(("speed", "duplex"))])
        speed = [n for n in notes if "speed" in n]
        self.assertEqual(len(speed), 1, notes)
        self.assertIn("port 1: speed 2500 not translated on TenGigabitEthernet1/0/37", speed[0])


class AggregationLimitTest(unittest.TestCase):
    def limit(self, ports):
        return backend(ports).limits["max_aggregate_sessions"]

    def test_never_more_than_32(self):
        self.assertEqual(self.limit("Gi1/0/1-48,Gi2/0/1-48"), 32)
        self.assertEqual(self.limit("Gi1/0/1-24,Te1/1/3-4"), 13)


if __name__ == "__main__":
    unittest.main()
