"""Run state: the durable payload that survives crashes.

Two properties matter more than anything else about it.

**It is immutable.** Every transition returns a new state, so a checkpoint is a
snapshot of a value that cannot change under it. That is what makes "resume from
checkpoint N" mean the same thing on every machine and at every time.

**It stays small.** State is written after *every* node transition, so its size is
multiplied by the number of nodes in a run.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import Field

from anyagent.core.enums import NodeStatus, RunStatus
from anyagent.core.ids import CorrelationId, NodeId, RunId
from anyagent.core.models.common import CostBreakdown, DomainModel, TokenUsage, utcnow
from anyagent.core.models.llm import Message


class NodeExecution(DomainModel):
    """One attempt at one node. The unit of execution history."""

    node_id: NodeId
    #: Which attempt this is. Retries are per-agent, so the inspector needs it.
    attempt: int = Field(default=1, ge=1)
    status: NodeStatus = NodeStatus.PENDING
    started_at: datetime = Field(default_factory=utcnow)
    finished_at: datetime | None = None
    output: str = ""
    usage: TokenUsage = Field(default_factory=TokenUsage.zero)
    cost: CostBreakdown = Field(default_factory=CostBreakdown.zero)
    error: str | None = None

    @property
    def duration_ms(self) -> float | None:
        if self.finished_at is None:
            return None
        return (self.finished_at - self.started_at).total_seconds() * 1000

    def complete(self, status: NodeStatus, **fields: Any) -> NodeExecution:
        return self.evolve(status=status, finished_at=utcnow(), **fields)


class RunState(DomainModel):
    """The complete durable state of one run."""

    run_id: RunId
    correlation_id: CorrelationId
    task: str = Field(min_length=1, max_length=2000)

    current_node: NodeId | None = None
    #: Per-node execution counts. The loop guard reads this; without it a graph
    #: that cycles runs until the budget is gone.
    visit_counts: dict[NodeId, int] = Field(default_factory=dict)
    history: tuple[NodeExecution, ...] = ()

    #: Values passed between nodes — the plan, the draft, the summary.
    scratch: dict[str, str] = Field(default_factory=dict)
    result: str | None = None

    #: The tool-calling conversation, persisted so a run can pause for a human
    #: and resume days later mid-loop. Without this the model would have to be
    #: re-prompted on resume and might produce a *different* action than the one
    #: that was approved.
    messages: tuple[Message, ...] = ()
    #: The call awaiting a decision: ``{"tool": ..., "arguments": {...},
    #: "call_id": ..., "summary": ...}``.
    pending_action: dict[str, Any] | None = None
    #: Set once a human has decided, and consumed by the resumed node. Holds the
    #: human's edit when they modified before approving.
    approved_action: dict[str, Any] | None = None

    usage: TokenUsage = Field(default_factory=TokenUsage.zero)
    cost: CostBreakdown = Field(default_factory=CostBreakdown.zero)
    llm_call_count: int = Field(default=0, ge=0)

    #: Cooperative cancellation, observed at node boundaries so a cancel lands
    #: promptly without killing a process mid-write.
    cancellation_requested: bool = False

    # ------------------------------------------------------------------ #
    # Transitions. Each returns a new state; none mutates in place.
    # ------------------------------------------------------------------ #

    def enter_node(self, node_id: NodeId) -> RunState:
        counts = dict(self.visit_counts)
        counts[node_id] = counts.get(node_id, 0) + 1
        return self.evolve(current_node=node_id, visit_counts=counts)

    def visits(self, node_id: NodeId) -> int:
        return self.visit_counts.get(node_id, 0)

    def record(self, execution: NodeExecution) -> RunState:
        """Append a completed node attempt and roll its accounting into the totals."""
        return self.evolve(
            history=(*self.history, execution),
            usage=self.usage + execution.usage,
            cost=self.cost + execution.cost,
            llm_call_count=self.llm_call_count + (1 if execution.usage.total_tokens else 0),
        )

    def put(self, key: str, value: str) -> RunState:
        return self.evolve(scratch={**self.scratch, key: value})

    def finish(self, result: str) -> RunState:
        return self.evolve(result=result)

    def request_cancellation(self) -> RunState:
        return self.evolve(cancellation_requested=True)

    def with_messages(self, messages: tuple[Message, ...]) -> RunState:
        return self.evolve(messages=messages)

    def await_approval(self, action: dict[str, Any]) -> RunState:
        """Park the run on a pending action."""
        return self.evolve(pending_action=action, approved_action=None)

    def grant_approval(self, action: dict[str, Any]) -> RunState:
        """Record the decision. The human's edit, if any, is what executes."""
        return self.evolve(approved_action=action, pending_action=None)

    def clear_approval(self) -> RunState:
        """Consume the approval once the action has run, so a later loop
        iteration cannot reuse it for a second call."""
        return self.evolve(approved_action=None, pending_action=None)

    @property
    def is_awaiting_approval(self) -> bool:
        return self.pending_action is not None

    @property
    def last_error(self) -> str | None:
        for execution in reversed(self.history):
            if execution.error:
                return execution.error
        return None


class Run(DomainModel):
    """The run header: status and timing, separate from the state payload.

    Split so a run list renders without deserialising every state blob, and so a
    status update is a narrow write that does not contend with checkpoint writes.
    """

    id: RunId
    correlation_id: CorrelationId
    task: str
    status: RunStatus = RunStatus.PENDING
    current_node: NodeId | None = None
    created_at: datetime = Field(default_factory=utcnow)
    started_at: datetime | None = None
    finished_at: datetime | None = None
    attempt: int = Field(default=1, ge=1)
    total_tokens: int = Field(default=0, ge=0)
    result: str | None = None
    error: str | None = None

    @property
    def duration_seconds(self) -> float | None:
        if self.started_at is None:
            return None
        return ((self.finished_at or utcnow()) - self.started_at).total_seconds()
