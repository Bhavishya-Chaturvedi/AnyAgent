"""Rate limiting for run submission.

In-process and per-IP. That is honest about its limits: it does not survive a
restart and does not coordinate across replicas. For a single-instance demo it is
the right size, and the alternative — a Redis counter — would add a service to
solve a problem this deployment does not have.

It exists because a run costs real money at a real provider. Without a limit, one
person with a loop is a bill.
"""

from __future__ import annotations

import time
from collections import defaultdict, deque

from anyagent.observability import get_logger

log = get_logger("anyagent.api.ratelimit")


class SlidingWindowLimiter:
    """Allow N events per window, per key."""

    def __init__(self, *, limit: int, window_seconds: float) -> None:
        self._limit = limit
        self._window = window_seconds
        self._hits: dict[str, deque[float]] = defaultdict(deque)

    def check(self, key: str, *, record: bool = True) -> tuple[bool, float]:
        """Return whether the caller may proceed, and seconds until they may.

        ``record=False`` inspects without consuming budget, so a caller can be
        checked before an operation and charged only if it fails. Login uses
        this: a *successful* sign-in should not count toward a guessing limit,
        or a legitimate user who mistypes twice then succeeds is throttled for
        the same behaviour as an attacker.

        Expired entries are dropped on read rather than swept on a timer: the
        work is proportional to traffic, and an idle process does nothing.
        """
        now = time.monotonic()
        hits = self._hits[key]
        while hits and now - hits[0] > self._window:
            hits.popleft()

        if len(hits) >= self._limit:
            return False, self._window - (now - hits[0])

        if record:
            hits.append(now)
        return True, 0.0

    def record(self, key: str) -> None:
        """Charge one event against a key without checking first."""
        self._hits[key].append(time.monotonic())

    def prune(self, *, max_keys: int = 10_000) -> None:
        """Drop empty buckets so a long-lived process cannot grow without bound.

        Without this, every IP that ever called leaves a permanent entry — a slow
        memory leak that only shows up after weeks of uptime.
        """
        if len(self._hits) <= max_keys:
            return
        for key in [k for k, v in self._hits.items() if not v]:
            del self._hits[key]
