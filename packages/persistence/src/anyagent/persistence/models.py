"""The MVP schema: five tables.

Everything here earns its place in the one user story the MVP delivers — submit a
task, watch an agent work through a graph, survive a worker crash, see what it
cost. Tables for approvals, plugins, memory and evaluation arrive with the
features that need them, not before.

Defaults are **server-side**. The engine and the API write through explicit SQL
rather than the ORM, so a Python-side ``default=`` would silently not apply and the
first insert would fail on a NOT NULL column. Putting the default in the database
means every writer — this code, a migration, a psql session — gets the same value.

``org_id`` is carried as a plain column with a constant default rather than a
foreign key to an organisations table. Single user, no tenancy enforcement, but
adding it later stays a change of authorisation rather than a backfill.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from anyagent.persistence.base import Base, TimestampMixin, uuid7_pk

#: The single local tenant. A constant, not a row — there is nothing to look up.
DEFAULT_ORG_ID = UUID("00000000-0000-7000-8000-000000000001")


class Run(Base, TimestampMixin):
    """A workflow run."""

    __tablename__ = "runs"
    __table_args__ = (
        Index("ix_runs_created_at", "created_at"),
        # Partial: terminal runs are the overwhelming majority and never match.
        Index(
            "ix_runs_active",
            "status",
            postgresql_where="status IN ('pending','running','retrying')",
        ),
        CheckConstraint("attempt >= 1", name="attempt_positive"),
    )

    id: Mapped[UUID] = uuid7_pk()
    org_id: Mapped[UUID] = mapped_column(default=DEFAULT_ORG_ID, nullable=False)
    correlation_id: Mapped[str] = mapped_column(String(64), nullable=False)

    task: Mapped[str] = mapped_column(String(2000), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    current_node: Mapped[str | None] = mapped_column(String(100))

    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    attempt: Mapped[int] = mapped_column(
        Integer, default=1, server_default=text("1"), nullable=False
    )

    #: Denormalised so the run list renders without joining llm_calls.
    total_tokens: Mapped[int] = mapped_column(
        BigInteger, default=0, server_default=text("0"), nullable=False
    )
    total_cost_usd: Mapped[Decimal] = mapped_column(
        Numeric(18, 8), default=Decimal(0), server_default=text("0"), nullable=False
    )
    result: Mapped[str | None] = mapped_column(Text)
    error: Mapped[str | None] = mapped_column(Text)


class RunCheckpoint(Base):
    """An immutable snapshot of run state after a node transition.

    ``(run_id, seq)`` is unique. That constraint is the concurrency guard: a
    stalled worker that gets reaped and then wakes up to write collides instead of
    interleaving a second history into the same run.
    """

    __tablename__ = "run_checkpoints"
    __table_args__ = (
        UniqueConstraint("run_id", "seq", name="uq_run_checkpoints_run_id_seq"),
        Index("ix_run_checkpoints_run_id_seq", "run_id", "seq"),
        CheckConstraint("seq >= 0", name="seq_non_negative"),
    )

    id: Mapped[UUID] = uuid7_pk()
    run_id: Mapped[UUID] = mapped_column(ForeignKey("runs.id", ondelete="CASCADE"), nullable=False)
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    node_id: Mapped[str | None] = mapped_column(String(100))
    state: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    #: Verified before the write. A worker holding a stale token has been reaped
    #: and must not resurrect its state over its successor's.
    fencing_token: Mapped[int] = mapped_column(BigInteger, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class RunEvent(Base):
    """Append-only run timeline. Written in the same transaction as the state
    change it describes, then broadcast over LISTEN/NOTIFY to the dashboard."""

    __tablename__ = "run_events"
    __table_args__ = (Index("ix_run_events_run_id_occurred_at", "run_id", "occurred_at"),)

    id: Mapped[UUID] = uuid7_pk()
    run_id: Mapped[UUID] = mapped_column(ForeignKey("runs.id", ondelete="CASCADE"), nullable=False)
    node_id: Mapped[str | None] = mapped_column(String(100))
    type: Mapped[str] = mapped_column(String(50), nullable=False)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(
        JSONB, default=dict, server_default=text("'{}'::jsonb"), nullable=False
    )


class WorkItem(Base, TimestampMixin):
    """A leasable unit of work: advance one run by one step.

    Claimed with ``SELECT … FOR UPDATE SKIP LOCKED`` so workers never block one
    another. The partial index is the hot path — consulted on every worker poll,
    and restricted to ready rows so it stays small however much history accrues.
    """

    __tablename__ = "work_items"
    __table_args__ = (
        Index(
            "ix_work_items_claimable",
            "available_at",
            postgresql_where="status = 'ready'",
        ),
        Index(
            "ix_work_items_expired_leases",
            "locked_until",
            postgresql_where="status = 'leased'",
        ),
        Index("ix_work_items_run_id", "run_id"),
        CheckConstraint(
            "(status <> 'leased') OR (locked_by IS NOT NULL AND locked_until IS NOT NULL)",
            name="leased_items_record_their_holder",
        ),
    )

    id: Mapped[UUID] = uuid7_pk()
    run_id: Mapped[UUID] = mapped_column(ForeignKey("runs.id", ondelete="CASCADE"), nullable=False)
    status: Mapped[str] = mapped_column(
        String(10), default="ready", server_default=text("'ready'"), nullable=False
    )
    available_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    attempts: Mapped[int] = mapped_column(
        Integer, default=0, server_default=text("0"), nullable=False
    )
    max_attempts: Mapped[int] = mapped_column(
        Integer, default=3, server_default=text("3"), nullable=False
    )
    locked_by: Mapped[str | None] = mapped_column(String(100))
    locked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    #: Incremented on every claim. Monotonic per item, so a stale holder is
    #: detected by comparison rather than by timing.
    fencing_token: Mapped[int] = mapped_column(
        BigInteger, default=0, server_default=text("0"), nullable=False
    )
    last_error: Mapped[str | None] = mapped_column(Text)


class AgentExecution(Base):
    """One agent's run through one node.

    The unit of per-agent observability. Without this, agent telemetry could only
    be reconstructed by parsing checkpoint JSON, which is neither queryable nor
    indexable — so "how is the researcher performing" would have no answer.
    """

    __tablename__ = "agent_executions"
    __table_args__ = (
        Index("ix_agent_executions_run_id_started_at", "run_id", "started_at"),
        Index("ix_agent_executions_agent_key_started_at", "agent_key", "started_at"),
        Index(
            "ix_agent_executions_live",
            "started_at",
            postgresql_where="status = 'running'",
        ),
    )

    id: Mapped[UUID] = uuid7_pk()
    run_id: Mapped[UUID] = mapped_column(ForeignKey("runs.id", ondelete="CASCADE"), nullable=False)
    agent_key: Mapped[str] = mapped_column(String(50), nullable=False)
    attempt: Mapped[int] = mapped_column(
        Integer, default=1, server_default=text("1"), nullable=False
    )
    status: Mapped[str] = mapped_column(String(20), nullable=False)

    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    duration_ms: Mapped[float] = mapped_column(
        Float, default=0.0, server_default=text("0"), nullable=False
    )

    input_tokens: Mapped[int] = mapped_column(
        Integer, default=0, server_default=text("0"), nullable=False
    )
    output_tokens: Mapped[int] = mapped_column(
        Integer, default=0, server_default=text("0"), nullable=False
    )
    cost_usd: Mapped[Decimal] = mapped_column(
        Numeric(18, 8), default=Decimal(0), server_default=text("0"), nullable=False
    )
    llm_calls: Mapped[int] = mapped_column(
        Integer, default=0, server_default=text("0"), nullable=False
    )
    tool_calls: Mapped[int] = mapped_column(
        Integer, default=0, server_default=text("0"), nullable=False
    )
    #: Which tools this agent actually used, for the inspector panel.
    tools_used: Mapped[list[str]] = mapped_column(
        ARRAY(String(64)), default=list, server_default=text("'{}'"), nullable=False
    )
    output: Mapped[str | None] = mapped_column(Text)
    error: Mapped[str | None] = mapped_column(Text)


class Worker(Base):
    """A worker process and its last heartbeat.

    Lets the health dashboard distinguish "no work" from "nothing is running" —
    two states that look identical from the queue alone and mean opposite things.
    """

    __tablename__ = "workers"

    id: Mapped[str] = mapped_column(String(120), primary_key=True)
    hostname: Mapped[str] = mapped_column(String(120), nullable=False)
    pid: Mapped[int] = mapped_column(Integer, nullable=False)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_heartbeat: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, index=True
    )
    #: Sampled from the process itself, so it is a real number rather than a
    #: per-agent figure invented to fill a dashboard tile.
    rss_mb: Mapped[float] = mapped_column(
        Float, default=0.0, server_default=text("0"), nullable=False
    )
    cpu_percent: Mapped[float] = mapped_column(
        Float, default=0.0, server_default=text("0"), nullable=False
    )
    runs_processed: Mapped[int] = mapped_column(
        Integer, default=0, server_default=text("0"), nullable=False
    )
    current_run_id: Mapped[UUID | None] = mapped_column()


class LogEntry(Base):
    """A queryable log line.

    stdout is fine for `docker logs` and useless for a log viewer: it cannot be
    filtered by agent, severity or correlation id, and it disappears on restart.
    """

    __tablename__ = "logs"
    __table_args__ = (
        Index("ix_logs_occurred_at", "occurred_at"),
        Index("ix_logs_run_id_occurred_at", "run_id", "occurred_at"),
        Index("ix_logs_severity_occurred_at", "severity", "occurred_at"),
        Index("ix_logs_correlation_id", "correlation_id"),
    )

    id: Mapped[UUID] = uuid7_pk()
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    severity: Mapped[str] = mapped_column(String(10), nullable=False)
    source: Mapped[str] = mapped_column(String(50), nullable=False)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    run_id: Mapped[UUID | None] = mapped_column(ForeignKey("runs.id", ondelete="CASCADE"))
    agent_key: Mapped[str | None] = mapped_column(String(50))
    correlation_id: Mapped[str | None] = mapped_column(String(64))
    duration_ms: Mapped[float | None] = mapped_column(Float)
    detail: Mapped[dict[str, Any]] = mapped_column(
        JSONB, default=dict, server_default=text("'{}'::jsonb"), nullable=False
    )


class Credential(Base, TimestampMixin):
    """A third-party credential, encrypted at rest.

    The plaintext never appears in this table, in a log line, or in an event
    payload. See ``vault.py`` for why the encryption is enveloped rather than
    direct — the short version is that rotation has to be cheap enough to
    actually happen.
    """

    __tablename__ = "credentials"
    __table_args__ = (
        UniqueConstraint(
            "org_id", "plugin", "account_ref", name="uq_credentials_org_plugin_account"
        ),
        Index("ix_credentials_org_id", "org_id", postgresql_where="revoked = false"),
    )

    id: Mapped[UUID] = uuid7_pk()
    org_id: Mapped[UUID] = mapped_column(nullable=False)
    plugin: Mapped[str] = mapped_column(String(32), nullable=False)
    #: Which account this is, so one org can connect several of the same plugin.
    account_ref: Mapped[str] = mapped_column(
        String(256), default="", server_default=text("''"), nullable=False
    )

    #: The secret, sealed under a per-credential data key.
    ciphertext: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    nonce: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    #: That data key, sealed under the root key.
    wrapped_dek: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    dek_nonce: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    #: Which root version wrapped the data key. Rotation reads this to find what
    #: still needs re-wrapping, and is what makes an interrupted pass resumable.
    key_version: Mapped[int] = mapped_column(
        Integer, default=1, server_default=text("1"), nullable=False
    )

    scopes: Mapped[list[str]] = mapped_column(
        ARRAY(String(200)), default=list, server_default=text("'{}'"), nullable=False
    )
    #: Set only after a live read-only probe succeeds. Holding a token is not
    #: evidence that it works.
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    verification_error: Mapped[str | None] = mapped_column(Text)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false"), nullable=False
    )


class UsageCounter(Base):
    """Global daily spend, counted in the database.

    In Postgres rather than process memory so a restart cannot reset the ceiling
    and replicas cannot each spend it separately. A public URL with an LLM behind
    it needs a limit that actually holds.
    """

    __tablename__ = "usage_counters"

    day: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    runs_started: Mapped[int] = mapped_column(
        Integer, default=0, server_default=text("0"), nullable=False
    )
    tokens: Mapped[int] = mapped_column(
        BigInteger, default=0, server_default=text("0"), nullable=False
    )
    cost_usd: Mapped[Decimal] = mapped_column(
        Numeric(18, 8), default=Decimal(0), server_default=text("0"), nullable=False
    )


class LoginAttempt(Base):
    """Failed sign-in attempts, for throttling.

    Only failures are recorded, and only an IP — never the password tried, which
    is frequently a real password for some other service.
    """

    __tablename__ = "login_attempts"
    __table_args__ = (Index("ix_login_attempts_ip_at", "source_ip", "attempted_at"),)

    id: Mapped[UUID] = uuid7_pk()
    source_ip: Mapped[str] = mapped_column(String(45), nullable=False)
    attempted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class Approval(Base, TimestampMixin):
    """A human decision on an irreversible action.

    The only way an ``approved`` row comes into existence is an authenticated
    human clicking. That is what makes the approval gate hold even against a
    model fully persuaded by hostile content — no amount of generated text can
    write one.
    """

    __tablename__ = "approvals"
    __table_args__ = (
        Index(
            "ix_approvals_open",
            "requested_at",
            postgresql_where="status = 'pending'",
        ),
        Index("ix_approvals_run_id", "run_id"),
        CheckConstraint(
            "status = 'pending' OR decided_at IS NOT NULL",
            name="decided_approvals_record_when",
        ),
    )

    id: Mapped[UUID] = uuid7_pk()
    run_id: Mapped[UUID] = mapped_column(ForeignKey("runs.id", ondelete="CASCADE"), nullable=False)
    node_id: Mapped[str] = mapped_column(String(100), nullable=False)
    status: Mapped[str] = mapped_column(
        String(20), default="pending", server_default=text("'pending'"), nullable=False
    )

    tool_name: Mapped[str] = mapped_column(String(64), nullable=False)
    summary: Mapped[str] = mapped_column(
        Text, default="", server_default=text("''"), nullable=False
    )
    #: What the agent proposed. Compared against the executed call, so approving
    #: one action cannot authorise a different one.
    proposed_arguments: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    #: The human's edit, when they changed it before approving. This is the most
    #: valuable signal the system collects: it shows exactly what was wrong.
    modified_arguments: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    #: Injection score of the untrusted content behind this action, shown on the
    #: card so a reviewer knows before clicking rather than after.
    injection_score: Mapped[float] = mapped_column(
        Float, default=0.0, server_default=text("0"), nullable=False
    )

    requested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reason: Mapped[str] = mapped_column(Text, default="", server_default=text("''"), nullable=False)


class LlmCall(Base):
    """One provider call: what it cost and how long it took."""

    __tablename__ = "llm_calls"
    __table_args__ = (Index("ix_llm_calls_run_id_created_at", "run_id", "created_at"),)

    id: Mapped[UUID] = uuid7_pk()
    run_id: Mapped[UUID | None] = mapped_column(ForeignKey("runs.id", ondelete="CASCADE"))
    node_id: Mapped[str | None] = mapped_column(String(100))
    #: Which agent spent this. Without it, cost can be attributed to a run but
    #: never to the agent responsible for it.
    agent_key: Mapped[str | None] = mapped_column(String(50), index=True)
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    model: Mapped[str] = mapped_column(String(100), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    latency_ms: Mapped[float] = mapped_column(
        Float, default=0.0, server_default=text("0"), nullable=False
    )

    input_tokens: Mapped[int] = mapped_column(
        Integer, default=0, server_default=text("0"), nullable=False
    )
    output_tokens: Mapped[int] = mapped_column(
        Integer, default=0, server_default=text("0"), nullable=False
    )
    # Numeric, never float: summed across every call, and a total that does not
    # reconcile poisons trust in every other number on the page.
    cost_usd: Mapped[Decimal] = mapped_column(
        Numeric(18, 8), default=Decimal(0), server_default=text("0"), nullable=False
    )
    error: Mapped[str | None] = mapped_column(Text)


__all__ = [
    "DEFAULT_ORG_ID",
    "AgentExecution",
    "Approval",
    "Base",
    "Credential",
    "LlmCall",
    "LogEntry",
    "LoginAttempt",
    "Run",
    "RunCheckpoint",
    "RunEvent",
    "UsageCounter",
    "WorkItem",
    "Worker",
]
