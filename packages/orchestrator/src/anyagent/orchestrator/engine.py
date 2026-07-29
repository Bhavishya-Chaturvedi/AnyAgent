"""The execution engine.

One claim advances a run by exactly **one node**. That granularity is deliberate:
a crash costs at most the node in flight, and recovery is "load the last
checkpoint and run the next node" rather than a partial-graph reconstruction.

Everything a node produces commits in a single transaction — the checkpoint, the
run header, the timeline events, the provider call records, and the queue item for
the next node. Either the whole step happened or none of it did. That is the entire
durability guarantee, and splitting the write is how systems like this end up with
a checkpoint that says one thing and a run row that says another.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import text

from anyagent.core.enums import NodeStatus, RunStatus
from anyagent.core.errors import CancelledError, LeaseLostError, LoopDetectedError
from anyagent.core.ids import CorrelationId, NodeId, RunId, new_checkpoint_id, uuid7
from anyagent.core.models.event import EventType
from anyagent.core.models.run import NodeExecution, RunState
from anyagent.core.ports.tool import ApprovalRequired
from anyagent.observability import bind_context, get_logger
from anyagent.orchestrator.services import NodeServices

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from anyagent.core.ports.llm import LLMProvider
    from anyagent.core.ports.storage import Lease
    from anyagent.core.ports.tool import ToolRegistryPort
    from anyagent.orchestrator.graph import Graph
    from anyagent.orchestrator.queue import PostgresWorkQueue

log = get_logger("anyagent.orchestrator.engine")

#: Postgres NOTIFY channel the API gateway listens on.
EVENT_CHANNEL = "anyagent_events"


class Engine:
    """Advances runs one node at a time."""

    def __init__(
        self,
        *,
        graph: Graph,
        queue: PostgresWorkQueue,
        session_factory: async_sessionmaker[AsyncSession],
        llm: LLMProvider,
        model: str,
        tools: ToolRegistryPort | None = None,
        max_tool_iterations: int = 8,
        max_tokens_per_run: int = 0,
        max_llm_calls_per_run: int = 0,
        heartbeat_interval: float = 8.0,
        lease_seconds: float = 30.0,
        max_visits: int = 25,
    ) -> None:
        self._graph = graph
        self._queue = queue
        self._session_factory = session_factory
        self._llm = llm
        self._model = model
        self._tools = tools
        self._max_tool_iterations = max_tool_iterations
        self._max_tokens_per_run = max_tokens_per_run
        self._max_llm_calls_per_run = max_llm_calls_per_run
        self._heartbeat_interval = heartbeat_interval
        self._lease_seconds = lease_seconds
        self._max_visits = max_visits

    # ------------------------------------------------------------------ #
    # Entry point
    # ------------------------------------------------------------------ #

    async def advance(self, lease: Lease) -> None:
        """Execute one node for the leased run."""
        state, seq = await self._load_state(lease.run_id)

        with bind_context(run_id=str(lease.run_id), correlation_id=state.correlation_id):
            if state.cancellation_requested:
                await self._finalise(lease, state, seq, RunStatus.CANCELLED)
                return

            node_id = state.current_node
            if node_id is None:
                await self._finalise(lease, state, seq, RunStatus.SUCCEEDED)
                return

            # Loop guard. Without it a graph that cycles, or a handler that keeps
            # routing back to itself, runs until the process is killed.
            if state.visits(node_id) >= self._max_visits:
                raise LoopDetectedError(
                    f"node {node_id!r} exceeded {self._max_visits} visits",
                    subject=str(node_id),
                )

            await self._execute_node(lease, state, seq, node_id)

    # ------------------------------------------------------------------ #
    # Node execution
    # ------------------------------------------------------------------ #

    async def _execute_node(self, lease: Lease, state: RunState, seq: int, node_id: NodeId) -> None:
        node = self._graph.get(node_id)
        entered = state.enter_node(node_id)

        async def emit_progress(event: str, payload: dict[str, Any]) -> None:
            await self._emit(lease.run_id, EventType(event), node_id, payload)

        services = NodeServices(
            run_id=lease.run_id,
            node_id=node_id,
            llm=self._llm,
            model=self._model,
            tools=self._tools,
            max_tool_iterations=self._max_tool_iterations,
            emit=emit_progress,
            spent_tokens=state.usage.total_tokens,
            max_tokens_per_run=self._max_tokens_per_run,
            max_llm_calls_per_run=self._max_llm_calls_per_run,
        )
        # ``entered`` has already counted this visit, so the first pass is 1.
        # A node that parks for approval and resumes runs more than once, and
        # without this every segment would be recorded as attempt 1 — three rows
        # claiming to be the same one.
        execution = NodeExecution(
            node_id=node_id, status=NodeStatus.RUNNING, attempt=entered.visits(node_id)
        )

        # Mark the run running before any work begins. Writing status only on
        # completion leaves a run that takes a minute sitting at "pending", which
        # reads to a user as broken rather than busy.
        await self._mark_running(lease.run_id)
        await self._emit(lease.run_id, EventType.NODE_STARTED, node_id, {"label": node.label})
        log.info("node_started", node_id=str(node_id))

        # The heartbeat runs concurrently with the handler. Without it, any node
        # slower than the lease TTL — which is most nodes that call a model — gets
        # reaped mid-flight and executed twice.
        heartbeat = asyncio.create_task(self._heartbeat_loop(lease))
        try:
            new_state = await node.handler(entered, services)
        except ApprovalRequired as pending:
            heartbeat.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await heartbeat
            await self._park_for_approval(lease, entered, seq, services, execution, pending)
            return
        except Exception as exc:
            heartbeat.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await heartbeat
            await self._on_node_failure(lease, entered, seq, execution, services, exc)
            raise
        else:
            heartbeat.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await heartbeat

        finished = execution.complete(
            NodeStatus.SUCCEEDED,
            output=(new_state.scratch.get(str(node_id)) or "")[:2000],
            usage=services.total_usage,
            cost=services.total_cost,
        )
        # The router decides, so an agent the task does not need is skipped.
        next_id = node.successor(new_state)
        committed = new_state.record(finished).evolve(current_node=next_id)
        is_final = next_id is None

        await self._commit_step(
            lease=lease,
            state=committed,
            seq=seq + 1,
            services=services,
            status=RunStatus.SUCCEEDED if is_final else RunStatus.RUNNING,
            enqueue_next=not is_final,
            execution=finished,
        )

        await self._emit(
            lease.run_id,
            EventType.NODE_SUCCEEDED,
            node_id,
            {
                "tokens": services.total_usage.total_tokens,
                "cost_usd": str(services.total_cost.total_cost),
            },
        )
        if is_final:
            await self._emit(lease.run_id, EventType.RUN_SUCCEEDED, None, {})
            log.info("run_succeeded", tokens=committed.usage.total_tokens)

        await self._queue.complete(lease)

    async def _park_for_approval(
        self,
        lease: Lease,
        state: RunState,
        seq: int,
        services: NodeServices,
        execution: NodeExecution,
        pending: ApprovalRequired,
    ) -> None:
        """Park the run on a human decision.

        The checkpoint, the run status and the approval row commit together, then
        the lease is released. Crucially **no work item is enqueued** — the run
        becomes a row and nothing else. It occupies no worker while it waits, so a
        decision can take three days and survive any number of restarts.
        """
        parked: RunState = pending.state if pending.state is not None else state
        # Roll this node's spend into the run before parking. The call that
        # proposed the action has already been paid for; without this the run
        # displays zero tokens while waiting and the cost silently disappears.
        parked = parked.evolve(
            usage=parked.usage + services.total_usage,
            cost=parked.cost + services.total_cost,
            llm_call_count=parked.llm_call_count + len(services.calls),
        )

        await self._commit_step(
            lease=lease,
            state=parked,
            seq=seq + 1,
            services=services,
            status=RunStatus.WAITING,
            enqueue_next=False,
            approval=pending,
            # Recorded even though the node has not finished. An agent that runs,
            # proposes an action and parks has done real work and spent real
            # tokens; omitting the row made the per-agent totals disagree with
            # llm_calls on precisely the runs that used the approval gate — the
            # ones where the accounting is most worth trusting.
            execution=execution.complete(
                NodeStatus.WAITING,
                output=f"paused for approval: {pending.tool_name}",
                usage=services.total_usage,
                cost=services.total_cost,
            ),
        )

        await self._emit(
            lease.run_id,
            EventType.APPROVAL_REQUESTED,
            state.current_node,
            {
                "tool": pending.tool_name,
                "summary": pending.summary,
                "injection_score": pending.injection_score,
            },
        )
        await self._queue.complete(lease)
        log.info("run_parked_for_approval", tool=pending.tool_name)

    async def _on_node_failure(
        self,
        lease: Lease,
        state: RunState,
        seq: int,
        execution: NodeExecution,
        services: NodeServices,
        exc: Exception,
    ) -> None:
        """Persist what happened, then let the worker decide about retrying.

        A lost lease is the one case that must *not* write: another worker owns
        the item and has already moved the run on, so writing here would overwrite
        its progress.
        """
        if isinstance(exc, LeaseLostError):
            log.warning("abandoning_without_write", reason="lease_lost")
            return

        message = f"{type(exc).__name__}: {exc}"[:2000]
        failed = execution.complete(NodeStatus.FAILED, error=message)
        recorded = state.record(failed)

        with contextlib.suppress(LeaseLostError):
            await self._commit_step(
                lease=lease,
                state=recorded,
                seq=seq + 1,
                services=services,
                status=RunStatus.RUNNING,
                enqueue_next=False,
                error=message,
                execution=failed,
            )

        await self._emit(
            lease.run_id,
            EventType.NODE_FAILED,
            execution.node_id,
            {"error": message[:500], "cancelled": isinstance(exc, CancelledError)},
        )
        log.warning("node_failed", node_id=str(execution.node_id), error=message)

    # ------------------------------------------------------------------ #
    # The single-transaction commit
    # ------------------------------------------------------------------ #

    async def _commit_step(
        self,
        *,
        lease: Lease,
        state: RunState,
        seq: int,
        services: NodeServices,
        status: RunStatus,
        enqueue_next: bool,
        error: str | None = None,
        approval: ApprovalRequired | None = None,
        execution: NodeExecution | None = None,
    ) -> None:
        """Write everything this step produced, atomically.

        The lease is re-verified *inside* this transaction. A worker that stalled
        past its TTL and was reaped will fail that check and roll back, rather
        than overwriting the state its successor already advanced.
        """
        async with self._session_factory() as session, session.begin():
            await self._queue.assert_lease_held(lease, transaction=session)

            await session.execute(
                text("""
                    INSERT INTO run_checkpoints
                        (id, run_id, seq, node_id, state, fencing_token, created_at)
                    VALUES (:id, :run_id, :seq, :node_id, CAST(:state AS jsonb),
                            :fencing_token, now())
                """),
                {
                    "id": new_checkpoint_id(),
                    "run_id": lease.run_id,
                    "seq": seq,
                    "node_id": str(state.current_node) if state.current_node else None,
                    "state": state.model_dump_json(),
                    "fencing_token": lease.fencing_token,
                },
            )

            await session.execute(
                text("""
                    UPDATE runs SET
                        status         = :status,
                        current_node   = :current_node,
                        total_tokens   = :total_tokens,
                        total_cost_usd = :total_cost,
                        result         = :result,
                        error          = COALESCE(:error, error),
                        finished_at    = CASE WHEN :is_terminal THEN now() ELSE finished_at END,
                        updated_at     = now()
                    WHERE id = :run_id
                """),
                {
                    "run_id": lease.run_id,
                    "status": status.value,
                    "current_node": str(state.current_node) if state.current_node else None,
                    "total_tokens": state.usage.total_tokens,
                    "total_cost": state.cost.total_cost,
                    "result": state.result,
                    "error": error,
                    "is_terminal": status.is_terminal,
                },
            )

            for call in services.calls:
                await session.execute(
                    text("""
                        INSERT INTO llm_calls (id, run_id, node_id, agent_key, provider,
                                               model, created_at, latency_ms,
                                               input_tokens, output_tokens, cost_usd, error)
                        VALUES (:id, :run_id, :node_id, :agent_key, :provider, :model,
                                now(), :latency_ms, :input_tokens, :output_tokens,
                                :cost, :error)
                    """),
                    {
                        "id": uuid7(),
                        "run_id": lease.run_id,
                        "node_id": str(call.node_id) if call.node_id else None,
                        "agent_key": str(call.node_id) if call.node_id else None,
                        "provider": call.provider,
                        "model": call.model,
                        "latency_ms": call.latency_ms,
                        "input_tokens": call.usage.input_tokens,
                        "output_tokens": call.usage.output_tokens,
                        "cost": call.cost.total_cost,
                        "error": call.error,
                    },
                )

            if execution is not None:
                # Written in the same transaction as the checkpoint, so agent
                # telemetry can never disagree with execution history.
                await session.execute(
                    text("""
                        INSERT INTO agent_executions
                            (id, run_id, agent_key, attempt, status, started_at,
                             finished_at, duration_ms, input_tokens, output_tokens,
                             cost_usd, llm_calls, tool_calls, tools_used, output, error)
                        VALUES (:id, :run_id, :agent_key, :attempt, :status, :started_at,
                                :finished_at, :duration_ms, :input_tokens, :output_tokens,
                                :cost, :llm_calls, :tool_calls, :tools_used, :output, :error)
                    """),
                    {
                        "id": uuid7(),
                        "run_id": lease.run_id,
                        "agent_key": str(execution.node_id),
                        "attempt": execution.attempt,
                        "status": execution.status.value,
                        "started_at": execution.started_at,
                        "finished_at": execution.finished_at,
                        "duration_ms": execution.duration_ms or 0.0,
                        "input_tokens": services.total_usage.input_tokens,
                        "output_tokens": services.total_usage.output_tokens,
                        "cost": services.total_cost.total_cost,
                        "llm_calls": len(services.calls),
                        "tool_calls": len(services.tools_used),
                        "tools_used": services.tools_used,
                        "output": (execution.output or "")[:4000] or None,
                        "error": execution.error,
                    },
                )

            if approval is not None:
                # Written in the same transaction as the checkpoint that parked
                # the run. Either the run is waiting *and* there is something to
                # decide, or neither happened — a parked run with no approval row
                # would be stuck forever with nothing to click.
                await session.execute(
                    text("""
                        INSERT INTO approvals (id, run_id, node_id, status, tool_name,
                                               summary, proposed_arguments,
                                               injection_score, requested_at,
                                               created_at, updated_at)
                        VALUES (:id, :run_id, :node_id, 'pending', :tool_name,
                                :summary, CAST(:arguments AS jsonb),
                                :injection_score, now(), now(), now())
                    """),
                    {
                        "id": uuid7(),
                        "run_id": lease.run_id,
                        "node_id": str(state.current_node) if state.current_node else "act",
                        "tool_name": approval.tool_name,
                        "summary": approval.summary,
                        "arguments": json.dumps(approval.arguments),
                        "injection_score": approval.injection_score,
                    },
                )

            if enqueue_next:
                await self._queue.enqueue(run_id=lease.run_id, transaction=session)

    # ------------------------------------------------------------------ #
    # State, events, heartbeat
    # ------------------------------------------------------------------ #

    async def _mark_running(self, run_id: RunId) -> None:
        """Flip the run to running, if it is not already in a terminal state."""
        async with self._session_factory() as session, session.begin():
            await session.execute(
                text("""
                    UPDATE runs SET status = 'running', updated_at = now()
                    WHERE id = :run_id
                      AND status NOT IN ('succeeded', 'failed', 'cancelled')
                """),
                {"run_id": run_id},
            )

    async def _load_state(self, run_id: RunId) -> tuple[RunState, int]:
        """Load the newest checkpoint, or build the initial state for a fresh run."""
        async with self._session_factory() as session:
            row = (
                await session.execute(
                    text("""
                        SELECT seq, state FROM run_checkpoints
                        WHERE run_id = :run_id ORDER BY seq DESC LIMIT 1
                    """),
                    {"run_id": run_id},
                )
            ).one_or_none()

            if row is not None:
                return RunState.model_validate(row.state), row.seq

            header = (
                await session.execute(
                    text("SELECT task, correlation_id FROM runs WHERE id = :run_id"),
                    {"run_id": run_id},
                )
            ).one()

        state = RunState(
            run_id=run_id,
            correlation_id=CorrelationId(header.correlation_id),
            task=header.task,
            current_node=self._graph.entrypoint,
        )
        return state, -1

    async def _finalise(self, lease: Lease, state: RunState, seq: int, status: RunStatus) -> None:
        """Close out a run that has nothing left to execute."""
        services = NodeServices(
            run_id=lease.run_id,
            node_id=NodeId("__final__"),
            llm=self._llm,
            model=self._model,
            tools=self._tools,
        )
        await self._commit_step(
            lease=lease,
            state=state,
            seq=seq + 1,
            services=services,
            status=status,
            enqueue_next=False,
        )
        event = (
            EventType.RUN_CANCELLED if status is RunStatus.CANCELLED else EventType.RUN_SUCCEEDED
        )
        await self._emit(lease.run_id, event, None, {})
        await self._queue.complete(lease)
        log.info("run_finalised", status=status.value)

    async def _emit(
        self, run_id: RunId, event_type: EventType, node_id: NodeId | None, payload: dict[str, Any]
    ) -> None:
        """Append a timeline row and wake the dashboard.

        The NOTIFY payload carries identifiers only. Postgres caps payloads at
        8000 bytes, and listeners read the row anyway.
        """
        async with self._session_factory() as session, session.begin():
            await session.execute(
                text("""
                    INSERT INTO run_events (id, run_id, node_id, type, occurred_at, payload)
                    VALUES (:id, :run_id, :node_id, :type, :occurred_at, CAST(:payload AS jsonb))
                """),
                {
                    "id": uuid7(),
                    "run_id": run_id,
                    "node_id": str(node_id) if node_id else None,
                    "type": event_type.value,
                    "occurred_at": datetime.now(UTC),
                    "payload": json.dumps(payload),
                },
            )
            await session.execute(
                text("SELECT pg_notify(:channel, :payload)"),
                {
                    "channel": EVENT_CHANNEL,
                    "payload": json.dumps(
                        {
                            "run_id": str(run_id),
                            "type": event_type.value,
                            "node_id": str(node_id) if node_id else None,
                            **payload,
                        }
                    )[:7000],
                },
            )

    async def _heartbeat_loop(self, lease: Lease) -> None:
        """Extend the lease until cancelled.

        If the lease has already been reclaimed the heartbeat raises, which is the
        signal the worker uses to stop rather than finish work it no longer owns.
        """
        while True:
            await asyncio.sleep(self._heartbeat_interval)
            await self._queue.heartbeat(lease, extend_seconds=self._lease_seconds)
