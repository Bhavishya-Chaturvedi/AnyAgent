"""Ambient execution context.

Correlation ids are carried in ``contextvars`` rather than threaded through every
function signature. The alternative — passing a context object down through the
engine, the agent runtime, the provider adapter and the tool layer — means every
new call site is one forgotten parameter away from an untraceable log line.

``contextvars`` propagate correctly across ``await`` boundaries and into tasks
created with ``asyncio.create_task``, which is what makes this safe in an
async-first system where many runs are in flight concurrently.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar, Token
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Iterator

    from anyagent.core.ids import CorrelationId, NodeId, OrgId, RunId, UserId

_correlation_id: ContextVar[str | None] = ContextVar("correlation_id", default=None)
_run_id: ContextVar[str | None] = ContextVar("run_id", default=None)
_node_id: ContextVar[str | None] = ContextVar("node_id", default=None)
_org_id: ContextVar[str | None] = ContextVar("org_id", default=None)
_user_id: ContextVar[str | None] = ContextVar("user_id", default=None)
_worker_id: ContextVar[str | None] = ContextVar("worker_id", default=None)
_attempt: ContextVar[int | None] = ContextVar("attempt", default=None)


def current_context() -> dict[str, Any]:
    """The ambient context as log fields, omitting anything unset.

    Omitting rather than emitting nulls keeps log lines readable and stops
    downstream indexes filling with columns that are empty 99% of the time.
    """
    values = {
        "correlation_id": _correlation_id.get(),
        "run_id": _run_id.get(),
        "node_id": _node_id.get(),
        "org_id": _org_id.get(),
        "user_id": _user_id.get(),
        "worker_id": _worker_id.get(),
        "attempt": _attempt.get(),
    }
    return {key: value for key, value in values.items() if value is not None}


def get_correlation_id() -> str | None:
    return _correlation_id.get()


def set_correlation_id(value: CorrelationId | str) -> Token[str | None]:
    return _correlation_id.set(str(value))


def set_worker_id(value: str) -> Token[str | None]:
    return _worker_id.set(value)


@contextmanager
def bind_context(
    *,
    correlation_id: CorrelationId | str | None = None,
    run_id: RunId | str | None = None,
    node_id: NodeId | str | None = None,
    org_id: OrgId | str | None = None,
    user_id: UserId | str | None = None,
    attempt: int | None = None,
) -> Iterator[None]:
    """Bind context for the duration of a block, restoring it on exit.

    Restoration matters in a worker: one process handles many runs in sequence,
    and a leaked ``run_id`` would silently attribute the next run's logs — and its
    traces — to the previous one.
    """
    tokens: list[tuple[ContextVar[Any], Token[Any]]] = []
    pairs: list[tuple[ContextVar[Any], Any]] = [
        (_correlation_id, str(correlation_id) if correlation_id is not None else None),
        (_run_id, str(run_id) if run_id is not None else None),
        (_node_id, str(node_id) if node_id is not None else None),
        (_org_id, str(org_id) if org_id is not None else None),
        (_user_id, str(user_id) if user_id is not None else None),
        (_attempt, attempt),
    ]
    for var, value in pairs:
        if value is not None:
            tokens.append((var, var.set(value)))
    try:
        yield
    finally:
        # Reset in reverse so nested binds unwind correctly.
        for var, token in reversed(tokens):
            var.reset(token)


def clear_context() -> None:
    """Drop all ambient context.

    For the top of a worker loop iteration, where the previous iteration's context
    must not survive into the next.
    """
    for var in (_correlation_id, _run_id, _node_id, _org_id, _user_id, _attempt):
        var.set(None)
