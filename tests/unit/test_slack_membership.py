"""Slack channel membership handling.

Slack refuses both reads and posts with ``not_in_channel`` for a channel the bot
has not joined — including channels it can list. The failure therefore surfaces
only at read or send time and reads like a scope problem, which is exactly the
kind of error that costs an hour to diagnose.

These tests pin the recovery: try to join, retry once, and otherwise fail with a
message that names the two things a human can actually do about it.
"""

from __future__ import annotations

from typing import Any

import pytest

from anyagent.tools.slack import NotInChannelError, _call_in_channel

#: CI selects by marker. An unmarked test is silently skipped there while
#: passing locally, which is worse than one that fails.
pytestmark = pytest.mark.unit


class FakeSlack:
    """Scripts one reply per method call, in order."""

    def __init__(self, replies: dict[str, list[Any]]) -> None:
        self._replies = {k: list(v) for k, v in replies.items()}
        self.calls: list[str] = []

    async def call(self, method: str, **params: Any) -> dict[str, Any]:
        del params
        self.calls.append(method)
        reply = self._replies[method].pop(0)
        if isinstance(reply, Exception):
            raise reply
        return dict(reply)


def _refused(error: str) -> RuntimeError:
    return RuntimeError(f"slack conversations.history failed: {error}")


@pytest.mark.asyncio
async def test_a_normal_call_passes_straight_through() -> None:
    client = FakeSlack({"conversations.history": [{"ok": True, "messages": []}]})

    await _call_in_channel(client, "conversations.history", channel="C1")  # type: ignore[arg-type]

    # No speculative join: the overwhelmingly common path must cost one request.
    assert client.calls == ["conversations.history"]


@pytest.mark.asyncio
async def test_it_joins_and_retries_when_the_bot_is_not_a_member() -> None:
    client = FakeSlack(
        {
            "conversations.history": [_refused("not_in_channel"), {"ok": True, "messages": []}],
            "conversations.join": [{"ok": True}],
        }
    )

    result = await _call_in_channel(client, "conversations.history", channel="C1")  # type: ignore[arg-type]

    assert result == {"ok": True, "messages": []}
    assert client.calls == ["conversations.history", "conversations.join", "conversations.history"]


@pytest.mark.asyncio
async def test_a_refused_join_explains_both_ways_out() -> None:
    client = FakeSlack(
        {
            "conversations.history": [_refused("not_in_channel")],
            "conversations.join": [RuntimeError("slack conversations.join failed: missing_scope")],
        }
    )

    with pytest.raises(NotInChannelError) as caught:
        await _call_in_channel(client, "conversations.history", channel="C1")  # type: ignore[arg-type]

    message = str(caught.value)
    # An accurate error that gives no remedy still leaves the user stuck, and
    # the underlying Slack error ("missing_scope") names neither option.
    assert "/invite" in message
    assert "channels:join" in message
    assert "missing_scope" in message


@pytest.mark.asyncio
async def test_unrelated_failures_are_not_treated_as_membership_problems() -> None:
    client = FakeSlack({"conversations.history": [_refused("invalid_auth")]})

    # Joining in response to a bad token would hide the real cause behind a
    # second, more confusing error.
    with pytest.raises(RuntimeError, match="invalid_auth"):
        await _call_in_channel(client, "conversations.history", channel="C1")  # type: ignore[arg-type]

    assert "conversations.join" not in client.calls
