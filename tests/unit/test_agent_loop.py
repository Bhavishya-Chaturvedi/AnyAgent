"""The agent tool loop.

The property under test is narrow but was a real defect: an agent asked to post
a Slack message replied with the *text of the message it would post* and called
nothing. The run then reported success while nothing had been sent — the worst
possible failure, because it is indistinguishable from working.

The fix is ``must_act``, which forces a tool call on the acting agent's opening
turn. These tests pin the three cases that matter: it is forced where it must
be, not forced where it must not be, and not forced again after a human has
already approved the action.
"""

from __future__ import annotations

from typing import Any

import pytest

from anyagent.agents.registry import OPERATOR_SPEC, RESEARCHER_SPEC
from anyagent.agents.task_agent import _run_agent
from anyagent.core.ids import LlmCallId, new_correlation_id, new_run_id, uuid7
from anyagent.core.models.llm import LLMResponse, Message, ToolCall
from anyagent.core.models.run import RunState
from anyagent.core.ports.tool import ToolResult
from anyagent.orchestrator.services import NodeServices

#: CI selects by marker. An unmarked test is silently skipped there while
#: passing locally, which is worse than one that fails.
pytestmark = pytest.mark.unit


class RecordingProvider:
    """Captures every request, and replies with a scripted turn."""

    name = "recording"

    def __init__(self, turns: list[Message]) -> None:
        self._turns = turns
        self.requests: list[Any] = []

    async def complete(self, request: Any) -> LLMResponse:
        self.requests.append(request)
        message = self._turns[min(len(self.requests) - 1, len(self._turns) - 1)]
        return LLMResponse(
            call_id=LlmCallId(uuid7()),
            provider=self.name,
            model=request.model,
            message=message,
        )

    @property
    def tool_choices(self) -> list[str]:
        return [r.tool_choice for r in self.requests]


class StubRegistry:
    """Enough of the tool port to drive the loop."""

    def __init__(self, names: set[str]) -> None:
        self.all_names = frozenset(names)
        self.invoked: list[str] = []

    def as_openai_schema(self, context: Any) -> list[dict[str, Any]]:
        return [
            {"type": "function", "function": {"name": n, "description": n, "parameters": {}}}
            for n in sorted(context.allowed_tools)
        ]

    async def invoke(self, name: str, arguments: dict[str, Any], context: Any) -> ToolResult:
        del arguments, context
        self.invoked.append(name)
        return ToolResult(tool_name=name, ok=True, output="done")

    def fence_output(self, result: ToolResult) -> str:
        return result.output

    def injection_score(self, result: ToolResult) -> float:
        del result
        return 0.0


def _state(**kwargs: Any) -> RunState:
    return RunState(
        run_id=new_run_id(),
        correlation_id=new_correlation_id(),
        task="post a summary to slack",
        **kwargs,
    )


def _services(provider: RecordingProvider, registry: StubRegistry) -> NodeServices:
    return NodeServices(
        run_id=new_run_id(),
        node_id=OPERATOR_SPEC.key,
        llm=provider,  # type: ignore[arg-type]
        model="test-model",
        tools=registry,  # type: ignore[arg-type]
    )


ALL_TOOLS = {"slack_post_message", "gmail_send", "github_comment", "slack_read_channel"}


@pytest.mark.asyncio
async def test_the_operator_is_forced_to_call_a_tool_on_its_first_turn() -> None:
    # A model that would rather narrate than act: it never emits a tool call.
    provider = RecordingProvider([Message.assistant("Here is the message I would post: ...")])
    registry = StubRegistry(ALL_TOOLS)

    await _run_agent(OPERATOR_SPEC, _state(), _services(provider, registry))

    assert provider.tool_choices[0] == "required", (
        "the acting agent must not be allowed to answer its opening turn with prose"
    )


@pytest.mark.asyncio
async def test_later_turns_leave_the_operator_free_to_stop() -> None:
    provider = RecordingProvider(
        [
            Message.assistant(
                "", tool_calls=(ToolCall(id="1", name="slack_post_message", arguments="{}"),)
            ),
            Message.assistant("Posted."),
        ]
    )
    registry = StubRegistry(ALL_TOOLS)

    await _run_agent(OPERATOR_SPEC, _state(), _services(provider, registry))

    # "required" on every turn is an infinite loop by construction: the agent
    # would have no way to signal that it is finished.
    assert provider.tool_choices == ["required", "auto"]
    assert registry.invoked == ["slack_post_message"]


@pytest.mark.asyncio
async def test_reading_agents_are_never_forced_to_act() -> None:
    provider = RecordingProvider([Message.assistant("Nothing needed gathering.")])
    registry = StubRegistry(ALL_TOOLS)

    await _run_agent(RESEARCHER_SPEC, _state(), _services(provider, registry))

    # Answering directly is a legitimate outcome for a research step, and a
    # forced tool call would invent a search nobody asked for.
    assert provider.tool_choices == ["auto"]


@pytest.mark.asyncio
async def test_an_approved_action_does_not_trigger_a_second_one() -> None:
    provider = RecordingProvider([Message.assistant("Posted, as approved.")])
    registry = StubRegistry(ALL_TOOLS)
    approved = {
        "tool": "slack_post_message",
        "arguments": {"channel": "social", "text": "hi"},
        "call_id": "call-1",
        "summary": "Post a message to Slack",
    }

    await _run_agent(
        OPERATOR_SPEC,
        _state(approved_action=approved, messages=(Message.user("post it"),)),
        _services(provider, registry),
    )

    # The approved call *was* the action. Forcing another would make every
    # approval spawn a second, unapproved one.
    assert registry.invoked == ["slack_post_message"]
    assert provider.tool_choices == ["auto"]


@pytest.mark.asyncio
async def test_an_operator_with_no_usable_tools_is_not_forced() -> None:
    # No connectors configured: forcing a call against an empty tool list is a
    # provider-level 400, which would turn a missing token into a crash.
    provider = RecordingProvider([Message.assistant("No connectors are configured.")])
    registry = StubRegistry(set())

    await _run_agent(OPERATOR_SPEC, _state(), _services(provider, registry))

    assert provider.tool_choices == ["auto"]


class FailingRegistry(StubRegistry):
    """A registry whose tools fail with a diagnosable reason."""

    async def invoke(self, name: str, arguments: dict[str, Any], context: Any) -> ToolResult:
        del arguments, context
        self.invoked.append(name)
        return ToolResult(tool_name=name, ok=False, error="the bot is not in this channel")


@pytest.mark.asyncio
async def test_a_failed_approved_action_reports_why() -> None:
    provider = RecordingProvider([Message.assistant("It did not post.")])
    registry = FailingRegistry(ALL_TOOLS)
    events: list[tuple[str, dict[str, Any]]] = []

    services = _services(provider, registry)
    services.emit = lambda event, payload: _record(events, event, payload)

    await _run_agent(
        OPERATOR_SPEC,
        _state(
            approved_action={
                "tool": "slack_post_message",
                "arguments": {"channel": "social", "text": "hi"},
                "call_id": "call-1",
                "summary": "Post a message to Slack",
            },
            messages=(Message.user("post it"),),
        ),
        services,
    )

    failed = [p for e, p in events if e == "tool.failed"]
    assert failed, "an approved action that failed must emit tool.failed"
    # The user authorised this and it did nothing. An empty error here is the
    # worst case: it looks like the action simply vanished.
    assert "not in this channel" in failed[0]["error"]


async def _record(sink: list[Any], event: str, payload: dict[str, Any]) -> None:
    sink.append((event, payload))


@pytest.mark.asyncio
async def test_pressure_stays_on_until_the_agent_actually_acts() -> None:
    """A forced call spent on a lookup must not count as having acted.

    The observed failure: told to post to Slack, the operator spent its one
    forced call on slack_list_channels, then wrote out the message it would
    have posted. The run reported success and nothing was sent.
    """
    provider = RecordingProvider(
        [
            # Turn 1: a legitimate lookup, but not the action.
            Message.assistant(
                "", tool_calls=(ToolCall(id="1", name="slack_list_channels", arguments="{}"),)
            ),
            # Turn 2: the real thing.
            Message.assistant(
                "", tool_calls=(ToolCall(id="2", name="slack_post_message", arguments="{}"),)
            ),
            Message.assistant("Posted."),
        ]
    )
    registry = StubRegistry(ALL_TOOLS)

    await _run_agent(OPERATOR_SPEC, _state(), _services(provider, registry))

    assert registry.invoked == ["slack_list_channels", "slack_post_message"]
    # Still forced on turn 2: the lookup did not discharge the obligation.
    assert provider.tool_choices == ["required", "required", "auto"]


@pytest.mark.asyncio
async def test_an_agent_that_only_looks_things_up_is_told_to_act() -> None:
    provider = RecordingProvider(
        [
            Message.assistant(
                "", tool_calls=(ToolCall(id="1", name="slack_list_channels", arguments="{}"),)
            )
        ]
    )
    registry = StubRegistry(ALL_TOOLS)

    await _run_agent(OPERATOR_SPEC, _state(), _services(provider, registry))

    nudges = [
        m
        for m in provider.requests[-1].messages
        if m.role.value == "user" and "have not performed the action" in m.content
    ]
    # Exactly one: repeating identical corrections degrades a small model rather
    # than steering it.
    assert len(nudges) == 1


@pytest.mark.asyncio
async def test_approving_a_commit_message_leaves_the_push_still_owed() -> None:
    """Resuming from a decision gate must not lift the pressure.

    Approving the wording of a commit message is agreement about something that
    has not happened yet. If the resume counted as acting, the operator could
    stop here and the run would report success with nothing on the branch.
    """
    provider = RecordingProvider(
        [
            Message.assistant(
                "", tool_calls=(ToolCall(id="2", name="github_push", arguments="{}"),)
            ),
            Message.assistant("Pushed."),
        ]
    )
    registry = StubRegistry({"github_draft_commit", "github_push"})

    await _run_agent(
        OPERATOR_SPEC,
        _state(
            approved_action={
                "tool": "github_draft_commit",
                "arguments": {"repo": "o/r", "commit_message": "add x"},
                "call_id": "call-1",
                "summary": "Approve the commit message",
            },
            messages=(Message.user("push it"),),
        ),
        _services(provider, registry),
    )

    assert registry.invoked == ["github_draft_commit", "github_push"]
    assert provider.tool_choices[0] == "required"
