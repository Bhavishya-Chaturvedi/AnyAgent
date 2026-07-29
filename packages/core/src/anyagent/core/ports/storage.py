"""Durability ports: leases, checkpoints and the transaction boundary.

These three protocols are what make "kill a worker mid-node and the run resumes
elsewhere with no duplicated work" a property of the system rather than a hope.

They are ports rather than concrete classes because this is the part most likely
to be replaced by Temporal if scale ever justifies it. ADR-0002 records the trigger.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from datetime import datetime
from typing import Any, Protocol, runtime_checkable

from pydantic import Field

from anyagent.core.enums import WorkItemStatus
from anyagent.core.ids import CheckpointId, NodeId, RunId, WorkItemId
from anyagent.core.models.common import DomainModel, utcnow
from anyagent.core.models.run import RunState


class Lease(DomainModel):
    """Proof that this worker currently owns a work item.

    ``fencing_token`` increases monotonically on every claim. A worker that stalls
    past its TTL, gets reaped, then wakes and tries to write presents a stale token
    and is refused. Without fencing it would happily overwrite the state its
    successor already advanced — the classic distributed-lock failure, and one that
    appears only under the conditions that make it hardest to reproduce.
    """

    work_item_id: WorkItemId
    run_id: RunId
    owner: str
    acquired_at: datetime = Field(default_factory=utcnow)
    expires_at: datetime
    fencing_token: int = Field(ge=1)
    attempts: int = Field(default=1, ge=1)

    @property
    def seconds_remaining(self) -> float:
        return max(0.0, (self.expires_at - utcnow()).total_seconds())


class Checkpoint(DomainModel):
    """An immutable snapshot of run state after a node transition."""

    id: CheckpointId
    run_id: RunId
    seq: int = Field(ge=0)
    node_id: NodeId | None
    state: RunState
    created_at: datetime = Field(default_factory=utcnow)


@runtime_checkable
class WorkQueue(Protocol):
    """The leased work queue.

    Backed by ``SELECT … FOR UPDATE SKIP LOCKED``, so workers never block each
    other and an item is invisible to everyone else while leased.
    """

    async def enqueue(
        self, *, run_id: RunId, available_at: datetime | None = None, transaction: Any = None
    ) -> WorkItemId: ...

    async def claim(self, *, owner: str, lease_seconds: float) -> Lease | None:
        """Atomically claim the oldest ready item, or ``None`` if the queue is idle."""
        ...

    async def heartbeat(self, lease: Lease, *, extend_seconds: float) -> Lease:
        """Extend a lease, raising ``LeaseLostError`` if it was already reaped.

        Losing a lease is not recoverable by retrying: another worker owns the item,
        so the only correct response is to abandon the work *without writing*.
        """
        ...

    async def complete(self, lease: Lease) -> None: ...

    async def fail(self, lease: Lease, *, error: str, retry_at: datetime | None) -> None:
        """Record a failure and either reschedule or dead-letter.

        Items past ``max_attempts`` are set aside rather than retried forever, so
        one poisoned item cannot consume the fleet.
        """
        ...

    async def reap_expired(self, *, limit: int = 100) -> int:
        """Reclaim items whose lease expired. Returns the count.

        This is the crash-recovery mechanism: a worker that dies without releasing
        its lease costs at most one TTL before its work is picked up again.
        """
        ...

    async def depth(self) -> dict[WorkItemStatus, int]: ...


@runtime_checkable
class Checkpointer(Protocol):
    """Persists and restores run state."""

    async def save(
        self,
        *,
        run_id: RunId,
        state: RunState,
        node_id: NodeId | None,
        seq: int,
        fencing_token: int,
        transaction: Any,
    ) -> CheckpointId:
        """Write a checkpoint inside the caller's transaction.

        ``(run_id, seq)`` is uniquely constrained, so two workers racing on one run
        cannot interleave histories — the loser's insert fails rather than
        corrupting the timeline.
        """
        ...

    async def load_latest(self, run_id: RunId) -> Checkpoint | None: ...

    async def history(self, run_id: RunId, *, limit: int = 100) -> Sequence[Checkpoint]: ...


@runtime_checkable
class EventStream(Protocol):
    """Live run events, for pushing to the dashboard."""

    async def subscribe(self) -> AsyncIterator[dict[str, Any]]:
        """Yield events as they are committed, until cancelled."""
        ...
