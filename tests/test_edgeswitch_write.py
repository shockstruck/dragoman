"""Writing with the EdgeSwitch backend (agent/edgeswitch.py, agent/edgeswitch_plan.py) to a simulated switch that keeps its
settings (tests/edgeswitch_sim.py): what it ends up with counts, not which commands it was sent."""
import copy
import itertools
import json
import os
import tempfile
import unittest
from unittest import mock

import tests.util  # noqa: F401  (puts agent/ on the path)
import cliwrite
import edgeswitch
import edgeswitch_plan as plan
import lifecycle
from tests.edgeswitch_sim import EdgeSwitch
from tests.test_portcfg import cfg

NETS = [(1, "untagged"), (20, "exclude"), (30, "exclude")]
CHANGE = {5: {"pvid": 20, "@1": "exclude", "@2": "untagged", "@3": "tagged", "name": "Bob's desk!"}, 7: {"status": "disabled"}}


def config(ports=None, nets=NETS):
    return cfg(ports, nets)


class Writing(unittest.TestCase):
    def setUp(self):
        self.sw = EdgeSwitch()
        self.addCleanup(self.sw.close)
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.dir = d.name
        for patch in (mock.patch.object(cliwrite, "READ_BACK", (0, 0)), mock.patch.object(edgeswitch.clishell, "SSH_TIMEOUT", 5)):
            patch.start()
            self.addCleanup(patch.stop)

    def backend(self, **env):
        env = {"EDGESWITCH_HOST": "127.0.0.1", "EDGESWITCH_PORT": str(self.sw.port), "EDGESWITCH_USER": "reader",
               "EDGESWITCH_PW": "secret", "EDGESWITCH_UPLINK": "13", "EDGESWITCH_APPLY": "1", **env}
        with mock.patch.dict(os.environ, env):
            return edgeswitch.EdgeSwitchBackend(self.dir)

    def ready(self, **env):
        """A backend past its first push, which matched."""
        b = self.backend(**env)
        self.assertTrue(b.apply(config(nets=NETS[:1])))
        self.assertFalse(b.first.held)
        self.assertEqual(self.sw.typed, [])
        return b

    def refused(self, b, text, why):
        before = len(self.sw.typed)
        with self.assertLogs("dragoman", "INFO") as logs:
            self.assertIs(b.apply(text), False)
        self.assertIn(why, "\n".join(logs.output))
        self.assertEqual(self.sw.typed[before:], [])

    def test_a_change_is_made_read_back_and_saved(self):
        b = self.ready()
        self.assertTrue(b.apply(config(CHANGE)))
        p = self.sw.run["ports"]
        self.assertEqual((p[5]["pvid"], p[5]["member"], p[5]["tag"], p[5]["name"]),
                         (20, {1: "exclude", 20: "include", 30: "include"}, {30}, "Bobs desk"))
        self.assertFalse(p[7]["on"])
        self.assertEqual(set(self.sw.run["vlans"]), {1, 20, 30})
        self.assertEqual((self.sw.saves, self.sw.flash), (1, self.sw.run))
        typed = len(self.sw.typed)
        self.assertTrue(b.apply(config(CHANGE)))               # nothing left to do, and nothing saved again
        self.assertEqual((len(self.sw.typed), self.sw.saves), (typed, 1))
        self.assertTrue(b.apply(config()))                     # and back: a name in UniFi's default form stays
        p = self.sw.run["ports"]
        self.assertEqual((p[5]["pvid"], p[7]["on"], p[5]["name"]), (1, True, "Bobs desk"))
        self.assertEqual(b.read_config().ports[5]._replace(name=None), b.read_config().ports[1])

    def test_every_kind_of_port_to_every_other(self):
        kinds = [{}, {"pvid": 20, "@1": "exclude", "@2": "untagged"}, {"@2": "tagged"}, {"@2": "tagged", "@3": "tagged"},
                 {"pvid": 20, "@1": "tagged", "@2": "untagged"}, {"@1": "exclude", "@3": "tagged"}, {"status": "disabled"}]
        b, todo, at = self.ready(), set(itertools.permutations(range(len(kinds)), 2)), 0
        while todo:              # one walk over every pair, each step a change
            to = next((z for a, z in sorted(todo) if a == at), None)
            to = min(todo)[0] if to is None else to
            todo.discard((at, to))
            with self.subTest(a=at, z=to):
                self.assertTrue(b.apply(config({5: kinds[to]})))
            at = to
        others = {n: p for n, p in self.sw.run["ports"].items() if n != 5}
        self.assertEqual({str(p["member"]) + str(p["tag"]) for p in others.values()}, {"{1: 'include'}set()"})

    def test_never_without_an_untagged_vlan_on_the_way(self):
        seen = []

        def watch(at):
            def look():
                self.sw.strike.pop(at)
                out = self.sw._interface(self.sw.run["ports"][5], at)
                p = self.sw.run["ports"][5]
                seen.append(p["member"].get(p["pvid"]) == "include")
                return out
            return look
        b = self.ready()
        text = config({5: {"pvid": 20, "@1": "exclude", "@2": "untagged"}})
        for c in ("vlan participation include 20", "vlan pvid 20", "vlan participation exclude 1"):
            self.sw.strike[c] = watch(c)
        self.assertTrue(b.apply(text))
        self.assertEqual(seen, [True] * 3)

    def test_a_dry_run_and_the_read_only_mode_send_nothing(self):
        for env in ({"EDGESWITCH_APPLY": "0", "FIRST_PUSH": "apply"}, {"EDGESWITCH_APPLY": "0", "EDGESWITCH_READ_ONLY": "1"}):
            with self.subTest(env), mock.patch.dict(os.environ, env), self.assertLogs("dragoman", "INFO") as logs:
                b = self.backend(**env)
                self.assertTrue(b.apply(config(CHANGE)))
                self.assertEqual(self.sw.typed, [])
                self.assertEqual("would send vlan pvid 20" in "\n".join(logs.output), "EDGESWITCH_READ_ONLY" not in env)

    def test_the_first_push_waits_until_it_matches(self):
        self.sw.run["ports"][5]["on"] = False
        b = self.backend()
        self.assertIs(b.apply(config()), lifecycle.HELD)
        self.assertEqual(self.sw.typed, [])

    def test_what_is_refused(self):
        b = self.ready()
        self.refused(b, config({13: {"status": "disabled"}}), "is the uplink and would be disabled")
        self.refused(b, config({13: {"pvid": 20, "@1": "exclude", "@2": "untagged"}}), "its untagged VLAN would change")
        self.refused(b, config({5: {"@1": "exclude"}}), "would have no VLAN at all")
        self.refused(b, config({5: {"pvid": 4094}}), "goes up to 4093")
        self.refused(b, config({13: {"stp.port_mode": "disabled"}}), "its spanning tree would be switched off")
        self.sw.strike["show vlan brief"] = "refuse"
        self.refused(b, config({5: {"status": "disabled"}}), "does not list its VLANs")
        self.sw.strike.clear()
        self.sw.up = {6}
        self.refused(b, config({5: {"status": "disabled"}}), "has no link")
        self.refused(self.backend(EDGESWITCH_PROTECT="5-6", EDGESWITCH_UPLINK="6"), config({5: {"name": "x"}}), "EDGESWITCH_PROTECT")

    def test_the_uplink_keeps_the_management_vlan(self):
        b = self.ready()
        self.assertTrue(b.apply(config({13: {"@2": "tagged", "@3": "tagged"}})))
        self.sw.run["management"] = 30
        self.refused(b, config(), "lose the tagged VLANs [30], which the switch is managed in")
        self.sw.strike["show network"] = "refuse"
        self.refused(b, config({13: {"@3": "tagged"}}), "may be the management VLAN")
        self.sw.strike.clear()
        self.assertTrue(b.apply(config({13: {"@3": "tagged"}})))       # 20 may go

    def test_a_refused_command_takes_the_whole_change_back(self):
        for bad, how in (("vlan pvid 20", "refuse"), ("vlan pvid 20", "ignore"), ("vlan 30", "refuse"), ("vlan tagging 30", "cut"),
                         ("shutdown", "ignore")):
            with self.subTest(bad=bad, how=how):
                self.sw.restart()
                b = self.ready() if not self.sw.typed else self.backend()
                before = b.read_config()
                typed = len(self.sw.typed)
                self.sw.strike = {bad: how}
                self.assertIs(b.apply(config(CHANGE)), False)
                self.sw.strike = {}
                after = b.read_config()
                self.assertEqual({i: p._replace(name=None) for i, p in after.ports.items()}, dict(before.ports))
                self.assertEqual((after.vlans, self.sw.saves), (before.vlans, 0))
                self.assertGreater(len(self.sw.typed), typed)
                self.refused(self.backend(), config(CHANGE), "failed on the switch before")      # also after a restart
                self.sw.typed.clear()
                os.remove(os.path.join(self.dir, "edgeswitch-change.json"))

    def test_a_lockout_and_a_restart_of_the_switch(self):
        b = self.ready()
        self.sw.strike["vlan pvid 20"] = "drop"
        self.assertIsNone(b.apply(config(CHANGE)))
        self.assertIsNone(b.apply(config(CHANGE)))             # still away
        self.sw.strike.clear()
        self.sw.restart()
        b = self.backend()                                     # the agent restarted too
        self.refused(b, config(CHANGE), "failed on the switch before")
        self.assertEqual((self.sw.run, self.sw.saves), (self.sw.flash, 0))
        self.assertTrue(b.apply(config({7: {"status": "disabled"}})))

    def test_an_agent_stopped_half_way_undoes_or_keeps_the_change(self):
        b = self.ready()
        with mock.patch.object(b, "_read_back", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            b.apply(config(CHANGE))
        self.assertTrue(self.backend().apply(config(CHANGE)))         # all of it was there: kept, and saved
        self.assertEqual((self.sw.saves, self.sw.flash), (1, self.sw.run))
        b = self.backend()
        self.sw.strike["vlan pvid 1"] = "cut"
        with mock.patch.object(b, "_read_back", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            b.apply(config())
        self.sw.strike.clear()
        self.refused_after_undo = self.backend().apply(config())
        self.assertIs(self.refused_after_undo, False)
        self.assertEqual((self.sw.run["ports"][5]["pvid"], self.sw.run["ports"][7]["on"]), (20, False))

    def test_somebody_else_at_the_switch(self):
        b = self.ready()
        read, calls = b.read_config, itertools.count()

        def reading():
            if next(calls) == 1:
                self.sw.run["ports"][9]["on"] = False
            return read()
        with mock.patch.object(b, "read_config", side_effect=reading):
            self.assertIsNone(b.apply(config(CHANGE)))
        self.assertEqual(self.sw.typed, [])

    def test_saving(self):
        b = self.ready(EDGESWITCH_SAVE="0")
        self.assertTrue(b.apply(config(CHANGE)))
        self.assertEqual(self.sw.saves, 0)
        self.sw.restart()
        self.assertEqual(self.sw.run["ports"][5]["pvid"], 1)
        b = self.backend()
        self.sw.strike["write memory confirm"] = "cut"
        self.assertIsNone(b.apply(config(CHANGE)))
        self.sw.strike.clear()
        self.assertTrue(self.backend().apply(config(CHANGE)))          # saved later, by an agent that was restarted
        self.assertEqual(self.sw.saves, 1)
        for answer in ("refuse", lambda: "Unable to save: flash error\n"):
            self.sw.strike["write memory confirm"] = answer
            with self.assertLogs("dragoman", "INFO") as logs:
                self.assertTrue(b.apply(config({7: {"status": "disabled" if answer == "refuse" else "enabled"}})))
            self.assertIn("save them by hand", "\n".join(logs.output))

    def test_a_name_the_switch_shortens_is_no_failure(self):
        self.sw.name_limit = 4
        b = self.ready()
        self.assertTrue(b.apply(config({5: {"name": "printer", "status": "disabled"}})))
        typed = len(self.sw.typed)
        self.assertTrue(b.apply(config({5: {"name": "printer", "status": "disabled"}})))
        self.assertEqual((len(self.sw.typed), self.sw.run["ports"][5]["name"], self.sw.saves), (typed, "prin", 1))

    def test_only_its_own_commands_can_be_sent(self):
        w = edgeswitch.Writer(mock.Mock())
        for bad in ("reload 1", "write memory", "clear config", "no vlan 1\nreload", "description 'a' reload", "description 'a\nb'", "interface 3/1",
                    "network mgmt_vlan 20", "vlan pvid 20 ", "username x password y", "copy a b", "show running-config"):
            with self.subTest(bad), self.assertRaises(edgeswitch.CliError):
                w._send(bad)


VLAN20 = {"pvid": 20, "@1": "exclude", "@2": "untagged"}
LAG = {"opmode": "aggregate", "lag": "3"}


class More(Writing):
    """Port modes, spanning tree, aggregations and PoE. `carried` is worked out here from what the switch runs, not by the agent."""
    # Writing's own tests are not run a second time
    locals().update({name: None for name in dir(Writing) if name.startswith("test_")})

    def carried(self, n):
        """(untagged VLAN or None, tagged VLANs) of a port, that of its port-channel if it is in one."""
        p = self.sw.run["ports"][n]
        p = self.sw.run["lags"][p["lag"]] if p["lag"] else p
        vlans = set(self.sw.run["vlans"])
        if p["mode"] == "Access":
            return p["access"], set()
        if p["mode"] == "Trunk":
            allowed = vlans if p["allowed"] == "All" else p["allowed"] & vlans
            return p["native"] if p["native"] in allowed else None, allowed - {p["native"]}
        inside = {v for v, how in p["member"].items() if how == "include"}
        plain = inside - p["tag"]
        self.assertLessEqual(len(plain), 1)
        self.assertTrue(not plain or p["accept"] != "VLAN Only" and p["pvid"] in plain)
        self.assertTrue(not inside & p["tag"] or p["accept"] != "Admit Untagged Only")
        return next(iter(plain), None), inside & p["tag"]

    def forget_failure(self):
        path = os.path.join(self.dir, "edgeswitch-change.json")
        with open(path) as fh:
            note = json.load(fh)
        self.assertTrue(note.pop("failed"))
        with open(path, "w") as fh:
            json.dump(note, fh)

    def assertCarries(self, n, native, tagged=()):
        self.assertEqual(self.carried(n), (native, set(tagged)))

    def test_a_port_keeps_its_mode_where_that_can_do_it(self):
        b, ports = self.ready(), self.sw.run["ports"]
        ports[4]["mode"], ports[5]["mode"] = "Access", "Trunk"
        ports[6].update(mode="Trunk", allowed={1})
        self.assertTrue(b.apply(config({4: VLAN20, 5: {"@2": "tagged", "@3": "tagged"}, 6: {"@2": "tagged"}})))
        self.assertEqual([ports[n]["mode"] for n in (4, 5, 6)], ["Access", "Trunk", "Trunk"])
        self.assertEqual((ports[5]["allowed"], ports[6]["allowed"]), ("All", {1, 20}))      # all it is, so it stays "all"
        self.assertCarries(4, 20)
        self.assertCarries(5, 1, {20, 30})
        self.assertCarries(6, 1, {20})
        self.assertTrue(b.apply(config({4: {"@2": "tagged"}, 5: {"@2": "tagged"}, 6: {"@1": "exclude", "@2": "tagged"}})))
        self.assertEqual([ports[n]["mode"] for n in (4, 5, 6)], ["General", "Trunk", "General"])
        self.assertCarries(4, 1, {20})
        self.assertCarries(5, 1, {20})
        self.assertCarries(6, None, {20})

    def test_general_settings_left_over_from_before_do_not_come_back(self):
        b = self.ready()
        self.sw.run["vlans"].update({20: "a", 30: "b", 40: "c"})
        for n, self.sw.hides in ((4, False), (5, True)):
            with self.subTest(hides=self.sw.hides):
                self.sw.run["ports"][n].update(mode="Access", member={1: "include", 30: "include", 40: "include"}, tag={20, 30},
                                               accept="Admit Untagged Only", pvid=40)
                self.assertTrue(b.apply(config({4: {"@2": "tagged"}, n: {"@2": "tagged"}})))
                self.assertCarries(n, 1, {20})

    def test_a_mode_change_that_fails_is_taken_back(self):
        for mode, more in (("Access", {"access": 1}), ("Trunk", {"allowed": {1}}), ("Trunk", {})):
            with self.subTest(mode, **more):
                self.sw.restart()
                self.sw.run["ports"][4].update(mode=mode, **more)
                self.sw.flash = copy.deepcopy(self.sw.run)
                before, b = self.carried(4), self.backend()
                self.assertTrue(b.apply(config(nets=NETS[:1])))
                self.sw.strike = {"spanning-tree edgeport": "refuse"}
                self.assertIs(b.apply(config({4: {"@1": "exclude", "@2": "tagged", "stp.edge": "enabled"}})), False)
                self.sw.strike = {}
                self.assertEqual((self.sw.run["ports"][4]["mode"], self.carried(4), set(self.sw.run["vlans"])), (mode, before, {1}))
                self.forget_failure()

    def test_the_uplink_keeps_its_mode(self):
        b = self.ready()
        self.sw.run["ports"][13]["mode"] = "Access"
        self.refused(b, config({13: {"@2": "tagged"}}), "would have to leave access mode")
        self.sw.run["ports"][13]["mode"] = "Trunk"
        self.assertTrue(b.apply(config({13: {"@2": "tagged"}})))
        self.assertCarries(13, 1, {20})

    def test_spanning_tree(self):
        b, ports = self.ready(), self.sw.run["ports"]
        self.assertTrue(b.apply(cfg({4: {"stp.port_mode": "disabled"}, 5: {"stp.edge": "enabled"}, 6: {"stp.edge": "disabled"}}, NETS[:1], 4096)))
        self.assertEqual((ports[4]["stp"], ports[5]["edgeport"], ports[6]["autoedge"], self.sw.run["priority"]), (False, True, False, 4096))
        self.sw.run["stp"] = False
        self.assertTrue(b.apply(config(nets=NETS[:1])))
        self.assertEqual((ports[4]["stp"], ports[5]["edgeport"], ports[6]["autoedge"], self.sw.run["priority"], self.sw.run["stp"]),
                         (True, False, True, 32768, True))
        self.sw.strike = {"spanning-tree edgeport": "refuse"}
        self.assertIs(b.apply(cfg({4: {"stp.port_mode": "disabled"}, 5: {"stp.edge": "enabled"}}, NETS[:1], 4096)), False)
        self.assertEqual((ports[4]["stp"], self.sw.run["priority"]), (True, 32768))

    def test_one_answer_that_is_missing_does_not_take_spanning_tree_away(self):
        self.sw.strike = {"show spanning-tree summary": "refuse", "show spanning-tree interface detailed 0/4": "refuse",
                          "show spanning-tree interface detailed 3/2": "refuse"}
        self.sw.run["ports"][4]["stp"] = False
        b = self.backend()
        with self.assertLogs("dragoman", "INFO") as logs:
            self.assertTrue(b.apply(config(nets=NETS[:1])))
            self.assertTrue(b.apply(cfg({4: {"stp.edge": "enabled", "name": "x"}, 5: {"stp.port_mode": "disabled"}}, NETS[:1], 4096)))
        self.assertEqual("\n".join(logs.output).count("does not say how the spanning tree of 0/4, 3/2 is set"), 1)
        self.assertLessEqual({"stp", "stp-auto-edge"}, b.features)
        ports = self.sw.run["ports"]
        self.assertEqual((ports[4]["stp"], ports[4]["edgeport"], ports[4]["name"], ports[5]["stp"], self.sw.run["priority"]),
                         (False, False, "x", False, 4096))

    def test_a_switch_that_says_nothing_about_the_whole_of_it(self):
        self.sw.strike = {"show spanning-tree summary": "refuse", "show spanning-tree": "refuse"}
        b = self.backend()
        with self.assertLogs("dragoman", "INFO") as logs:
            self.assertTrue(b.apply(config(nets=NETS[:1])))
        self.assertNotIn("stp", b.features)
        self.assertIn("Not understood: 'show spanning-tree summary', 'show spanning-tree'", "\n".join(logs.output))

    def test_firmware_that_does_not_say_how_its_spanning_tree_is_set(self):
        self.sw.strike = {f"show spanning-tree interface detailed 0/{n}": "refuse" for n in range(1, 17)}
        self.sw.run["ports"][4]["stp"] = False
        b = self.backend()
        self.assertTrue(b.apply(config(nets=NETS[:1])))
        self.assertFalse({"stp", "stp-auto-edge"} & b.features)
        self.assertTrue(b.apply(config({4: {**VLAN20, "stp.edge": "enabled"}})))
        self.assertCarries(4, 20)
        self.assertFalse(self.sw.run["ports"][4]["stp"] or self.sw.run["ports"][4]["edgeport"])

    def test_an_aggregation_is_made_changed_and_taken_apart(self):
        b, ports, lags = self.ready(), self.sw.run["ports"], self.sw.run["lags"]
        ports[4]["lacp"] = False
        lags[1].update(static=True, on=False, member={1: "exclude", 30: "include"}, stp=False)
        self.assertTrue(b.apply(config({4: {**LAG, "@2": "tagged"}, 5: LAG, 7: VLAN20})))
        self.assertEqual([ports[n]["lag"] for n in (4, 5, 6, 7)], [1, 1, 0, 0])
        self.assertEqual((ports[4]["lacp"], lags[1]["static"], lags[1]["on"], lags[1]["stp"]), (True, False, True, True))
        self.assertCarries(4, 1, {20})
        self.sw.up |= {4, 5}
        rows = b.read_state()[0]
        self.assertEqual((rows[3]["aggregate_num_ports"], rows[4]["aggregated_by"], rows[3]["stp_state"]), (2, 4, "forwarding"))
        # Another number for it in UniFi, a third port and other VLANs: the same port-channel
        self.assertTrue(b.apply(config({n: {"opmode": "aggregate", "lag": "1", **VLAN20, "@3": "tagged"} for n in (4, 5, 6)})))
        self.assertEqual([ports[n]["lag"] for n in (4, 5, 6)], [1, 1, 1])
        self.assertCarries(5, 20, {30})
        typed = len(self.sw.typed)
        self.assertTrue(b.apply(config({n: {"opmode": "aggregate", "lag": "1", **VLAN20, "@3": "tagged"} for n in (4, 5, 6)})))
        self.assertEqual(len(self.sw.typed), typed)
        self.assertTrue(b.apply(config({4: VLAN20})))
        self.assertEqual([ports[n]["lag"] for n in (4, 5, 6)], [0, 0, 0])
        self.assertCarries(4, 20)
        self.assertCarries(5, 1)

    def test_a_port_that_leaves_an_aggregation_gets_all_its_settings(self):
        left = {"member": {1: "exclude", 30: "include"}, "tag": {1, 20}, "pvid": 30, "stp": False, "edgeport": True}
        for self.sw.leaves in ({}, left):
            with self.subTest(self.sw.leaves):
                b = self.ready() if not self.sw.typed else self.backend()
                self.assertTrue(b.apply(config({4: {**LAG, **VLAN20}, 5: LAG})))
                self.assertTrue(b.apply(config({4: VLAN20})))       # the same VLANs as the aggregation had
                self.assertCarries(4, 20)
                self.assertCarries(5, 1)
                self.assertTrue(self.sw.run["ports"][4]["stp"] and not self.sw.run["ports"][4]["edgeport"])
                self.assertTrue(b.apply(config()))

    def test_an_aggregation_that_fails_is_taken_back(self):
        b = self.ready()
        for bad in ("addport 3/1", "vlan tagging 30"):
            with self.subTest(bad):
                self.sw.strike = {bad: "refuse"}
                self.assertIs(b.apply(config({4: {**LAG, "@3": "tagged"}, 5: LAG, 7: {"status": "disabled"}})), False)
                self.sw.strike = {}
                self.assertEqual({p["lag"] for p in self.sw.run["ports"].values()}, {0})
                self.assertEqual((self.carried(4), self.sw.run["ports"][7]["on"], set(self.sw.run["vlans"])), ((1, set()), True, {1}))
                self.forget_failure()
                b = self.backend()
        self.assertTrue(b.apply(config({4: LAG, 5: LAG})))
        self.sw.strike = {"deleteport 3/1": "ignore"}
        self.assertIs(b.apply(config({4: VLAN20})), False)
        self.assertEqual([self.sw.run["ports"][n]["lag"] for n in (4, 5)], [1, 1])

    def test_aggregations_that_are_refused(self):
        b, ports = self.ready(), self.sw.run["ports"]
        self.refused(b, config({12: LAG, 13: LAG}), "is the uplink and its link aggregation would change")
        self.refused(b, config({n: LAG for n in range(1, 10)}), "at most 8 ports")
        self.sw.run["lags"][1]["static"], ports[4]["lag"], ports[5]["lag"] = True, 1, 1
        self.refused(b, config({4: LAG, 5: LAG, 6: LAG}), "is a static link aggregation")
        self.assertTrue(b.apply(config({4: {**LAG, **VLAN20}, 5: LAG})))       # its ports stay, so it stays static
        self.assertTrue(self.sw.run["lags"][1]["static"])
        for n in range(2, 7):
            ports[2 * n + (4 if n > 4 else 2)]["lag"] = n
        self.refused(self.backend(EDGESWITCH_PORTS="0/1-5,0/13", EDGESWITCH_UPLINK="6"), config({1: LAG, 2: LAG, 4: {**LAG, "lag": "1", **VLAN20}, 5: {**LAG, "lag": "1"}}),
                     "no port-channel left")
        ports[7]["lag"] = 1
        self.refused(self.backend(EDGESWITCH_PORTS="0/1-5,0/13", EDGESWITCH_UPLINK="6"), config({4: LAG, 5: LAG}), "also has ports that are not mapped")

    def test_an_uplink_that_is_an_aggregation(self):
        ports = self.sw.run["ports"]
        ports[12]["lag"], ports[13]["lag"], self.sw.up = 2, 2, {12, 13}
        two = {12: LAG, 13: LAG}
        b = self.backend()
        self.assertTrue(b.apply(config(two, NETS[:1])))
        self.assertFalse(b.first.held)
        self.refused(b, config({n: {**LAG, **VLAN20} for n in two}), "its untagged VLAN would change")
        self.refused(b, config(), "its link aggregation would change")
        self.assertTrue(b.apply(config({n: {**LAG, "@2": "tagged"} for n in two})))
        self.assertCarries(13, 1, {20})

    def test_isolation_and_storm_control(self):
        b, ports = self.ready(), self.sw.run["ports"]
        storm = {"stormctrl.status": "enabled", "stormctrl.type": "level", "stormctrl.bcast": "5", "stormctrl.ucast": "20"}
        self.assertTrue(b.apply(config({4: {"isolation": "enabled", **storm}, 5: {**storm, "stormctrl.type": "rate"}, 6: {"isolation": "enabled"}}, NETS[:1])))
        self.assertEqual([ports[n]["protected"] for n in (4, 5, 6)], [True, False, True])
        self.assertEqual((ports[4]["storm"], ports[5]["storm"], ports[6]["storm"]),
                         ({"broad": ("level", 5), "uni": ("level", 20)}, {"broad": ("rate", 5), "uni": ("rate", 20)}, {}))
        self.assertTrue(b.apply(config({4: {**storm, "stormctrl.type": "rate", "stormctrl.ucast": "", "stormctrl.mcast": "9"}}, NETS[:1])))
        self.assertEqual((ports[4]["storm"], ports[5]["storm"], ports[4]["protected"]), ({"broad": ("rate", 5), "multi": ("rate", 9)}, {}, False))
        with self.assertLogs("dragoman", "INFO") as logs:
            self.assertTrue(b.apply(config({4: {**storm, "stormctrl.bcast": "101", "stormctrl.ucast": ""}}, NETS[:1])))
        self.assertIn("is not one the switch has; left out", "\n".join(logs.output))
        self.assertEqual(ports[4]["storm"], {})
        self.sw.strike = {"switchport protected 0": "refuse"}
        self.assertIs(b.apply(config({4: {"isolation": "enabled", **storm}}, NETS[:1])), False)
        self.assertEqual((ports[4]["storm"], ports[4]["protected"]), ({}, False))

    def test_isolation_of_an_aggregation(self):
        b = self.ready()
        self.assertTrue(b.apply(config({4: {**LAG, "isolation": "enabled"}, 5: {**LAG, "isolation": "enabled"}}, NETS[:1])))
        self.assertTrue(self.sw.run["lags"][1]["protected"])
        self.assertTrue(b.apply(config(nets=NETS[:1])))
        self.assertFalse(self.sw.run["ports"][4]["protected"])

    def test_a_forced_speed(self):
        def forced(speed, duplex="enabled"):
            return {"autoneg": "disabled", "speed": str(speed), "duplex": duplex}
        b, ports = self.ready(), self.sw.run["ports"]
        with self.assertLogs("dragoman", "INFO") as logs:
            self.assertTrue(b.apply(config({4: forced(10000), 13: forced(10000), 14: forced(100, "disabled"), 5: forced(2500)}, NETS[:1])))
        said = "\n".join(logs.output)
        self.assertEqual([ports[n]["speed"] for n in (4, 5, 13, 14)], ["10G Full", "", "", "100 Half"])
        for words in ("port 4: WARNING: held to 10000 Mbit/s full duplex", "port 13: speed 10000 Mbit/s full duplex is NOT set, as this is the uplink",
                      "port 5: speed 2500 Mbit/s full duplex is not one the switch has"):
            self.assertIn(words, said)
        typed = len(self.sw.typed)
        self.assertTrue(b.apply(config({4: forced(10000), 13: forced(10000), 14: forced(100, "disabled"), 5: forced(2500)}, NETS[:1])))
        self.assertEqual(len(self.sw.typed), typed)
        ports[13]["speed"] = "10G Full"                     # set on the switch: it stays when UniFi says automatic
        self.assertTrue(b.apply(config({14: forced(100, "disabled")}, NETS[:1])))
        self.assertEqual([ports[n]["speed"] for n in (4, 13, 14)], ["", "10G Full", "100 Half"])

    def test_the_speed_of_every_port_beside_the_uplink_is_left_alone(self):
        ports = self.sw.run["ports"]
        ports[12]["lag"], ports[13]["lag"], self.sw.up = 2, 2, {12, 13}
        slow = {"autoneg": "disabled", "speed": "1000", "duplex": "enabled"}
        b = self.backend()
        self.assertIs(b.apply(config({12: LAG, 13: LAG}, NETS[:1])), True)
        self.assertIs(b.apply(config({12: {**LAG, **slow}, 13: {**LAG, **slow}}, NETS[:1])), True)
        self.assertEqual((ports[12]["speed"], ports[13]["speed"], self.sw.typed), ("", "", []))

    def test_a_speed_that_does_not_go_back_does_not_keep_the_rest(self):
        b, ports = self.ready(), self.sw.run["ports"]
        self.sw.strike = {"auto-negotiate": "refuse", "vlan pvid 20": "ignore"}
        fast = {"autoneg": "disabled", "speed": "1000", "duplex": "enabled"}
        self.assertIs(b.apply(config({4: {**VLAN20, **fast}, 5: {"status": "disabled", **fast}}, NETS)), False)
        self.assertEqual((self.carried(4), ports[5]["on"], set(self.sw.run["vlans"])), ((1, set()), True, {1}))
        self.assertEqual((ports[4]["speed"], ports[5]["speed"]), ("1000 Full", "1000 Full"))
        self.sw.strike = {}
        self.assertTrue(b.apply(config(nets=NETS[:1])))         # not stuck, and it gets there with the next config
        self.assertEqual((ports[4]["speed"], ports[5]["speed"]), ("", ""))

    def test_undo_goes_on_after_a_refused_setting_but_not_after_a_refused_interface(self):
        b = self.ready()
        self.sw.strike = {"auto-negotiate": "refuse", "interface 0/5": "refuse"}
        b._send(["configure", "interface 0/4", "auto-negotiate", "shutdown", "exit", "exit"], lenient=True)
        self.assertFalse(self.sw.run["ports"][4]["on"])
        for lenient in (True, False):
            with self.assertRaises(edgeswitch.CliError):
                b._send(["configure", "interface 0/5", "shutdown"], lenient=lenient)
        with self.assertRaises(edgeswitch.CliError):
            b._send(["configure", "interface 0/4", "auto-negotiate", "no shutdown"])
        self.assertEqual((self.sw.typed[-1], self.sw.run["ports"][4]["on"]), ("auto-negotiate", False))

    def test_an_egress_limit_in_whole_percents(self):
        b, ports = self.ready(), self.sw.run["ports"]
        ask = lambda **kbps: config({int(n[1:]): {"egress_rate_limit_kbps": str(v)} for n, v in kbps.items()}, NETS[:1])
        with self.assertLogs("dragoman", "INFO") as logs:
            self.assertTrue(b.apply(ask(p5=250000, p6=50000, p13=9999999)))       # no link, 10G and 1G
        self.assertEqual([ports[n]["shape"] for n in (5, 6, 13)], [25, 1, 0])
        said = "\n".join(logs.output)
        self.assertIn("port 6: egress limit 50000 kbit/s is set as 100000 kbit/s", said)
        self.assertIn("port 13: egress limit 9999999 kbit/s is set as none", said)
        self.assertNotIn("port 5: egress limit", said)
        self.sw.up.add(5)                                       # 10G comes up: a quarter of that is ten times as much
        self.assertTrue(b.apply(ask(p5=250000, p6=50000)))
        self.assertEqual(ports[5]["shape"], 2)
        self.sw.up.discard(5)                                   # and what was right for the link is kept without it
        typed = len(self.sw.typed)
        self.assertTrue(b.apply(ask(p5=250000, p6=50000)))
        self.assertEqual(len(self.sw.typed), typed)
        self.assertTrue(b.apply(config(nets=NETS[:1])))
        self.assertEqual([ports[n]["shape"] for n in (5, 6)], [0, 0])

    def snooping(self, *vlans, querier=False):
        """A config with networks 20 and 30, IGMP snooping on in some of its VLANs."""
        return config() + "".join(f"\nswitch.vlan.{n}.igmp_snooping={str(v in vlans).lower()}" + f"\nswitch.vlan.{n}.igmp_querier_status=true" * querier
                                  for n, (v, _) in enumerate(NETS, 1))

    def test_igmp_snooping(self):
        b = self.ready()
        self.assertTrue(b.apply(self.snooping(20, 30)))         # in VLANs that are made with it
        self.assertEqual((self.sw.run["igmp"], self.sw.run["snoop"]), (True, {20, 30}))
        self.assertTrue(b.apply(self.snooping(1, 30, querier=True)))
        self.assertEqual(self.sw.run["snoop"], {1, 30})
        typed = len(self.sw.typed)
        self.assertTrue(b.apply(self.snooping(1, 30)))
        self.assertEqual(len(self.sw.typed), typed)
        self.sw.strike = {"no set igmp 1": "ignore"}
        self.assertIs(b.apply(self.snooping(20)), False)
        self.sw.strike = {}
        self.assertEqual(self.sw.run["snoop"], {1, 30})
        self.assertTrue(b.apply(self.snooping()))
        self.assertEqual(self.sw.run["snoop"], set())

    def test_igmp_snooping_that_fails_with_new_vlans_is_taken_back(self):
        b = self.ready()
        self.sw.strike = {"set igmp 30": "refuse"}
        self.assertIs(b.apply(self.snooping(20, 30)), False)
        self.assertEqual((self.sw.run["snoop"], set(self.sw.run["vlans"]), self.sw.run["igmp"]), (set(), {1}, False))

    def test_what_the_switch_does_not_say_is_not_offered_and_the_rest_works(self):
        cases = (("show storm-control all", "storm-control"), ("show igmpsnooping", "igmp-snooping"), ("show igmpsnooping 1", "igmp-snooping"),
                 ("show interfaces cos-queue 0/3", "egress-rate-limit"))
        for n, (command, feature) in enumerate(cases):
            with self.subTest(command):
                self.sw.strike = {command: "refuse"}
                b = self.backend()
                with self.assertLogs("dragoman", "INFO") as logs:
                    self.assertTrue(b.apply(config({4: VLAN20}) if n else config(nets=NETS[:1])))
                    self.assertTrue(b.apply(self.snooping(20) + f"\nswitch.port.7.status={('disabled', 'enabled')[n % 2]}"
                                            "\nswitch.port.7.stormctrl.status=enabled\nswitch.port.7.stormctrl.type=level\nswitch.port.7.stormctrl.mcast=7"))
                self.assertIn(f"{command!r} is not understood", "\n".join(logs.output))
                self.assertNotIn(feature, b.features)
                self.assertEqual((self.sw.run["ports"][7]["on"], bool(self.sw.run["ports"][7]["storm"])), (bool(n % 2), n > 0))
                self.sw.run["ports"][7]["storm"].clear()

    def test_reset_stats_and_restart(self):
        wait = mock.patch.object(edgeswitch, "KEY_WAIT", 0.3)
        wait.start()
        self.addCleanup(wait.stop)
        for self.sw.asks, self.sw.enter in ((True, False), (True, True), (False, False)):
            b = self.backend() if self.sw.cleared else self.ready()
            b.read_state()
            b.clear_counters(5)
            b.clear_counters(None)
            b.clear_counters(99)
        self.assertEqual(self.sw.cleared, ["0/5", ""] * 3)
        dry = self.backend(EDGESWITCH_APPLY="0", EDGESWITCH_ALLOW_REBOOT="1")
        dry.read_state()
        dry.clear_counters(5)
        self.assertIs(dry.reboot({}), False)
        self.assertIs(b.reboot({}), False)
        self.assertEqual((len(self.sw.cleared), self.sw.restarts), (6, 0))
        b = self.backend(EDGESWITCH_ALLOW_REBOOT="1", EDGESWITCH_SAVE="0")
        for self.sw.enter in (False, True):
            self.assertTrue(b.reboot({}))
            self.assertTrue(b.apply(config({5: {"status": "disabled"}}, NETS[:1])))      # not saved, and a restart does not save it
            self.assertTrue(b.reboot({}))
            self.assertEqual((self.sw.saves, self.sw.run["ports"][5]["on"]), (0, True))
        self.assertEqual(self.sw.restarts, 4)
        for how in ("cut", "refuse"):
            self.sw.strike = {"reload": how}
            with self.subTest(how), self.assertRaises((ValueError, OSError)):
                b.reboot({})
        self.assertEqual(self.sw.restarts, 4)

    def test_cpu_and_memory(self):
        system = self.backend().read_state()[1]
        self.assertEqual((system["cpu"], system["mem_used"], system["mem_total"]), ("1.55", 423227392, 529678336))
        self.assertEqual(edgeswitch.load(""), {})

    def test_poe(self):
        self.sw = EdgeSwitch(poe=range(1, 9))
        self.addCleanup(self.sw.close)
        ports = self.sw.run["ports"]
        ports[3]["poe"] = "Passive24V"
        b = self.backend(EDGESWITCH_POE="1")
        on = {n: {"poe": "auto"} for n in range(1, 9)}
        self.assertTrue(b.apply(config(on, NETS[:1])))
        self.assertFalse(b.first.held)
        rows, status = b.read_state()[0], b.poe_status()
        self.assertEqual((set(b.poe_ports()), status[6]["poe_power"], status[6]["poe_class"], status[5]["poe_good"], status[3]["poe_mode"]),
                         (set(range(1, 9)), "12.40", "Class 4", False, "pasv24"))
        self.assertTrue(b.apply(config({**on, 5: {"poe": "shutdown"}}, NETS[:1])))
        self.assertEqual([ports[n]["poe"] for n in (3, 4, 5)], ["Passive24V", "Auto", "Shutdown"])
        self.assertTrue(b.apply(config({**on, 4: {"poe": "passive24v"}}, NETS[:1])))
        self.assertEqual([ports[n]["poe"] for n in (3, 4, 5)], ["Passive24V", "Auto", "Auto"])
        typed = len(self.sw.typed)
        with mock.patch.object(edgeswitch, "POE_OFF", 0):
            b.power_cycle(6)
            self.assertEqual([c for c in self.sw.typed[typed:] if "poe" in c], ["poe opmode shutdown", "poe opmode auto"])
            typed = len(self.sw.typed)
            for n in (3, 13, 0, 99):
                b.power_cycle(n)
            for b.protect, b.uplink in ((frozenset({6}), 13), (frozenset(), 6)):
                b.power_cycle(6)
        self.assertEqual((len(self.sw.typed), len(rows)), (typed, 16))
        self.assertNotIn("poe", self.backend().offers)

    def test_an_upgrade_that_offers_more_is_held_until_it_matches(self):
        self.sw.run["ports"][4]["stp"] = False
        b = self.backend()                           # what 0.18.0-rc.1 left: released, a record, and no note of what it offered
        b.first.release()
        b._write_record()
        os.remove(os.path.join(self.dir, "edgeswitch-change.json"))
        b = self.backend()
        self.assertIs(b.apply(config(nets=NETS[:1])), lifecycle.HELD)
        self.assertEqual(self.sw.typed, [])
        self.assertTrue(b.apply(config({4: {"stp.port_mode": "disabled"}}, NETS[:1])))
        self.assertFalse(self.backend().first.held)              # once, not at every start
        self.assertTrue(self.backend(EDGESWITCH_POE="1").first.held)
        with open(os.path.join(self.dir, "edgeswitch-change.json")) as fh:
            self.assertIn("poe", json.load(fh)["offers"])


class Planning(unittest.TestCase):
    A = plan.State(plain=frozenset({1}))

    def test_a_port_that_takes_untagged_frames_only_is_opened_for_tagged_ones(self):
        a = self.A._replace(accept="untagged")
        self.assertIn("vlan acceptframe all", plan.port_steps(a, a._replace(tagged=frozenset({20}), accept="all")))

    def test_a_disabled_port_goes_off_first_and_on_last(self):
        b = self.A._replace(enabled=False, tagged=frozenset({20}))
        self.assertEqual(plan.port_steps(self.A, b)[0], "shutdown")
        self.assertEqual(plan.port_steps(b, self.A)[-1], "no shutdown")

    def test_the_journal_keeps_a_state(self):
        s = {"0/1": self.A._replace(tagged=frozenset({30, 20}), name="x")}
        self.assertEqual(plan.load(plan.dump(s)), s)
        old = {"0/1": ["general", 1, [1], [], [], "all", True, ""]}        # as 0.18.0-rc.1 wrote it
        self.assertEqual(plan.load(old), {"0/1": self.A})


if __name__ == "__main__":
    unittest.main()
