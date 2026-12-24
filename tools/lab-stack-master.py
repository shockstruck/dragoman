"""The simulated stack with one difference: unit 1's MAC in stack_table is the device's own. tools/lab-stack.py runs
it inside the agent's container as a variant, to tell what the controller makes of that. The agent is not changed."""

import sys

sys.path.insert(0, "/app")
import dragoman  # noqa: E402

built = dragoman.stack_inform


def stack_inform(body, ports):
    body = built(body, ports)
    body["stack_table"][0]["mac"] = dragoman.MAC
    return body


dragoman.stack_inform = stack_inform
dragoman.main()
