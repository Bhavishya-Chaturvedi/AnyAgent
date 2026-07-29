"""What a node handler is given to work with.

A single bundle rather than a growing parameter list, so adding a capability later
does not change every handler signature.

Both completion methods funnel through ``_dispatch``. That is deliberate: it is
the only route to a model, so token accounting and cost cannot be forgotten —
there is no other way to make a call.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

from anyagent.core.errors import BudgetExceededError
from anyagent.core.models.common import CostBreakdown, TokenUsage
from anyagent.core.models.llm import LLMRequest, Message, ToolDefinition

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence

    from anyagent.core.ids import NodeId, RunId
    from anyagent.core.models.llm import LLMResponse
    from anyagent.core.ports.llm import LLMProvider
    from anyagent.core.ports.tool import ToolRegistryPort


@dataclass(slots=True)
class CallRecord:
    """One provider call, awaiting persistence by the engine."""

    node_id: NodeId | None
    provider: str
    model: str
    latency_ms: float
    usage: TokenUsage
    cost: CostBreakdown
    error: str | None = None


@dataclass(slots=True)
class NodeServices:
    """Handles and accumulators handed to a node handler."""

    run_id: RunId
    node_id: NodeId
    llm: LLMProvider
    model: str
    #: The tool layer, injected by the composition root as a port. ``None`` when
    #: no connectors are configured, so the agent degrades to answering from the
    #: model alone rather than failing to start.
    tools: ToolRegistryPort | None = None
    #: Ceiling on tool calls in one node execution. Bounds the cost of a model
    #: that loops on a tool, which is the usual failure mode of a tool loop.
    max_tool_iterations: int = 8
    #: Spend already committed by earlier nodes of this run, so ceilings apply to
    #: the run as a whole rather than resetting at every node.
    spent_tokens: int = 0
    #: Hard ceilings, checked before dispatch. Zero disables the check.
    max_tokens_per_run: int = 0
    max_llm_calls_per_run: int = 0
    #: Calls made during this node. The engine persists them in the same
    #: transaction as the checkpoint, so accounting cannot drift from execution.
    calls: list[CallRecord] = field(default_factory=list)
    #: Progress channel, wired by the engine. A node execution can run for a
    #: minute or more; without this the dashboard shows nothing between "started"
    #: and "finished", which is indistinguishable from being hung.
    emit: Callable[[str, dict[str, Any]], Awaitable[None]] | None = None
    #: Tools this agent invoked, in order. Recorded here rather than counted from
    #: events later, so the inspector shows what an agent did even if event
    #: delivery lagged.
    tools_used: list[str] = field(default_factory=list)

    async def report(self, event: str, **payload: Any) -> None:
        """Emit a progress event and record tool usage.

        A no-op when no channel is wired, so nodes need no branching and tests
        need no stub.
        """
        if event == "tool.started" and (tool := payload.get("tool")):
            self.tools_used.append(str(tool))
        if self.emit is not None:
            await self.emit(event, payload)

    async def complete(
        self,
        *,
        system: str,
        user: str,
        temperature: float = 0.0,
        max_output_tokens: int | None = 1024,
    ) -> LLMResponse:
        """Single-turn completion."""
        return await self._dispatch(
            LLMRequest(
                model=self.model,
                messages=(Message.system(system), Message.user(user)),
                temperature=temperature,
                max_output_tokens=max_output_tokens,
            )
        )

    async def complete_messages(
        self,
        messages: Sequence[Message],
        *,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: Literal["auto", "none", "required"] = "auto",
        temperature: float = 0.0,
        max_output_tokens: int | None = 2048,
    ) -> LLMResponse:
        """Completion over an existing conversation.

        The tool-loop form: the caller owns the message history, because it has to
        survive a pause for human approval and be replayed exactly on resume.
        """
        return await self._dispatch(
            LLMRequest(
                model=self.model,
                messages=tuple(messages),
                tools=tuple(
                    ToolDefinition(
                        name=t["function"]["name"],
                        description=t["function"].get("description", ""),
                        parameters=t["function"].get("parameters", {}),
                    )
                    for t in (tools or [])
                ),
                tool_choice=tool_choice,
                temperature=temperature,
                max_output_tokens=max_output_tokens,
            )
        )

    async def _dispatch(self, request: LLMRequest) -> LLMResponse:
        """Call the provider and record what it cost.

        Failures are recorded too, then re-raised. A provider error that leaves no
        trace is one nobody can explain afterwards, and a run that died on a rate
        limit would look identical to one that died on a bug.
        """
        # Checked before the call, never after. Detecting an overrun once the
        # tokens are spent is an audit trail, not a control.
        self._enforce_budget()

        started = time.perf_counter()
        try:
            response = await self.llm.complete(request)
        except Exception as exc:
            self.calls.append(
                CallRecord(
                    node_id=self.node_id,
                    provider=getattr(self.llm, "name", "unknown"),
                    model=self.model,
                    latency_ms=(time.perf_counter() - started) * 1000,
                    usage=TokenUsage.zero(),
                    cost=CostBreakdown.zero(),
                    error=f"{type(exc).__name__}: {exc}"[:2000],
                )
            )
            raise

        self.calls.append(
            CallRecord(
                node_id=self.node_id,
                provider=response.provider,
                model=response.model,
                latency_ms=response.latency_ms,
                usage=response.usage,
                cost=response.cost,
            )
        )
        return response

    def _enforce_budget(self) -> None:
        """Refuse a call that would breach a ceiling.

        Raises ``BudgetExceededError``, which is never retryable — retrying would
        spend the budget the ceiling exists to protect.
        """
        if self.max_llm_calls_per_run and len(self.calls) >= self.max_llm_calls_per_run:
            raise BudgetExceededError(
                f"run reached its ceiling of {self.max_llm_calls_per_run} provider calls",
                subject="calls",
                context={"calls": len(self.calls)},
            )
        spent = self.spent_tokens + self.total_usage.total_tokens
        if self.max_tokens_per_run and spent >= self.max_tokens_per_run:
            raise BudgetExceededError(
                f"run reached its ceiling of {self.max_tokens_per_run} tokens",
                subject="tokens",
                context={"spent": spent},
            )

    @property
    def total_usage(self) -> TokenUsage:
        total = TokenUsage.zero()
        for call in self.calls:
            total = total + call.usage
        return total

    @property
    def total_cost(self) -> CostBreakdown:
        total = CostBreakdown.zero()
        for call in self.calls:
            total = total + call.cost
        return total
