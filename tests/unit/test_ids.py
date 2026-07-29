"""UUIDv7 generation.

Ordering is not cosmetic here: these ids are used as pagination cursors and as
the physical insert order for the high-volume append-only tables. If monotonicity
breaks under a clock step or a same-millisecond burst, pagination silently skips
rows — a bug that looks like data loss and is nearly impossible to reproduce.
"""

from __future__ import annotations

import threading
from datetime import UTC, datetime

import pytest

from anyagent.core.ids import new_correlation_id, new_run_id, timestamp_of, uuid7

pytestmark = pytest.mark.unit


def test_uuid7_has_correct_version_and_variant() -> None:
    value = uuid7()
    assert value.version == 7
    # RFC 9562 variant bits are 0b10.
    assert (value.int >> 62) & 0b11 == 0b10


def test_uuid7_embeds_creation_time() -> None:
    before = datetime.now(UTC)
    value = uuid7()
    after = datetime.now(UTC)

    recovered = timestamp_of(value)
    # The embedded timestamp is millisecond-truncated, so allow the boundary.
    assert before.timestamp() - 0.001 <= recovered.timestamp() <= after.timestamp() + 0.001


def test_timestamp_of_rejects_non_v7() -> None:
    import uuid

    with pytest.raises(ValueError, match="not a UUIDv7"):
        timestamp_of(uuid.uuid4())


def test_uuid7_is_monotonic_across_a_same_millisecond_burst() -> None:
    # Far more than the 12-bit sub-millisecond counter can hold, forcing the
    # generator to borrow from the next millisecond. It must stay ordered anyway.
    values = [uuid7() for _ in range(20_000)]
    assert values == sorted(values)
    assert len(set(values)) == len(values)


def test_uuid7_is_monotonic_and_unique_under_concurrency() -> None:
    """Threads share the counter, so this is where a missing lock would show."""
    results: list[list[object]] = []
    lock = threading.Lock()

    def worker() -> None:
        batch = [uuid7() for _ in range(2000)]
        with lock:
            results.append(list(batch))

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    everything = [value for batch in results for value in batch]
    assert len(set(everything)) == len(everything), "concurrent generation produced a collision"
    # Each thread's own sequence must still be internally ordered.
    for batch in results:
        assert batch == sorted(batch)  # type: ignore[type-var]


def test_typed_id_factories_produce_distinct_values() -> None:
    assert new_run_id() != new_run_id()


def test_correlation_id_is_a_bare_hex_string() -> None:
    value = new_correlation_id()
    assert len(value) == 32
    assert all(ch in "0123456789abcdef" for ch in value)
