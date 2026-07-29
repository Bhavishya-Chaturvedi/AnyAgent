"""Run endpoints, approval endpoints and the live event stream."""

from __future__ import annotations

import asyncio
import contextlib
import json
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any
from uuid import UUID

from fastapi import (
    APIRouter,
    HTTPException,
    Query,
    Request,
    WebSocket,
    WebSocketDisconnect,
    status,
)
from pydantic import BaseModel, Field
from sqlalchemy import text

from anyagent.agents.task_agent import build_graph
from anyagent.api.auth import SessionDep, get_gate
from anyagent.api.dependencies import ContainerDep
from anyagent.core.ids import RunId, new_correlation_id, uuid7
from anyagent.observability import get_logger

router = APIRouter(tags=["runs"])
log = get_logger("anyagent.api.runs")


class CreateRun(BaseModel):
    task: str = Field(min_length=1, max_length=2000)


class RunSummary(BaseModel):
    id: UUID
    task: str
    status: str
    current_node: str | None
    created_at: datetime
    finished_at: datetime | None
    total_tokens: int
    total_cost_usd: Decimal


class RunDetail(RunSummary):
    result: str | None
    error: str | None
    events: list[dict[str, Any]]
    #: The open approval, when the run is parked on one.
    approval: dict[str, Any] | None = None


class ApprovalDecision(BaseModel):
    """A human decision. Supplying ``arguments`` means approve-with-edit."""

    approve: bool
    arguments: dict[str, Any] | None = None
    reason: str = ""


# --------------------------------------------------------------------------- #
# Runs
# --------------------------------------------------------------------------- #


@router.post("/api/runs", status_code=status.HTTP_201_CREATED, summary="Submit a task")
async def create_run(
    body: CreateRun, request: Request, container: ContainerDep, _: SessionDep
) -> RunSummary:
    """Create a run and enqueue its first step.

    The run row and its work item commit together. A run without an item would
    never be picked up; an item without a run would have a worker claiming work
    for something that does not exist.
    """
    caller = request.client.host if request.client else "unknown"
    allowed, retry_after = request.app.state.limiter.check(caller)
    if not allowed:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            f"rate limit reached; retry in {int(retry_after)}s",
            headers={"Retry-After": str(int(retry_after) + 1)},
        )
    request.app.state.limiter.prune()

    run_id = uuid7()
    correlation_id = new_correlation_id()

    async with container.session_factory() as session, session.begin():
        await session.execute(
            text("""
                INSERT INTO runs (id, org_id, correlation_id, task, status,
                                  current_node, started_at, created_at, updated_at)
                VALUES (:id, :org_id, :correlation_id, :task, 'pending',
                        NULL, now(), now(), now())
            """),
            {
                "id": run_id,
                "org_id": container.org_id,
                "correlation_id": correlation_id,
                "task": body.task,
            },
        )
        await container.queue.enqueue(run_id=RunId(run_id), transaction=session)

    log.info("run_created", run_id=str(run_id), correlation_id=correlation_id)
    return await _load_summary(container, run_id)


@router.get("/api/runs", summary="List runs, newest first")
async def list_runs(
    container: ContainerDep,
    _: SessionDep,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> list[RunSummary]:
    async with container.session_factory() as session:
        rows = (
            (
                await session.execute(
                    text("""
                        SELECT id, task, status, current_node, created_at, finished_at,
                               total_tokens, total_cost_usd
                        FROM runs ORDER BY created_at DESC LIMIT :limit
                    """),
                    {"limit": limit},
                )
            )
            .mappings()
            .all()
        )
    return [RunSummary.model_validate(dict(row)) for row in rows]


@router.get("/api/runs/{run_id}", summary="One run, with its timeline")
async def get_run(run_id: UUID, container: ContainerDep, _: SessionDep) -> RunDetail:
    async with container.session_factory() as session:
        row = (
            (
                await session.execute(
                    text("""
                        SELECT id, task, status, current_node, created_at, finished_at,
                               total_tokens, total_cost_usd, result, error
                        FROM runs WHERE id = :run_id
                    """),
                    {"run_id": run_id},
                )
            )
            .mappings()
            .one_or_none()
        )
        if row is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "no such run")

        events = (
            (
                await session.execute(
                    text("""
                        SELECT type, node_id, occurred_at, payload
                        FROM run_events WHERE run_id = :run_id ORDER BY occurred_at
                    """),
                    {"run_id": run_id},
                )
            )
            .mappings()
            .all()
        )

        approval = (
            (
                await session.execute(
                    text("""
                        SELECT id, tool_name, summary, proposed_arguments, injection_score
                        FROM approvals WHERE run_id = :run_id AND status = 'pending'
                        ORDER BY requested_at DESC LIMIT 1
                    """),
                    {"run_id": run_id},
                )
            )
            .mappings()
            .one_or_none()
        )

    return RunDetail.model_validate(
        dict(row)
        | {
            "events": [dict(event) for event in events],
            "approval": dict(approval) if approval else None,
        }
    )


@router.post("/api/runs/{run_id}/cancel", summary="Request cancellation")
async def cancel_run(run_id: UUID, container: ContainerDep, _: SessionDep) -> dict[str, str]:
    """Request cooperative cancellation.

    Sets a flag rather than killing anything. The engine observes it at the next
    node boundary, where state is consistent and abandoning work is safe.
    """
    async with container.session_factory() as session, session.begin():
        # RETURNING rather than rowcount: the guard lives in the WHERE clause, so
        # a run that already finished matches nothing and two concurrent cancels
        # cannot disagree about what happened.
        cancelled = (
            await session.execute(
                text("""
                    UPDATE runs SET status = 'cancelled', finished_at = now(),
                                    updated_at = now()
                    WHERE id = :run_id
                      AND status IN ('pending', 'running', 'retrying', 'waiting')
                    RETURNING id
                """),
                {"run_id": run_id},
            )
        ).one_or_none() is not None

        if cancelled:
            await session.execute(
                text("""
                    UPDATE work_items SET status = 'done', updated_at = now()
                    WHERE run_id = :run_id AND status = 'ready'
                """),
                {"run_id": run_id},
            )
            # A cancelled run must not leave an approval card behind for an
            # action that can no longer execute.
            await session.execute(
                text("""
                    UPDATE approvals SET status = 'rejected', decided_at = now(),
                           reason = 'run cancelled', updated_at = now()
                    WHERE run_id = :run_id AND status = 'pending'
                """),
                {"run_id": run_id},
            )

    return {"status": "cancelled" if cancelled else "already-finished"}


# --------------------------------------------------------------------------- #
# Approvals
# --------------------------------------------------------------------------- #


@router.get("/api/approvals", summary="Open approval requests")
async def list_approvals(container: ContainerDep, _: SessionDep) -> list[dict[str, Any]]:
    async with container.session_factory() as session:
        rows = (
            (
                await session.execute(
                    text("""
                        SELECT a.id, a.run_id, a.tool_name, a.summary,
                               a.proposed_arguments, a.injection_score,
                               a.requested_at, r.task
                        FROM approvals a JOIN runs r ON r.id = a.run_id
                        WHERE a.status = 'pending'
                        ORDER BY a.requested_at
                    """)
                )
            )
            .mappings()
            .all()
        )
    return [dict(row) for row in rows]


@router.post("/api/approvals/{approval_id}", summary="Approve, edit or reject")
async def decide_approval(
    approval_id: UUID, body: ApprovalDecision, container: ContainerDep, _: SessionDep
) -> dict[str, str]:
    """Record the decision and, on approval, wake the run.

    Everything commits in one transaction. A decision recorded without the work
    item would strand the run waiting on an approval that has already been given.

    On approval the *approved* arguments — the human's edit, if they made one —
    are written into run state. The agent then executes exactly that payload
    rather than re-asking the model, so what runs is what the human saw.
    """
    async with container.session_factory() as session, session.begin():
        approval = (
            (
                await session.execute(
                    text("""
                        SELECT id, run_id, node_id, tool_name, proposed_arguments
                        FROM approvals WHERE id = :id AND status = 'pending'
                        FOR UPDATE
                    """),
                    {"id": approval_id},
                )
            )
            .mappings()
            .one_or_none()
        )
        if approval is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "no pending approval with that id")

        proposed = approval["proposed_arguments"]
        arguments = body.arguments if body.arguments is not None else proposed
        edited = body.arguments is not None and body.arguments != proposed
        decision = ("modified" if edited else "approved") if body.approve else "rejected"

        await session.execute(
            text("""
                UPDATE approvals SET status = :status, decided_at = now(),
                       modified_arguments = CAST(:modified AS jsonb),
                       reason = :reason, updated_at = now()
                WHERE id = :id
            """),
            {
                "id": approval_id,
                "status": decision,
                "modified": json.dumps(body.arguments) if edited else None,
                "reason": body.reason,
            },
        )

        checkpoint = (
            (
                await session.execute(
                    text("""
                        SELECT seq, state FROM run_checkpoints
                        WHERE run_id = :run_id ORDER BY seq DESC LIMIT 1
                    """),
                    {"run_id": approval["run_id"]},
                )
            )
            .mappings()
            .one()
        )

        state = dict(checkpoint["state"])
        pending = state.get("pending_action") or {}
        state["pending_action"] = None

        if body.approve:
            state["approved_action"] = {
                "tool": approval["tool_name"],
                "arguments": arguments,
                "call_id": pending.get("call_id", ""),
            }
            state["current_node"] = approval["node_id"]
            run_status = "running"
            result = None
        else:
            # A rejection ends the run. Resuming would put the agent straight back
            # into a loop proposing the action it was just told not to take.
            state["approved_action"] = None
            result = f"Rejected: {body.reason or 'no reason given'}"
            state["result"] = result
            run_status = "cancelled"

        await session.execute(
            text("""
                INSERT INTO run_checkpoints (id, run_id, seq, node_id, state,
                                             fencing_token, created_at)
                VALUES (:id, :run_id, :seq, :node_id, CAST(:state AS jsonb), 0, now())
            """),
            {
                "id": uuid7(),
                "run_id": approval["run_id"],
                "seq": checkpoint["seq"] + 1,
                "node_id": approval["node_id"] if body.approve else None,
                "state": json.dumps(state, default=str),
            },
        )
        await session.execute(
            text("""
                UPDATE runs SET status = :status,
                       finished_at = CASE WHEN :terminal THEN now() ELSE finished_at END,
                       result = COALESCE(:result, result), updated_at = now()
                WHERE id = :run_id
            """),
            {
                "run_id": approval["run_id"],
                "status": run_status,
                "terminal": not body.approve,
                "result": result,
            },
        )

        if body.approve:
            await container.queue.enqueue(run_id=RunId(approval["run_id"]), transaction=session)

        await session.execute(
            text("""
                INSERT INTO run_events (id, run_id, node_id, type, occurred_at, payload)
                VALUES (:id, :run_id, :node_id, :type, now(), CAST(:payload AS jsonb))
            """),
            {
                "id": uuid7(),
                "run_id": approval["run_id"],
                "node_id": approval["node_id"],
                "type": "approval.granted" if body.approve else "approval.rejected",
                "payload": json.dumps({"tool": approval["tool_name"], "edited": edited}),
            },
        )
        await session.execute(
            text("SELECT pg_notify('anyagent_events', :payload)"),
            {
                "payload": json.dumps(
                    {"run_id": str(approval["run_id"]), "type": f"approval.{decision}"}
                )
            },
        )

    log.info("approval_decided", approval_id=str(approval_id), decision=decision)
    return {"status": decision}


# --------------------------------------------------------------------------- #
# Graph and live stream
# --------------------------------------------------------------------------- #


@router.get("/api/graph", summary="The workflow shape, for rendering")
async def get_graph(_: SessionDep) -> list[dict[str, object]]:
    return build_graph().describe()


@router.get("/api/connectors", summary="Which integrations are configured")
async def get_connectors(container: ContainerDep, _: SessionDep) -> dict[str, Any]:
    """Report which connectors have credentials.

    Surfaced so "the agent cannot see my email" is one request to diagnose rather
    than a log-reading exercise. Names only — never the tokens.
    """
    return {
        "enabled": container.settings.connectors.enabled,
        "tools": sorted(container.tools.all_names) if container.tools else [],
    }


@router.websocket("/ws")
async def stream(websocket: WebSocket) -> None:
    """Push run events to the dashboard as they commit.

    A keepalive goes out whenever the stream is quiet: idle WebSockets are closed
    by proxies and some browsers, and a dashboard that has stopped receiving
    updates looks exactly like a system with nothing happening.
    """
    # Authenticate BEFORE accepting. Accepting first would stream run data to an
    # anonymous socket for however long it took to notice.
    token = websocket.cookies.get("anyagent_session") or websocket.query_params.get("token")
    try:
        if not token:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "no session")
        get_gate(websocket).read(token)
    except HTTPException:
        await websocket.close(code=4401, reason="authentication required")
        return

    await websocket.accept()
    broadcaster = websocket.app.state.broadcaster

    async with broadcaster.subscribe() as queue:
        try:
            while True:
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=25.0)
                except TimeoutError:
                    await websocket.send_json({"type": "keepalive"})
                    continue
                await websocket.send_json(event)
        except WebSocketDisconnect:
            pass
        except Exception as exc:
            log.warning("stream_closed", exc_info=exc)
            with contextlib.suppress(Exception):
                await websocket.close()


async def _load_summary(container: ContainerDep, run_id: UUID) -> RunSummary:
    async with container.session_factory() as session:
        row = (
            (
                await session.execute(
                    text("""
                        SELECT id, task, status, current_node, created_at, finished_at,
                               total_tokens, total_cost_usd
                        FROM runs WHERE id = :run_id
                    """),
                    {"run_id": run_id},
                )
            )
            .mappings()
            .one()
        )
    return RunSummary.model_validate(dict(row))
