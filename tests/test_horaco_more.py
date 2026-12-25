"""What the Horaco backend sets beyond VLANs and ports on or off (agent/horaco_more.py), on the switch of test_horaco_write.py."""
import copy
import itertools
import json
import os
import unittest
from unittest import mock

import tests.util  # noqa: F401  (puts agent/ on the path)
import capabilities
import horaco
import horaco_more as more
import lifecycle
from tests.test_horaco_write import Case, cfg

STP = "switch.stp.status=enabled"


def port(i, **keys):
    return [f"switch.port.{i}.{k.replace('_', '.', 1) if k.startswith(('stormctrl', 'stp')) else k}={v}" for k, v in keys.items()]


def lag(number, *ports):
    return [line for i in ports for line in port(i, opmode="aggregate", lag=number)]


def storm(i, **kinds):
    return port(i, stormctrl_status="enabled", stormctrl_type="level", **{f"stormctrl_{k}": v for k, v in kinds.items()})


# One of everything, the uplink (port 9) left alone.
ALL = [*port(3, autoneg="disabled", speed=1000, duplex="enabled"), *lag(7, 5, 6), *port(1, isolation="enabled"), *port(2, isolation="enabled"),
       *port(8, opmode="mirror", mirror_port=4), *storm(4, bcast="1", mcast="0.5", ucast="2"), *port(4, egress_rate_limit_kbps=100000),
       "switch.vlan.1.igmp_snooping=true"]


class More(Case):
    def send(self, lines=(), ports=None, vlans=(10,)):
        with self.assertLogs("dragoman", "INFO") as logs:
            result = self.b.apply("\n".join([cfg(9, ports or self.same(), vlans), *lines]))
        self.log = "\n".join(logs.output)
        return result

    def pages(self):
        return [p for p, _ in self.s.forms]


class Setting(More):
    def test_everything_and_back(self):
        s, _ = self.start(HORACO_STP="1")
        before = copy.deepcopy(s.run)
        self.assertIs(self.send([*ALL, STP, "switch.stp.priority=8192", *port(3, stp_edge="enabled")]), True)
        r = s.run
        self.assertEqual((r["speed"][3], r["lag"], r["mirror"], r["igmp"]), ("1000Full", {"Trunk1": {5, 6}}, ("BOTH", 8, {4}), True))
        self.assertEqual((r["reach"][1], r["reach"][2], r["reach"][3]), ({1, 3, 4, 5, 6, 7, 8, 9}, {2, 3, 4, 5, 6, 7, 8, 9}, set(range(1, 10))))
        self.assertEqual([r["storm"][k, 4] for k in (3, 2, 1, 0)], [25000, 12500, 12500, 50000])
        self.assertEqual((r["egress"][4], r["loop"][0], r["bridge"][1], r["edge"][3][3], r["edge"][4][3]), (100000, "3", 8192, True, False))
        self.assertEqual((s.flash, s.saves), (r, 1))
        s.forms.clear()
        self.assertIs(self.send([*ALL, STP, "switch.stp.priority=8192", *port(3, stp_edge="enabled")]), True)
        self.assertEqual(s.forms, [])
        self.assertIs(self.send(), True)
        self.assertEqual((s.run, s.flash), (before, before))

    def test_nothing_asked_nothing_sent(self):
        s, _ = self.start()
        self.assertIs(self.send(), True)
        self.assertEqual(s.forms, [])

    def test_rates(self):
        s, _ = self.start()
        self.assertIs(self.send([*port(4, egress_rate_limit_kbps=1000), *port(5, egress_rate_limit_kbps=2500000), *storm(4, bcast="100"),
                                 *storm(6, bcast="0.33"), *storm(9, bcast="1")]), True)
        self.assertEqual((s.run["egress"][4], s.run["egress"][5]), (992, 0))
        self.assertIn("port 4: egress limit 1000 kbit/s is set as 992", self.log)
        self.assertEqual([s.run["storm"][3, i] for i in (4, 6, 9)], [0, 8250, 100000])       # port 9 is a 10G port
        self.send([*port(4, stormctrl_status="enabled", stormctrl_type="rate", stormctrl_bcast=100)])
        self.assertIn("packets per second is not translated", self.log)
        self.send(storm(4, bcast="x"))
        self.assertIn("port 4: storm control bcast 'x' is not a percentage", self.log)

    def test_speeds(self):
        s, _ = self.start()
        self.assertIs(self.send([*port(3, autoneg="disabled", speed=10000, duplex="enabled"), *port(4, autoneg="disabled", speed=100, duplex="disabled"),
                                 *port(5, autoneg="disabled", speed=2500, duplex="enabled")]), True)
        self.assertEqual([s.run["speed"][i] for i in (3, 4, 5)], ["Auto", "100 Half", "2.5G Full"])
        self.assertIn("port 3: 10000 Mbit/s full duplex is not a speed of this port", self.log)
        self.assertIs(self.send(), True)
        self.assertEqual(set(s.run["speed"].values()), {"Auto"})

    def test_one_isolated_port_is_none(self):
        s, _ = self.start()
        self.assertIs(self.send(port(3, isolation="enabled")), True)
        self.assertIn("there is only one", self.log)
        self.assertEqual(s.forms, [])

    def test_a_mirror_moves(self):
        s, _ = self.start()
        self.send(port(8, opmode="mirror", mirror_port=4))
        self.assertIs(self.send(port(7, opmode="mirror", mirror_port=3)), True)
        self.assertEqual(s.run["mirror"], ("BOTH", 7, {3}))
        s.run["mirror"] = ("Rx", 7, {3})
        self.assertIs(self.send(port(7, opmode="mirror", mirror_port=3)), True)
        self.assertEqual(s.run["mirror"], ("BOTH", 7, {3}))


class Aggregation(More):
    def test_vlans_first_and_apart_before_them(self):
        s, _ = self.start()
        self.assertIs(self.send(lag(1, 5, 6), self.same(p5=(10, ()), p6=(1, ()))), True)     # UniFi keeps its settings on port 5
        self.assertEqual((s.run["lag"], s.run["pvid"][6]), ({"Trunk1": {5, 6}}, 10))
        self.assertEqual(self.pages()[-2:], [more.TRUNK, horaco.SAVE])
        s.forms.clear()
        self.assertIs(self.send(lag(1, 5, 6, 7), self.same(p5=(1, (10,)))), True)
        self.assertEqual((self.pages()[0], s.run["lag"]), (more.UNTRUNK, {"Trunk1": {5, 6, 7}}))

    def test_a_bundled_one_is_written_as_one(self):
        s, b = self.start()
        self.send(lag(1, 5, 6))
        s.run["bundled"].add("Trunk1")
        s.flash = copy.deepcopy(s.run)
        s.forms.clear()
        lines = [*lag(1, 5, 6), *storm(5, bcast="1"), *port(5, autoneg="disabled", speed=1000, duplex="enabled"), *port(1, isolation="enabled"),
                 *port(5, isolation="enabled")]
        self.assertIs(self.send(lines, self.same(p5=(10, (1,)))), True)
        r = s.run
        self.assertEqual((r["lag"], r["bundled"]), ({"Trunk1": {5, 6}}, {"Trunk1"}))
        self.assertEqual([(r["pvid"][i], r["in"][1][i], r["speed"][i], r["storm"][3, i], r["reach"][i]) for i in (5, 6)],
                         [(10, "T", "1000Full", 25000, {2, 3, 4, 5, 6, 7, 8, 9})] * 2)
        self.assertEqual([f["ports"] for p, f in s.forms if p == horaco.PVIDS], ["10"])
        self.assertIn("vlanPort_10", next(f for p, f in s.forms if p == horaco.VLANS))
        b.tick()
        row = b.table()[4]
        self.assertEqual((row["lag_member"], row["aggregate_num_ports"], b.table()[5]["aggregated_by"]), (True, 2, 5))
        self.assertIs(self.send(), True)
        self.assertEqual((s.run["lag"], s.run["pvid"][5]), ({}, 1))

    def test_two_and_their_names(self):
        s, _ = self.start()
        self.assertIs(self.send([*lag(1, 3, 4), *lag(2, 5, 6)]), True)
        self.assertEqual(s.run["lag"], {"Trunk1": {3, 4}, "Trunk2": {5, 6}})
        s.forms.clear()
        self.assertIs(self.send(lag(2, 5, 6)), True)
        self.assertEqual((s.run["lag"], self.pages()), ({"Trunk2": {5, 6}}, [more.UNTRUNK, horaco.SAVE]))

    def test_a_limited_port(self):
        s, _ = self.start()
        self.send(port(5, egress_rate_limit_kbps=1600))
        self.assertIs(self.send([*lag(1, 5, 6), *port(5, egress_rate_limit_kbps=1600)]), True)
        self.assertEqual((s.run["lag"], s.run["egress"][5]), ({"Trunk1": {5, 6}}, 0))
        self.assertIn("no egress limit in a link aggregation", self.log)

    def test_a_static_one_is_not_ours(self):
        s, _ = self.start()
        s.run["lag"]["Trunk1"] = {3, 4}
        s.run["bundled"], s.static = {"Trunk1"}, {"Trunk1"}
        self.assertIs(self.send(ports=self.same(p7=(10, ()))), False)
        self.assertIn("ports [3, 4] are in a link aggregation: take them out", self.log)
        self.assertEqual(s.forms, [])


class Refused(More):
    def test_before_anything_is_sent(self):
        up = port(9, autoneg="disabled", speed=1000, duplex="enabled")
        for lines, words in ((lag(1, 1, 2, 3, 4, 5), "the switch takes 4"), ([*lag(1, 1, 2), *lag(2, 3, 4), *lag(3, 5, 6)], "the switch has 2"),
                             (lag(1, 8, 9), "is the uplink and its link aggregation would change"), (up, "is the uplink and its speed would change"),
                             (port(9, opmode="mirror", mirror_port=4), "is the uplink and would become a mirror port"),
                             (port(4, opmode="mirror", mirror_port=4), "not another port"), (port(4, opmode="mirror", mirror_port=12), "not another port"),
                             ([*port(4, opmode="mirror", mirror_port=1), *port(5, opmode="mirror", mirror_port=1)], "the switch has one"),
                             ([*lag(1, 5, 6), *port(1, opmode="mirror", mirror_port=2), "switch.port.5.mirror_port=1"], None)):
            with self.subTest(words):
                s, _ = self.start()
                self.assertIs(self.send(lines), not words)
                if words:
                    self.assertIn(words, self.log)
                    self.assertEqual(s.forms, [])

    def test_a_protected_port(self):
        s, _ = self.start(HORACO_PROTECT="4")
        for lines in (storm(4, bcast="1"), port(4, egress_rate_limit_kbps=1600), lag(1, 4, 5), port(4, opmode="mirror", mirror_port=2)):
            self.assertIs(self.send(lines), False)
            self.assertIn("port 4 is in HORACO_PROTECT", self.log)
        self.assertEqual(s.forms, [])


class Tree(More):
    def test_only_when_asked_for(self):
        s, b = self.start()
        self.assertIs(self.send([STP, "switch.stp.priority=4096", *port(3, stp_edge="enabled")]), True)
        self.assertEqual((s.forms, "stp" in b.features), ([], False))

    def test_asking_for_it_later_holds_nothing(self):
        s, b = self.start(FIRST_PUSH="hold")
        b.first.release()
        self.assertIs(self.send(), True)
        with mock.patch.dict(os.environ, {"HORACO_STP": "1"}):
            self.b = horaco.HoracoBackend(os.path.dirname(b._offers))
        self.b.first.release()
        self.assertIs(self.send([STP, "switch.stp.priority=32768"]), True)
        self.assertEqual(s.run["loop"][0], "3")

    def test_it_starts_first_and_is_set_after(self):
        s, _ = self.start(HORACO_STP="1")
        s.run["bridge"], s.run["edge"][2] = (1, 4096, 20, 2, 15), (0, 128, "auto", True)       # the firmware forgets these when it starts
        self.assertIs(self.send([STP, "switch.stp.priority=32768", *port(3, stp_edge="enabled")]), True)
        self.assertEqual(self.pages(), [more.LOOP, more.EDGE, horaco.SAVE])
        self.assertEqual((s.run["bridge"], s.run["edge"][2][3], s.run["edge"][3][3]), (more.NEW_BRIDGE, False, True))
        s.forms.clear()
        self.assertIs(self.send(), True)
        self.assertEqual((self.pages(), s.run["loop"][0]), ([more.LOOP, more.EDGE, horaco.SAVE], "0"))

    def test_no_answer_while_it_starts(self):
        s, b = self.start(HORACO_STP="1")
        send = b.web.send

        def silent(path, form, *args):
            out = send(path, form, *args)
            if path == more.LOOP:
                raise TimeoutError("timed out")
            return out
        b.web.send = silent
        self.assertIs(self.send([STP, "switch.stp.priority=32768"]), True)
        self.assertEqual((s.run["loop"][0], s.saves), ("3", 1))

    def test_what_is_shown(self):
        for env in ({}, {"HORACO_READ_ONLY": "1", "HORACO_APPLY": "0"}):
            s, b = self.start(**env)
            s.run["loop"] = ("3", "2", "10")
            b.tick()
            self.assertEqual([(r["stp_role"], r["stp_state"], r["stp_pathcost"]) for r in b.table()[7:]], [("disabled", "disabled", 0), ("root", "forwarding", 2000)])
            self.assertEqual(b.system(), {"root_switch": "02:00:00:00:00:aa"})


class Claims(More):
    def test_by_model(self):
        for model, there in ((("HC-SWTGW218AS", "V1.9.1"), True), (("ZX-SWTGW218AS", "V1.9.1"), True), (("RTL8373", "V1.9.1"), False),
                             (("ZX-SWTGW218AS", "V1.9"), False), (("HC-SWTGW218AS", "V1.9.2"), False)):
            s, b = self.start()
            s.model = model
            b.tick()
            caps = b.capabilities()["switch_caps"]
            self.assertEqual(bool(caps["feature_caps"] & capabilities.SW_LACP), there, model)
            self.assertEqual((caps.get("max_aggregate_sessions"), caps.get("max_mirror_sessions")), (2, 1) if there else (None, None))
            self.assertFalse(caps["feature_caps"] & capabilities.SW_STP)

    def test_others_are_never_sent_any_of_it(self):
        s, _ = self.start()
        s.model = ("RTL8373", "V1.9.1")
        self.assertIs(self.send([x for x in ALL if "lag" not in x and "aggregate" not in x] + [STP], self.same(p3=(10, ()))), True)
        self.assertLessEqual(set(self.pages()), {horaco.VLANS, horaco.PVIDS, horaco.SAVE})
        self.assertIn("port 3: forced speed 1000 is not translated", self.log)

    def test_withheld_settings_stay_as_they_are(self):
        s, b = self.start()
        b.withhold({"storm-control", "isolation", "igmp-snooping", "egress-rate-limit"})
        s.run["storm"][3, 4], s.run["igmp"], s.run["egress"][4], s.run["reach"][4] = 5000, True, 1600, {4, 9}
        self.assertIs(self.send(), True)
        self.assertEqual(s.forms, [])

    def test_the_first_config_after_an_upgrade_is_held(self):
        s, b = self.start(FIRST_PUSH="hold")
        b.first.release()                                    # 0.18.0 applied here
        s.run["speed"][3] = "1000Full"
        self.assertIs(self.send(), lifecycle.HELD)
        self.assertIn("new for the controller: ", self.log)
        self.assertEqual(s.forms, [])
        self.assertIs(self.send(port(3, autoneg="disabled", speed=1000, duplex="enabled")), True)
        with open(b._offers) as fh:
            self.assertIn("lacp", json.load(fh))
        again = horaco.HoracoBackend(os.path.dirname(b._offers))
        with self.assertLogs("dragoman", "INFO"):
            self.assertIs(again.apply(cfg(9, self.same(), (10,))), True)
        self.assertEqual(s.run["speed"][3], "Auto")


class Commands(More):
    def test_reset_stats(self):
        s, b = self.start()
        b.tick()
        b.clear_counters(3)
        self.assertEqual(s.cleared, 0)
        b.clear_counters(None)
        self.assertEqual(s.cleared, 1)
        s, b = self.start(HORACO_APPLY="0")
        b.tick()
        b.clear_counters(None)
        self.assertEqual(s.cleared, 0)

    def test_restart(self):
        for allow in ("0", "1"):
            s, b = self.start(HORACO_ALLOW_REBOOT=allow)
            b.tick()
            self.assertEqual((b.reboot({}), s.restarts), (allow == "1", int(allow)))


class Breaking(More):
    """Something goes wrong at each form of a change of everything in turn."""

    def each(self, how):
        for n in itertools.count(1):
            s, _ = self.start(HORACO_STP="1")
            before = copy.deepcopy(s.run)
            s.strike = {n: how}
            result = self.send([*ALL, STP, "switch.stp.priority=8192", *port(3, stp_edge="enabled")])
            if s.strike:
                self.assertGreater(n, 15)
                return
            yield s, before, result, s.forms[n - 1][0]

    def test_a_form_that_does_nothing(self):
        for s, before, result, page in self.each("nothing"):
            with self.subTest(page):
                self.assertIs(result, None if page == horaco.SAVE else False)
                self.assertEqual(s.flash, before)
                if page != horaco.SAVE:
                    self.assertEqual(s.run, before)

    def test_the_connection_ends(self):
        for how in ("lost", "unanswered"):
            for s, before, result, page in self.each(how):
                with self.subTest(page, how=how):
                    self.assertIsNone(result)
                    if page != horaco.SAVE:
                        self.assertEqual(s.flash, before)
                    s.dead = False
                    for _ in range(s.lag + 1):
                        s.page("port.cgi")
                    if how == "lost" and len(s.forms) == 1:
                        self.assertIs(self.check(), False)
                    else:
                        self.assertIs(self.check(), True)
                        self.assertEqual((s.flash, s.run["lag"], s.run["loop"][0]), (s.run, {"Trunk1": {5, 6}}, "3"))


if __name__ == "__main__":
    unittest.main()
