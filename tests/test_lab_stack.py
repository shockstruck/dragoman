"""The stack test's reading of what the controller answered (tools/lab-stack.py): no Docker and no controller."""

import importlib.util
import os
import unittest

PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools", "lab-stack.py")
SPEC = importlib.util.spec_from_file_location("lab_stack", PATH)
lab = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(lab)


def run(units, adopted=True, **device):
    changes = [(u, p) for u, p in lab.CHANGES if u <= units]
    record = {
        "port_table": [{**({"unit_id": u} if units > 1 else {}), "port_idx": i}
                       for u in range(1, units + 1) for i in range(1, lab.PORTS_PER_UNIT + 1)],
        "port_overrides": [{**({"unit_id": u} if units > 1 else {}), "port_idx": p, "name": f"lab-u{u}p{p}"}
                           for u, p in changes],
        **({"stacking": {"members": [{"unit_id": 1}, {"unit_id": 2}]}, "stacking_group_id": "1"} if units > 1 else {}),
        **device,
    }
    return {"units": units, "pending": True, "adopted": adopted, "device": record, "override_answer": {"rc": "ok"}}


ONE = {"before": "a=1\n", "after": "a=1\nswitch.port.2.name=lab-u1p2\n"}
TWO = {"before": "a=1\n", "after": "a=1\nswitch.port.2.name=lab-u1p2\nstack.2.switch.port.3.name=lab-u2p3\n"}


class Verdict(unittest.TestCase):
    def test_works(self):
        self.assertEqual(lab.verdict(run(1), ONE, run(2), TWO), (0, "works"))

    def test_nothing_is_concluded_when_the_control_fails(self):
        code, line = lab.verdict(run(1, adopted=False), {}, run(2), TWO)
        self.assertEqual(code, 1)
        self.assertIn("no verdict", line)

    def test_refused_names_the_controllers_answer(self):
        stack = run(2, adopted=False, state=10, unsupported_reason=3)
        stack["adopt_answer"] = {"rc": "error", "msg": "api.err.Example"}
        self.assertEqual(lab.verdict(run(1), ONE, stack, {}),
                         (0, "refused: adopt answered error api.err.Example, state 10, unsupported_reason=3"))

    def test_in_part_names_what_is_missing(self):
        code, line = lab.verdict(run(1), ONE, run(2), ONE)
        self.assertEqual((code, line), (0, "works in part: no changed system_cfg line for unit 2 port 3"))
        code, line = lab.verdict(run(1), ONE, run(2, stacking=None, stacking_group_id=None), TWO)
        self.assertIn("0 stack member(s)", line)
        self.assertIn("no switch stack", line)

    def test_notes_leave_the_verdict_to_the_agent_as_it_is(self):
        stack = run(2)
        stack["override_answers"] = [{"rc": "error", "msg": "api.err.Example"}, {"rc": "ok"}]
        [note] = lab.notes(stack)
        self.assertIn("api.err.Example", note)

    def test_a_unit_1_line_does_not_count_for_unit_2(self):
        self.assertFalse(lab.sent_to(2, 3, ["switch.port.3.name=x", "stack.1.switch.port.3.name=x"]))
        self.assertTrue(lab.sent_to(1, 3, ["stack.1.switch.port.3.name=x"]))

    def test_credentials_are_hidden(self):
        creds = lab.Secrets()
        self.assertNotIn(creds.db, creds.hide(f"mongodb://unifi:{creds.db}@lab-mongo"))


class Settings(unittest.TestCase):
    def test_a_stack_needs_two_units(self):
        self.assertTrue(lab.formed([{"units": [{"index": 1}, {"index": 2}]}]))
        self.assertFalse(lab.formed([{"units": [{"index": 1}]}]))
        self.assertFalse(lab.formed({"meta": {"rc": "error"}}))

    def test_accepted_reads_both_apis(self):
        self.assertTrue(lab.accepted([{"also_sent": {}, "rc": "error"}, {"also_sent": {}, "rc": "ok"}]))
        self.assertFalse(lab.accepted([{"also_sent": {}, "rc": "error"}]))
        self.assertTrue(lab.accepted({"_id": "1", "lag_groups": []}))
        self.assertFalse(lab.accepted({"meta": {"rc": "error", "http": 400}}))

    def test_vlan_indexes_are_read_by_unit(self):
        text = "stack.1.switch.vlan.2.id=30\nstack.2.switch.vlan.3.id=30\nstack.2.switch.vlan.3.port.1.mode=tagged"
        self.assertEqual(lab.vlan_indexes(text), {1: {2: 30}, 2: {3: 30}})

    def test_config_shape_counts_lines_without_a_unit(self):
        self.assertEqual(lab.config_shape("# x\nswitch.port.1.name=a\n"),
                         {"lines": 1, "stack.status": None, "switch.port. lines without stack.": 1, "units": []})
        shape = lab.config_shape("stack.status=enabled\nstack.2.switch.port.1.name=a\n")
        self.assertEqual((shape["stack.status"], shape["units"]), ("enabled", [2]))

    def test_report_keeps_a_failed_step_apart_from_the_rest(self):
        run = {"attempts": [{"ports_per_unit": 52, "adopted": True, "formed": True}], "steps": [
            {"question": 2, "title": "first", "before": "a", "after": "b", "error": "RuntimeError: x"},
            {"question": 3, "title": "second", "before": "b", "after": "c", "answer": {}}]}
        text = lab.report_settings("10", run, {"b": "", "c": "stack.2.switch.port.7.lag=1\n"})
        self.assertIn("### first: not determinable: RuntimeError: x", text)
        self.assertIn("### second: accepted", text)
        self.assertIn("stack.2.switch.port.7.lag=1", text)

    def test_aggregation_fields_are_found_wherever_they_sit(self):
        record = {"flags": 1, "port_table": [{"unit_id": 2, "port_idx": 7, "op_mode": "aggregate", "lag_idx": 1},
                                             {"unit_id": 2, "port_idx": 8, "op_mode": "switch"}],
                  "stacking": {"lag_groups": []}}
        self.assertEqual(lab.lag_fields(record), {"port_table[2/7].op_mode": "aggregate",
                                                  "port_table[2/7].lag_idx": 1, "stacking.lag_groups": []})

    def test_every_case_is_undone_and_a_refusal_does_not_stop_the_next(self):
        overrides, groups, left = {}, [], []

        class Steps:
            mac = "02:00:00:00:00:01"

            class api:
                def device(mac):
                    return {"port_overrides": [{"unit_id": 1, "port_idx": 3}]}

            def ports(self, question, title, changed, drop=()):
                for key in drop:
                    overrides.pop(key, None)
                overrides.update({(e["unit_id"], e["port_idx"]): e for e in changed})
                left.append((question, len(overrides), len(groups)))

            def lags(self, question, title, lag_groups):
                groups[:] = lag_groups
                left.append((question, len(overrides), len(groups)))

        lab.lag_steps(Steps(), ("a", "b", "c"))
        for question in lab.LAG_QUESTIONS:
            self.assertEqual([x[1:] for x in left if x[0] == question][-1], (0, 0), question)

    def test_report_shows_the_lag_lines_of_both_groups(self):
        run = {"attempts": [{"ports_per_unit": 52, "adopted": True, "formed": True}],
               "steps": [{"question": 10, "title": "both", "before": "a", "after": "b", "answer": {}}]}
        text = lab.report_settings("10", run, {"b": "stack.1.switch.port.5.lag=1\nstack.2.switch.port.7.lag=1\n"})
        block = text.split("system_cfg lines about aggregation (2)")[1]
        self.assertIn("stack.1.switch.port.5.lag=1\nstack.2.switch.port.7.lag=1", block)


if __name__ == "__main__":
    unittest.main()
