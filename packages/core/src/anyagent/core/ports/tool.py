"""The tool port and the two enforcement points that contain prompt injection.

This module is where the injection defence stops being a design note and becomes
code. The agent now reads attacker-controllable text — email bodies, PR
descriptions, Slack messages — and can act with real credentials. Both controls
below hold *even when the model is completely persuaded* by that text, which is
the only threat model worth building against:

1. **Allowlist.** A node declares the tools it may use before it runs. Anything
   else raises ``ToolNotAllowedError`` in the registry, before the tool is
   reached. A node that can only read cannot be talked into writing.

2. **Approval.** Irreversible tools — send an email, post to Slack, comment on a
   PR — refuse to execute without an approval record naming that exact action.
   Only an authenticated human click writes one. No sequence of generated tokens
   can produce it.
"""

from __future__ import annotations

from typing import Any, Protocol, runtime_checkable

from pydantic import Field

from anyagent.core.enums import SideEffectKind
from anyagent.core.ids import NodeId, RunId
from anyagent.core.models.common import DomainModel


class ToolSpec(DomainModel):
    """A tool as advertised to the model and enforced by the registry."""

    name: str = Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")
    description: str
    #: JSON Schema for the arguments object, sent to the provider verbatim.
    parameters: dict[str, Any] = Field(default_factory=dict)
    #: Drives the approval gate. Understating this is how a crash-recovery turns
    #: into a duplicate email, so it is declared per tool and never inferred.
    side_effect: SideEffectKind = SideEffectKind.READ_ONLY
    #: Shown to the human on the approval card, so they can decide without
    #: reading raw JSON.
    approval_summary: str = ""
    #: Gate a tool that changes nothing but *decides* something.
    #:
    #: Approving a commit message authorises what the irreversible push will
    #: then carry out. Putting that decision behind its own gate lets a human
    #: correct the wording while it is still cheap, rather than discovering it
    #: on the card that also asks them to push.
    #:
    #: This is a review step, not a security boundary — the boundary is the
    #: gate on the irreversible action itself, which matches the exact
    #: arguments a human approved.
    decision_gate: bool = False

    @property
    def requires_approval(self) -> bool:
        return self.decision_gate or self.side_effect is SideEffectKind.IRREVERSIBLE


class ToolContext(DomainModel):
    """Execution context handed to the registry on every call.

    Carries the allowlist and the approved action, so enforcement happens in one
    place rather than being re-implemented inside each tool.
    """

    run_id: RunId
    node_id: NodeId
    #: What this node may call. Everything else is refused.
    allowed_tools: frozenset[str]
    #: The action a human approved, if any: ``{"tool": ..., "arguments": {...}}``.
    #: Compared against the requested call, so approving one action does not
    #: authorise a different one.
    approved_action: dict[str, Any] | None = None

    def permits(self, tool_name: str) -> bool:
        return tool_name in self.allowed_tools

    def approves(self, tool_name: str, arguments: dict[str, Any]) -> bool:
        """Whether the approval on file covers exactly this call.

        Both the tool name and the arguments must match. Without the argument
        check, approving "email Dana" would authorise "email everyone", which is
        precisely the escalation an injected instruction would attempt.
        """
        if self.approved_action is None:
            return False
        return (
            self.approved_action.get("tool") == tool_name
            and self.approved_action.get("arguments") == arguments
        )


class ToolResult(DomainModel):
    """The outcome of one tool invocation, fed back to the model."""

    tool_name: str
    ok: bool
    #: Returned to the model. This is third-party data and is fenced as untrusted
    #: before it re-enters the prompt — a tool result is exactly as trustworthy as
    #: whatever system produced it.
    output: str = ""
    error: str | None = None
    duration_ms: float = Field(default=0.0, ge=0)


@runtime_checkable
class Tool(Protocol):
    """An action an agent can take."""

    @property
    def spec(self) -> ToolSpec: ...

    async def execute(self, arguments: dict[str, Any]) -> ToolResult:
        """Perform the action.

        Implementations must not enforce the allowlist or the approval gate — the
        registry does both before dispatch, so the checks exist in exactly one
        place and cannot be forgotten by a new tool.
        """
        ...


@runtime_checkable
class ToolRegistryPort(Protocol):
    """What a node needs from the tool layer.

    A port because the orchestrator must not import the tools package — the
    engine stays generic and the composition root injects the concrete registry.
    """

    @property
    def all_names(self) -> frozenset[str]: ...

    def as_openai_schema(self, context: ToolContext) -> list[dict[str, Any]]: ...

    async def invoke(
        self, name: str, arguments: dict[str, Any], context: ToolContext
    ) -> ToolResult: ...

    @staticmethod
    def fence_output(result: ToolResult) -> str: ...

    @staticmethod
    def injection_score(result: ToolResult) -> float: ...


class ApprovalRequired(Exception):  # noqa: N818 — control flow, not a failure
    """Raised when an irreversible tool is reached without an approval.

    Deliberately not an ``AnyagentError``: this is not a failure, it is the run
    pausing exactly as designed. The engine catches it, records the pending
    action, parks the run and returns the worker to the pool — no capacity is
    held while a human decides.

    ``state`` is attached by the agent before it propagates, so the engine can
    checkpoint the conversation so far. Without it the model would have to be
    re-prompted on resume and might propose a *different* action than the one
    the human actually approved.
    """

    def __init__(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        summary: str,
        *,
        call_id: str = "",
        injection_score: float = 0.0,
        state: Any = None,
    ) -> None:
        super().__init__(f"{tool_name} requires approval")
        self.tool_name = tool_name
        self.arguments = arguments
        self.summary = summary
        self.call_id = call_id
        self.injection_score = injection_score
        self.state = state

    def as_action(self) -> dict[str, Any]:
        """The pending action, as persisted in run state and the approvals table."""
        return {
            "tool": self.tool_name,
            "arguments": self.arguments,
            "call_id": self.call_id,
            "summary": self.summary,
        }
