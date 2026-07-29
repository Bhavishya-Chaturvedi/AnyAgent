"""Typed identifiers and time-ordered ID generation.

Every identifier in the domain is a distinct ``NewType`` over ``UUID``. This costs
nothing at runtime but means ``mypy`` rejects passing a ``RunId`` where a ``NodeId``
is expected — a class of bug that is otherwise invisible until production.

IDs are UUIDv7 (RFC 9562), not UUIDv4. UUIDv7 is time-ordered, so rows inserted in
chronological order land in adjacent B-tree pages. For the high-volume append-only
tables in this system (``run_events``, ``llm_calls``, ``outbox``, ``run_checkpoints``)
this is the difference between sequential inserts and random-page thrash, and it
gives us a free chronological sort key.
"""

from __future__ import annotations

import secrets
import threading
import time
from datetime import UTC, datetime
from typing import NewType
from uuid import UUID

# --------------------------------------------------------------------------- #
# Typed identifiers
# --------------------------------------------------------------------------- #

OrgId = NewType("OrgId", UUID)
UserId = NewType("UserId", UUID)

WorkflowId = NewType("WorkflowId", UUID)
WorkflowVersionId = NewType("WorkflowVersionId", UUID)
RunId = NewType("RunId", UUID)
CheckpointId = NewType("CheckpointId", UUID)
WorkItemId = NewType("WorkItemId", UUID)
TimerId = NewType("TimerId", UUID)
ApprovalId = NewType("ApprovalId", UUID)

EventId = NewType("EventId", UUID)
OutboxId = NewType("OutboxId", UUID)
DeliveryId = NewType("DeliveryId", UUID)

AgentId = NewType("AgentId", UUID)
AgentVersionId = NewType("AgentVersionId", UUID)
PromptVersionId = NewType("PromptVersionId", UUID)

LlmCallId = NewType("LlmCallId", UUID)
ToolCallId = NewType("ToolCallId", UUID)
MemoryItemId = NewType("MemoryItemId", UUID)
CredentialId = NewType("CredentialId", UUID)
FeedbackId = NewType("FeedbackId", UUID)

# Node identity is authored, not generated — a node's id is stable across workflow
# versions so execution history stays comparable when a graph is edited.
NodeId = NewType("NodeId", str)
EdgeId = NewType("EdgeId", str)
CapabilityName = NewType("CapabilityName", str)
CorrelationId = NewType("CorrelationId", str)

# --------------------------------------------------------------------------- #
# UUIDv7 generation
# --------------------------------------------------------------------------- #

_UUID7_LOCK = threading.Lock()
_last_ms: int = 0
_counter: int = 0

_MAX_COUNTER = 0xFFF  # 12 bits of rand_a used as a sub-millisecond sequence


def uuid7() -> UUID:
    """Generate a time-ordered UUIDv7.

    Monotonic even across same-millisecond bursts and backwards clock steps: the
    generator never emits an id that sorts before one it already emitted. Ordering
    is what makes these ids usable as pagination cursors, so it must hold under
    NTP adjustments too.
    """
    global _last_ms, _counter

    with _UUID7_LOCK:
        ms = max(time.time_ns() // 1_000_000, _last_ms)
        if ms == _last_ms:
            _counter += 1
            if _counter > _MAX_COUNTER:
                # Sub-millisecond space exhausted: borrow from the next millisecond
                # rather than block. Drift self-corrects as soon as the wall clock
                # catches up.
                ms += 1
                _counter = 0
        else:
            # Seed low so a burst has room to increment without borrowing.
            _counter = secrets.randbits(10)
        _last_ms = ms
        counter = _counter

    value = (ms & 0xFFFF_FFFF_FFFF) << 80  # 48-bit unix millis
    value |= 0x7 << 76  # version 7
    value |= counter << 64  # 12-bit sub-ms sequence
    value |= 0b10 << 62  # RFC 9562 variant
    value |= secrets.randbits(62)  # entropy
    return UUID(int=value)


def timestamp_of(value: UUID) -> datetime:
    """Recover the creation time embedded in a UUIDv7.

    Lets us answer "when was this created?" from the id alone, without a column
    read — useful in logs and when triaging an id pasted into an incident channel.
    """
    if value.version != 7:
        raise ValueError(f"not a UUIDv7: {value}")
    return datetime.fromtimestamp((value.int >> 80) / 1000, tz=UTC)


# --------------------------------------------------------------------------- #
# Factories — one per identifier type, so call sites read unambiguously
# --------------------------------------------------------------------------- #


def new_org_id() -> OrgId:
    return OrgId(uuid7())


def new_user_id() -> UserId:
    return UserId(uuid7())


def new_workflow_id() -> WorkflowId:
    return WorkflowId(uuid7())


def new_workflow_version_id() -> WorkflowVersionId:
    return WorkflowVersionId(uuid7())


def new_run_id() -> RunId:
    return RunId(uuid7())


def new_checkpoint_id() -> CheckpointId:
    return CheckpointId(uuid7())


def new_work_item_id() -> WorkItemId:
    return WorkItemId(uuid7())


def new_timer_id() -> TimerId:
    return TimerId(uuid7())


def new_approval_id() -> ApprovalId:
    return ApprovalId(uuid7())


def new_event_id() -> EventId:
    return EventId(uuid7())


def new_outbox_id() -> OutboxId:
    return OutboxId(uuid7())


def new_delivery_id() -> DeliveryId:
    return DeliveryId(uuid7())


def new_agent_id() -> AgentId:
    return AgentId(uuid7())


def new_agent_version_id() -> AgentVersionId:
    return AgentVersionId(uuid7())


def new_prompt_version_id() -> PromptVersionId:
    return PromptVersionId(uuid7())


def new_llm_call_id() -> LlmCallId:
    return LlmCallId(uuid7())


def new_tool_call_id() -> ToolCallId:
    return ToolCallId(uuid7())


def new_memory_item_id() -> MemoryItemId:
    return MemoryItemId(uuid7())


def new_credential_id() -> CredentialId:
    return CredentialId(uuid7())


def new_feedback_id() -> FeedbackId:
    return FeedbackId(uuid7())


def new_correlation_id() -> CorrelationId:
    """A correlation id ties every log line, span, event and DB row for one
    logical operation together. Rendered as a bare hex string because it travels
    through HTTP headers, Slack payloads and log greps.
    """
    return CorrelationId(uuid7().hex)
