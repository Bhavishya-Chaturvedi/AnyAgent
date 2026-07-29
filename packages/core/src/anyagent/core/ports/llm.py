"""The LLM provider port.

Every provider adapter implements this and nothing more. The contract is
deliberately narrow: switching primary provider must be a configuration change,
and that only holds if callers cannot reach vendor-specific behaviour.

**Conformance is tested, not trusted.** ``tests/contract/`` runs the same suite
against every adapter, including the error-mapping cases — an adapter that raises
``httpx.HTTPStatusError`` instead of ``ProviderRateLimitedError`` breaks the retry
service silently, and only a contract test catches that.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Protocol, runtime_checkable

from anyagent.core.models.common import TokenUsage
from anyagent.core.models.llm import LLMRequest, LLMResponse, ModelSpec


class StreamChunk(Protocol):
    """An incremental piece of a streamed completion."""

    @property
    def delta(self) -> str: ...

    @property
    def is_final(self) -> bool: ...


@runtime_checkable
class LLMProvider(Protocol):
    """A large-language-model backend.

    Implementations must:

    * translate every transport and API failure into the ``ProviderError``
      hierarchy, so the retry service can act on ``retryable`` without knowing
      which vendor was involved;
    * populate ``TokenUsage`` from the provider's own accounting where available
      and fall back to estimation only when it is not, marking which was used —
      billing that silently mixes measured and guessed numbers cannot be trusted;
    * honour ``LLMRequest.timeout_seconds`` and raise rather than hanging, because
      a worker blocked on a socket still holds its lease.
    """

    @property
    def name(self) -> str:
        """Stable identifier used in config, metrics and cost attribution."""
        ...

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """Run a completion to termination."""
        ...

    def stream(self, request: LLMRequest) -> AsyncIterator[StreamChunk]:
        """Stream a completion.

        Not a coroutine: returns the iterator directly so callers can pass it
        around before consuming it.
        """
        ...

    async def model_spec(self, model: str) -> ModelSpec:
        """Context window, limits and pricing for a model.

        Needed *before* dispatch: pre-flight budget enforcement has to know what a
        call will cost while it can still decline to make it.
        """
        ...

    async def count_tokens(self, request: LLMRequest) -> TokenUsage:
        """Estimate input tokens without calling the model.

        Used by the context-window strategy to decide whether compaction is needed,
        and by budget enforcement. Adapters should use the provider's own
        tokeniser where one exists.
        """
        ...

    async def health_check(self) -> bool:
        """Cheap liveness probe. Feeds the circuit breaker and the health dashboard."""
        ...


@runtime_checkable
class EmbeddingProvider(Protocol):
    """Text embedding, kept separate from completion.

    Split because the two are independently configurable in practice: it is normal
    to run completions against a hosted frontier model while embedding locally,
    where volume is high and privacy matters more.
    """

    @property
    def name(self) -> str: ...

    @property
    def dimensions(self) -> int:
        """Vector width. Must match the pgvector column, or writes fail at insert."""
        ...

    async def embed(self, texts: list[str]) -> list[list[float]]:
        """Embed a batch. Order of results matches order of input."""
        ...
