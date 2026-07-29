"""Async engine, session factory and the unit of work.

``PostgresUnitOfWork`` is the transaction boundary the durability layer is built
on. Its whole purpose is that a state change, its checkpoint and its outbox event
commit together or not at all — every guarantee in the plan reduces to that.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any

from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import QueuePool

from anyagent.core.errors import ConfigurationError

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from anyagent.core.config import DatabaseSettings


def create_engine(settings: DatabaseSettings) -> AsyncEngine:
    """Build the async engine.

    ``pool_pre_ping`` costs one cheap round trip per checkout and removes the
    entire class of "first query after an idle period fails" errors that appear
    when a firewall or the server silently drops a pooled connection.
    """
    return create_async_engine(
        str(settings.dsn),
        pool_size=settings.pool_size,
        max_overflow=settings.max_overflow,
        pool_timeout=settings.pool_timeout_seconds,
        pool_recycle=settings.pool_recycle_seconds,
        pool_pre_ping=True,
        echo=settings.echo_sql,
        connect_args={
            "server_settings": {
                # A runaway query must not pin a worker for the whole lease TTL.
                "statement_timeout": str(int(settings.statement_timeout_seconds * 1000)),
                "application_name": "anyagent",
            }
        },
    )


def create_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    """Build the session factory.

    ``expire_on_commit=False`` because objects are read after commit constantly in
    this codebase — the default would fire a lazy reload on attribute access,
    which in async SQLAlchemy raises rather than silently querying.
    """
    return async_sessionmaker(engine, expire_on_commit=False, autoflush=False)


class PostgresUnitOfWork:
    """A transaction boundary satisfying the ``UnitOfWork`` port.

    Nesting is rejected rather than quietly opening a savepoint. A caller that
    thinks it owns a transaction but is actually inside someone else's will commit
    at the wrong time, and that failure is invisible until a crash lands in the
    window it opened.
    """

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory
        self._session: AsyncSession | None = None

    @asynccontextmanager
    async def begin(self) -> AsyncIterator[AsyncSession]:
        """Open a transaction, committing on clean exit and rolling back on error."""
        if self._session is not None:
            raise ConfigurationError(
                "PostgresUnitOfWork.begin() is already active; nested transactions "
                "must be explicit savepoints, not accidental re-entry"
            )
        async with self._session_factory() as session:
            self._session = session
            try:
                async with session.begin():
                    yield session
            finally:
                self._session = None

    @property
    def transaction(self) -> AsyncSession:
        """The active session, for passing to ``EventPublisher.publish``."""
        if self._session is None:
            raise ConfigurationError(
                "no active transaction; call begin() before publishing an event, or "
                "the event will not be atomic with the change it describes"
            )
        return self._session


async def check_health(engine: AsyncEngine) -> dict[str, Any]:
    """Probe the database for the health endpoint.

    Reports pool saturation alongside liveness. A reachable database with an
    exhausted pool presents to users exactly like an unreachable one, so a check
    that only answers "can I connect" misses half the outages it exists to catch.
    """
    from sqlalchemy import text

    async with engine.connect() as connection:
        result = await connection.execute(text("SELECT 1"))
        result.scalar_one()

    status: dict[str, Any] = {"ok": True}
    # Only the queue-based pools expose these counters. Tests and migrations run
    # on NullPool, where asking for them would raise and turn a healthy service
    # into a failing health check.
    pool = engine.pool
    if isinstance(pool, QueuePool):
        status["pool_size"] = pool.size()
        status["checked_out"] = pool.checkedout()
        status["overflow"] = pool.overflow()
    return status
