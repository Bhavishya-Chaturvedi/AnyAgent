"""Persistence: SQLAlchemy models, migrations and the unit of work.

Postgres is the only datastore. It serves as the relational store, the work queue
(``FOR UPDATE SKIP LOCKED``), the pub/sub bus (``LISTEN/NOTIFY``) and — from M7 —
the vector store (``pgvector``). ADR-0003 records why that is one service rather
than four.

Migrations run with the synchronous psycopg driver; the application runs with
asyncpg. Both URLs derive from the same setting, so they cannot drift.
"""

from anyagent.persistence.base import NAMING_CONVENTION, Base, OrgScopedMixin, TimestampMixin
from anyagent.persistence.engine import (
    PostgresUnitOfWork,
    check_health,
    create_engine,
    create_session_factory,
)

__all__ = [
    "NAMING_CONVENTION",
    "Base",
    "OrgScopedMixin",
    "PostgresUnitOfWork",
    "TimestampMixin",
    "check_health",
    "create_engine",
    "create_session_factory",
]
