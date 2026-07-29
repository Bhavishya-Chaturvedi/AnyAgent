"""Gmail connector over IMAP and SMTP, authenticated with an app password.

An app password rather than OAuth: it needs no Google Cloud project, no consent
screen, no callback URL and no refresh lifecycle, and reaches the same mailbox.
It does require 2FA on the account, which is a fair trade.

``imaplib`` and ``smtplib`` are blocking, so every call runs in a worker thread.
Calling them directly on the event loop would stall the whole worker process —
including the lease heartbeat, which would get the run reaped mid-execution.
"""

from __future__ import annotations

import asyncio
import email
import imaplib
import smtplib
from email.header import decode_header, make_header
from email.message import EmailMessage
from email.utils import parsedate_to_datetime
from typing import Any

from anyagent.core.enums import SideEffectKind
from anyagent.core.ports.tool import ToolResult, ToolSpec
from anyagent.observability import get_logger

log = get_logger("anyagent.tools.gmail")

IMAP_HOST = "imap.gmail.com"
SMTP_HOST = "smtp.gmail.com"
SMTP_PORT = 587

#: Bodies are truncated here as well as in the registry. A single newsletter can
#: exceed a model's whole context window on its own.
MAX_BODY_CHARS = 4000


def _decode(raw: str | None) -> str:
    """Decode an RFC 2047 header. Real subjects are routinely encoded."""
    if not raw:
        return ""
    try:
        return str(make_header(decode_header(raw)))
    except (UnicodeDecodeError, LookupError, ValueError):
        return raw


def _plain_body(message: email.message.Message) -> str:
    """Extract the text body, preferring text/plain over HTML.

    Attachments are skipped rather than decoded: they are usually large, often
    binary, and never what the agent needs to read.
    """
    if not message.is_multipart():
        payload = message.get_payload(decode=True)
        return payload.decode(errors="replace") if isinstance(payload, bytes) else str(payload)

    for part in message.walk():
        if part.get_content_type() == "text/plain" and "attachment" not in str(
            part.get("Content-Disposition", "")
        ):
            payload = part.get_payload(decode=True)
            if isinstance(payload, bytes):
                return payload.decode(errors="replace")
    return "(no plain-text body)"


class GmailAccount:
    """Credentials plus the blocking IMAP/SMTP operations they authorise."""

    def __init__(self, address: str, app_password: str) -> None:
        self._address = address
        self._password = app_password

    @property
    def address(self) -> str:
        return self._address

    # --- blocking, always called via asyncio.to_thread ---------------------- #

    def _search(self, query: str, limit: int) -> list[dict[str, str]]:
        with imaplib.IMAP4_SSL(IMAP_HOST) as imap:
            imap.login(self._address, self._password)
            imap.select("INBOX", readonly=True)
            criteria = f'(TEXT "{query}")' if query else "ALL"
            _status, data = imap.search(None, criteria)
            ids = data[0].split()[-limit:] if data and data[0] else []

            results: list[dict[str, str]] = []
            for message_id in reversed(ids):
                _status, fetched = imap.fetch(message_id, "(RFC822.HEADER)")
                if not fetched or not isinstance(fetched[0], tuple):
                    continue
                headers = email.message_from_bytes(fetched[0][1])
                results.append(
                    {
                        "id": message_id.decode(),
                        "from": _decode(headers.get("From")),
                        "subject": _decode(headers.get("Subject")),
                        "date": headers.get("Date", ""),
                    }
                )
            return results

    def _read(self, message_id: str) -> dict[str, str]:
        with imaplib.IMAP4_SSL(IMAP_HOST) as imap:
            imap.login(self._address, self._password)
            imap.select("INBOX", readonly=True)
            _status, fetched = imap.fetch(message_id, "(RFC822)")
            if not fetched or not isinstance(fetched[0], tuple):
                raise LookupError(f"no message with id {message_id}")
            message = email.message_from_bytes(fetched[0][1])
            return {
                "from": _decode(message.get("From")),
                "to": _decode(message.get("To")),
                "subject": _decode(message.get("Subject")),
                "date": message.get("Date", ""),
                "body": _plain_body(message)[:MAX_BODY_CHARS],
            }

    def _send(self, to: str, subject: str, body: str) -> None:
        message = EmailMessage()
        message["From"] = self._address
        message["To"] = to
        message["Subject"] = subject
        message.set_content(body)

        with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=30) as smtp:
            smtp.starttls()
            smtp.login(self._address, self._password)
            smtp.send_message(message)


class GmailSearch:
    """Search the inbox."""

    spec = ToolSpec(
        name="gmail_search",
        description="Search the inbox and return matching message headers. "
        "Returns ids to pass to gmail_read.",
        parameters={
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Free text to match, or empty for the most recent.",
                },
                "limit": {"type": "integer", "description": "How many messages, max 25."},
            },
        },
        side_effect=SideEffectKind.READ_ONLY,
    )

    def __init__(self, account: GmailAccount) -> None:
        self._account = account

    async def execute(self, arguments: dict[str, Any]) -> ToolResult:
        query = str(arguments.get("query", "")).strip()
        limit = min(int(arguments.get("limit", 10)), 25)
        rows = await asyncio.to_thread(self._account._search, query, limit)
        if not rows:
            return ToolResult(tool_name=self.spec.name, ok=True, output="no matching messages")
        lines = [
            f"id={r['id']} | from: {r['from']} | subject: {r['subject']} | {r['date']}"
            for r in rows
        ]
        return ToolResult(tool_name=self.spec.name, ok=True, output="\n".join(lines))


class GmailRead:
    """Read one message in full."""

    spec = ToolSpec(
        name="gmail_read",
        description="Read the full body of one email by its id.",
        parameters={
            "type": "object",
            "properties": {
                "message_id": {"type": "string", "description": "Id from gmail_search."}
            },
            "required": ["message_id"],
        },
        side_effect=SideEffectKind.READ_ONLY,
    )

    def __init__(self, account: GmailAccount) -> None:
        self._account = account

    async def execute(self, arguments: dict[str, Any]) -> ToolResult:
        message = await asyncio.to_thread(
            self._account._read,
            str(arguments["message_id"]),
        )
        rendered = (
            f"From: {message['from']}\nTo: {message['to']}\n"
            f"Subject: {message['subject']}\nDate: {message['date']}\n\n{message['body']}"
        )
        return ToolResult(tool_name=self.spec.name, ok=True, output=rendered)


class GmailSend:
    """Send an email. Irreversible in the most literal sense available."""

    spec = ToolSpec(
        name="gmail_send",
        description="Send an email. Requires human approval.",
        parameters={
            "type": "object",
            "properties": {
                "to": {"type": "string", "description": "Recipient address."},
                "subject": {"type": "string"},
                "body": {"type": "string"},
            },
            "required": ["to", "subject", "body"],
        },
        side_effect=SideEffectKind.IRREVERSIBLE,
        approval_summary="Send an email",
    )

    def __init__(self, account: GmailAccount) -> None:
        self._account = account

    async def execute(self, arguments: dict[str, Any]) -> ToolResult:
        to = str(arguments["to"])
        await asyncio.to_thread(
            self._account._send,
            to,
            str(arguments["subject"]),
            str(arguments["body"]),
        )
        log.info("email_sent", to=to)
        return ToolResult(tool_name=self.spec.name, ok=True, output=f"sent to {to}")


def build_gmail_tools(address: str, app_password: str) -> list[Any]:
    account = GmailAccount(address, app_password)
    return [GmailSearch(account), GmailRead(account), GmailSend(account)]


__all__ = [
    "GmailAccount",
    "GmailRead",
    "GmailSearch",
    "GmailSend",
    "build_gmail_tools",
    "parsedate_to_datetime",
]
