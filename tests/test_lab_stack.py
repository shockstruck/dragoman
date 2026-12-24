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
        first, second = lab.notes(stack, run(2), TWO)
        self.assertIn("api.err.Example", first)
        self.assertTrue(second.endswith("the device's MAC: works"))

    def test_a_unit_1_line_does_not_count_for_unit_2(self):
        self.assertFalse(lab.sent_to(2, 3, ["switch.port.3.name=x", "stack.1.switch.port.3.name=x"]))
        self.assertTrue(lab.sent_to(1, 3, ["stack.1.switch.port.3.name=x"]))

    def test_credentials_are_hidden(self):
        creds = lab.Secrets()
        self.assertNotIn(creds.db, creds.hide(f"mongodb://unifi:{creds.db}@lab-mongo"))


if __name__ == "__main__":
    unittest.main()
