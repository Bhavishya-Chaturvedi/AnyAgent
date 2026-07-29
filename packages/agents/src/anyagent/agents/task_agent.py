"""The multi-agent graph.

Four specialised agents rather than one general one:

    Planner ──► Researcher ──► Operator? ──► Validator

The Operator is skipped when the plan says no action is needed, so a task that
only reads does not pay for an agent whose job is writing.

Two things this buys beyond a nicer diagram:

**Containment.** Each agent declares its tools up front. The Researcher has no
write tools *at all*, so hostile content in an email it reads cannot persuade it
to send one — the attempt raises in the registry before any tool is reached. Only
the Operator writes, and everything it writes is approval-gated. This is stronger
than one agent holding every tool and being asked nicely to behave.

**Observability.** Each agent is a real graph node with its own execution record,
latency, token spend and lifecycle, so per-agent telemetry has a genuine source
rather than being inferred.

Untrusted content is fenced throughout: the task from the user, and every tool
result, arrive inside nonce-delimited blocks where they are data rather than
instruction.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from anyagent.agents.registry import (
    ALL_AGENTS,
    BY_KEY,
    OPERATOR,
    PLANNER,
    RESEARCHER,
    VALIDATOR,
    AgentSpec,
)
from anyagent.core.enums import TrustLevel
from anyagent.core.ids import NodeId  # noqa: TC001 — router return type at runtime
from anyagent.core.models.content import Content, PromptAssembly
from anyagent.core.models.llm import Message
from anyagent.core.ports.tool import ApprovalRequired, ToolContext
from anyagent.observability import get_logger
from anyagent.orchestrator.graph import Graph, Node
from anyagent.tools.registry import parse_arguments

if TYPE_CHECKING:
    from anyagent.core.models.run import RunState
    from anyagent.orchestrator.services import NodeServices

log = get_logger("anyagent.agents")


def _fence(body: str, source: str) -> str:
    """Render third-party text as inert data.

    The fence nonce is generated per render, so content inside cannot close it
    and escape into instruction context.
    """
    return PromptAssembly(
        system="",
        untrusted_context=(Content(body=body, trust=TrustLevel.UNTRUSTED, source=source),),
    ).render_user_message()


def _briefing(state: RunState) -> str:
    """What each agent is told about the work so far.

    Prior agents' output is *our* text, not third-party content, so it is passed
    plainly. Only the original task is fenced — it came from outside.
    """
    parts = [f"Task:\n{_fence(state.task, 'user:task')}"]
    if plan := state.scratch.get("plan"):
        parts.append(f"Plan from the planner:\n{plan}")
    if findings := state.scratch.get("researcher"):
        parts.append(f"Findings from the researcher:\n{findings}")
    if action := state.scratch.get("operator"):
        parts.append(f"Action taken by the operator:\n{action}")
    return "\n\n".join(parts)


async def _run_agent(spec: AgentSpec, state: RunState, services: NodeServices) -> RunState:
    """Execute one agent: a bounded tool loop against its own allowlist.

    Shared by all four. The differences between agents live entirely in their
    spec — prompt, tools, iteration ceiling — which is what keeps adding a fifth
    agent a data change rather than a code change.
    """
    registry = services.tools
    # Each agent sees only its own tools, intersected with what is actually
    # configured. A model is never offered a tool it would be refused.
    allowed = frozenset(spec.tools & registry.all_names) if registry else frozenset()
    context = ToolContext(run_id=state.run_id, node_id=spec.key, allowed_tools=allowed)

    messages = list(state.messages) or [
        Message.system(spec.system_prompt),
        Message.user(_briefing(state)),
    ]
    working = state

    # Resume path: a human approved an action while this agent was parked.
    # Execute exactly what they approved rather than re-asking the model, which
    # could produce a different action than the one they saw.
    if working.approved_action is not None and registry is not None:
        approved = working.approved_action
        await services.report("tool.started", tool=approved["tool"], approved=True)
        result = await registry.invoke(
            approved["tool"], approved["arguments"], context.evolve(approved_action=approved)
        )
        await services.report(
            "tool.succeeded" if result.ok else "tool.failed",
            tool=approved["tool"],
            approved=True,
            # Carried explicitly. Without it an approved action that failed showed
            # the user an empty error — the one case where they are most owed an
            # explanation, because they authorised it and it silently did nothing.
            error=(result.error or "")[:200] if not result.ok else "",
        )
        messages.append(
            Message.tool_result(
                approved.get("call_id") or "approved",
                registry.fence_output(result),
                approved["tool"],
            )
        )
        working = working.clear_approval()
        resumed_tool = str(approved["tool"])
    else:
        resumed_tool = ""

    # Which tools would count as this agent having done its job. Empty unless the
    # spec names them and they survived the intersection with what is configured:
    # forcing a call the agent cannot make would be an unsatisfiable demand.
    act_tools = spec.act_tools & allowed
    # An approved action counts only if it was a real action. Approving a commit
    # *message* is a decision about something still to come — treating it as the
    # deed would lift the pressure one step early and let the agent stop having
    # pushed nothing, which is the exact failure the pressure exists to prevent.
    acted = resumed_tool in act_tools or not (spec.must_act and act_tools)
    nudged = False

    for iteration in range(spec.max_iterations):
        await services.report("agent.thinking", agent=str(spec.key), step=iteration + 1)
        offer_tools = registry.as_openai_schema(context) if registry and allowed else None
        response = await services.complete_messages(
            messages,
            tools=offer_tools,
            # Pressure stays on until the agent actually acts, then lifts — it
            # needs a way to say it is finished, and "required" forever is an
            # infinite loop by construction.
            tool_choice="required" if not acted and offer_tools else "auto",
        )
        messages.append(response.message)

        if not response.tool_calls:
            return working.with_messages(()).put(str(spec.key), response.text)

        if registry is None:  # pragma: no cover — defensive
            break

        for call in response.tool_calls:
            try:
                arguments = parse_arguments(call.arguments)
            except (ValueError, TypeError) as exc:
                # Hand the error back; models usually correct themselves, and
                # failing a run over malformed JSON would be brittle.
                await services.report("tool.failed", tool=call.name, error=str(exc)[:200])
                messages.append(Message.tool_result(call.id, f"ERROR: {exc}", call.name))
                continue

            await services.report("tool.started", tool=call.name, agent=str(spec.key))
            try:
                result = await registry.invoke(call.name, arguments, context)
            except ApprovalRequired as pending:
                pending.call_id = call.id
                pending.state = working.with_messages(tuple(messages)).await_approval(
                    {
                        "tool": pending.tool_name,
                        "arguments": pending.arguments,
                        "call_id": call.id,
                        "summary": pending.summary,
                    }
                )
                raise

            await services.report(
                "tool.succeeded" if result.ok else "tool.failed",
                tool=call.name,
                agent=str(spec.key),
                duration_ms=round(result.duration_ms),
                injection_score=registry.injection_score(result),
                error=(result.error or "")[:200] if not result.ok else "",
            )
            messages.append(Message.tool_result(call.id, registry.fence_output(result), call.name))
            if call.name in act_tools:
                acted = True

        if not acted and not nudged:
            # It called something, but a lookup rather than the action — the
            # observed failure was an operator spending its forced call on
            # slack_list_channels and then describing the message it would post.
            # Said once, not every turn: repeated identical scolding degrades a
            # small model's output rather than steering it.
            nudged = True
            messages.append(
                Message.user(
                    "You have gathered what you need but have not performed the "
                    "action yet. Call the tool that performs it now. Describing "
                    "the action does not carry it out."
                )
            )

    log.warning("agent_iterations_exhausted", agent=str(spec.key), limit=spec.max_iterations)
    return working.with_messages(()).put(
        str(spec.key), "Reached the tool-call limit without converging."
    )


def _handler(spec: AgentSpec) -> Any:
    """Bind one spec into a node handler."""

    async def handler(state: RunState, services: NodeServices) -> RunState:
        return await _run_agent(spec, state, services)

    handler.__name__ = f"agent_{spec.key}"
    return handler


async def _planner(state: RunState, services: NodeServices) -> RunState:
    """Plan, then record whether the run needs the Operator at all."""
    result = await _run_agent(BY_KEY[PLANNER], state, services)
    reply = result.scratch.get(str(PLANNER), "")

    # Parsed rather than trusted: a model that ignores the format must not
    # silently unlock the write agent, so anything unparseable means "no".
    needs_action = False
    for line in reply.splitlines():
        if line.upper().startswith("NEEDS_ACTION:"):
            needs_action = line.split(":", 1)[1].strip().lower().startswith("y")
            break

    plan = reply
    for line in reply.splitlines():
        if line.upper().startswith("PLAN:"):
            plan = line.split(":", 1)[1].strip()
            break

    log.info("planned", needs_action=needs_action)
    return result.put("plan", plan).put("needs_action", "yes" if needs_action else "no")


async def _validator(state: RunState, services: NodeServices) -> RunState:
    """Review everything and write the answer the user sees."""
    result = await _run_agent(BY_KEY[VALIDATOR], state, services)
    return result.finish(result.scratch.get(str(VALIDATOR), ""))


def _after_researcher(state: RunState) -> NodeId | None:
    """Skip the Operator unless the plan called for an action.

    Not merely an optimisation: it means a read-only task never enters the agent
    that holds the write tools.
    """
    return OPERATOR if state.scratch.get("needs_action") == "yes" else VALIDATOR


def build_graph() -> Graph:
    """Planner → Researcher → (Operator) → Validator."""
    return Graph(
        entrypoint=PLANNER,
        nodes=(
            Node(
                id=PLANNER,
                label=BY_KEY[PLANNER].name,
                handler=_planner,
                next_id=RESEARCHER,
                role=BY_KEY[PLANNER].role,
                description=BY_KEY[PLANNER].description,
                tools=BY_KEY[PLANNER].tools,
            ),
            Node(
                id=RESEARCHER,
                label=BY_KEY[RESEARCHER].name,
                handler=_handler(BY_KEY[RESEARCHER]),
                router=_after_researcher,
                role=BY_KEY[RESEARCHER].role,
                description=BY_KEY[RESEARCHER].description,
                tools=BY_KEY[RESEARCHER].tools,
            ),
            Node(
                id=OPERATOR,
                label=BY_KEY[OPERATOR].name,
                handler=_handler(BY_KEY[OPERATOR]),
                next_id=VALIDATOR,
                role=BY_KEY[OPERATOR].role,
                description=BY_KEY[OPERATOR].description,
                tools=BY_KEY[OPERATOR].tools,
            ),
            Node(
                id=VALIDATOR,
                label=BY_KEY[VALIDATOR].name,
                handler=_validator,
                next_id=None,
                role=BY_KEY[VALIDATOR].role,
                description=BY_KEY[VALIDATOR].description,
                tools=BY_KEY[VALIDATOR].tools,
            ),
        ),
    )


__all__ = ["ALL_AGENTS", "BY_KEY", "build_graph"]
