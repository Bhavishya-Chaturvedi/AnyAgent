"""Composition root.

The only place permitted to know about concrete implementations. Everything below
`apps/` talks to ports; the wiring that connects a port to an adapter happens here,
once, at startup.

Held on `app.state` rather than in module globals, so the app can be instantiated
twice — which is what test isolation requires.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Annotated
from uuid import UUID  # noqa: TC003 — dataclass default is evaluated at runtime

from fastapi import Depends, Request

from anyagent.orchestrator.queue import PostgresWorkQueue
from anyagent.persistence import create_engine, create_session_factory
from anyagent.persistence.models import DEFAULT_ORG_ID
from anyagent.tools import ToolRegistry, build_registry

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

    from anyagent.core.config import Settings


@dataclass(slots=True)
class Container:
    """Process-wide singletons, constructed once at startup.

    A dataclass rather than a DI framework: the dependency graph is small and
    static, and a framework would add indirection without removing complexity.
    """

    settings: Settings
    engine: AsyncEngine
    session_factory: async_sessionmaker[AsyncSession]
    queue: PostgresWorkQueue
    tools: ToolRegistry | None = None
    org_id: UUID = DEFAULT_ORG_ID
    #: Connector clients holding connection pools, closed on shutdown.
    _closeables: list[object] = field(default_factory=list)

    @classmethod
    def build(cls, settings: Settings) -> Container:
        engine = create_engine(settings.database)
        session_factory = create_session_factory(engine)

        # The API only needs the registry to *report* what is configured — it
        # never invokes a tool. Execution happens in the worker.
        connectors = settings.connectors
        registry, closeables = build_registry(
            slack_bot_token=connectors.slack_bot_token.get_secret_value(),
            gmail_address=connectors.gmail_address,
            gmail_app_password=connectors.gmail_app_password.get_secret_value(),
            github_token=connectors.github_token.get_secret_value(),
        )

        return cls(
            settings=settings,
            engine=engine,
            session_factory=session_factory,
            queue=PostgresWorkQueue(session_factory),
            tools=registry,
            _closeables=closeables,
        )

    #: Set by the app on startup so health can report live WebSocket fan-out
    #: without the routes reaching into app.state themselves.
    broadcaster_subscribers: int = 0

    async def aclose(self) -> None:
        """Release pooled connections. Without this a reload leaks the pool and
        Postgres accumulates idle connections until it refuses new ones."""
        for closeable in self._closeables:
            aclose = getattr(closeable, "aclose", None)
            if aclose is not None:
                await aclose()
        await self.engine.dispose()


def get_container(request: Request) -> Container:
    return request.app.state.container  # type: ignore[no-any-return]


ContainerDep = Annotated[Container, Depends(get_container)]
