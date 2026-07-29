"""Observability: structured logging and correlation-ID propagation.

Sits just above `core` so every other package can use it. Tracing and metrics are
deliberately absent from the MVP — on one machine, structured logs with a
correlation id answer every question they would, without another service to run.

Wired once per process in the composition root:

    configure_logging(level=..., json_logs=..., redact_keys=...)

Then, per unit of work:

    with bind_context(correlation_id=..., run_id=...):
        log.info("node_started")
"""

from anyagent.observability.context import (
    bind_context,
    clear_context,
    current_context,
    get_correlation_id,
    set_correlation_id,
    set_worker_id,
)
from anyagent.observability.logging import REDACTED, configure_logging, get_logger

__all__ = [
    "REDACTED",
    "bind_context",
    "clear_context",
    "configure_logging",
    "current_context",
    "get_correlation_id",
    "get_logger",
    "set_correlation_id",
    "set_worker_id",
]
