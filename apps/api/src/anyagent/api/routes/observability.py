"""Observability endpoints: metrics, agents, logs, analytics, health, activity.

Every figure here is read from a table. Nothing is estimated, and anything the
architecture cannot honestly produce is absent rather than filled with a
plausible number — a dashboard whose third value is invented is worse than one
with three fewer tiles.

Two exclusions are deliberate and worth stating: there is no per-agent memory or
CPU, because agents are function calls rather than processes; the worker process
figures are reported instead, labelled as such.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Annotated, Any

from fastapi import APIRouter, Query
from sqlalchemy import text

from anyagent.agents.task_agent import BY_KEY, build_graph
from anyagent.api.auth import SessionDep
from anyagent.api.dependencies import ContainerDep

router = APIRouter(tags=["observability"])

#: A worker silent for longer than this is treated as gone. Three missed
#: 10-second heartbeats — tolerant of one slow write, not of a dead process.
WORKER_STALE_SECONDS = 35


@router.get("/api/metrics", summary="System overview")
async def metrics(container: ContainerDep, _: SessionDep) -> dict[str, Any]:
    """Live counters for the dashboard header."""
    async with container.session_factory() as session:
        runs = (
            (
                await session.execute(
                    text("""
                        SELECT
                          count(*) FILTER (
                            WHERE status IN ('pending','running','retrying')
                          ) AS active,
                          count(*) FILTER (WHERE status = 'waiting')   AS waiting,
                          count(*) FILTER (WHERE status = 'succeeded') AS succeeded,
                          count(*) FILTER (WHERE status = 'failed')    AS failed,
                          count(*) FILTER (WHERE status = 'cancelled') AS cancelled,
                          count(*) AS total,
                          COALESCE(sum(total_tokens), 0)   AS tokens,
                          COALESCE(sum(total_cost_usd), 0) AS cost
                        FROM runs
                    """)
                )
            )
            .mappings()
            .one()
        )
        queue = (
            (
                await session.execute(
                    text("""
                        SELECT
                          count(*) FILTER (WHERE status = 'ready')  AS ready,
                          count(*) FILTER (WHERE status = 'leased') AS leased,
                          count(*) FILTER (WHERE status = 'dead')   AS dead
                        FROM work_items
                    """)
                )
            )
            .mappings()
            .one()
        )
        latency = (
            (
                await session.execute(
                    text("""
                        SELECT
                          COALESCE(avg(latency_ms), 0) AS mean_ms,
                          count(*) AS calls
                        FROM llm_calls
                        WHERE created_at > now() - interval '1 hour' AND error IS NULL
                    """)
                )
            )
            .mappings()
            .one()
        )
        workers = (
            (
                await session.execute(
                    text("""
                        SELECT count(*) AS total,
                               count(*) FILTER (
                                 WHERE last_heartbeat > now() - make_interval(secs => :stale)
                               ) AS alive
                        FROM workers
                    """),
                    {"stale": WORKER_STALE_SECONDS},
                )
            )
            .mappings()
            .one()
        )

    finished = runs["succeeded"] + runs["failed"] + runs["cancelled"]
    return {
        "runs": {
            "active": runs["active"],
            "waiting": runs["waiting"],
            "succeeded": runs["succeeded"],
            "failed": runs["failed"],
            "cancelled": runs["cancelled"],
            "total": runs["total"],
            # Undefined rather than 100% when nothing has finished: a fresh
            # install claiming a perfect success rate is a lie.
            "success_rate": round(runs["succeeded"] / finished, 4) if finished else None,
        },
        "queue": dict(queue),
        "tokens": int(runs["tokens"]),
        "cost_usd": str(runs["cost"]),
        "latency": {
            "mean_ms": round(float(latency["mean_ms"]), 1),
            "calls_last_hour": latency["calls"],
        },
        "workers": dict(workers),
        "agents": {"registered": len(BY_KEY)},
        "connectors": container.settings.connectors.enabled,
        "provider": container.settings.providers.resolve().name,
        "model": container.settings.providers.resolve().model,
    }


@router.get("/api/agents", summary="Agent roster with live status")
async def agents(container: ContainerDep, _: SessionDep) -> list[dict[str, Any]]:
    """Every agent, its remit, and how it has actually been performing.

    Static identity comes from the registry; every number comes from
    ``agent_executions``. An agent that has never run reports zeroes rather than
    being hidden — "never used" is itself a useful signal.
    """
    async with container.session_factory() as session:
        stats = (
            (
                await session.execute(
                    text("""
                        SELECT agent_key,
                               count(*)                                   AS executions,
                               count(*) FILTER (WHERE status='succeeded') AS succeeded,
                               count(*) FILTER (WHERE status='failed')    AS failed,
                               count(*) FILTER (WHERE status='running')   AS running,
                               COALESCE(avg(duration_ms), 0)              AS mean_ms,
                               COALESCE(sum(input_tokens), 0)             AS input_tokens,
                               COALESCE(sum(output_tokens), 0)            AS output_tokens,
                               COALESCE(sum(cost_usd), 0)                 AS cost,
                               COALESCE(sum(tool_calls), 0)               AS tool_calls,
                               max(started_at)                            AS last_run,
                               max(finished_at) FILTER (WHERE status='succeeded') AS last_success,
                               max(finished_at) FILTER (WHERE status='failed')    AS last_failure
                        FROM agent_executions GROUP BY agent_key
                    """)
                )
            )
            .mappings()
            .all()
        )
        live = (
            (
                await session.execute(
                    text("""
                        SELECT e.agent_key, e.run_id, r.task, e.started_at
                        FROM agent_executions e JOIN runs r ON r.id = e.run_id
                        WHERE e.status = 'running'
                    """)
                )
            )
            .mappings()
            .all()
        )

    by_key = {row["agent_key"]: row for row in stats}
    active = {row["agent_key"]: row for row in live}
    graph = {node["id"]: node for node in build_graph().describe()}

    result = []
    for key, spec in BY_KEY.items():
        row = by_key.get(str(key))
        current = active.get(str(key))
        executions = row["executions"] if row else 0
        succeeded = row["succeeded"] if row else 0
        result.append(
            {
                "key": str(key),
                "name": spec.name,
                "role": spec.role,
                "description": spec.description,
                "glyph": spec.glyph,
                "tools": sorted(spec.tools),
                "conditional": graph.get(str(key), {}).get("conditional", False),
                "status": "working" if current else ("idle" if executions else "never_run"),
                "health": _health(executions, row["failed"] if row else 0),
                "current_run_id": str(current["run_id"]) if current else None,
                "current_task": current["task"] if current else None,
                "executions": executions,
                "succeeded": succeeded,
                "failed": row["failed"] if row else 0,
                "success_rate": round(succeeded / executions, 4) if executions else None,
                "mean_duration_ms": round(float(row["mean_ms"]), 1) if row else 0.0,
                "input_tokens": int(row["input_tokens"]) if row else 0,
                "output_tokens": int(row["output_tokens"]) if row else 0,
                "cost_usd": str(row["cost"]) if row else "0",
                "tool_calls": int(row["tool_calls"]) if row else 0,
                "last_run": row["last_run"] if row else None,
                "last_success": row["last_success"] if row else None,
                "last_failure": row["last_failure"] if row else None,
            }
        )
    return result


def _health(executions: int, failed: int) -> str:
    """Health from observed outcomes rather than a liveness ping.

    An agent is a function, so there is nothing to ping. What can be said
    honestly is how often it has failed recently.
    """
    if executions == 0:
        return "unknown"
    ratio = failed / executions
    if ratio == 0:
        return "healthy"
    return "degraded" if ratio < 0.25 else "unhealthy"


@router.get("/api/agents/{agent_key}/executions", summary="Inspector: recent executions")
async def agent_executions(
    agent_key: str,
    container: ContainerDep,
    _: SessionDep,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
) -> list[dict[str, Any]]:
    async with container.session_factory() as session:
        rows = (
            (
                await session.execute(
                    text("""
                        SELECT e.id, e.run_id, r.task, e.status, e.attempt, e.started_at,
                               e.finished_at, e.duration_ms, e.input_tokens, e.output_tokens,
                               e.cost_usd, e.llm_calls, e.tool_calls, e.tools_used,
                               e.output, e.error
                        FROM agent_executions e JOIN runs r ON r.id = e.run_id
                        WHERE e.agent_key = :key
                        ORDER BY e.started_at DESC LIMIT :limit
                    """),
                    {"key": agent_key, "limit": limit},
                )
            )
            .mappings()
            .all()
        )
    return [dict(row) for row in rows]


@router.get("/api/logs", summary="Filtered log stream")
async def logs(
    container: ContainerDep,
    _: SessionDep,
    severity: Annotated[str | None, Query()] = None,
    run_id: Annotated[str | None, Query()] = None,
    agent: Annotated[str | None, Query()] = None,
    search: Annotated[str | None, Query(max_length=200)] = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> list[dict[str, Any]]:
    """Logs, filterable the way an operator actually looks for them.

    Every filter is a bound parameter — a log viewer that interpolated a search
    term into SQL would be an injection hole reachable from a text box.
    """
    clauses = ["1=1"]
    params: dict[str, Any] = {"limit": limit}
    if severity:
        clauses.append("severity = :severity")
        params["severity"] = severity
    if run_id:
        clauses.append("run_id = CAST(:run_id AS uuid)")
        params["run_id"] = run_id
    if agent:
        clauses.append("agent_key = :agent")
        params["agent"] = agent
    if search:
        clauses.append("message ILIKE :search")
        params["search"] = f"%{search}%"

    async with container.session_factory() as session:
        rows = (
            (
                await session.execute(
                    text(f"""
                        SELECT id, occurred_at, severity, source, message, run_id,
                               agent_key, correlation_id, duration_ms, detail
                        FROM logs WHERE {" AND ".join(clauses)}
                        ORDER BY occurred_at DESC LIMIT :limit
                    """),  # noqa: S608 — clauses are literals; every value is bound
                    params,
                )
            )
            .mappings()
            .all()
        )
    return [dict(row) for row in rows]


@router.get("/api/analytics/tokens", summary="Token and cost analytics")
async def token_analytics(
    container: ContainerDep,
    _: SessionDep,
    days: Annotated[int, Query(ge=1, le=90)] = 7,
) -> dict[str, Any]:
    since = datetime.now(UTC) - timedelta(days=days)
    async with container.session_factory() as session:
        daily = (
            (
                await session.execute(
                    text("""
                        SELECT date_trunc('day', created_at) AS day,
                               COALESCE(sum(input_tokens), 0)  AS input_tokens,
                               COALESCE(sum(output_tokens), 0) AS output_tokens,
                               COALESCE(sum(cost_usd), 0)      AS cost,
                               count(*)                        AS calls
                        FROM llm_calls WHERE created_at >= :since
                        GROUP BY 1 ORDER BY 1
                    """),
                    {"since": since},
                )
            )
            .mappings()
            .all()
        )
        by_agent = (
            (
                await session.execute(
                    text("""
                        SELECT COALESCE(agent_key, 'unattributed') AS agent,
                               COALESCE(sum(input_tokens), 0)  AS input_tokens,
                               COALESCE(sum(output_tokens), 0) AS output_tokens,
                               COALESCE(sum(cost_usd), 0)      AS cost,
                               count(*)                        AS calls
                        FROM llm_calls WHERE created_at >= :since
                        GROUP BY 1 ORDER BY 4 DESC
                    """),
                    {"since": since},
                )
            )
            .mappings()
            .all()
        )
        by_provider = (
            (
                await session.execute(
                    text("""
                        SELECT provider, model,
                               COALESCE(sum(input_tokens + output_tokens), 0) AS tokens,
                               COALESCE(sum(cost_usd), 0) AS cost,
                               count(*) AS calls,
                               COALESCE(avg(latency_ms), 0) AS mean_ms
                        FROM llm_calls WHERE created_at >= :since
                        GROUP BY 1, 2 ORDER BY 3 DESC
                    """),
                    {"since": since},
                )
            )
            .mappings()
            .all()
        )

    return {
        "window_days": days,
        "daily": [dict(r) for r in daily],
        "by_agent": [dict(r) for r in by_agent],
        "by_provider": [dict(r) for r in by_provider],
    }


@router.get("/api/activity", summary="Recent activity across all runs")
async def activity(
    container: ContainerDep,
    _: SessionDep,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> list[dict[str, Any]]:
    async with container.session_factory() as session:
        rows = (
            (
                await session.execute(
                    text("""
                        SELECT e.type, e.node_id, e.occurred_at, e.payload,
                               e.run_id, r.task, r.status AS run_status
                        FROM run_events e JOIN runs r ON r.id = e.run_id
                        ORDER BY e.occurred_at DESC LIMIT :limit
                    """),
                    {"limit": limit},
                )
            )
            .mappings()
            .all()
        )
    return [dict(row) for row in rows]


@router.get("/api/health/detailed", summary="Per-component health")
async def detailed_health(container: ContainerDep, _: SessionDep) -> dict[str, Any]:
    """Health per component.

    Components that genuinely cannot be checked report ``unknown`` rather than
    ``healthy``. Reporting an unverified component as green is how a dashboard
    talks somebody out of investigating a real outage.
    """
    components: dict[str, dict[str, Any]] = {}
    workers: list[Any] = []
    depth: dict[str, Any] = {"ready": 0, "dead": 0}

    try:
        async with container.session_factory() as session:
            await session.execute(text("SELECT 1"))
            worker_rows = (
                (
                    await session.execute(
                        text("""
                            SELECT id, hostname, pid, last_heartbeat, rss_mb, cpu_percent,
                                   last_heartbeat > now() - make_interval(secs => :stale) AS alive
                            FROM workers ORDER BY last_heartbeat DESC
                        """),
                        {"stale": WORKER_STALE_SECONDS},
                    )
                )
                .mappings()
                .all()
            )
            workers = [dict(w) for w in worker_rows]
            depth_row = (
                (
                    await session.execute(
                        text("""
                            SELECT count(*) FILTER (WHERE status='ready') AS ready,
                                   count(*) FILTER (WHERE status='dead')  AS dead
                            FROM work_items
                        """)
                    )
                )
                .mappings()
                .one()
            )
            depth = dict(depth_row)
        components["database"] = {"status": "healthy", "detail": "postgres reachable"}
    except Exception as exc:  # noqa: BLE001 — a health check must never raise
        components["database"] = {"status": "error", "detail": type(exc).__name__}
        workers = []
        depth = {"ready": 0, "dead": 0}

    alive = [w for w in workers if w["alive"]]
    components["workers"] = {
        "status": "healthy" if alive else ("error" if workers else "unknown"),
        "detail": f"{len(alive)} of {len(workers)} alive",
        "instances": [
            {
                "id": w["id"],
                "hostname": w["hostname"],
                "pid": w["pid"],
                "alive": w["alive"],
                "last_heartbeat": w["last_heartbeat"],
                "rss_mb": w["rss_mb"],
                "cpu_percent": w["cpu_percent"],
            }
            for w in workers
        ],
    }
    components["queue"] = {
        "status": "warning" if depth["dead"] else "healthy",
        "detail": f"{depth['ready']} ready, {depth['dead']} dead-lettered",
    }

    enabled = container.settings.connectors.enabled
    for name in ("gmail", "github", "slack"):
        # Deliberately NOT "healthy". Holding a token is not proof it works — a
        # revoked Slack token looks identical here to a valid one. Claiming
        # health we have not verified is how a dashboard talks somebody out of
        # investigating a real outage. `python -m anyagent.tools.doctor` probes
        # for real; this reports configuration only, and says so.
        components[name] = {
            "status": "configured" if name in enabled else "offline",
            "detail": "token present, not verified" if name in enabled else "no credentials",
        }

    resolved = container.settings.providers.resolve()
    components["llm_provider"] = {
        "status": "healthy" if resolved.usable else "offline",
        "detail": f"{resolved.name} · {resolved.model}",
    }
    components["websocket"] = {
        "status": "healthy",
        "detail": f"{container.broadcaster_subscribers} subscriber(s)",
    }

    worst = "healthy"
    for component in components.values():
        if component["status"] == "error":
            worst = "error"
            break
        if component["status"] in ("warning", "unknown") and worst == "healthy":
            worst = "warning"
    # "configured" is neither healthy nor broken, so it never drags the overall
    # verdict down — but it never props it up either.

    return {"overall": worst, "components": components}
