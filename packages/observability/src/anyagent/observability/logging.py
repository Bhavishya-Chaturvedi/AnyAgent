"""Structured logging.

Three properties this configuration is responsible for:

**Every line carries the ambient context.** Correlation id, run id and node id are
injected by a processor rather than passed at each call site, so a log line cannot
be written without them.

**Secrets are redacted before rendering.** The redactor walks the whole event dict
recursively. It is not a convenience — logs are the most-copied artefact in any
incident, and a token in a log line is a token in a screenshot in a chat thread.

**Exceptions keep their structure.** ``AnyagentError`` carries a signature,
retryability and context; flattening it to ``str(exc)`` throws away exactly the
fields needed to triage it.
"""

from __future__ import annotations

import logging
import sys
from typing import TYPE_CHECKING, Any

import structlog

from anyagent.core.errors import AnyagentError
from anyagent.observability.context import current_context

if TYPE_CHECKING:
    from structlog.typing import EventDict, Processor, WrappedLogger

#: Replaces a redacted value. A fixed marker rather than removal, so it is obvious
#: that a field existed and was withheld rather than never being set.
REDACTED = "***redacted***"

_MAX_REDACTION_DEPTH = 6


def add_ambient_context(_logger: WrappedLogger, _method: str, event_dict: EventDict) -> EventDict:
    """Merge correlation ids into every event.

    Explicit fields win: a call site that passes ``run_id=`` is describing a
    different run than the ambient one, and overriding that would be a lie.
    """
    for key, value in current_context().items():
        event_dict.setdefault(key, value)
    return event_dict


def _normalise_key(text: str) -> str:
    """Reduce a key to lowercase alphanumerics.

    So ``api_key``, ``apiKey``, ``API-KEY`` and ``ANTHROPIC_API_KEY`` all collapse
    to a form containing ``apikey``. Third-party payloads from Slack, GitHub and
    Google are camelCase throughout, so a matcher that only understood snake_case
    would miss ``accessToken`` and ``refreshToken`` — the two most valuable
    secrets this system handles.
    """
    return "".join(ch for ch in text.lower() if ch.isalnum())


def make_redactor(redact_keys: frozenset[str]) -> Processor:
    """Build a processor that recursively removes sensitive values.

    Matching is case-insensitive, separator-insensitive and substring-based, so a
    key does not have to be spelled exactly as configured to be caught.
    """
    # An empty marker would substring-match every key and redact the entire log.
    markers = frozenset(normalised for key in redact_keys if (normalised := _normalise_key(key)))

    def _is_sensitive(key: str) -> bool:
        normalised = _normalise_key(key)
        return any(marker in normalised for marker in markers)

    def _scrub(value: Any, depth: int) -> Any:
        if depth > _MAX_REDACTION_DEPTH:
            # Deeply nested structures are truncated rather than walked forever:
            # a cyclic or pathological payload must not hang the logger.
            return "<truncated>"
        if isinstance(value, dict):
            return {
                key: (REDACTED if _is_sensitive(str(key)) else _scrub(item, depth + 1))
                for key, item in value.items()
            }
        if isinstance(value, list | tuple):
            return [_scrub(item, depth + 1) for item in value]
        return value

    def processor(_logger: WrappedLogger, _method: str, event_dict: EventDict) -> EventDict:
        return {
            key: (REDACTED if _is_sensitive(str(key)) else _scrub(value, 0))
            for key, value in event_dict.items()
        }

    return processor


def unpack_anyagent_error(_logger: WrappedLogger, _method: str, event_dict: EventDict) -> EventDict:
    """Promote ``AnyagentError`` fields to first-class log fields.

    ``error_signature`` is what joins a log line to the failure-pattern table, and
    ``retryable`` explains why the engine did or did not try again — both are
    invisible if the exception is rendered as a string.
    """
    exc = event_dict.get("exc_info")
    if isinstance(exc, AnyagentError):
        event_dict["error_signature"] = exc.signature
        event_dict["error_retryable"] = exc.retryable
        event_dict["error_type"] = type(exc).__name__
        if exc.context:
            event_dict["error_context"] = exc.context
        if exc.retry_after_seconds is not None:
            event_dict["retry_after_seconds"] = exc.retry_after_seconds
    return event_dict


def drop_color_message(_logger: WrappedLogger, _method: str, event_dict: EventDict) -> EventDict:
    """Discard uvicorn's duplicate pre-coloured message.

    Uvicorn emits ``color_message`` alongside ``event``; keeping both doubles the
    size of every access log line for no benefit.
    """
    event_dict.pop("color_message", None)
    return event_dict


def configure_logging(
    *,
    level: str = "INFO",
    json_logs: bool = True,
    redact_keys: frozenset[str] | None = None,
    service_name: str = "anyagent",
) -> None:
    """Configure structlog and route the stdlib logging tree through it.

    Routing stdlib logging through structlog matters because most log volume in
    production comes from libraries — uvicorn, sqlalchemy, httpx — and a
    half-structured log stream is barely better than an unstructured one.
    """
    keys = redact_keys or frozenset({"password", "token", "api_key", "secret", "authorization"})

    shared: list[Processor] = [
        structlog.contextvars.merge_contextvars,
        add_ambient_context,
        structlog.stdlib.add_log_level,
        structlog.stdlib.add_logger_name,
        structlog.processors.TimeStamper(fmt="iso", utc=True),
        structlog.processors.StackInfoRenderer(),
        drop_color_message,
        unpack_anyagent_error,
        structlog.processors.format_exc_info,
        # Redaction runs last among the shared processors, so it also scrubs
        # anything the processors above introduced.
        make_redactor(keys),
    ]

    renderer: Processor = (
        structlog.processors.JSONRenderer()
        if json_logs
        else structlog.dev.ConsoleRenderer(colors=True)
    )

    structlog.configure(
        processors=[
            *shared,
            structlog.stdlib.ProcessorFormatter.wrap_for_formatter,
        ],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=True,
    )

    formatter = structlog.stdlib.ProcessorFormatter(
        foreign_pre_chain=shared,
        processors=[
            structlog.stdlib.ProcessorFormatter.remove_processors_meta,
            renderer,
        ],
    )

    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(formatter)

    root = logging.getLogger()
    # Replace rather than append: re-configuring (as tests and reload do) would
    # otherwise stack handlers and emit each line once per configure() call.
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(level.upper())

    # Quiet the noisy libraries. Note the direction: setting a level *raises* the
    # floor, so these must be pinned at WARNING rather than INFO. Setting
    # sqlalchemy.engine to INFO does not quieten it — it switches SQL echo on, and
    # buries every application log line under the statements around it.
    for noisy in ("uvicorn.access", "sqlalchemy.engine", "sqlalchemy.pool", "httpx", "httpcore"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    structlog.get_logger(service_name).debug("logging_configured", json=json_logs, level=level)


def get_logger(name: str = "anyagent") -> structlog.stdlib.BoundLogger:
    """A bound logger. The only sanctioned way to obtain one."""
    return structlog.stdlib.get_logger(name)
