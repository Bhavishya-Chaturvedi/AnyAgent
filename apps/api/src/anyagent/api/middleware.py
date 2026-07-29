"""HTTP middleware: correlation propagation and uniform error handling."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse

from anyagent.core.errors import AnyagentError
from anyagent.core.ids import new_correlation_id
from anyagent.observability import bind_context, get_logger

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from starlette.requests import Request
    from starlette.responses import Response

log = get_logger("anyagent.api")

CORRELATION_HEADER = "X-Correlation-ID"


class CorrelationMiddleware(BaseHTTPMiddleware):
    """Bind a correlation id to every request and echo it back.

    An inbound id is honoured so a caller — the dashboard, a webhook source, a
    curl in an incident — can tie its own logs to ours. It is length-capped
    because it lands in log fields and database columns, and an unbounded header
    is a cheap way to fill both.
    """

    MAX_ID_LENGTH = 64

    async def dispatch(
        self, request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        inbound = request.headers.get(CORRELATION_HEADER, "").strip()
        correlation_id = inbound[: self.MAX_ID_LENGTH] if inbound else str(new_correlation_id())

        started = time.perf_counter()
        with bind_context(correlation_id=correlation_id):
            response = await call_next(request)
            duration_ms = (time.perf_counter() - started) * 1000

            response.headers[CORRELATION_HEADER] = correlation_id

            log.info(
                "http_request",
                method=request.method,
                path=request.url.path,
                status=response.status_code,
                duration_ms=round(duration_ms, 2),
            )
        return response


async def handle_anyagent_error(request: Request, exc: Exception) -> JSONResponse:
    """Map domain errors onto HTTP without leaking internals.

    ``client_fault`` decides 4xx versus 5xx, and ``retryable`` becomes a
    ``Retry-After`` header so well-behaved clients back off instead of hammering.
    The message is returned only for client faults; a server-side failure returns
    a correlation id and nothing else, because the detail belongs in the logs.
    """
    # Starlette types every handler as taking `Exception`. Narrowing with a real
    # branch rather than an `assert`, because asserts vanish under `python -O`
    # and this one guards the attribute access below.
    if not isinstance(exc, AnyagentError):
        return await handle_unexpected_error(request, exc)

    status = 400 if exc.client_fault else 500
    if type(exc).__name__ in ("NotFoundError",):
        status = 404
    elif type(exc).__name__ in ("ConflictError",):
        status = 409
    elif type(exc).__name__ in ("UnauthorizedError",):
        status = 401
    elif type(exc).__name__ in ("ForbiddenError", "ToolNotAllowedError"):
        status = 403
    elif type(exc).__name__ in ("ProviderRateLimitedError", "CircuitOpenError"):
        status = 429

    if status >= 500:
        log.error("unhandled_domain_error", exc_info=exc, signature=exc.signature)
    else:
        log.warning("client_error", signature=exc.signature)

    body = {
        "error": exc.signature,
        "detail": exc.message if exc.client_fault else "internal error",
    }
    headers = {}
    if exc.retry_after_seconds is not None:
        headers["Retry-After"] = str(int(exc.retry_after_seconds))
    return JSONResponse(body, status_code=status, headers=headers)


async def handle_unexpected_error(request: Request, exc: Exception) -> JSONResponse:
    """Anything that is not an ``AnyagentError`` is a bug.

    Logged with a stack trace and returned as an opaque 500. Echoing the exception
    text would leak internals — query fragments, file paths, occasionally secrets.
    """
    del request
    log.error("unhandled_exception", exc_info=exc)
    return JSONResponse({"error": "InternalError", "detail": "internal error"}, status_code=500)
