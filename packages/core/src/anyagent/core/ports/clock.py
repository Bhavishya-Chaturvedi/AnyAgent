"""Clock and cancellation ports.

Time is injected rather than read from ``datetime.now`` in execution code. Timers,
leases and timeouts are the hardest part of this system to test, and they are
untestable if the only way to reach a deadline is to wait for it. A fake clock
turns "does a lease expire correctly after 30 seconds" into a fast, deterministic
unit test instead of a flaky 30-second one.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Protocol, runtime_checkable


@runtime_checkable
class Clock(Protocol):
    """A source of time."""

    def now(self) -> datetime:
        """Current time. Always timezone-aware."""
        ...

    async def sleep(self, seconds: float) -> None:
        """Yield for a duration.

        For short in-process waits only — polling intervals, backoff between
        retries within one node. Anything a human or an external system might wait
        on belongs in ``TimerStore``, because a sleeping coroutine does not
        survive a restart.
        """
        ...

    def deadline_in(self, seconds: float) -> datetime:
        return self.now() + timedelta(seconds=seconds)


@runtime_checkable
class CancellationToken(Protocol):
    """Cooperative cancellation.

    Cooperative rather than pre-emptive: killing a coroutine between "sent the
    email" and "recorded that we sent it" is precisely the state the idempotency
    layer exists to prevent, so cancellation is observed at safe points instead of
    forced at arbitrary ones.
    """

    @property
    def is_cancelled(self) -> bool: ...

    def raise_if_cancelled(self) -> None:
        """Raise ``CancelledError`` if cancellation was requested.

        Called at node boundaries and between tool calls — points where the state
        is consistent and abandoning work is safe.
        """
        ...

    async def wait_for_cancellation(self) -> None:
        """Block until cancelled. Lets long operations race their own cancellation
        rather than polling for it."""
        ...
