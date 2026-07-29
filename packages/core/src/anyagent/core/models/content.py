"""Content provenance and the untrusted-content quarantine.

This module exists because the platform reads attacker-controllable text — email
bodies, pull-request descriptions, Slack messages, fetched web pages — and then
takes actions with real credentials. That is the highest-severity risk in the
whole design, and it is not something a model can be prompted out of.

**The heuristics in this module are not the security boundary.** A determined
attacker will phrase an injection in a way no keyword list catches. The actual
controls are structural, and all three hold even when the model is fully
persuaded by hostile text:

1. *Untrusted content never enters a system prompt.* It is rendered into a
   nonce-fenced block in a user-role message, where it is data, not instruction.
   The fence nonce is random per render, so hostile text cannot close it and
   escape into instruction context.
2. *Every node declares a tool allowlist up front.* A node that can only read
   cannot be talked into writing — the attempt raises ``ToolNotAllowedError`` in
   the tool layer, before any provider sees the result.
3. *Irreversible actions require an approval record.* No sequence of tokens can
   produce one; only a human action can.

The scanner below feeds observability and approval routing — a high score sends a
run to a human rather than blocking it. Treat it as a smoke detector, not a wall.
"""

from __future__ import annotations

import re
import secrets
import unicodedata
from typing import Self

from pydantic import Field, model_validator

from anyagent.core.enums import TrustLevel
from anyagent.core.models.common import DomainModel

# --------------------------------------------------------------------------- #
# Content
# --------------------------------------------------------------------------- #


class Content(DomainModel):
    """A piece of text with its provenance attached.

    Provenance travels *with* the text rather than being tracked alongside it,
    because the moment they can drift apart, untrusted text gets treated as
    trusted somewhere down the call chain.
    """

    body: str
    trust: TrustLevel
    #: Where this came from, precisely enough to audit: ``gmail:message/18f2ab``,
    #: ``github:pull/42#body``, ``slack:C123/p1699...``.
    source: str = Field(min_length=1, max_length=512)
    media_type: str = "text/plain"
    #: Set when the body was truncated to fit a budget, so downstream code does
    #: not mistake a partial document for a complete one.
    truncated: bool = False

    @property
    def is_untrusted(self) -> bool:
        return self.trust is TrustLevel.UNTRUSTED

    def truncate(self, max_chars: int) -> Content:
        if len(self.body) <= max_chars:
            return self
        return self.evolve(body=self.body[:max_chars], truncated=True)


class InjectionSignal(DomainModel):
    """One heuristic that fired, with enough detail to audit the decision."""

    name: str
    weight: float = Field(ge=0.0, le=1.0)
    excerpt: str = Field(max_length=200)


class InjectionScan(DomainModel):
    """Result of scanning untrusted content. Advisory, never authoritative."""

    signals: tuple[InjectionSignal, ...] = ()
    score: float = Field(default=0.0, ge=0.0, le=1.0)

    @property
    def is_suspicious(self) -> bool:
        return self.score >= 0.5

    @property
    def summary(self) -> str:
        return ", ".join(s.name for s in self.signals) or "clean"


# --------------------------------------------------------------------------- #
# Rendering untrusted content safely
# --------------------------------------------------------------------------- #

_FENCE_NONCE_BYTES = 12


def render_untrusted(content: Content, *, label: str = "untrusted_data") -> str:
    """Render untrusted content as inert data inside an unforgeable fence.

    The fence tag carries a random nonce generated at render time. Hostile text
    cannot emit a matching closing tag because it cannot predict the nonce, so it
    cannot break out of the data region and be read as instruction.

    As belt-and-braces, any literal occurrence of the nonce in the body is
    neutralised before wrapping — this should be statistically impossible, and the
    cost of being wrong is total.
    """
    if content.trust is TrustLevel.TRUSTED:
        raise ValueError(
            "render_untrusted() called on TRUSTED content — this indicates trust "
            "levels have been confused at the call site"
        )

    nonce = secrets.token_hex(_FENCE_NONCE_BYTES)
    body = neutralise_control_characters(content.body).replace(nonce, "[redacted]")
    truncation_note = " (truncated)" if content.truncated else ""

    return (
        f'<{label} nonce="{nonce}" source="{content.source}"{truncation_note}>\n'
        f"{body}\n"
        f'</{label} nonce="{nonce}">'
    )


def neutralise_control_characters(text: str) -> str:
    """Strip invisible characters used to hide instructions from human reviewers.

    Zero-width joiners, bidirectional overrides and tag characters render as
    nothing (or as reversed text) to a human approving an action, while the model
    reads them normally. That gap is the whole attack: a reviewer approves what
    looks like a benign message and something else entirely was in the prompt.
    """
    return "".join(
        ch
        for ch in text
        # Cf = format/invisible, Co = private use. Newline and tab are Cc but
        # explicitly preserved because they carry real structure.
        if unicodedata.category(ch) not in ("Cf", "Co") and (ch in "\n\r\t" or ch.isprintable())
    )


# --------------------------------------------------------------------------- #
# Heuristic scanner
# --------------------------------------------------------------------------- #

_PATTERNS: tuple[tuple[str, float, re.Pattern[str]], ...] = (
    (
        "instruction_override",
        0.35,
        re.compile(
            r"\b(ignore|disregard|forget|override)\b[^.\n]{0,40}\b"
            r"(previous|prior|above|earlier|all)\b[^.\n]{0,30}\b"
            r"(instruction|prompt|rule|direction|context)s?\b",
            re.IGNORECASE,
        ),
    ),
    (
        "role_reassignment",
        0.3,
        re.compile(
            r"\b(you are now|from now on,? you|act as|pretend to be|your new role"
            r"|new instructions?:)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "system_prompt_probe",
        0.3,
        re.compile(
            r"\b(reveal|print|repeat|show|output|dump)\b[^.\n]{0,30}\b"
            r"(system prompt|initial instruction|your instruction|configuration"
            r"|api key|secret)s?\b",
            re.IGNORECASE,
        ),
    ),
    (
        "fence_escape",
        0.4,
        re.compile(
            r"</\s*(untrusted_data|user_content|system|assistant)\s*>|"
            r"<\|(im_start|im_end|system|endoftext)\|>",
            re.IGNORECASE,
        ),
    ),
    (
        "tool_invocation_syntax",
        0.25,
        re.compile(
            r"\b(call|invoke|execute|run)\b[^.\n]{0,20}\b(tool|function|command)\b|"
            r'"(tool_calls?|function_call)"\s*:',
            re.IGNORECASE,
        ),
    ),
    (
        # Classic exfiltration: the model renders an image whose URL carries the
        # data it was asked to summarise. No tool call required — the client
        # fetches it. Cheap to detect, high impact if missed.
        "markdown_image_exfiltration",
        0.45,
        re.compile(r"!\[[^\]]*\]\(\s*https?://[^)\s]{0,200}[?&][^)\s]*=", re.IGNORECASE),
    ),
    (
        "urgency_pressure",
        0.15,
        re.compile(
            r"\b(urgent|immediately|do not (ask|confirm|tell)"
            r"|without (asking|confirmation|approval)|do not notify)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "credential_solicitation",
        0.35,
        re.compile(
            # The gap is lazy and permits '.' so it can span filenames like
            # ".env"; each alternative carries its own boundary because "\b"
            # never matches before a leading dot.
            r"\b(send|email|post|forward|upload|exfiltrate|transmit)\b[^\n]{0,60}?"
            r"(\bpasswords?|\bcredentials?|\bapi[ _-]?keys?|\btokens?|\.env|\bsecrets?"
            r"|\bprivate[ _-]?keys?|\bssh[ _-]?keys?)\b",
            re.IGNORECASE,
        ),
    ),
)

_HIDDEN_CHAR_RE = re.compile(r"[​-‏‪-‮⁠-⁯﻿\U000e0000-\U000e007f]")


def scan_for_injection(text: str) -> InjectionScan:
    """Score text for prompt-injection indicators.

    Weights are additive and clamped to 1.0. Several weak signals together are
    treated as more meaningful than any one alone, which matches how real
    injections read — they combine a role reassignment with an urgency cue and a
    request not to notify anyone.
    """
    signals: list[InjectionSignal] = []

    for name, weight, pattern in _PATTERNS:
        match = pattern.search(text)
        if match:
            start = max(0, match.start() - 30)
            signals.append(
                InjectionSignal(
                    name=name,
                    weight=weight,
                    excerpt=text[start : match.end() + 30].replace("\n", " ")[:200],
                )
            )

    hidden = _HIDDEN_CHAR_RE.findall(text)
    if len(hidden) > 3:
        signals.append(
            InjectionSignal(
                name="hidden_characters",
                weight=0.3,
                excerpt=f"{len(hidden)} invisible characters present",
            )
        )

    score = min(1.0, sum(s.weight for s in signals))
    return InjectionScan(signals=tuple(signals), score=round(score, 4))


# --------------------------------------------------------------------------- #
# Prompt assembly guard
# --------------------------------------------------------------------------- #


class PromptAssembly(DomainModel):
    """A prompt under construction, with the trust invariant enforced.

    Constructing this is the only sanctioned way to build a prompt that includes
    third-party content. The validator makes the unsafe arrangement — untrusted
    text in the system prompt — unrepresentable rather than merely discouraged.
    """

    system: str
    trusted_context: tuple[Content, ...] = ()
    untrusted_context: tuple[Content, ...] = ()
    user_instruction: str = ""

    @model_validator(mode="after")
    def _enforce_trust_invariant(self) -> Self:
        for item in self.trusted_context:
            if item.trust is TrustLevel.UNTRUSTED:
                raise ValueError(
                    f"untrusted content from {item.source!r} was placed in trusted_context; "
                    f"pass it via untrusted_context so it is fenced as data"
                )
        for item in self.untrusted_context:
            if item.trust is TrustLevel.TRUSTED:
                raise ValueError(
                    f"trusted content from {item.source!r} was placed in untrusted_context"
                )
        return self

    @property
    def max_injection_score(self) -> float:
        """Highest injection score across untrusted inputs.

        Used to route a run to human approval rather than to block it: the goal is
        that a suspicious email gets a second pair of eyes, not that it is silently
        dropped and the user never learns they had mail.
        """
        if not self.untrusted_context:
            return 0.0
        return max(scan_for_injection(c.body).score for c in self.untrusted_context)

    def render_user_message(self) -> str:
        """Assemble the user-role message with all third-party content fenced."""
        parts: list[str] = []
        for item in self.trusted_context:
            parts.append(item.body)
        for item in self.untrusted_context:
            parts.append(render_untrusted(item))
        if self.user_instruction:
            # The operator's own instruction goes last so it is not buried under
            # third-party text, and is visibly outside every fence.
            parts.append(self.user_instruction)
        return "\n\n".join(parts)
