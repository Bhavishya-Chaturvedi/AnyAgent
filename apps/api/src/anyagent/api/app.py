"""FastAPI application factory.

A factory rather than a module-level `app`, so tests can build an isolated
instance with its own settings and container.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
from typing import TYPE_CHECKING

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse

from anyagent.api.auth import PasswordGate
from anyagent.api.broadcast import EventBroadcaster
from anyagent.api.dependencies import Container
from anyagent.api.middleware import (
    CorrelationMiddleware,
    handle_anyagent_error,
    handle_unexpected_error,
)
from anyagent.api.ratelimit import SlidingWindowLimiter
from anyagent.api.routes import auth, health, observability, runs
from anyagent.core.config import Settings, get_settings
from anyagent.core.errors import AnyagentError
from anyagent.observability import configure_logging, get_logger

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

log = get_logger("anyagent.api")

#: The dashboard. A single self-contained file — no build step, no bundler.
STATIC_DIR = Path(__file__).resolve().parents[3] / "static"


def create_app(settings: Settings | None = None) -> FastAPI:
    """Build the application."""
    resolved = settings or get_settings()

    configure_logging(
        level=resolved.observability.log_level,
        json_logs=resolved.observability.json_logs,
        redact_keys=frozenset(resolved.observability.redact_keys),
        service_name=resolved.service_name,
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        app.state.container = Container.build(resolved)
        # Constructed at startup so a missing password fails the boot rather than
        # silently leaving the API open.
        app.state.gate = PasswordGate(resolved.security)
        app.state.limiter = SlidingWindowLimiter(
            limit=resolved.budget.max_runs_per_hour, window_seconds=3600
        )
        # Separate and much tighter. Password guessing and task submission are
        # different threats: one is an attack, the other is normal use.
        app.state.login_limiter = SlidingWindowLimiter(limit=10, window_seconds=900)
        app.state.broadcaster = EventBroadcaster(str(resolved.database.dsn))
        await app.state.broadcaster.start()
        log.info("api_started", environment=resolved.environment)
        try:
            yield
        finally:
            # Runs even if startup partly failed, so a crash during boot does not
            # leave the pool or the listener open.
            await app.state.broadcaster.stop()
            await app.state.container.aclose()
            log.info("api_stopped")

    app = FastAPI(
        title="Anyagent",
        description="Durable multi-agent orchestration.",
        version="0.1.0",
        lifespan=lifespan,
        docs_url="/docs" if resolved.is_local else None,
        redoc_url=None,
        # OpenAPI documents every endpoint and its auth; publishing it
        # unauthenticated in production is free reconnaissance.
        openapi_url="/openapi.json" if resolved.is_local else None,
    )

    # Middleware runs in reverse registration order, so CORS is added last to run
    # first — otherwise a rejected preflight never gets its CORS headers and the
    # browser reports an opaque failure instead of the real status.
    app.add_middleware(CorrelationMiddleware)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=resolved.security.cors_origins,
        allow_credentials=True,
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["Content-Type", "X-Correlation-ID"],
        expose_headers=["X-Correlation-ID"],
    )

    app.add_exception_handler(AnyagentError, handle_anyagent_error)
    app.add_exception_handler(Exception, handle_unexpected_error)

    app.include_router(health.router)
    app.include_router(auth.router)
    app.include_router(runs.router)
    app.include_router(observability.router)

    # Served by an explicit route rather than a StaticFiles mount at "/". A
    # catch-all mount matches every unclaimed path, which silently shadows any
    # route registered after it — including ones added by a test or a later
    # feature — and turns a missing endpoint into a 200 with an HTML body.
    index = STATIC_DIR / "index.html"
    if index.is_file():

        @app.get("/", include_in_schema=False)
        async def dashboard() -> FileResponse:
            return FileResponse(index)

        log.info("serving_dashboard", path=str(index))

    return app
