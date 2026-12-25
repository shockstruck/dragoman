"""system_cfg as plain port settings (agent/portcfg.py) and the base backends share
(agent/polled.py): comparing, the first-push hold, seeding, drift and failed reads."""
import os
import tempfile
import unittest
from unittest import mock

from tests.util import fixture
import lifecycle
import polled
import portcfg
from portcfg import ALL, Config, Port

NETS = [(1, "untagged"), (20, "tagged"), (30, "tagged")]


def cfg(ports=None, nets=NETS, priority=32768):
    """A system_cfg: `ports` {idx: {"name": ..., "@2": the mode of the second network on this port}}."""
    out = ["switch.stp.status=enabled", f"switch.stp.priority={priority}"]
    for n, (vid, mode) in enumerate(nets, 1):
        out += [f"switch.vlan.{n}.id={vid}", f"switch.vlan.{n}.mode={mode}", f"switch.vlan.{n}.status=enabled"]
    for idx, settings in (ports or {}).items():
        out += [f"switch.vlan.{k[1:]}.port.{idx}.mode={v}" if k[0] == "@" else f"switch.port.{idx}.{k}={v}"
                for k, v in settings.items()]
    return "\n".join(out)


class ParseTest(unittest.TestCase):
    def test_a_real_config(self):
        c, notes = portcfg.parse(fixture("system_cfg_us24pro2_udm.txt"), 26)
        self.assertEqual(notes, [])
        self.assertEqual(c.ports[1], Port(tagged=frozenset({20, 25, 30, 40, 50, 70, 80})))
        self.assertEqual(c.ports[11], Port(name="Server", native=20, tagged=frozenset({1, 25, 30, 40, 50, 70, 80}),
                                           edge="enabled", guard=True))
        self.assertEqual((c.vlans, c.priority), (frozenset({1, 20, 25, 30, 40, 50, 70, 80}), 32768))

    def test_block_all_and_disabled(self):
        c, _ = portcfg.parse(cfg({1: {"@1": "exclude", "@2": "exclude", "@3": "exclude"}, 2: {"status": "disabled"}}), 2)
        self.assertEqual((c.ports[1].native, c.ports[1].tagged), (None, frozenset()))
        self.assertFalse(c.ports[2].enabled)

    def test_a_native_vlan_without_a_network_still_exists(self):
        self.assertIn(77, portcfg.parse(cfg({1: {"pvid": 77}}), 1)[0].vlans)

    def test_bad_values_are_noted_not_used(self):
        c, notes = portcfg.parse(cfg({1: {"pvid": "²", "speed": "100", "autoneg": "disabled"}},
                                     nets=[(1, "untagged"), (5000, "tagged")], priority=100), 1)
        self.assertEqual((c.ports[1].native, c.vlans, c.priority), (1, frozenset({1}), None))
        self.assertEqual(len(notes), 2)
        portcfg.limit(c, set(), notes)
        self.assertEqual(notes[2:], ["port 1: forced speed 100 is not translated; the port keeps the switch's setting"])

    def test_speed_mirror_and_storm_control(self):
        c, notes = portcfg.parse(cfg({1: {"autoneg": "disabled", "speed": "1000", "duplex": "disabled", "opmode": "mirror", "mirror_port": "2"},
                                      2: {"egress_rate_limit_kbps": "640"}}), 2)
        self.assertEqual((c.ports[1].speed, c.ports[1].mirror, c.ports[2].egress, notes), ((1000, False), 2, 640, []))
        self.assertEqual({p[-3:] for p in portcfg.limit(c, set(), notes).ports.values()}, {portcfg.Port()[-3:]})
        self.assertEqual(len(notes), 3)
        state = portcfg.seed_state(c.ports[2]._replace(storm=frozenset({"broadcast level 2.5"})), {"egress-rate-limit"})
        self.assertEqual((state["storm"], state["egress_kbps"]), ({"type": "level", "bcast": 2.5}, 640))

    def test_aggregation(self):
        lag = {"opmode": "aggregate", "lag": "2"}
        c, notes = portcfg.parse(cfg({1: {**lag, "pvid": 20}, 2: lag, 3: {"opmode": "aggregate", "lag": "3"}}), 3)
        self.assertEqual([(p.lag, p.native) for p in c.ports.values()], [(2, 20), (2, 20), (None, 1)])
        self.assertEqual(len(notes), 1)
        notes.clear()
        c = portcfg.limit(c, {"stp"}, notes)
        self.assertEqual([p.lag for p in c.ports.values()], [None] * 3)
        self.assertEqual((notes, c.igmp), (["ports [1, 2]: link aggregation is not translated"], None))

    def test_names(self):
        for raw, want in (("Port 3", None), ("SFP+ 1", None), ("", None), ("AP hall", "AP hall"),
                          ('a"; delete system\n{x}\\', "a delete systemx"), ("caf\u00e9", "caf")):
            self.assertEqual(portcfg.clean_name(raw), want)

    def test_expand_ports(self):
        self.assertEqual(portcfg.expand_ports("ether1-3,sfp-sfpplus1-2"),
                         ["ether1", "ether2", "ether3", "sfp-sfpplus1", "sfp-sfpplus2"])
        self.assertEqual(portcfg.expand_ports("ge-0/0/0-1, xe-0/1/0"), ["ge-0/0/0", "ge-0/0/1", "xe-0/1/0"])
        for bad in ("", "ether", "ether3-1", "ether1,ether1", "ether1 ether2", 'ether1";x1', "ether1-9999"):
            with self.assertRaises(ValueError, msg=bad):
                portcfg.expand_ports(bad)


class DiffTest(unittest.TestCase):
    def one(self, want, live, vlans=None, exist=None):
        return portcfg.diff(Config({1: want}, frozenset(vlans or {1})), Config({1: live}, exist))

    def test_equal(self):
        self.assertEqual(self.one(Port(), Port()), [])

    def test_a_missing_vlan_is_harmless(self):
        self.assertEqual([h for *_, h in self.one(Port(), Port(), {1, 20}, frozenset({1}))], [True])

    def test_a_trunk_narrowed_by_vlans_that_do_not_exist_is_harmless(self):
        want = Port(tagged=frozenset({20}))
        for live, exist, harmless in ((ALL, {1, 20}, True), (ALL, {1, 20, 30}, False), ({20, 99}, {1, 20}, True),
                                      ({20, 30}, {1, 20, 30}, False), (set(), {1, 20}, False)):
            live = live if live == ALL else frozenset(live)
            found = self.one(want, Port(tagged=live), {1, 20}, frozenset(exist))
            self.assertEqual([h for *_, h in found], [harmless], (live, exist))

    def test_all_vlans_with_no_list_is_not_harmless(self):
        self.assertFalse(self.one(Port(), Port(tagged=ALL))[0][2])

    def test_a_port_off_on_both_sides_carries_nothing(self):
        found = self.one(Port(enabled=False, tagged=frozenset({20})), Port(enabled=False, native=None, name="x"), {1, 20})
        self.assertEqual({h for *_, h in found}, {True})
        self.assertEqual(len(found), 3)

    def test_everything_else_counts(self):
        for live in (Port(name="x"), Port(native=2), Port(enabled=False), Port(guard=True), Port(odd="strange")):
            self.assertEqual([h for *_, h in self.one(Port(), live)], [False])


class Fake(polled.PolledBackend):
    label, docs = "fake", "docs/backends.md"

    def __init__(self, state_dir, live, apply=True):
        super().__init__(state_dir, "02:00:00:00:00:01", "192.0.2.9", ["p1", "p2"], 0, apply, False, "X_REPIN")
        self.live, self.pushed, self.fail, self.result = live, [], None, True

    def read_state(self):
        if self.fail:
            raise self.fail
        return [polled.row(1, "p1", True, 1000, False, macs=[{"mac": "02:00:00:00:00:05"}]),
                polled.row(2, "p2", False, 0, True)], {"uptime": 5}, [], {}

    def read_config(self):
        if self.fail:
            raise self.fail
        return self.live

    def push(self, want, live):
        self.pushed.append(want)
        if self.result:
            self.live = want
        return self.result


class PolledTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.env = mock.patch.dict(os.environ, {"FIRST_PUSH": "apply"})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.same = Config({1: Port(tagged=frozenset({20, 30})), 2: Port(tagged=frozenset({20, 30}))}, None,
                           True, 32768)

    def test_pushes_only_a_difference(self):
        b = Fake(self.tmp.name, self.same)
        self.assertIs(b.apply(cfg()), True)
        self.assertEqual(b.pushed, [])
        self.assertIs(b.apply(cfg({1: {"name": "AP"}})), True)
        self.assertEqual([w.ports[1].name for w in b.pushed], ["AP"])

    def test_dry_run_sends_nothing(self):
        b = Fake(self.tmp.name, self.same, apply=False)
        self.assertIs(b.apply(cfg({1: {"name": "AP"}})), True)
        self.assertEqual(b.pushed, [])

    def test_unreadable_switch(self):
        b = Fake(self.tmp.name, self.same)
        b.fail = ConnectionError("gone")
        self.assertIsNone(b.apply(cfg()))

    def test_first_push_is_held_until_it_matches_and_survives_a_restart(self):
        with mock.patch.dict(os.environ, {"FIRST_PUSH": "hold"}):
            b = Fake(self.tmp.name, self.same)
            b.adopted()
            self.assertEqual(b.apply(cfg({1: {"name": "AP"}})), lifecycle.HELD)
            b = Fake(self.tmp.name, self.same)
            self.assertEqual(b.apply(cfg({1: {"name": "AP"}})), lifecycle.HELD)
            self.assertEqual(b.pushed, [])
            self.assertIs(b.apply(cfg()), True)
            self.assertIs(b.apply(cfg({1: {"name": "AP"}})), True)
            self.assertEqual(len(b.pushed), 1)

    def test_a_config_without_vlans_is_held_where_the_switch_can_be_changed(self):
        with mock.patch.dict(os.environ, {"FIRST_PUSH": "hold"}):
            b = Fake(self.tmp.name, self.same)
            b.adopted()
            with self.assertLogs("dragoman", "INFO") as logs:
                self.assertEqual(b.apply(cfg(nets=())), lifecycle.HELD)
            self.assertIn("wanted None", "\n".join(logs.output))
            self.assertEqual(b.pushed, [])

    def test_a_held_push_seeds_the_ports_that_differ(self):
        with mock.patch.dict(os.environ, {"FIRST_PUSH": "hold"}):
            live = self.same._replace(ports={**self.same.ports, 2: Port(name="NAS", native=20)}, priority=4096)
            b = Fake(self.tmp.name, live)
            b.seeder = mock.Mock()
            b.seeder.seed.return_value = (["ports 2"], [])
            b.adopted()
            self.assertEqual(b.apply(cfg()), lifecycle.HELD)
            ports, device = b.seeder.seed.call_args[0]
            self.assertEqual(list(ports), [2])
            self.assertEqual((ports[2]["name"], ports[2]["native"], ports[2]["tagged"]), ("NAS", 20, frozenset()))
            self.assertEqual(device, {"stp_priority": 4096})

    def test_drift_is_repaired_but_not_every_minute(self):
        b = Fake(self.tmp.name, self.same)
        b.apply(cfg())
        for expected in (1, 1):
            b.live = self.same._replace(ports={**self.same.ports, 1: Port(native=9)})
            b._check_t = 0
            b.tick()
            self.assertEqual(len(b.pushed), expected)

    def test_failed_reads_repeat_the_table_then_stop_the_informs(self):
        b = Fake(self.tmp.name, self.same)
        b.tick()
        self.assertEqual([r["is_uplink"] for r in b.table()], [True, False])
        b.fail = ConnectionError("gone")
        b.tick()
        self.assertTrue(b.table_stale and b.table() and not b.offline())
        b._stale_since -= polled.STALE_MAX
        b.tick()
        self.assertTrue(b.offline())
        self.assertIn("unreachable", b.problem())
        b.fail = None
        b.tick()
        self.assertFalse(b.offline() or b.table_stale or b.problem())

    def test_never_read_is_offline(self):
        b = Fake(self.tmp.name, self.same)
        b.fail = ConnectionError("gone")
        b.tick()
        self.assertTrue(b.offline())



class PortNumbers(unittest.TestCase):
    def test_lists_and_ranges(self):
        self.assertEqual(portcfg.port_numbers(""), frozenset())
        self.assertEqual(portcfg.port_numbers("3,5-7,5"), {3, 5, 6, 7})
        for bad in ("0", "7-5", "a", "1,", "1 ,2", "1-", "-2", "100"):
            with self.subTest(bad), self.assertRaises(ValueError):
                portcfg.port_numbers(bad)

if __name__ == "__main__":
    unittest.main()
