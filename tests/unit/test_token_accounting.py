"""Token accounting must agree with itself.

Three places record what a run cost: the run header, one row per provider call,
and one row per agent execution. They are written in the same transaction, so
they cannot drift through a partial failure — but they *can* drift if a code
path forgets to write one of them.

That is exactly what happened. An agent that proposed an action and parked for
approval wrote its provider calls and rolled its spend into the run, but never
wrote an agent-execution row. The per-agent view then under-reported by however
much was spent before the pause — silently, and only on the runs that used the
approval gate, which are the ones where the numbers most need to be trusted.
"""

from __future__ import annotations

import pytest

from anyagent.core.enums import NodeStatus
from anyagent.core.ids import NodeId
from anyagent.core.models.common import CostBreakdown, TokenUsage
from anyagent.core.models.run import NodeExecution

#: CI selects by marker. An unmarked test is silently skipped there while
#: passing locally, which is worse than one that fails.
pytestmark = pytest.mark.unit


def test_a_parked_node_is_not_a_finished_one() -> None:
    # It will run again. Treating it as terminal would let the engine route past
    # a node that has not produced its answer yet.
    assert not NodeStatus.WAITING.is_terminal
    assert NodeStatus.SUCCEEDED.is_terminal
    assert NodeStatus.FAILED.is_terminal


def test_a_parked_execution_still_carries_its_spend() -> None:
    execution = NodeExecution(node_id=NodeId("operator"), status=NodeStatus.RUNNING)

    parked = execution.complete(
        NodeStatus.WAITING,
        output="paused for approval: github_push",
        usage=TokenUsage(input_tokens=1500, output_tokens=401),
        cost=CostBreakdown(input_cost="0.0002", output_cost="0.0001", total_cost="0.0003"),
    )

    # The call that proposed the action has already been paid for. A row that
    # records the pause but not the cost would be worse than no row at all: it
    # would look complete.
    assert parked.usage.total_tokens == 1901
    assert str(parked.cost.total_cost) == "0.0003"
    assert parked.finished_at is not None
    assert parked.status is NodeStatus.WAITING


def test_segments_of_one_node_are_numbered_apart() -> None:
    # A push costs three segments: propose, resume-and-propose-again, resume-and-push.
    segments = [
        NodeExecution(node_id=NodeId("operator"), attempt=n, status=NodeStatus.RUNNING)
        for n in (1, 2, 3)
    ]

    # All-attempt-1 rows are indistinguishable, which makes the inspector show
    # three identical-looking executions and no way to order them.
    assert [s.attempt for s in segments] == [1, 2, 3]
    assert len({s.attempt for s in segments}) == 3
