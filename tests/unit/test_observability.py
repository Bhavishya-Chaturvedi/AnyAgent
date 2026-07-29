"""Logging context and redaction.

Redaction is a security control, not formatting. Logs are the most-copied artefact
in any incident — a token in a log line becomes a token in a screenshot in a chat
thread — so these tests treat a leak as a failure, not a cosmetic issue.
"""

from __future__ import annotations

import json
import logging
from typing import Any

import pytest
import structlog

from anyagent.core.errors import ProviderRateLimitedError
from anyagent.observability.context import (
    bind_context,
    clear_context,
    current_context,
    get_correlation_id,
)
from anyagent.observability.logging import (
    REDACTED,
    add_ambient_context,
    configure_logging,
    make_redactor,
    unpack_anyagent_error,
)

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _clean_context() -> Any:
    clear_context()
    yield
    clear_context()


# --------------------------------------------------------------------------- #
# Redaction
# --------------------------------------------------------------------------- #

REDACT_KEYS = frozenset({"password", "token", "api_key", "secret", "authorization"})


def _redact(event: dict[str, Any]) -> dict[str, Any]:
    # structlog types a processor's return as a union; ours always yields a dict.
    result = make_redactor(REDACT_KEYS)(None, "info", event)
    assert isinstance(result, dict)
    return result


def test_top_level_secrets_are_redacted() -> None:
    out = _redact({"event": "call", "api_key": "sk-live-abc123"})
    assert out["api_key"] == REDACTED
    assert out["event"] == "call"


@pytest.mark.parametrize(
    "key",
    [
        "api_key",
        "API_KEY",
        "ANTHROPIC_API_KEY",
        "apiKey",
        "api-key",
        "userApiKeyHash",
        "Authorization",
        "refresh_token",
        "refreshToken",
        "accessToken",
        "client_secret",
        "PASSWORD",
    ],
)
def test_secret_keys_are_caught_in_every_spelling(key: str) -> None:
    """Third-party payloads are camelCase, so snake_case-only matching leaks."""
    assert _redact({key: "sensitive-value"})[key] == REDACTED


def test_an_empty_configured_key_does_not_redact_everything() -> None:
    """An empty marker substring-matches every key and would blank the whole log."""
    out = make_redactor(frozenset({"", "  "}))(None, "info", {"event": "x", "count": 1})
    assert out == {"event": "x", "count": 1}


def test_nested_secrets_are_redacted() -> None:
    out = _redact(
        {
            "event": "provider_call",
            "config": {"model": "llama", "credentials": {"api_key": "sk-live-abc"}},
        }
    )
    assert out["config"]["credentials"]["api_key"] == REDACTED
    assert out["config"]["model"] == "llama"


def test_secrets_inside_lists_are_redacted() -> None:
    out = _redact({"accounts": [{"name": "a", "token": "t-1"}, {"name": "b", "token": "t-2"}]})
    assert [item["token"] for item in out["accounts"]] == [REDACTED, REDACTED]
    assert [item["name"] for item in out["accounts"]] == ["a", "b"]


def test_pathological_nesting_is_truncated_rather_than_walked_forever() -> None:
    deep: dict[str, Any] = {"level": 0}
    node = deep
    for i in range(1, 30):
        node["child"] = {"level": i}
        node = node["child"]

    out = _redact({"deep": deep})
    rendered = json.dumps(out)
    assert "<truncated>" in rendered


def test_non_sensitive_data_survives_untouched() -> None:
    event = {"event": "node_started", "node_kind": "agent", "attempt": 2, "cost": 0.001}
    assert _redact(dict(event)) == event


# --------------------------------------------------------------------------- #
# Ambient context
# --------------------------------------------------------------------------- #


def test_bind_context_populates_log_fields() -> None:
    with bind_context(correlation_id="corr-1", run_id="run-1", node_id="classify"):
        context = current_context()
    assert context["correlation_id"] == "corr-1"
    assert context["run_id"] == "run-1"
    assert context["node_id"] == "classify"


def test_context_is_restored_on_exit() -> None:
    """A leaked run_id would attribute the next run's logs to the previous one."""
    with bind_context(run_id="run-1"):
        assert current_context()["run_id"] == "run-1"
    assert "run_id" not in current_context()


def test_nested_binds_unwind_correctly() -> None:
    with bind_context(correlation_id="outer"):
        with bind_context(correlation_id="inner"):
            assert get_correlation_id() == "inner"
        assert get_correlation_id() == "outer"
    assert get_correlation_id() is None


def test_unset_fields_are_omitted_not_null() -> None:
    with bind_context(run_id="run-1"):
        context = current_context()
    assert set(context) == {"run_id"}


def test_ambient_context_is_merged_into_events() -> None:
    with bind_context(run_id="run-1"):
        event = add_ambient_context(None, "info", {"event": "x"})
    assert event["run_id"] == "run-1"


def test_explicit_fields_win_over_ambient_ones() -> None:
    """A call site naming a different run is describing a different run."""
    with bind_context(run_id="ambient"):
        event = add_ambient_context(None, "info", {"event": "x", "run_id": "explicit"})
    assert event["run_id"] == "explicit"


# --------------------------------------------------------------------------- #
# Error unpacking
# --------------------------------------------------------------------------- #


def test_anyagent_error_fields_are_promoted() -> None:
    error = ProviderRateLimitedError("429", subject="nvidia", retry_after_seconds=5)
    event = unpack_anyagent_error(None, "error", {"exc_info": error})
    assert event["error_signature"] == "ProviderRateLimited:nvidia"
    assert event["error_retryable"] is True
    assert event["retry_after_seconds"] == 5


def test_plain_exceptions_are_left_alone() -> None:
    event = unpack_anyagent_error(None, "error", {"exc_info": ValueError("x")})
    assert "error_signature" not in event


# --------------------------------------------------------------------------- #
# End-to-end through the configured pipeline
# --------------------------------------------------------------------------- #


def test_configured_logger_emits_redacted_json_with_context(
    capsys: pytest.CaptureFixture[str],
) -> None:
    configure_logging(level="INFO", json_logs=True, redact_keys=REDACT_KEYS)
    try:
        with bind_context(correlation_id="corr-9", run_id="run-9"):
            structlog.stdlib.get_logger("test").info(
                "provider_call", provider="nvidia", api_key="sk-live-leak"
            )
        line = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    finally:
        logging.getLogger().handlers.clear()

    assert line["event"] == "provider_call"
    assert line["correlation_id"] == "corr-9"
    assert line["run_id"] == "run-9"
    assert line["provider"] == "nvidia"
    assert line["api_key"] == REDACTED
    assert "sk-live-leak" not in json.dumps(line)


def test_reconfiguring_does_not_duplicate_output(capsys: pytest.CaptureFixture[str]) -> None:
    """Stacked handlers emit each line once per configure() call."""
    try:
        for _ in range(3):
            configure_logging(level="INFO", json_logs=True, redact_keys=REDACT_KEYS)
        structlog.stdlib.get_logger("test").info("once")
        lines = [ln for ln in capsys.readouterr().out.strip().splitlines() if "once" in ln]
    finally:
        logging.getLogger().handlers.clear()

    assert len(lines) == 1
