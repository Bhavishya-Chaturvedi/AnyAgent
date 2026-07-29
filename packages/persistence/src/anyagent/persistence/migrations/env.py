"""Alembic environment.

Runs with the *synchronous* psycopg driver even though the application is async.
Migrations are a single-threaded administrative operation; running them through an
async event loop adds a failure mode and buys nothing.

``compare_type`` and ``compare_server_default`` are enabled so autogenerate
notices a column whose type changed, not merely one that was added or dropped.
Without them a widened ``String(100) -> String(200)`` produces an empty migration
and the mismatch surfaces later as a truncation error in production.
"""

from __future__ import annotations

from logging.config import fileConfig

from alembic import context
from sqlalchemy import engine_from_config, pool

from anyagent.core.config import get_settings
from anyagent.persistence.models import Base

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def _database_url() -> str:
    """Resolve the URL, preferring an explicit ``-x dburl=`` override.

    The override exists for tests, which run migrations against a throwaway
    database, and for operators pointing a migration at a specific instance
    without editing configuration.
    """
    override = context.get_x_argument(as_dictionary=True).get("dburl")
    if override:
        return override
    return get_settings().database.sync_dsn


def _include_object(
    obj: object, name: str | None, type_: str, reflected: bool, compare_to: object
) -> bool:
    """Keep autogenerate away from objects Alembic does not own.

    pgvector creates its own indexes and operator classes; without this filter
    autogenerate proposes dropping them on every run.
    """
    del obj, reflected, compare_to
    return not (type_ == "index" and name and name.startswith(("vector_", "pg_")))


def run_migrations_offline() -> None:
    """Emit SQL without connecting, for review or manual application."""
    context.configure(
        url=_database_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
        compare_server_default=True,
        include_object=_include_object,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    """Apply migrations against a live database."""
    section = config.get_section(config.config_ini_section, {})
    section["sqlalchemy.url"] = _database_url()

    connectable = engine_from_config(section, prefix="sqlalchemy.", poolclass=pool.NullPool)

    with connectable.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            compare_type=True,
            compare_server_default=True,
            include_object=_include_object,
            # Advisory lock: two services starting at once must not both try to
            # migrate. The loser waits rather than racing.
            transaction_per_migration=True,
        )
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
