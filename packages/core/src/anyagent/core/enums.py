"""Domain enumerations and the state machines they belong to.

Statuses are strings, not integers: a human reading a database row or a log line
should not need a lookup table, and adding a value must never renumber existing rows.

The transition maps are the single source of truth for state changes. The engine
consults them and raises ``StateTransitionError`` on a violation, so an illegal
transition is impossible to persist rather than merely discouraged.
"""

from __future__ import annotations

from enum import StrEnum


class RunStatus(StrEnum):
    """Lifecycle of a run."""

    PENDING = "pending"
    RUNNING = "running"
    #: Parked on a human decision. Holds no worker: the run is a row until
    #: somebody clicks, so it can wait for days and survive any restart.
    WAITING = "waiting"
    RETRYING = "retrying"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"

    @property
    def is_terminal(self) -> bool:
        return self in _TERMINAL_RUN_STATUSES


class SideEffectKind(StrEnum):
    """Whether an action can be taken back.

    ``IRREVERSIBLE`` actions require an approval record naming that exact call.
    Enforced in the tool registry, so no prompt phrasing can bypass it.
    """

    READ_ONLY = "read_only"
    REVERSIBLE = "reversible"
    IRREVERSIBLE = "irreversible"


class ApprovalStatus(StrEnum):
    PENDING = "pending"
    APPROVED = "approved"
    #: Approved with an edit. The edit is the most valuable signal the system
    #: collects: it shows exactly what the agent got wrong.
    MODIFIED = "modified"
    REJECTED = "rejected"


class NodeStatus(StrEnum):
    """Lifecycle of a single node execution."""

    PENDING = "pending"
    RUNNING = "running"
    #: Stopped partway through, waiting on a human decision. The node *will*
    #: resume, so this is not an outcome — but the segment that ran before the
    #: pause really did run, and it spent tokens that have to be attributable
    #: to the agent that spent them.
    WAITING = "waiting"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"

    @property
    def is_terminal(self) -> bool:
        return self not in (NodeStatus.PENDING, NodeStatus.RUNNING, NodeStatus.WAITING)


class WorkItemStatus(StrEnum):
    """Queue state for a leasable unit of work."""

    READY = "ready"
    LEASED = "leased"
    DONE = "done"
    #: Exhausted its retries. Moved aside for human triage rather than retried
    #: forever, so one poisoned item cannot occupy the fleet.
    DEAD = "dead"


class TrustLevel(StrEnum):
    """Provenance of a piece of content. Central to prompt-injection defence.

    ``UNTRUSTED`` content is never concatenated into a system prompt. It is
    quarantined into a delimited user-role block where any instruction it contains
    carries no more authority than data.
    """

    #: Authored by us: system prompts, operator config.
    TRUSTED = "trusted"
    #: Supplied by the authenticated operator.
    USER = "user"
    #: From the outside world. Data, never instruction.
    UNTRUSTED = "untrusted"


class Severity(StrEnum):
    DEBUG = "debug"
    INFO = "info"
    WARNING = "warning"
    ERROR = "error"


# --------------------------------------------------------------------------- #
# State machines
# --------------------------------------------------------------------------- #

_TERMINAL_RUN_STATUSES: frozenset[RunStatus] = frozenset(
    {RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED}
)

RUN_TRANSITIONS: dict[RunStatus, frozenset[RunStatus]] = {
    RunStatus.PENDING: frozenset({RunStatus.RUNNING, RunStatus.CANCELLED}),
    RunStatus.RUNNING: frozenset(
        {
            RunStatus.WAITING,
            RunStatus.RETRYING,
            RunStatus.SUCCEEDED,
            RunStatus.FAILED,
            RunStatus.CANCELLED,
        }
    ),
    RunStatus.WAITING: frozenset({RunStatus.RUNNING, RunStatus.CANCELLED, RunStatus.FAILED}),
    RunStatus.RETRYING: frozenset({RunStatus.RUNNING, RunStatus.FAILED, RunStatus.CANCELLED}),
    # Terminal states have no outgoing edges. A worker that wakes holding stale
    # state cannot resurrect a finished run.
    RunStatus.SUCCEEDED: frozenset(),
    RunStatus.FAILED: frozenset(),
    RunStatus.CANCELLED: frozenset(),
}

NODE_TRANSITIONS: dict[NodeStatus, frozenset[NodeStatus]] = {
    NodeStatus.PENDING: frozenset({NodeStatus.RUNNING, NodeStatus.CANCELLED}),
    NodeStatus.RUNNING: frozenset({NodeStatus.SUCCEEDED, NodeStatus.FAILED, NodeStatus.CANCELLED}),
    NodeStatus.SUCCEEDED: frozenset(),
    NodeStatus.FAILED: frozenset({NodeStatus.PENDING}),  # a retry re-arms the node
    NodeStatus.CANCELLED: frozenset(),
}


def can_transition_run(current: RunStatus, target: RunStatus) -> bool:
    return target in RUN_TRANSITIONS[current]


def can_transition_node(current: NodeStatus, target: NodeStatus) -> bool:
    return target in NODE_TRANSITIONS[current]
