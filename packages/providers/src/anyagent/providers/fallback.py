"""Provider failover.

Free model tiers are aggressively rate limited — the one this project defaults to
returns ``ResourceExhausted: Worker local total request limit reached`` under very
ordinary load, because a four-agent pipeline needs four or more calls per run.

A single provider therefore turns a normal demo into a failed run. This tries
each configured provider in order and only gives up when all of them refuse.

Failover happens **only on retryable errors**. An authentication failure or a
malformed request will fail identically everywhere, so trying three providers
would just take three times as long to deliver the same error — and would spend
three times the quota discovering it.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from anyagent.core.errors import ProviderError
from anyagent.observability import get_logger

if TYPE_CHECKING:
    from collections.abc import Sequence

    from anyagent.core.models.llm import LLMRequest, LLMResponse

log = get_logger("anyagent.providers.fallback")


class FallbackProvider:
    """Tries providers in order until one answers."""

    def __init__(self, providers: Sequence[tuple[Any, str]]) -> None:
        """``providers`` is ordered ``(provider, model)`` pairs, best first."""
        if not providers:
            raise ValueError("a fallback chain needs at least one provider")
        self._chain = list(providers)

    @property
    def name(self) -> str:
        """The primary's name. Telemetry records the provider that actually
        answered, taken from the response, so a fallback is visible in the data
        rather than hidden behind this label."""
        return str(getattr(self._chain[0][0], "name", "unknown"))

    async def complete(self, request: LLMRequest) -> LLMResponse:
        last: ProviderError | None = None

        for index, (provider, model) in enumerate(self._chain):
            try:
                # Each link may use a different model, so the request is retargeted
                # rather than passed through unchanged.
                response: LLMResponse = await provider.complete(request.evolve(model=model))
                return response
            except ProviderError as exc:
                if not exc.retryable:
                    # Auth failures and malformed requests fail the same way
                    # everywhere. Trying the rest wastes quota to learn nothing.
                    raise
                last = exc
                remaining = len(self._chain) - index - 1
                log.warning(
                    "provider_failed_over",
                    failed=getattr(provider, "name", "unknown"),
                    model=model,
                    remaining=remaining,
                    signature=exc.signature,
                )
                if remaining == 0:
                    break

        assert last is not None  # noqa: S101 — the loop cannot exit without setting it
        raise last

    async def aclose(self) -> None:
        for provider, _ in self._chain:
            close = getattr(provider, "aclose", None)
            if close is not None:
                await close()
