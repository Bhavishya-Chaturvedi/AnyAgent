"""The leased work queue.

Claiming uses ``SELECT … FOR UPDATE SKIP LOCKED``, so N workers polling
concurrently never block one another: each skips rows another worker is already
holding rather than waiting behind them.

Written as explicit SQL rather than through the ORM. The claim is a single
atomic statement — subquery, lock, update and return in one round trip. Expressed
as an ORM read-then-write it would be two statements with a race between them,
which is precisely the bug the locking clause exists to prevent.
"""

from __future__ import annotations

from datetime import datetime  # noqa: TC003 — used in runtime signatures
from typing import TYPE_CHECKING, Any
from uuid import UUID

from sqlalchemy import text

from anyagent.core.enums import WorkItemStatus
from anyagent.core.errors import LeaseLostError
from anyagent.core.ids import RunId, WorkItemId
from anyagent.core.ports.storage import Lease
from anyagent.observability import get_logger

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

log = get_logger("anyagent.orchestrator.queue")

_CLAIM = text("""
    UPDATE work_items SET
        status        = 'leased',
        locked_by     = :owner,
        locked_until  = now() + make_interval(secs => :lease_seconds),
        fencing_token = fencing_token + 1,
        attempts      = attempts + 1,
        updated_at    = now()
    WHERE id = (
        SELECT id FROM work_items
        WHERE status = 'ready' AND available_at <= now()
        ORDER BY available_at
        FOR UPDATE SKIP LOCKED
        LIMIT 1
    )
    RETURNING id, run_id, fencing_token, locked_until, attempts
""")

_HEARTBEAT = text("""
    UPDATE work_items SET
        locked_until = now() + make_interval(secs => :extend_seconds),
        updated_at   = now()
    WHERE id = :item_id
      AND status = 'leased'
      AND locked_by = :owner
      AND fencing_token = :fencing_token
    RETURNING locked_until
""")

# Reaping is two statements, deliberately. Items with attempts left go back to
# ready; those that have exhausted them are set aside instead of cycling forever
# and starving healthy work behind them.
_REAP_RETRYABLE = text("""
    UPDATE work_items SET
        status       = 'ready',
        locked_by    = NULL,
        locked_until = NULL,
        updated_at   = now()
    WHERE status = 'leased'
      AND locked_until < now()
      AND attempts < max_attempts
    RETURNING id, run_id
""")

_REAP_EXHAUSTED = text("""
    UPDATE work_items SET
        status       = 'dead',
        locked_by    = NULL,
        locked_until = NULL,
        last_error   = COALESCE(last_error, 'lease expired with no attempts remaining'),
        updated_at   = now()
    WHERE status = 'leased'
      AND locked_until < now()
      AND attempts >= max_attempts
    RETURNING id, run_id
""")


class PostgresWorkQueue:
    """A ``WorkQueue`` backed by Postgres."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def enqueue(
        self,
        *,
        run_id: RunId,
        available_at: datetime | None = None,
        transaction: Any = None,
    ) -> WorkItemId:
        """Add work, optionally inside the caller's transaction.

        Passing a transaction is what lets "advance the run" be enqueued in the
        same commit as the state change that made it ready — so the item exists
        if and only if the state that justifies it does.
        """
        statement = text("""
            INSERT INTO work_items (id, run_id, status, available_at, created_at, updated_at)
            VALUES (gen_random_uuid(), :run_id, 'ready',
                    COALESCE(:available_at, now()), now(), now())
            RETURNING id
        """)
        params = {"run_id": run_id, "available_at": available_at}

        if transaction is not None:
            row = (await transaction.execute(statement, params)).one()
            return WorkItemId(row.id)

        async with self._session_factory() as session, session.begin():
            row = (await session.execute(statement, params)).one()
            return WorkItemId(row.id)

    async def claim(self, *, owner: str, lease_seconds: float) -> Lease | None:
        """Atomically claim the oldest ready item, or ``None`` when idle."""
        async with self._session_factory() as session, session.begin():
            row = (
                await session.execute(_CLAIM, {"owner": owner, "lease_seconds": lease_seconds})
            ).one_or_none()

        if row is None:
            return None

        return Lease(
            work_item_id=WorkItemId(row.id),
            run_id=RunId(row.run_id),
            owner=owner,
            expires_at=row.locked_until,
            fencing_token=row.fencing_token,
            attempts=row.attempts,
        )

    async def heartbeat(self, lease: Lease, *, extend_seconds: float) -> Lease:
        """Extend a lease, or raise if it has already been reaped.

        The fencing token is part of the predicate, so a worker whose lease was
        reclaimed and re-issued to someone else cannot extend the new holder's
        lease by accident.
        """
        async with self._session_factory() as session, session.begin():
            row = (
                await session.execute(
                    _HEARTBEAT,
                    {
                        "item_id": lease.work_item_id,
                        "owner": lease.owner,
                        "fencing_token": lease.fencing_token,
                        "extend_seconds": extend_seconds,
                    },
                )
            ).one_or_none()

        if row is None:
            raise LeaseLostError(
                "lease was reclaimed while this worker held it",
                subject=lease.owner,
                context={"work_item_id": str(lease.work_item_id)},
            )
        return lease.evolve(expires_at=row.locked_until)

    async def complete(self, lease: Lease) -> None:
        async with self._session_factory() as session, session.begin():
            await session.execute(
                text("""
                    UPDATE work_items SET status='done', locked_by=NULL,
                                          locked_until=NULL, updated_at=now()
                    WHERE id = :item_id AND fencing_token = :fencing_token
                """),
                {"item_id": lease.work_item_id, "fencing_token": lease.fencing_token},
            )

    async def fail(self, lease: Lease, *, error: str, retry_at: datetime | None = None) -> bool:
        """Record a failure and either reschedule or set the item aside.

        Returns whether the item was dead-lettered.

        When it is, the run is failed in the same transaction. A dead work item
        is the *only* thing that would have advanced that run, so leaving the run
        `running` strands it forever — visible in the dashboard as a task that is
        perpetually in progress, with the reason buried in a log.
        """
        async with self._session_factory() as session, session.begin():
            row = (
                await session.execute(
                    text("""
                        UPDATE work_items SET
                            status = CASE
                                WHEN attempts >= max_attempts THEN 'dead' ELSE 'ready'
                            END,
                            locked_by = NULL,
                            locked_until = NULL,
                            available_at = COALESCE(:retry_at, now()),
                            last_error = :error,
                            updated_at = now()
                        WHERE id = :item_id AND fencing_token = :fencing_token
                        RETURNING status, run_id
                    """),
                    {
                        "item_id": lease.work_item_id,
                        "fencing_token": lease.fencing_token,
                        "error": error[:2000],
                        "retry_at": retry_at,
                    },
                )
            ).one_or_none()

            if row is None or row.status != "dead":
                return False

            await session.execute(
                text("""
                    UPDATE runs SET status = 'failed', error = :error,
                           finished_at = now(), updated_at = now()
                    WHERE id = :run_id AND status NOT IN ('succeeded', 'failed', 'cancelled')
                """),
                {"run_id": row.run_id, "error": error[:2000]},
            )
            await session.execute(
                text("""
                    INSERT INTO run_events (id, run_id, node_id, type, occurred_at, payload)
                    VALUES (gen_random_uuid(), :run_id, NULL, 'run.failed', now(),
                            jsonb_build_object('error', :short_error))
                """),
                {"run_id": row.run_id, "short_error": error[:300]},
            )
            await session.execute(
                text("SELECT pg_notify('anyagent_events', :payload)"),
                {"payload": f'{{"run_id":"{row.run_id}","type":"run.failed"}}'},
            )

        log.error("run_dead_lettered", run_id=str(row.run_id), error=error[:200])
        return True

    async def reap_expired(self, *, limit: int = 100) -> int:
        """Reclaim items whose lease expired. Returns how many were reclaimed.

        This is the crash-recovery mechanism: a worker killed without releasing
        its lease costs at most one lease TTL before its work is picked up again.
        """
        del limit
        async with self._session_factory() as session, session.begin():
            retryable = (await session.execute(_REAP_RETRYABLE)).all()
            exhausted = (await session.execute(_REAP_EXHAUSTED)).all()

        for row in retryable:
            log.warning("lease_reaped", run_id=str(row.run_id), outcome="requeued")
        for row in exhausted:
            log.error("lease_reaped", run_id=str(row.run_id), outcome="dead_lettered")

        return len(retryable) + len(exhausted)

    async def depth(self) -> dict[WorkItemStatus, int]:
        async with self._session_factory() as session:
            rows = (
                await session.execute(
                    text("SELECT status, count(*) AS n FROM work_items GROUP BY status")
                )
            ).all()
        counts = dict.fromkeys(WorkItemStatus, 0)
        for row in rows:
            counts[WorkItemStatus(row.status)] = row.n
        return counts

    async def assert_lease_held(self, lease: Lease, *, transaction: AsyncSession) -> None:
        """Re-verify the lease inside the caller's write transaction.

        The critical fencing check. A worker that stalled past its TTL, was
        reaped, and then woke up to write must not overwrite the state its
        successor has already advanced. Because this runs in the same transaction
        as the write, there is no window between checking and writing.
        """
        row = (
            await transaction.execute(
                text("""
                    SELECT 1 FROM work_items
                    WHERE id = :item_id
                      AND locked_by = :owner
                      AND fencing_token = :fencing_token
                      AND status = 'leased'
                    FOR UPDATE
                """),
                {
                    "item_id": lease.work_item_id,
                    "owner": lease.owner,
                    "fencing_token": lease.fencing_token,
                },
            )
        ).one_or_none()

        if row is None:
            raise LeaseLostError(
                "lease no longer held; abandoning without writing",
                subject=lease.owner,
                context={
                    "work_item_id": str(lease.work_item_id),
                    "fencing_token": lease.fencing_token,
                },
            )


def as_uuid(value: str | UUID) -> UUID:
    return value if isinstance(value, UUID) else UUID(value)
