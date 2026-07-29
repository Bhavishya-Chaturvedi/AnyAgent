"""Domain invariants: state machines, run state, accounting, graph and config.

Each rule here exists because violating it corrupts something expensive to detect
later — a resurrected terminal run, a graph that can never finish, or a cost
report that quietly drifts.
"""

from __future__ import annotations

import secrets
from decimal import Decimal

import pytest
from pydantic import ValidationError

from anyagent.core.config import OrchestratorSettings, SecuritySettings, Settings
from anyagent.core.enums import (
    NodeStatus,
    RunStatus,
    can_transition_node,
    can_transition_run,
)
from anyagent.core.errors import (
    BudgetExceededError,
    ProviderRateLimitedError,
)
from anyagent.core.errors import (
    ValidationError as DomainValidationError,
)
from anyagent.core.ids import NodeId, new_run_id
from anyagent.core.models.common import CostBreakdown, TokenUsage
from anyagent.core.models.event import EventType, RunEvent
from anyagent.core.models.llm import LLMRequest, Message, ModelSpec, Role
from anyagent.core.models.run import NodeExecution, RunState
from anyagent.orchestrator.graph import Graph, Node

pytestmark = pytest.mark.unit


# --------------------------------------------------------------------------- #
# State machines
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("terminal", [RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED])
def test_terminal_runs_cannot_be_resurrected(terminal: RunStatus) -> None:
    """A worker waking with stale state must not restart a finished run."""
    assert terminal.is_terminal
    for target in RunStatus:
        assert not can_transition_run(terminal, target)


def test_running_can_reach_every_outcome() -> None:
    for target in (RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED):
        assert can_transition_run(RunStatus.RUNNING, target)


def test_failed_node_can_be_rearmed_for_retry() -> None:
    assert can_transition_node(NodeStatus.FAILED, NodeStatus.PENDING)
    assert not can_transition_node(NodeStatus.SUCCEEDED, NodeStatus.PENDING)


# --------------------------------------------------------------------------- #
# Run state
# --------------------------------------------------------------------------- #


def test_transitions_do_not_mutate_the_original(run_state: RunState) -> None:
    """Checkpoints snapshot a value; one that mutates underneath is a divergence bug."""
    advanced = run_state.enter_node(NodeId("plan"))
    assert run_state.current_node is None
    assert advanced.current_node == NodeId("plan")


def test_visit_counts_accumulate_for_the_loop_guard(run_state: RunState) -> None:
    state = run_state
    for _ in range(3):
        state = state.enter_node(NodeId("plan"))
    assert state.visits(NodeId("plan")) == 3
    assert state.visits(NodeId("never_run")) == 0


def test_recording_an_execution_rolls_up_usage_and_cost(run_state: RunState) -> None:
    cost = CostBreakdown(
        input_cost=Decimal("0.001"), output_cost=Decimal("0.002"), total_cost=Decimal("0.003")
    )
    execution = NodeExecution(
        node_id=NodeId("plan"),
        usage=TokenUsage(input_tokens=100, output_tokens=50),
        cost=cost,
    ).complete(NodeStatus.SUCCEEDED)

    state = run_state.record(execution).record(execution)
    assert state.usage.total_tokens == 300
    assert state.cost.total_cost == Decimal("0.006")
    assert len(state.history) == 2


def test_scratch_carries_values_between_nodes(run_state: RunState) -> None:
    state = run_state.put("plan", "1. do the thing").put("execute", "done")
    assert state.scratch["plan"] == "1. do the thing"
    assert state.scratch["execute"] == "done"


def test_last_error_finds_the_most_recent_failure(run_state: RunState) -> None:
    ok = NodeExecution(node_id=NodeId("plan")).complete(NodeStatus.SUCCEEDED)
    bad = NodeExecution(node_id=NodeId("execute")).complete(
        NodeStatus.FAILED, error="ProviderUnavailable"
    )
    assert run_state.record(ok).record(bad).last_error == "ProviderUnavailable"
    assert run_state.record(ok).last_error is None


def test_state_survives_a_json_round_trip(run_state: RunState) -> None:
    """Checkpoints are stored as JSONB, so this is the actual persistence path."""
    state = (
        run_state.enter_node(NodeId("plan"))
        .put("plan", "steps")
        .record(NodeExecution(node_id=NodeId("plan")).complete(NodeStatus.SUCCEEDED))
    )
    restored = RunState.model_validate_json(state.model_dump_json())
    assert restored == state


# --------------------------------------------------------------------------- #
# Graph
# --------------------------------------------------------------------------- #


async def _noop(state: RunState, _services: object) -> RunState:
    return state


def _node(node_id: str, next_id: str | None) -> Node:
    return Node(
        id=NodeId(node_id),
        label=node_id.title(),
        handler=_noop,
        next_id=NodeId(next_id) if next_id else None,
    )


def test_valid_graph_is_accepted() -> None:
    graph = Graph(entrypoint=NodeId("a"), nodes=(_node("a", "b"), _node("b", None)))
    assert graph.node_ids == (NodeId("a"), NodeId("b"))
    assert graph.get(NodeId("a")).next_id == NodeId("b")


def test_graph_without_a_terminal_node_is_rejected() -> None:
    """A graph with no exit can only ever end by failing."""
    with pytest.raises(DomainValidationError, match="no terminal node"):
        Graph(entrypoint=NodeId("a"), nodes=(_node("a", "b"), _node("b", "a")))


def test_dangling_edge_is_rejected() -> None:
    with pytest.raises(DomainValidationError, match="unknown node"):
        Graph(entrypoint=NodeId("a"), nodes=(_node("a", "nowhere"),))


def test_unknown_entrypoint_is_rejected() -> None:
    with pytest.raises(DomainValidationError, match="entrypoint"):
        Graph(entrypoint=NodeId("zzz"), nodes=(_node("a", None),))


def test_unreachable_node_is_rejected() -> None:
    """An orphan can never execute, which usually means an edge points elsewhere."""
    with pytest.raises(DomainValidationError, match="unreachable"):
        Graph(
            entrypoint=NodeId("a"),
            nodes=(_node("a", None), _node("orphan", None)),
        )


def test_duplicate_node_ids_are_rejected() -> None:
    with pytest.raises(DomainValidationError, match="duplicate"):
        Graph(entrypoint=NodeId("a"), nodes=(_node("a", None), _node("a", None)))


def test_describe_gives_the_dashboard_the_whole_shape() -> None:
    graph = Graph(entrypoint=NodeId("a"), nodes=(_node("a", "b"), _node("b", None)))
    described = graph.describe()
    assert described[0]["id"] == "a"
    assert described[0]["next"] == "b"
    assert described[1]["next"] is None
    assert described[0]["conditional"] is False


# --------------------------------------------------------------------------- #
# Accounting
# --------------------------------------------------------------------------- #


def test_cost_uses_exact_decimal_arithmetic() -> None:
    """Ten cents summed as floats is not ten cents; as Decimal it is."""
    penny = CostBreakdown(
        input_cost=Decimal("0.01"), output_cost=Decimal("0"), total_cost=Decimal("0.01")
    )
    total = CostBreakdown.zero()
    for _ in range(10):
        total = total + penny
    assert total.total_cost == Decimal("0.10")


def test_cost_that_does_not_reconcile_is_rejected() -> None:
    with pytest.raises(ValidationError, match="does not reconcile"):
        CostBreakdown(input_cost=Decimal("1"), output_cost=Decimal("1"), total_cost=Decimal("5"))


def test_model_spec_prices_input_and_output_separately() -> None:
    spec = ModelSpec(
        provider="nvidia",
        model="test",
        context_window=128_000,
        max_output_tokens=4096,
        input_price_per_mtok=Decimal("10"),
        output_price_per_mtok=Decimal("30"),
    )
    cost = spec.estimate_cost(TokenUsage(input_tokens=1_000_000, output_tokens=1_000_000))
    assert cost.input_cost == Decimal("10")
    assert cost.output_cost == Decimal("30")
    assert cost.total_cost == Decimal("40")


def test_token_usage_adds() -> None:
    total = TokenUsage(input_tokens=10, output_tokens=5) + TokenUsage(
        input_tokens=1, output_tokens=2
    )
    assert total.total_tokens == 18


# --------------------------------------------------------------------------- #
# Errors
# --------------------------------------------------------------------------- #


def test_error_signature_is_low_cardinality() -> None:
    assert ProviderRateLimitedError("slow", subject="nvidia").signature == (
        "ProviderRateLimited:nvidia"
    )


def test_policy_errors_are_never_retryable() -> None:
    """Retrying a budget breach spends the budget it is protecting."""
    assert not BudgetExceededError.retryable
    assert ProviderRateLimitedError.retryable


# --------------------------------------------------------------------------- #
# Events and messages
# --------------------------------------------------------------------------- #


def test_event_payload_rejects_secrets() -> None:
    """Payloads reach browsers over WebSocket and persist in the timeline."""
    with pytest.raises(ValidationError, match="must not contain secrets"):
        RunEvent(
            run_id=new_run_id(),
            type=EventType.RUN_STARTED,
            payload={"api_key": "sk-live-123"},
        )


def test_tool_message_must_reference_its_call() -> None:
    with pytest.raises(ValidationError, match="tool_call_id"):
        Message(role=Role.TOOL, content="result")


def test_system_message_must_lead_the_conversation() -> None:
    """A system message after untrusted content is either a bug or an attempt to
    smuggle instructions past the fence."""
    with pytest.raises(ValidationError, match="must lead"):
        LLMRequest(
            model="m",
            messages=(Message.user("hello"), Message.system("you are helpful")),
        )


# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #


def test_weak_secrets_are_rejected_at_startup() -> None:
    with pytest.raises(ValidationError, match="at least 32 characters"):
        SecuritySettings(jwt_secret="short", credential_encryption_key="x" * 40)


def test_heartbeat_must_be_well_inside_the_lease_ttl() -> None:
    """Three beats per TTL: two may be lost to a pause and the lease still holds."""
    with pytest.raises(ValidationError, match="at most a third"):
        OrchestratorSettings(lease_ttl_seconds=30.0, heartbeat_interval_seconds=20.0)


def test_default_durability_settings_are_self_consistent() -> None:
    settings = OrchestratorSettings()
    assert settings.heartbeat_interval_seconds * 3 <= settings.lease_ttl_seconds


def test_production_rejects_plaintext_public_url() -> None:
    with pytest.raises(ValidationError, match="must be https"):
        Settings(
            environment="production",
            security={
                "access_password": secrets.token_urlsafe(24),
                "jwt_secret": secrets.token_urlsafe(48),
                "credential_encryption_key": secrets.token_urlsafe(48),
                "public_base_url": "http://x.example",
            },
        )


def test_local_environment_derives_a_sync_dsn(settings: Settings) -> None:
    """Alembic needs psycopg; the app uses asyncpg. Both come from one setting so
    they cannot drift."""
    assert settings.is_local
    assert settings.database.sync_dsn.startswith("postgresql+psycopg://")


# --------------------------------------------------------------------------- #
# Multi-agent graph
#
# The per-agent tool allowlists are a containment boundary, not organisation:
# an agent with no write tools cannot be talked into writing, however persuasive
# the content it reads.
# --------------------------------------------------------------------------- #


def test_agent_graph_has_four_specialised_agents() -> None:
    from anyagent.agents.task_agent import build_graph

    assert build_graph().node_ids == ("planner", "researcher", "operator", "validator")


def test_researcher_holds_no_write_tools() -> None:
    """The agent that reads attacker-controlled content cannot send anything."""
    from anyagent.agents.registry import RESEARCHER_SPEC, WRITE_TOOLS

    assert not (RESEARCHER_SPEC.tools & WRITE_TOOLS)
    assert RESEARCHER_SPEC.tools, "the researcher still needs read tools"


def test_only_the_operator_holds_write_tools() -> None:
    from anyagent.agents.registry import ALL_AGENTS, OPERATOR, WRITE_TOOLS

    writers = {spec.key for spec in ALL_AGENTS if spec.tools & WRITE_TOOLS}
    assert writers == {OPERATOR}


def test_planner_and_validator_hold_no_tools_at_all() -> None:
    """They reason over text produced by others; giving them reach adds risk
    without adding capability."""
    from anyagent.agents.registry import PLANNER_SPEC, VALIDATOR_SPEC

    assert PLANNER_SPEC.tools == frozenset()
    assert VALIDATOR_SPEC.tools == frozenset()


def test_read_only_tasks_skip_the_operator() -> None:
    """A task that only reads never enters the agent holding the write tools."""
    from anyagent.agents.task_agent import _after_researcher

    reading = RunState(
        run_id=new_run_id(),
        correlation_id="c",
        task="summarise my email",
        scratch={"needs_action": "no"},
    )
    assert _after_researcher(reading) == "validator"


def test_action_tasks_route_through_the_operator() -> None:
    from anyagent.agents.task_agent import _after_researcher

    acting = RunState(
        run_id=new_run_id(),
        correlation_id="c",
        task="email dana",
        scratch={"needs_action": "yes"},
    )
    assert _after_researcher(acting) == "operator"


def test_unparseable_plan_defaults_to_no_action() -> None:
    """A model that ignores the output format must not silently unlock the
    write agent — anything unparseable means no."""
    from anyagent.agents.task_agent import _after_researcher

    garbled = RunState(
        run_id=new_run_id(), correlation_id="c", task="x", scratch={"needs_action": "maybe"}
    )
    assert _after_researcher(garbled) == "validator"
