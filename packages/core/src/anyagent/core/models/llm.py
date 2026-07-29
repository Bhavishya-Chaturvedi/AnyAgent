"""Provider-neutral LLM request/response models.

These types are the contract every provider adapter translates to and from. They
are deliberately *not* shaped like any one vendor's API: if they mirrored OpenAI's
wire format, switching primary provider would stop being a configuration change,
which is one of the platform's stated goals.

Every response carries what the replay system needs — the exact request, the exact
response, the model, and the token counts — so any run can be re-executed offline
without calling a provider.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any, Literal, Self

from pydantic import Field, model_validator

from anyagent.core.ids import LlmCallId, RunId
from anyagent.core.models.common import CostBreakdown, DomainModel, TokenUsage, Usd, utcnow


class Role(StrEnum):
    SYSTEM = "system"
    USER = "user"
    ASSISTANT = "assistant"
    TOOL = "tool"


class FinishReason(StrEnum):
    STOP = "stop"
    LENGTH = "length"
    TOOL_CALLS = "tool_calls"
    CONTENT_FILTER = "content_filter"
    ERROR = "error"


class ToolCall(DomainModel):
    """A tool invocation requested by the model.

    ``arguments`` stays a raw string until the tool layer validates it against the
    tool's schema. Parsing early would mean malformed JSON raises somewhere with
    no context about which tool or node produced it.
    """

    id: str
    name: str
    arguments: str


class ToolDefinition(DomainModel):
    """A tool as advertised to the model."""

    name: str = Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")
    description: str
    #: JSON Schema for the arguments object.
    parameters: dict[str, Any] = Field(default_factory=dict)


class Message(DomainModel):
    """One turn in a conversation."""

    role: Role
    content: str = ""
    #: Present on assistant turns that requested tools.
    tool_calls: tuple[ToolCall, ...] = ()
    #: Present on tool turns, linking the result back to the request.
    tool_call_id: str | None = None
    name: str | None = None

    @model_validator(mode="after")
    def _shape_matches_role(self) -> Self:
        if self.role is Role.TOOL and not self.tool_call_id:
            raise ValueError("tool messages must carry the tool_call_id they answer")
        if self.tool_calls and self.role is not Role.ASSISTANT:
            raise ValueError("only assistant messages may carry tool_calls")
        return self

    @classmethod
    def system(cls, content: str) -> Message:
        return cls(role=Role.SYSTEM, content=content)

    @classmethod
    def user(cls, content: str) -> Message:
        return cls(role=Role.USER, content=content)

    @classmethod
    def assistant(cls, content: str = "", tool_calls: tuple[ToolCall, ...] = ()) -> Message:
        return cls(role=Role.ASSISTANT, content=content, tool_calls=tool_calls)

    @classmethod
    def tool_result(cls, tool_call_id: str, content: str, name: str | None = None) -> Message:
        return cls(role=Role.TOOL, content=content, tool_call_id=tool_call_id, name=name)


class ModelSpec(DomainModel):
    """Static facts about a model: what it can take, and what it costs.

    Prices are per *million* tokens because that is how vendors publish them —
    storing them per-token invites transcription errors with several leading zeros.
    """

    provider: str
    model: str
    context_window: int = Field(gt=0)
    max_output_tokens: int = Field(gt=0)
    input_price_per_mtok: Usd = Decimal(0)
    output_price_per_mtok: Usd = Decimal(0)
    cached_input_price_per_mtok: Usd = Decimal(0)
    supports_tools: bool = True
    supports_json_mode: bool = True
    supports_streaming: bool = True

    def estimate_cost(self, usage: TokenUsage) -> CostBreakdown:
        """Cost for a given usage, in exact decimal arithmetic."""
        million = Decimal(1_000_000)
        billable_input = usage.input_tokens - usage.cached_input_tokens
        input_cost = (
            Decimal(max(0, billable_input)) * self.input_price_per_mtok
            + Decimal(usage.cached_input_tokens) * self.cached_input_price_per_mtok
        ) / million
        # Reasoning tokens bill at the output rate on every provider that exposes them.
        output_cost = (
            Decimal(usage.output_tokens + usage.reasoning_tokens) * self.output_price_per_mtok
        ) / million
        return CostBreakdown(
            input_cost=input_cost,
            output_cost=output_cost,
            total_cost=input_cost + output_cost,
        )


class LLMRequest(DomainModel):
    """A provider-neutral completion request."""

    model: str
    messages: tuple[Message, ...] = Field(min_length=1)
    tools: tuple[ToolDefinition, ...] = ()
    tool_choice: Literal["auto", "none", "required"] = "auto"
    temperature: float = Field(default=0.0, ge=0.0, le=2.0)
    max_output_tokens: int | None = Field(default=None, gt=0)
    #: Request a JSON object back. Adapters that cannot enforce it must say so
    #: rather than silently ignoring it, or downstream parsing breaks unpredictably.
    json_schema: dict[str, Any] | None = None
    stop: tuple[str, ...] = ()
    seed: int | None = None
    timeout_seconds: float | None = Field(default=None, gt=0)

    @model_validator(mode="after")
    def _system_message_placement(self) -> Self:
        # A system message anywhere but first is either a mistake or an attempt to
        # smuggle instructions after untrusted content. Neither should proceed.
        for index, message in enumerate(self.messages):
            if message.role is Role.SYSTEM and index != 0:
                raise ValueError(
                    f"system message at position {index}; system messages must lead "
                    f"the conversation"
                )
        return self

    @property
    def approximate_input_chars(self) -> int:
        """Cheap size proxy for pre-flight budget checks, before tokenisation."""
        return sum(len(m.content) for m in self.messages)


class LLMResponse(DomainModel):
    """A provider-neutral completion response, with everything replay needs."""

    call_id: LlmCallId
    run_id: RunId | None = None
    provider: str
    model: str
    message: Message
    usage: TokenUsage = Field(default_factory=TokenUsage.zero)
    cost: CostBreakdown = Field(default_factory=CostBreakdown.zero)
    finish_reason: FinishReason = FinishReason.STOP
    latency_ms: float = Field(default=0.0, ge=0)
    created_at: datetime = Field(default_factory=utcnow)
    #: True when served from the replay store rather than the provider. Surfaced
    #: on the dashboard so a replayed run is never mistaken for a live one.
    replayed: bool = False
    #: Vendor payload, retained for the replay window then purged by retention.
    raw: dict[str, Any] | None = None

    @property
    def text(self) -> str:
        return self.message.content

    @property
    def tool_calls(self) -> tuple[ToolCall, ...]:
        return self.message.tool_calls

    @property
    def was_truncated(self) -> bool:
        """Length-truncated output is a silent correctness hazard.

        A JSON object cut off mid-string parses as invalid rather than as wrong,
        but a truncated *prose* answer looks complete. Callers must check.
        """
        return self.finish_reason is FinishReason.LENGTH
