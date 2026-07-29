"""The error hierarchy.

Two design rules make this more than a list of exception classes:

1. **Every error declares whether it is retryable.** The retry service must never
   guess. Retrying a ``BudgetExceededError`` burns budget; retrying a
   ``ProviderUnavailableError`` is exactly right. Encoding this on the exception
   keeps the decision next to the knowledge, instead of in a growing ``isinstance``
   ladder in the orchestrator.

2. **Every error exposes a low-cardinality ``signature``.** The failure-pattern
   table (learning mechanism 2) maps ``error_signature -> remediation``. That only
   works if signatures are stable and bounded — so signatures carry a class name
   and an optional coarse subject (``"RateLimited:nvidia"``), never a run id, a
   URL or an interpolated message.
"""

from __future__ import annotations

from typing import Any, ClassVar, Self


class AnyagentError(Exception):
    """Root of every error this system raises deliberately.

    Anything escaping that is *not* an ``AnyagentError`` is a bug, and is treated
    as such: logged with a stack trace and surfaced as an internal error rather
    than retried.
    """

    #: Whether a retry could plausibly succeed with no other change.
    retryable: ClassVar[bool] = False
    #: Whether this represents a caller mistake (4xx) rather than a system fault (5xx).
    client_fault: ClassVar[bool] = False

    def __init__(
        self,
        message: str,
        *,
        subject: str | None = None,
        context: dict[str, Any] | None = None,
        retry_after_seconds: float | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        #: Coarse subject for the signature — a provider name, plugin name or node id.
        self.subject = subject
        #: Structured detail for logs. Must never contain secrets or raw user content.
        self.context = context or {}
        #: Honoured by the retry service when present (e.g. a Retry-After header).
        self.retry_after_seconds = retry_after_seconds

    @property
    def signature(self) -> str:
        """Stable, low-cardinality key for the failure-pattern table."""
        base = type(self).__name__.removesuffix("Error")
        return f"{base}:{self.subject}" if self.subject else base

    def with_context(self, **fields: Any) -> Self:
        """Attach detail as the error propagates, without losing the original type."""
        self.context.update(fields)
        return self

    def __repr__(self) -> str:
        return f"{type(self).__name__}({self.message!r}, subject={self.subject!r})"


# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #


class ConfigurationError(AnyagentError):
    """Invalid or missing configuration. Never retryable — fail fast at startup."""


# --------------------------------------------------------------------------- #
# Domain
# --------------------------------------------------------------------------- #


class DomainError(AnyagentError):
    client_fault = True


class ValidationError(DomainError):
    """Input failed schema or invariant validation."""


class NotFoundError(DomainError):
    """A referenced entity does not exist."""


class ConflictError(DomainError):
    """Optimistic concurrency or uniqueness conflict."""


class StateTransitionError(DomainError):
    """An illegal state machine transition was attempted.

    Raised rather than silently permitted: a run moving from ``SUCCEEDED`` back to
    ``RUNNING`` means something is badly wrong, and hiding it would corrupt history.
    """


# --------------------------------------------------------------------------- #
# Execution
# --------------------------------------------------------------------------- #


class ExecutionError(AnyagentError):
    """Raised while executing a graph node."""


class NodeExecutionError(ExecutionError):
    retryable = True


class NodeTimeoutError(ExecutionError):
    """A node exceeded its configured deadline."""

    retryable = True


class RunTimeoutError(ExecutionError):
    """The whole run exceeded its deadline. Not retryable — the budget is spent."""


class CancelledError(ExecutionError):
    """Cooperative cancellation was observed at a checkpoint boundary."""


class LeaseLostError(ExecutionError):
    """This worker no longer holds the lease on the work item.

    Almost always means the worker stalled long enough for the reaper to reclaim
    the item. The correct response is to abandon the work *without* writing —
    another worker now owns it, and writing anyway would corrupt state.
    """


class DeadlineExceededError(ExecutionError):
    retryable = True


# --------------------------------------------------------------------------- #
# Policy — deliberate refusals. Never retryable: the answer will not change.
# --------------------------------------------------------------------------- #


class PolicyError(AnyagentError):
    client_fault = True


class BudgetExceededError(PolicyError):
    """A pre-flight token or cost ceiling would be breached.

    Raised *before* the provider call, not after. The run is parked for a human
    decision rather than failed, because the work so far is still valuable.
    """


class ToolNotAllowedError(PolicyError):
    """A node attempted a tool outside its declared allowlist.

    This is the primary containment boundary for prompt injection: even if a model
    is fully persuaded by hostile content, it cannot reach a tool the node did not
    declare up front.
    """


class ApprovalRequiredError(PolicyError):
    """An irreversible action was attempted without an approval record."""


class CircuitOpenError(PolicyError):
    """A circuit breaker is open for this provider or plugin."""

    retryable = True


class LoopDetectedError(PolicyError):
    """A node-visit ceiling, run depth limit or trigger cycle was hit."""


# --------------------------------------------------------------------------- #
# Providers
# --------------------------------------------------------------------------- #


class ProviderError(AnyagentError):
    pass


class ProviderUnavailableError(ProviderError):
    retryable = True


class ProviderRateLimitedError(ProviderError):
    retryable = True


class ProviderAuthError(ProviderError):
    """Credentials rejected. Retrying with the same key cannot help."""


class ProviderResponseError(ProviderError):
    """The provider returned a response we could not parse or validate."""

    retryable = True


class ContextWindowExceededError(ProviderError):
    """The assembled prompt does not fit.

    Retrying unchanged is pointless, but this is recoverable by the context
    strategy (compaction, summarisation, dropping low-value memory), so it is
    caught by the agent runtime rather than the retry service.
    """


# --------------------------------------------------------------------------- #
# Plugins and ingress
# --------------------------------------------------------------------------- #


class PluginError(AnyagentError):
    pass


class IngressError(PluginError):
    retryable = True


class WebhookVerificationError(PluginError):
    """Signature, timestamp or replay-window check failed on an inbound webhook.

    Because the receiver is publicly reachable, this is an expected steady-state
    event (scanners), not an anomaly. Logged at warning, counted, never retried.
    """

    client_fault = True


class CredentialError(PluginError):
    """A stored credential is missing, expired or failed to refresh."""


class SideEffectConflictError(PluginError):
    """An idempotency key was already consumed by a prior attempt.

    Not a failure: this is the exactly-once guarantee doing its job. Callers treat
    it as "already done" and continue.
    """


# --------------------------------------------------------------------------- #
# Security
# --------------------------------------------------------------------------- #


class SecurityError(AnyagentError):
    pass


class UnauthorizedError(SecurityError):
    client_fault = True


class ForbiddenError(SecurityError):
    client_fault = True


class PromptInjectionSuspectedError(SecurityError):
    """Untrusted content tripped an injection heuristic.

    Never auto-retried and never silently dropped — it is routed to a human,
    because a false negative here means an attacker steering a tool call.
    """
