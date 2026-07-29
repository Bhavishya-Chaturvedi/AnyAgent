"""Declarative base, naming conventions and shared column types.

Two conventions here are worth more than they look:

**Explicit constraint naming.** Without a naming convention, PostgreSQL invents
constraint names and Alembic autogenerate produces migrations full of churn — and,
worse, a downgrade cannot reliably drop a constraint it cannot name. Setting this
once at the base means every index, unique and foreign key is named deterministically.

**Timezone-aware timestamps everywhere.** ``DateTime(timezone=True)`` maps to
``timestamptz``. A naive timestamp column is how a lease expiry ends up compared
against a value from a different offset, and the resulting bug appears only when
the two disagree — which is to say, in production, twice a year.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import DateTime, MetaData, func
from sqlalchemy.dialects.postgresql import JSONB

# N811: PgUUID is a dialect type, not a constant — the alias avoids colliding
# with uuid.UUID, which this module also needs.
from sqlalchemy.dialects.postgresql import UUID as PgUUID  # noqa: N811
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from anyagent.core.ids import uuid7

#: Deterministic constraint names, so migrations are stable and reversible.
NAMING_CONVENTION = {
    "ix": "ix_%(table_name)s_%(column_0_N_name)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    """Declarative base for every table."""

    metadata = MetaData(naming_convention=NAMING_CONVENTION)

    type_annotation_map = {  # noqa: RUF012
        dict[str, Any]: JSONB,
        datetime: DateTime(timezone=True),
        UUID: PgUUID(as_uuid=True),
    }


def uuid7_pk() -> Mapped[UUID]:
    """A time-ordered primary key.

    UUIDv7 rather than v4 so inserts land in adjacent B-tree pages instead of
    scattering across the index. On the append-heavy tables in this schema —
    ``run_events``, ``llm_calls``, ``outbox`` — that is the difference between
    sequential writes and random-page churn.
    """
    return mapped_column(PgUUID(as_uuid=True), primary_key=True, default=uuid7)


class TimestampMixin:
    """``created_at`` / ``updated_at``, maintained by the database.

    Server-side defaults rather than Python ones, so rows written by a migration,
    a psql session or a future service all get consistent values.
    """

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )


class OrgScopedMixin:
    """Tenant scoping.

    Present from the first migration even though the platform ships single-user.
    Retrofitting a tenant key onto a populated schema means backfilling every
    table and auditing every query; carrying the column from day one makes
    enabling multi-tenancy a policy change rather than a rewrite.
    """

    org_id: Mapped[UUID] = mapped_column(PgUUID(as_uuid=True), nullable=False, index=True)
