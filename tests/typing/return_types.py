"""This file checks that actions that do not return TreeStatus are flagged
as type errors by pyrefly.
"""

import btreeny as bt


@bt.simple_action  # pyrefly: ignore[bad-argument-type]
def invalid_simple_action_none(blackboard: None):
    return None


@bt.simple_action  # pyrefly: ignore[bad-argument-type]
def invalid_simple_action_str(blackboard: None):
    return "Failed"


@bt.action  # pyrefly: ignore[bad-argument-type]
def invalid_action(node_id: bt.IdType):
    def tick(blackboard: None):
        return None

    yield tick
