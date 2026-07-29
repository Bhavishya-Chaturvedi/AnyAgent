"""Run events.

Written in the same transaction as the state change they describe, so an event
exists if and only if that change committed. Both alternatives — an event for a
change that rolled back, or a committed change with no event — are silent and
surface far from their cause.
"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Any, Self

from pydantic import Field, model_validator

from anyagent.core.ids import EventId, NodeId, RunId, new_event_id
from anyagent.core.models.common import DomainModel, utcnow


class EventType(StrEnum):
    """Named ``entity.past_tense`` because an event records what already happened.
    A name in the imperative is a command, and commands do not belong in an
    event log."""

    RUN_CREATED = "run.created"
    RUN_STARTED = "run.started"
    RUN_SUCCEEDED = "run.succeeded"
    RUN_FAILED = "run.failed"
    RUN_CANCELLED = "run.cancelled"

    NODE_STARTED = "node.started"
    NODE_SUCCEEDED = "node.succeeded"
    NODE_FAILED = "node.failed"

    APPROVAL_REQUESTED = "approval.requested"
    APPROVAL_GRANTED = "approval.granted"
    APPROVAL_REJECTED = "approval.rejected"

    #: Progress inside a node. The tool loop can run for a minute; these are what
    #: let the dashboard show which capability is active right now.
    AGENT_THINKING = "agent.thinking"
    TOOL_STARTED = "tool.started"
    TOOL_SUCCEEDED = "tool.succeeded"
    TOOL_FAILED = "tool.failed"

    LLM_CALL_COMPLETED = "llm.call_completed"
    LEASE_REAPED = "lease.reaped"


class RunEvent(DomainModel):
    """An immutable record of something that happened during a run."""

    id: EventId = Field(default_factory=new_event_id)
    run_id: RunId
    node_id: NodeId | None = None
    type: EventType
    occurred_at: datetime = Field(default_factory=utcnow)
    payload: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _payload_carries_no_secrets(self) -> Self:
        # Payloads reach browsers over WebSocket and persist for the retention
        # window, so a credential landing here is a durable leak. The shape is
        # rejected rather than redacted.
        forbidden = {"password", "api_key", "secret", "access_token", "refresh_token"}
        leaked = forbidden & {k.lower() for k in self.payload}
        if leaked:
            raise ValueError(f"event payload must not contain secrets: {sorted(leaked)}")
        return self
