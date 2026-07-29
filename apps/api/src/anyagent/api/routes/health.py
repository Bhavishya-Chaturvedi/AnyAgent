"""Health endpoints.

Liveness and readiness are separate, and the distinction is operational. `/health`
answers "is this process alive" and touches nothing external — if it checked the
database, a brief Postgres blip would fail every container's liveness probe and
turn a ten-second glitch into a restart storm. `/health/ready` answers "can this
process serve traffic" and does check dependencies.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Response, status

from anyagent.api.dependencies import ContainerDep
from anyagent.observability import get_logger
from anyagent.persistence import check_health

router = APIRouter(tags=["health"])
log = get_logger("anyagent.api.health")


@router.get("/health", summary="Liveness probe")
async def health(container: ContainerDep) -> dict[str, Any]:
    """Process liveness. Checks nothing external, by design."""
    return {"status": "ok", "environment": container.settings.environment}


@router.get("/health/ready", summary="Readiness probe")
async def readiness(container: ContainerDep, response: Response) -> dict[str, Any]:
    """Dependency readiness.

    Returns 503 with per-check detail rather than raising, so a probe and a human
    both learn *which* dependency is unhealthy from the same response.
    """
    checks: dict[str, Any] = {}
    ready = True
    try:
        checks["database"] = await check_health(container.engine)
    except Exception as exc:
        ready = False
        checks["database"] = {"ok": False, "error": type(exc).__name__}
        log.warning("readiness_check_failed", component="database", exc_info=exc)

    if not ready:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    return {"ready": ready, "checks": checks}
