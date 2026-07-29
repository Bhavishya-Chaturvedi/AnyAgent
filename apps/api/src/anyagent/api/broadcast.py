"""Live event fan-out: Postgres LISTEN/NOTIFY to connected WebSockets.

One database listener per process, not one per browser tab. A connection per
client would exhaust the Postgres connection limit long before it exhausted
anything else, and every client would receive the same rows anyway.

Clients that fall behind are dropped rather than buffered. A slow consumer that
applies backpressure to the listener would stall delivery for everyone; a dropped
dashboard reconnects and re-reads state over REST, which is the cheaper failure.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from typing import TYPE_CHECKING, Any

import asyncpg

from anyagent.observability import get_logger

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

log = get_logger("anyagent.api.broadcast")

EVENT_CHANNEL = "anyagent_events"

#: Per-client queue depth. Small on purpose — a dashboard more than this many
#: events behind is not displaying live data, so dropping it is honest.
CLIENT_BUFFER = 64


class EventBroadcaster:
    """Fans Postgres notifications out to subscribed clients."""

    def __init__(self, dsn: str) -> None:
        # asyncpg takes a bare libpq URL; the SQLAlchemy dialect prefix is ours.
        self._dsn = dsn.replace("postgresql+asyncpg://", "postgresql://")
        self._subscribers: set[asyncio.Queue[dict[str, Any]]] = set()
        self._connection: asyncpg.Connection[Any] | None = None
        self._task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        self._task = asyncio.create_task(self._listen_forever())

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
        if self._connection is not None:
            await self._connection.close()

    async def _listen_forever(self) -> None:
        """Hold a LISTEN connection, reconnecting on failure.

        A dropped connection is routine — a database restart, a network blip — and
        must not silently end live updates for the rest of the process's life.
        """
        delay = 1.0
        while True:
            try:
                self._connection = await asyncpg.connect(self._dsn)
                await self._connection.add_listener(EVENT_CHANNEL, self._on_notify)
                log.info("listening", channel=EVENT_CHANNEL)
                delay = 1.0
                # Hold the connection open; notifications arrive on the callback.
                while not self._connection.is_closed():
                    await asyncio.sleep(1.0)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("listener_reconnecting", exc_info=exc, delay_seconds=delay)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 30.0)

    def _on_notify(self, _connection: object, _pid: int, _channel: str, payload: str) -> None:
        try:
            event = json.loads(payload)
        except json.JSONDecodeError:
            log.warning("undecodable_notification")
            return

        for queue in list(self._subscribers):
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:
                # Drop the client rather than block the listener for everyone else.
                self._subscribers.discard(queue)
                log.info("subscriber_dropped", reason="buffer_full")

    @contextlib.asynccontextmanager
    async def subscribe(self) -> AsyncIterator[asyncio.Queue[dict[str, Any]]]:
        """Register a client for the duration of its connection."""
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=CLIENT_BUFFER)
        self._subscribers.add(queue)
        try:
            yield queue
        finally:
            self._subscribers.discard(queue)

    @property
    def subscriber_count(self) -> int:
        return len(self._subscribers)
