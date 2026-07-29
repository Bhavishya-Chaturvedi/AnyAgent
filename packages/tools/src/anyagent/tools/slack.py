"""Slack connector, authenticated with a bot token.

A bot token (``xoxb-``) rather than the OAuth install flow: for a single operator
there is no second workspace to authorise, and OAuth would add a consent screen, a
callback URL and a refresh lifecycle to reach the same API.

Required scopes: ``channels:read``, ``channels:history``, ``chat:write``. Grant no
more — the token is the blast radius if anything here is ever compromised.
"""

from __future__ import annotations

from typing import Any

import httpx

from anyagent.core.enums import SideEffectKind
from anyagent.core.ports.tool import ToolResult, ToolSpec

API = "https://slack.com/api"


class SlackClient:
    """Thin async client. One connection pool shared by all Slack tools."""

    def __init__(self, bot_token: str, *, timeout: float = 20.0) -> None:
        self._client = httpx.AsyncClient(
            base_url=API,
            timeout=timeout,
            headers={"Authorization": f"Bearer {bot_token}"},
        )

    async def call(self, method: str, **params: Any) -> dict[str, Any]:
        """Call a Web API method.

        Slack returns HTTP 200 with ``{"ok": false, "error": ...}`` for logical
        failures, so the status code alone says nothing. Checking ``ok`` is what
        turns "invalid_auth" into a real error instead of a silent empty result.
        """
        response = await self._client.post(f"/{method}", data=params)
        response.raise_for_status()
        body: dict[str, Any] = response.json()
        if not body.get("ok"):
            raise RuntimeError(f"slack {method} failed: {body.get('error', 'unknown')}")
        return body

    async def aclose(self) -> None:
        await self._client.aclose()


class NotInChannelError(RuntimeError):
    """The bot is not a member of the channel and could not join it.

    Distinct from a generic Slack error because the fix is a specific human
    action, and the agent should relay it rather than retrying.
    """


async def _call_in_channel(client: SlackClient, method: str, **params: Any) -> dict[str, Any]:
    """Call a channel-scoped method, joining the channel first if Slack insists.

    Slack refuses both ``conversations.history`` and ``chat.postMessage`` with
    ``not_in_channel`` for a channel the bot has not joined — even one it can
    see in ``conversations.list``. It therefore looks like a permission bug at
    read time rather than a missing membership, which is why it is handled in
    one place with an explicit remedy.

    Joining is attempted here rather than left to the user because otherwise
    every channel needs a manual invite before the agent can do anything. It is
    a deliberate, narrow exception to the read-only boundary: a join is visible
    in the channel, so it is not literally side-effect free, but it discloses
    nothing and cannot be used to say anything.

    ``conversations.join`` works only on public channels and only with the
    ``channels:join`` scope, so anything else still needs a human invite.
    """
    try:
        return await client.call(method, **params)
    except RuntimeError as exc:
        if "not_in_channel" not in str(exc):
            raise

    try:
        await client.call("conversations.join", channel=params["channel"])
    except RuntimeError as join_failed:
        raise NotInChannelError(
            f"the bot is not in this channel and could not join it ({join_failed}). "
            f"Fix it either way: invite the bot from inside the channel with "
            f"'/invite @<bot-name>', or grant the app the 'channels:join' scope and "
            f"reinstall it so it can join public channels itself. Private channels "
            f"always require the invite."
        ) from join_failed

    return await client.call(method, **params)


class SlackListChannels:
    """List channels the bot can see."""

    spec = ToolSpec(
        name="slack_list_channels",
        description="List Slack channels the bot has access to. Use this to find "
        "a channel id before reading or posting.",
        parameters={"type": "object", "properties": {}},
        side_effect=SideEffectKind.READ_ONLY,
    )

    def __init__(self, client: SlackClient) -> None:
        self._client = client

    async def execute(self, arguments: dict[str, Any]) -> ToolResult:
        del arguments
        body = await self._client.call(
            "conversations.list", types="public_channel,private_channel", limit=100
        )
        lines = [
            f"#{c['name']} (id={c['id']})"
            for c in body.get("channels", [])
            if not c.get("is_archived")
        ]
        return ToolResult(
            tool_name=self.spec.name,
            ok=True,
            output="\n".join(lines) or "no channels visible to the bot",
        )


class SlackReadChannel:
    """Read recent messages from a channel."""

    spec = ToolSpec(
        name="slack_read_channel",
        description="Read the most recent messages in a Slack channel.",
        parameters={
            "type": "object",
            "properties": {
                "channel": {
                    "type": "string",
                    "description": "Channel id (e.g. C0123ABCD) or name without '#'.",
                },
                "limit": {"type": "integer", "description": "How many messages, max 50."},
            },
            "required": ["channel"],
        },
        side_effect=SideEffectKind.READ_ONLY,
    )

    def __init__(self, client: SlackClient) -> None:
        self._client = client

    async def execute(self, arguments: dict[str, Any]) -> ToolResult:
        channel = str(arguments["channel"]).lstrip("#")
        limit = min(int(arguments.get("limit", 20)), 50)

        # Accept a name as well as an id: models reliably produce "#general"
        # rather than "C0123ABCD", and failing on that is a pointless round trip.
        if not channel.startswith("C"):
            listing = await self._client.call(
                "conversations.list", types="public_channel,private_channel", limit=200
            )
            match = next((c for c in listing.get("channels", []) if c["name"] == channel), None)
            if match is None:
                return ToolResult(
                    tool_name=self.spec.name, ok=False, error=f"no channel named {channel!r}"
                )
            channel = match["id"]

        try:
            body = await _call_in_channel(
                self._client, "conversations.history", channel=channel, limit=limit
            )
        except NotInChannelError as exc:
            return ToolResult(tool_name=self.spec.name, ok=False, error=str(exc))

        lines = [
            f"[{m.get('user', 'unknown')}] {m.get('text', '')}"
            for m in reversed(body.get("messages", []))
        ]
        return ToolResult(
            tool_name=self.spec.name, ok=True, output="\n".join(lines) or "(no messages)"
        )


class SlackPostMessage:
    """Post a message. Irreversible — other people see it immediately."""

    spec = ToolSpec(
        name="slack_post_message",
        description="Post a message to a Slack channel. Requires human approval.",
        parameters={
            "type": "object",
            "properties": {
                "channel": {"type": "string", "description": "Channel id or name without '#'."},
                "text": {"type": "string", "description": "Message body."},
            },
            "required": ["channel", "text"],
        },
        # Slack messages can be deleted, but a notification has already fired on
        # every device in the channel. Treating this as reversible would be a lie.
        side_effect=SideEffectKind.IRREVERSIBLE,
        approval_summary="Post a message to Slack",
    )

    def __init__(self, client: SlackClient) -> None:
        self._client = client

    async def execute(self, arguments: dict[str, Any]) -> ToolResult:
        channel = str(arguments["channel"]).lstrip("#")
        try:
            body = await _call_in_channel(
                self._client, "chat.postMessage", channel=channel, text=str(arguments["text"])
            )
        except NotInChannelError as exc:
            # Reported rather than raised: the user approved this send, so the
            # reason it did not happen has to reach them as a result, not as a
            # worker traceback they never see.
            return ToolResult(tool_name=self.spec.name, ok=False, error=str(exc))

        return ToolResult(
            tool_name=self.spec.name,
            ok=True,
            output=f"posted to {body.get('channel')} at ts={body.get('ts')}",
        )


def build_slack_tools(bot_token: str) -> tuple[SlackClient, list[Any]]:
    """Construct the Slack toolset and the client that owns its connection pool."""
    client = SlackClient(bot_token)
    return client, [
        SlackListChannels(client),
        SlackReadChannel(client),
        SlackPostMessage(client),
    ]
