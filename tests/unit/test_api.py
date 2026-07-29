"""API wiring: health, readiness, correlation propagation and error mapping.

Readiness is exercised with a deliberately unreachable database, because the
interesting behaviour is what happens when a dependency is down — a readiness
probe that has only ever been tested against a healthy system tells you nothing.
"""

from __future__ import annotations

import secrets
from typing import TYPE_CHECKING

import pytest
from fastapi.testclient import TestClient

if TYPE_CHECKING:
    from collections.abc import Iterator

    from fastapi import FastAPI

from anyagent.api.app import create_app
from anyagent.core.config import Settings
from anyagent.core.errors import (
    ConflictError,
    NotFoundError,
    ProviderRateLimitedError,
    ValidationError,
)

pytestmark = pytest.mark.unit


def _settings(**overrides: object) -> Settings:
    base: dict[str, object] = {
        "environment": "test",
        "security": {
            "access_password": secrets.token_urlsafe(24),
            "jwt_secret": secrets.token_urlsafe(48),
            "credential_encryption_key": secrets.token_urlsafe(48),
        },
        # Port 1 is reserved and never listening, so readiness fails fast rather
        # than hanging on a connect timeout.
        "database": {"dsn": "postgresql+asyncpg://nobody:nobody@127.0.0.1:1/absent"},
    }
    return Settings.model_validate(base | overrides)


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(create_app(_settings())) as test_client:
        yield test_client


# --------------------------------------------------------------------------- #
# Liveness vs readiness
# --------------------------------------------------------------------------- #


def test_liveness_does_not_depend_on_the_database(client: TestClient) -> None:
    """The database here is unreachable, and liveness must still be green.

    If liveness checked Postgres, a ten-second blip would fail every container's
    probe and turn a glitch into a restart storm.
    """
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"


def test_readiness_reports_503_when_the_database_is_unreachable(client: TestClient) -> None:
    response = client.get("/health/ready")
    assert response.status_code == 503
    body = response.json()
    assert body["ready"] is False
    assert body["checks"]["database"]["ok"] is False


def test_readiness_names_the_failing_component(client: TestClient) -> None:
    """A probe and a human should learn *which* dependency is down from one response."""
    assert "database" in client.get("/health/ready").json()["checks"]


def test_graph_shape_is_served_for_rendering(auth_client: TestClient) -> None:
    """The dashboard draws the whole graph before anything has run."""
    nodes = auth_client.get("/api/graph").json()
    assert [n["id"] for n in nodes] == ["planner", "researcher", "operator", "validator"]
    assert nodes[-1]["next"] is None
    # The dashboard renders role and tool count per agent, so both must be served.
    assert all(n["role"] for n in nodes)
    assert nodes[1]["conditional"] is True  # researcher routes past the operator


# --------------------------------------------------------------------------- #
# Correlation
# --------------------------------------------------------------------------- #


def test_correlation_id_is_generated_when_absent(client: TestClient) -> None:
    value = client.get("/health").headers["X-Correlation-ID"]
    assert value
    assert len(value) <= 64


def test_inbound_correlation_id_is_honoured(client: TestClient) -> None:
    """Lets a caller tie its own logs to ours across the boundary."""
    response = client.get("/health", headers={"X-Correlation-ID": "caller-supplied-123"})
    assert response.headers["X-Correlation-ID"] == "caller-supplied-123"


def test_oversized_correlation_id_is_truncated(client: TestClient) -> None:
    """An unbounded header lands in log fields and database columns."""
    response = client.get("/health", headers={"X-Correlation-ID": "x" * 500})
    assert len(response.headers["X-Correlation-ID"]) == 64


def test_each_request_gets_a_distinct_correlation_id(client: TestClient) -> None:
    first = client.get("/health").headers["X-Correlation-ID"]
    second = client.get("/health").headers["X-Correlation-ID"]
    assert first != second


# --------------------------------------------------------------------------- #
# Error mapping
# --------------------------------------------------------------------------- #


@pytest.fixture
def failing_app() -> FastAPI:
    """An app with routes that raise, to exercise the exception handlers."""
    app = create_app(_settings())

    @app.get("/boom/not-found")
    async def not_found() -> None:
        raise NotFoundError("no such run", subject="run")

    @app.get("/boom/conflict")
    async def conflict() -> None:
        raise ConflictError("already exists")

    @app.get("/boom/rate-limited")
    async def rate_limited() -> None:
        raise ProviderRateLimitedError("slow down", subject="nvidia", retry_after_seconds=7)

    @app.get("/boom/validation")
    async def validation() -> None:
        raise ValidationError("bad input: secret-value-do-not-leak")

    @app.get("/boom/unexpected")
    async def unexpected() -> None:
        raise RuntimeError("internal detail: /etc/passwd and a connection string")

    return app


@pytest.mark.parametrize(
    ("path", "expected_status"),
    [
        ("/boom/not-found", 404),
        ("/boom/conflict", 409),
        ("/boom/rate-limited", 429),
        ("/boom/validation", 400),
        ("/boom/unexpected", 500),
    ],
)
def test_domain_errors_map_to_http_status(
    failing_app: FastAPI, path: str, expected_status: int
) -> None:
    with TestClient(failing_app, raise_server_exceptions=False) as client:
        assert client.get(path).status_code == expected_status


def test_retryable_errors_advertise_retry_after(failing_app: FastAPI) -> None:
    """So well-behaved clients back off instead of hammering a struggling provider."""
    with TestClient(failing_app, raise_server_exceptions=False) as client:
        response = client.get("/boom/rate-limited")
    assert response.headers["Retry-After"] == "7"


def test_error_response_carries_the_low_cardinality_signature(failing_app: FastAPI) -> None:
    with TestClient(failing_app, raise_server_exceptions=False) as client:
        assert client.get("/boom/rate-limited").json()["error"] == "ProviderRateLimited:nvidia"


def test_unexpected_errors_do_not_leak_internals(failing_app: FastAPI) -> None:
    """Exception text routinely contains paths, query fragments and credentials."""
    with TestClient(failing_app, raise_server_exceptions=False) as client:
        body = client.get("/boom/unexpected").text
    assert "/etc/passwd" not in body
    assert "connection string" not in body
    assert "internal error" in body


def test_client_fault_messages_are_returned_to_the_caller(failing_app: FastAPI) -> None:
    """A 4xx is the caller's mistake, so telling them what was wrong is the point."""
    with TestClient(failing_app, raise_server_exceptions=False) as client:
        assert "bad input" in client.get("/boom/validation").json()["detail"]


# --------------------------------------------------------------------------- #
# Environment-dependent surface
# --------------------------------------------------------------------------- #


def test_openapi_is_exposed_locally() -> None:
    with TestClient(create_app(_settings())) as client:
        assert client.get("/openapi.json").status_code == 200


def test_openapi_is_withheld_in_production() -> None:
    """The schema documents every endpoint and its auth — free reconnaissance."""
    settings = _settings(
        environment="production",
        security={
            "access_password": secrets.token_urlsafe(24),
            "jwt_secret": secrets.token_urlsafe(48),
            "credential_encryption_key": secrets.token_urlsafe(48),
            "public_base_url": "https://anyagent.example",
        },
    )
    with TestClient(create_app(settings)) as client:
        assert client.get("/openapi.json").status_code == 404
        assert client.get("/docs").status_code == 404


# --------------------------------------------------------------------------- #
# Authentication
#
# The connectors are the operator's real Gmail and GitHub accounts, so an
# unauthenticated route is not a missing feature — it is a live credential leak.
# Every one of these asserts a refusal.
# --------------------------------------------------------------------------- #

TEST_PASSWORD = "correct-horse-battery-staple-42"


def _gated_settings() -> Settings:
    return _settings(
        security={
            "access_password": TEST_PASSWORD,
            "jwt_secret": secrets.token_urlsafe(48),
            "credential_encryption_key": secrets.token_urlsafe(48),
        }
    )


@pytest.fixture
def gated_client() -> Iterator[TestClient]:
    with TestClient(create_app(_gated_settings())) as client:
        yield client


@pytest.fixture
def auth_client(gated_client: TestClient) -> TestClient:
    assert gated_client.post("/api/login", json={"password": TEST_PASSWORD}).status_code == 200
    return gated_client


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("get", "/api/runs"),
        ("get", "/api/graph"),
        ("get", "/api/connectors"),
        ("get", "/api/approvals"),
        ("get", "/api/me"),
        ("post", "/api/runs"),
    ],
)
def test_every_data_route_refuses_anonymous_callers(
    gated_client: TestClient, method: str, path: str
) -> None:
    response = (
        gated_client.post(path, json={"task": "x"}) if method == "post" else gated_client.get(path)
    )
    assert response.status_code == 401, f"{path} served an anonymous caller"


def test_wrong_password_is_refused(gated_client: TestClient) -> None:
    assert gated_client.post("/api/login", json={"password": "wrong"}).status_code == 401


def test_correct_password_opens_a_session(gated_client: TestClient) -> None:
    assert gated_client.post("/api/login", json={"password": TEST_PASSWORD}).status_code == 200
    # /api/graph touches no database, so this asserts authorisation and nothing else.
    assert gated_client.get("/api/graph").status_code == 200


def test_session_cookie_is_httponly(gated_client: TestClient) -> None:
    """Unreadable from JavaScript, so an XSS bug cannot exfiltrate the session."""
    response = gated_client.post("/api/login", json={"password": TEST_PASSWORD})
    assert "httponly" in response.headers["set-cookie"].lower()


def test_logout_ends_the_session(auth_client: TestClient) -> None:
    assert auth_client.post("/api/logout").status_code == 200
    assert auth_client.get("/api/graph").status_code == 401


def test_forged_session_is_refused(gated_client: TestClient) -> None:
    """A token signed with the wrong key must not be accepted."""
    import jwt

    forged = jwt.encode({"sub": "operator", "exp": 9_999_999_999}, "not-the-key", algorithm="HS256")
    gated_client.cookies.set("anyagent_session", forged)
    assert gated_client.get("/api/graph").status_code == 401


def test_expired_session_is_refused(gated_client: TestClient) -> None:
    import jwt

    settings = _gated_settings()
    expired = jwt.encode(
        {"sub": "operator", "exp": 1},
        settings.security.jwt_secret.get_secret_value(),
        algorithm="HS256",
    )
    gated_client.cookies.set("anyagent_session", expired)
    assert gated_client.get("/api/graph").status_code == 401


def test_websocket_refuses_anonymous_connections(gated_client: TestClient) -> None:
    """The socket streams live run data, so it needs the same gate as the API."""
    from starlette.websockets import WebSocketDisconnect

    with pytest.raises(WebSocketDisconnect), gated_client.websocket_connect("/ws"):
        pass


def test_session_probe_is_public_but_uninformative(gated_client: TestClient) -> None:
    """The dashboard needs to know whether to show the login screen; nothing else."""
    body = gated_client.get("/api/session").json()
    assert body == {"authenticated": False}


def test_health_stays_public_for_probes(gated_client: TestClient) -> None:
    """Container healthchecks cannot authenticate."""
    assert gated_client.get("/health").status_code == 200


def test_starting_without_a_password_fails_loudly() -> None:
    """A missing gate must stop the boot, not default to open."""
    from anyagent.core.errors import ConfigurationError

    settings = _settings(
        security={
            "jwt_secret": secrets.token_urlsafe(48),
            "credential_encryption_key": secrets.token_urlsafe(48),
        }
    )
    with (
        pytest.raises(ConfigurationError, match="access_password"),
        TestClient(create_app(settings)),
    ):
        pass
