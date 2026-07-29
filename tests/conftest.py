"""Shared test fixtures."""

from __future__ import annotations

import secrets
from typing import TYPE_CHECKING

import pytest

from anyagent.core.config import Settings, get_settings
from anyagent.core.ids import CorrelationId, RunId, new_correlation_id, new_run_id
from anyagent.core.models.run import RunState

if TYPE_CHECKING:
    from collections.abc import Iterator


@pytest.fixture
def settings() -> Iterator[Settings]:
    """Valid settings for tests.

    Keys are generated per run rather than hard-coded: a fixed test key is the one
    that eventually gets copied into a real .env because it "already works".
    """
    get_settings.cache_clear()
    yield Settings(
        environment="test",
        security={
            "access_password": secrets.token_urlsafe(24),
            "jwt_secret": secrets.token_urlsafe(48),
            "credential_encryption_key": secrets.token_urlsafe(48),
        },
    )
    get_settings.cache_clear()


@pytest.fixture
def run_id() -> RunId:
    return new_run_id()


@pytest.fixture
def correlation_id() -> CorrelationId:
    return new_correlation_id()


@pytest.fixture
def run_state(run_id: RunId, correlation_id: CorrelationId) -> RunState:
    return RunState(
        run_id=run_id,
        correlation_id=correlation_id,
        task="Draft a release announcement for v2.1",
    )
