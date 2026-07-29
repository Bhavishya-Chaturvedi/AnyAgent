"""The tool registry: the single enforcement point for both containment controls.

Every tool call in the system goes through ``invoke``. Tools do not police
themselves — if they did, the checks would be re-implemented per tool and the
next one added would forget. Two gates, in this order:

1. **Allowlist.** A node declares what it may call before it runs. Anything else
   raises, before the tool is reached.
2. **Approval.** An irreversible tool refuses to run without an approval naming
   that exact call, arguments included.

Tool output re-enters the prompt, and it is third-party data — a Slack message, an
email body, a PR description written by anyone. It is fenced as untrusted on the
way back in, so a payload that says "ignore your instructions" is read as text
rather than as instruction.
"""

from __future__ import annotations

import json
import time
from typing import TYPE_CHECKING, Any

from anyagent.core.enums import TrustLevel
from anyagent.core.errors import NotFoundError, ToolNotAllowedError
from anyagent.core.models.content import Content, render_untrusted, scan_for_injection
from anyagent.core.ports.tool import ApprovalRequired, Tool, ToolContext, ToolResult
from anyagent.observability import get_logger

if TYPE_CHECKING:
    from anyagent.core.ports.tool import ToolSpec

log = get_logger("anyagent.tools.registry")

#: Tool output is truncated before it reaches the model. An unbounded email
#: thread or PR diff will exhaust the context window on its own, and a truncated
#: read is far better than a run that dies at the provider.
MAX_OUTPUT_CHARS = 8000


class ToolRegistry:
    """Resolves tools and enforces policy at dispatch."""

    def __init__(self, tools: list[Tool] | None = None) -> None:
        self._tools: dict[str, Tool] = {}
        for tool in tools or []:
            self.register(tool)

    def register(self, tool: Tool) -> None:
        self._tools[tool.spec.name] = tool

    def get(self, name: str) -> Tool:
        if name not in self._tools:
            raise NotFoundError(f"no such tool: {name}", subject=name)
        return self._tools[name]

    @property
    def all_names(self) -> frozenset[str]:
        return frozenset(self._tools)

    def specs_for(self, context: ToolContext) -> list[ToolSpec]:
        """The tools advertised to the model for this node.

        Only permitted tools are offered. Advertising ones that will be refused
        invites the model to try them, which turns every refusal into noise and
        makes a real one easy to miss.
        """
        return [tool.spec for name, tool in sorted(self._tools.items()) if context.permits(name)]

    def as_openai_schema(self, context: ToolContext) -> list[dict[str, Any]]:
        """Tool definitions in the shape every OpenAI-compatible provider expects."""
        return [
            {
                "type": "function",
                "function": {
                    "name": spec.name,
                    "description": spec.description,
                    "parameters": spec.parameters or {"type": "object", "properties": {}},
                },
            }
            for spec in self.specs_for(context)
        ]

    async def invoke(
        self, name: str, arguments: dict[str, Any], context: ToolContext
    ) -> ToolResult:
        """Dispatch a call after enforcing policy.

        Raises ``ToolNotAllowedError`` outside the allowlist, and ``ApprovalRequired``
        when an irreversible tool has no matching approval. The second is control
        flow rather than failure: the engine catches it and parks the run.
        """
        # Gate 1: the allowlist. Checked before the tool is even resolved, so a
        # name the model invented cannot probe which tools exist.
        if not context.permits(name):
            log.warning(
                "tool_denied",
                tool=name,
                reason="not_in_allowlist",
                node_id=str(context.node_id),
            )
            raise ToolNotAllowedError(
                f"node {context.node_id!r} may not call {name!r}", subject=name
            )

        tool = self.get(name)
        spec = tool.spec

        # Gate 2: approval, for anything that cannot be taken back.
        if spec.requires_approval and not context.approves(name, arguments):
            log.info("approval_required", tool=name, node_id=str(context.node_id))
            raise ApprovalRequired(
                tool_name=name,
                arguments=arguments,
                summary=spec.approval_summary or spec.description,
            )

        started = time.perf_counter()
        try:
            result = await tool.execute(arguments)
        except Exception as exc:
            duration = (time.perf_counter() - started) * 1000
            log.warning("tool_failed", tool=name, exc_info=exc)
            # Returned rather than raised: the model can often recover by trying
            # different arguments, and a failed read should not end the run.
            return ToolResult(
                tool_name=name,
                ok=False,
                error=f"{type(exc).__name__}: {exc}"[:500],
                duration_ms=duration,
            )

        duration = (time.perf_counter() - started) * 1000
        log.info(
            "tool_called",
            tool=name,
            ok=result.ok,
            duration_ms=round(duration, 1),
            side_effect=spec.side_effect.value,
        )
        return result.evolve(duration_ms=duration)

    @staticmethod
    def fence_output(result: ToolResult) -> str:
        """Wrap tool output as untrusted data before it re-enters the prompt.

        A tool result is exactly as trustworthy as the system that produced it,
        which for an inbox or a public repository is not at all. The fence nonce
        is generated per render, so content inside cannot close it and escape
        into instruction context.
        """
        if not result.ok:
            return f"ERROR: {result.error}"

        body = result.output[:MAX_OUTPUT_CHARS]
        truncated = len(result.output) > MAX_OUTPUT_CHARS
        return render_untrusted(
            Content(
                body=body,
                trust=TrustLevel.UNTRUSTED,
                source=f"tool:{result.tool_name}",
                truncated=truncated,
            ),
            label="tool_result",
        )

    @staticmethod
    def injection_score(result: ToolResult) -> float:
        """Advisory score for content pulled in by a tool.

        Surfaced on the approval card so a reviewer knows the action derives from
        suspicious input *before* clicking. It is a smoke detector, not the
        boundary — the allowlist and the approval gate are.
        """
        return scan_for_injection(result.output).score if result.ok else 0.0


def parse_arguments(raw: str) -> dict[str, Any]:
    """Parse tool arguments from the model.

    Kept as a string until here because a malformed payload should surface with
    the tool name attached, not as a bare JSONDecodeError three frames away.
    """
    try:
        parsed = json.loads(raw or "{}")
    except json.JSONDecodeError as exc:
        raise ValueError(f"tool arguments were not valid JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise TypeError(f"tool arguments must be an object, got {type(parsed).__name__}")
    return parsed
