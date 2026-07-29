"""Connector doctor: prove the credentials work, without involving a model.

    docker compose -f deploy/compose.yaml exec worker python -m anyagent.tools.doctor

Tool calling needs a real LLM, but the connectors do not — they are ordinary API
clients. This exercises the exact code paths the agent uses, so a failure here is
a credential or a parsing bug rather than anything to do with prompting.

**Read-only.** It never invokes an irreversible tool. A diagnostic that sends mail
to prove mail can be sent is not a diagnostic.
"""

from __future__ import annotations

import asyncio
import logging
import sys
from typing import Any

from anyagent.core.config import get_settings
from anyagent.core.enums import SideEffectKind
from anyagent.core.ids import NodeId, new_run_id
from anyagent.core.ports.tool import ToolContext
from anyagent.tools import build_registry

OK = "  ok  "
FAIL = " FAIL "
SKIP = " skip "
WARN = " warn "

#: Known failures mapped to the actual fix. A doctor that prints a stack trace has
#: told you something broke; one that prints the remedy has told you what to do.
REMEDIES: tuple[tuple[str, str], ...] = (
    (
        "application-specific password required",
        "That is the account password. Gmail needs an *app password*:\n"
        "          1. Turn on 2-Step Verification\n"
        "          2. https://myaccount.google.com/apppasswords -> generate for 'Mail'\n"
        "          3. Put the 16-character value in ANYAGENT_CONNECTORS__GMAIL_APP_PASSWORD",
    ),
    (
        "invalid credentials",
        "Wrong address or app password. Check ANYAGENT_CONNECTORS__GMAIL_ADDRESS is the\n"
        "          full address, and regenerate the app password if unsure.",
    ),
    (
        "invalid_auth",
        "The Slack token was rejected. It must be the *Bot User* OAuth token (starts\n"
        "          xoxb-), taken from OAuth & Permissions AFTER clicking Install to Workspace.\n"
        "          A signing secret or app-level token (xapp-) will not work here.",
    ),
    (
        "missing_scope",
        "The Slack bot is missing a scope. Add channels:read, channels:history and\n"
        "          chat:write under Bot Token Scopes, then REINSTALL the app — scope changes\n"
        "          do not apply until reinstall.",
    ),
    (
        "not_in_channel",
        "The bot is not in that channel. Invite it:  /invite @yourbotname",
    ),
    (
        "bad credentials",
        "The GitHub token was rejected. Generate a new one at\n"
        "          https://github.com/settings/tokens with the 'repo' scope.",
    ),
)


def line(status: str, label: str, detail: str = "") -> None:
    sys.stdout.write(f"[{status}] {label}{'  ' + detail if detail else ''}\n")


def remedy(message: str) -> None:
    """Print the fix for a known failure, if we recognise it."""
    lowered = message.lower()
    for marker, advice in REMEDIES:
        if marker in lowered:
            sys.stdout.write(f"         -> {advice}\n")
            return
    sys.stdout.write("         -> unrecognised failure; the message above is verbatim\n")


async def _try(label: str, coro: Any) -> Any:
    try:
        result = await coro
    except Exception as exc:  # noqa: BLE001 — a doctor reports failures, never raises
        line(FAIL, label, str(exc)[:200])
        remedy(str(exc))
        return None
    return result


def _report(label: str, result: Any) -> bool:
    """Report a ToolResult. Tools return failures rather than raising."""
    if result is None:
        return False
    if not result.ok:
        line(FAIL, label, (result.error or "unknown")[:200])
        remedy(result.error or "")
        return False
    return True


async def main() -> int:
    # A diagnostic should print a report, not an application log. The library
    # loggers would otherwise interleave stack traces with the findings.
    logging.disable(logging.WARNING)

    settings = get_settings()
    connectors = settings.connectors

    sys.stdout.write("\n=== provider ===\n")
    resolved = settings.providers.resolve()
    if resolved.usable:
        key_length = len(resolved.api_key.get_secret_value())
        line(OK, "provider", f"{resolved.name} -> {resolved.model}")
        line(OK, "api key", f"{key_length} chars, base_url={resolved.base_url}")
        if key_length < 20:
            line(
                WARN,
                "key length",
                "suspiciously short — check deploy/.env for a duplicate line "
                "overwriting the real value",
            )
    else:
        line(
            SKIP,
            "provider",
            f"{resolved.name} has no key — the worker falls back to echo, which cannot call tools",
        )

    sys.stdout.write("\n=== connectors ===\n")
    if not connectors.enabled:
        line(FAIL, "none configured", "add tokens to deploy/.env")
        return 1

    registry, closeables = build_registry(
        slack_bot_token=connectors.slack_bot_token.get_secret_value(),
        gmail_address=connectors.gmail_address,
        gmail_app_password=connectors.gmail_app_password.get_secret_value(),
        github_token=connectors.github_token.get_secret_value(),
    )
    line(
        OK,
        "registered",
        f"{len(registry.all_names)} tools: {', '.join(sorted(registry.all_names))}",
    )

    # Read-only allowlist. The doctor cannot send anything even by mistake,
    # because the registry refuses tools that are not in this set.
    read_only = frozenset(
        name
        for name in registry.all_names
        if registry.get(name).spec.side_effect is not SideEffectKind.IRREVERSIBLE
    )
    context = ToolContext(run_id=new_run_id(), node_id=NodeId("doctor"), allowed_tools=read_only)
    failures = 0

    try:
        if "gmail_search" in registry.all_names:
            sys.stdout.write("\n--- gmail ---\n")
            # Google app passwords are exactly 16 characters, usually shown in
            # four spaced groups. Anything else is almost certainly the account
            # password, and checking costs nothing.
            secret = connectors.gmail_app_password.get_secret_value().replace(" ", "")
            if len(secret) != 16:
                line(
                    WARN,
                    "app password shape",
                    f"{len(secret)} chars after removing spaces; app passwords are exactly 16",
                )

            result = await _try(
                "gmail_search",
                registry.invoke("gmail_search", {"query": "", "limit": 3}, context),
            )
            if not _report("gmail_search", result):
                failures += 1
            else:
                line(OK, "gmail_search", f"{connectors.gmail_address}")
                for row in result.output.splitlines()[:3]:
                    sys.stdout.write(f"        {row[:110]}\n")

                first_id = next(
                    (
                        r.split("id=")[1].split(" ")[0]
                        for r in result.output.splitlines()
                        if r.startswith("id=")
                    ),
                    None,
                )
                if first_id:
                    read = await _try(
                        "gmail_read",
                        registry.invoke("gmail_read", {"message_id": first_id}, context),
                    )
                    if read is not None and read.ok:
                        line(OK, "gmail_read", f"{len(read.output)} chars from message {first_id}")
                    else:
                        failures += 1

        if "github_list_pull_requests" in registry.all_names:
            sys.stdout.write("\n--- github ---\n")
            from anyagent.tools.github import GitHubClient

            client = GitHubClient(connectors.github_token.get_secret_value())
            try:
                user = await _try("github token", client.get("/user"))
                if user is None:
                    failures += 1
                else:
                    line(OK, "github token", f"authenticated as {user['login']}")
                    repos = await _try(
                        "github repos", client.get("/user/repos", per_page=5, sort="updated")
                    )
                    if repos:
                        names = [r["full_name"] for r in repos]
                        line(OK, "repos visible", ", ".join(names[:5]))
                        probe = await _try(
                            "github_list_pull_requests",
                            registry.invoke(
                                "github_list_pull_requests", {"repo": names[0]}, context
                            ),
                        )
                        if probe is not None and probe.ok:
                            first = probe.output.splitlines()[0][:100]
                            line(OK, "github_list_pull_requests", f"{names[0]} -> {first}")
                        else:
                            failures += 1
                    else:
                        line(SKIP, "repos visible", "token sees no repositories")
            finally:
                await client.aclose()

        if "slack_list_channels" in registry.all_names:
            sys.stdout.write("\n--- slack ---\n")
            token = connectors.slack_bot_token.get_secret_value()
            if not token.startswith("xoxb-"):
                line(
                    WARN,
                    "token shape",
                    f"starts {token[:5]!r} — a bot token starts 'xoxb-'. "
                    f"'xapp-' is an app-level token and 'xoxp-' is a user token.",
                )

            result = await _try(
                "slack_list_channels", registry.invoke("slack_list_channels", {}, context)
            )
            if not _report("slack_list_channels", result):
                failures += 1
            else:
                channels = result.output.splitlines()
                line(OK, "slack_list_channels", f"{len(channels)} channels")
                for row in channels[:5]:
                    sys.stdout.write(f"        {row[:110]}\n")

        # The containment gate, demonstrated rather than asserted: the doctor's
        # context permits only read-only tools, so a write is refused here exactly
        # as it would be for a model that had been talked into attempting one.
        sys.stdout.write("\n=== containment ===\n")
        writers = sorted(registry.all_names - read_only)
        if writers:
            from anyagent.core.errors import ToolNotAllowedError

            try:
                await registry.invoke(writers[0], {}, context)
                line(FAIL, "write refused", f"{writers[0]} executed — the gate is broken")
                failures += 1
            except ToolNotAllowedError:
                line(OK, "write refused", f"{writers[0]} blocked by the allowlist")
            except Exception as exc:  # noqa: BLE001
                line(FAIL, "write refused", f"unexpected {type(exc).__name__}: {exc}")
                failures += 1
    finally:
        for closeable in closeables:
            aclose = getattr(closeable, "aclose", None)
            if aclose is not None:
                await aclose()

    sys.stdout.write(
        "\n" + ("all checks passed\n" if not failures else f"{failures} check(s) failed\n")
    )
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
