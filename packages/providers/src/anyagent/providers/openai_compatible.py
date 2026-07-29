"""One adapter for every OpenAI-compatible provider.

NVIDIA NIM, OpenAI, Groq, OpenRouter and Ollama all speak the same
``/chat/completions`` shape, so one adapter covers all of them and switching is a
base URL and an API key. That is the whole of the MVP's provider story — a
per-vendor adapter layer buys nothing until a vendor actually diverges.

What this does carry over from the full design is error mapping. Transport
failures are translated into the ``ProviderError`` hierarchy so the caller can act
on ``retryable`` without knowing which vendor was involved. An adapter that leaks
``httpx.HTTPStatusError`` breaks retry handling silently.
"""

from __future__ import annotations

import time
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import httpx

from anyagent.core.errors import (
    ProviderAuthError,
    ProviderRateLimitedError,
    ProviderResponseError,
    ProviderUnavailableError,
)
from anyagent.core.ids import new_llm_call_id
from anyagent.core.models.common import CostBreakdown, TokenUsage
from anyagent.core.models.llm import (
    FinishReason,
    LLMResponse,
    Message,
    ModelSpec,
    Role,
    ToolCall,
)

if TYPE_CHECKING:
    from anyagent.core.models.llm import LLMRequest

#: Published prices per million tokens. Only what the MVP might actually call.
#: Missing entries cost zero rather than guessing — a wrong number is worse than
#: an obviously absent one, because it looks authoritative.
PRICING: dict[str, tuple[Decimal, Decimal]] = {
    "meta/llama-3.3-70b-instruct": (Decimal("0.20"), Decimal("0.20")),
    "meta/llama-3.1-8b-instruct": (Decimal("0.05"), Decimal("0.05")),
    "gpt-4o-mini": (Decimal("0.15"), Decimal("0.60")),
    "gpt-4o": (Decimal("2.50"), Decimal("10.00")),
}

DEFAULT_CONTEXT_WINDOW = 128_000


def _wire_message(message: Message) -> dict[str, Any]:
    """Render one message in the OpenAI wire shape.

    Assistant turns that requested tools and the tool results answering them must
    both round-trip exactly, or the provider rejects the conversation on the next
    turn: an assistant message with ``tool_calls`` requires a matching ``tool``
    message for every call id, and vice versa.
    """
    wire: dict[str, Any] = {"role": message.role.value, "content": message.content}

    if message.tool_calls:
        wire["tool_calls"] = [
            {
                "id": call.id,
                "type": "function",
                "function": {"name": call.name, "arguments": call.arguments},
            }
            for call in message.tool_calls
        ]
        # Providers reject an assistant turn carrying both tool_calls and a
        # non-null content on some models; an empty string is the safe form.
        wire["content"] = message.content or None

    if message.tool_call_id:
        wire["tool_call_id"] = message.tool_call_id
    if message.name:
        wire["name"] = message.name
    return wire


def _parse_tool_calls(raw: list[dict[str, Any]] | None) -> tuple[ToolCall, ...]:
    """Parse the tool calls a model requested.

    Arguments stay a raw string. Parsing here would raise without the tool name
    attached, and a malformed payload is something the registry should report
    against the specific call that produced it.
    """
    if not raw:
        return ()
    return tuple(
        ToolCall(
            id=call.get("id") or f"call_{index}",
            name=call["function"]["name"],
            arguments=call["function"].get("arguments") or "{}",
        )
        for index, call in enumerate(raw)
        if call.get("function")
    )


class OpenAICompatibleProvider:
    """Chat completions over any OpenAI-compatible endpoint."""

    def __init__(
        self,
        *,
        name: str,
        base_url: str,
        api_key: str,
        default_model: str,
        timeout_seconds: float = 120.0,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        self._name = name
        self._default_model = default_model
        self._client = httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            timeout=httpx.Timeout(timeout_seconds, connect=10.0),
            headers={
                # Ollama needs no key; sending an empty bearer is harmless and
                # keeps one code path for every provider.
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
                **(extra_headers or {}),
            },
        )

    @property
    def name(self) -> str:
        return self._name

    async def aclose(self) -> None:
        await self._client.aclose()

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """Run a completion, mapping every failure into the domain hierarchy."""
        payload: dict[str, Any] = {
            "model": request.model or self._default_model,
            "messages": [_wire_message(m) for m in request.messages],
            "temperature": request.temperature,
        }
        if request.max_output_tokens:
            payload["max_tokens"] = request.max_output_tokens
        if request.json_schema is not None:
            payload["response_format"] = {"type": "json_object"}
        # Ask the provider to report what the call actually cost. OpenRouter
        # returns a real figure per call, which beats a local price table that
        # would need an entry for each of several hundred models — and would be
        # confidently wrong for every model it lacked.
        payload["usage"] = {"include": True}
        if request.tools:
            payload["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": t.name,
                        "description": t.description,
                        "parameters": t.parameters or {"type": "object", "properties": {}},
                    },
                }
                for t in request.tools
            ]
            payload["tool_choice"] = request.tool_choice

        started = time.perf_counter()
        try:
            response = await self._client.post("/chat/completions", json=payload)
        except httpx.TimeoutException as exc:
            raise ProviderUnavailableError("provider timed out", subject=self._name) from exc
        except httpx.HTTPError as exc:
            raise ProviderUnavailableError(
                f"transport failure: {type(exc).__name__}", subject=self._name
            ) from exc

        latency_ms = (time.perf_counter() - started) * 1000
        self._raise_for_status(response)

        try:
            body = response.json()
        except ValueError as exc:
            raise ProviderResponseError(
                f"response was not JSON: {response.text[:200]}", subject=self._name
            ) from exc

        # A 2xx does not mean success. OpenRouter (and several gateways) return
        # HTTP 200 with an error object when a model is rate limited, unavailable
        # or refuses — so the status code alone would let this through and the
        # failure would surface later as an unexplained KeyError.
        if isinstance(body.get("error"), dict):
            detail = body["error"]
            message = str(detail.get("message", detail))[:300]
            code = detail.get("code")
            if code in (429, "429", "rate_limit_exceeded"):
                raise ProviderRateLimitedError(message, subject=self._name)
            if code in (401, 403, "401", "403"):
                raise ProviderAuthError(message, subject=self._name)
            raise ProviderUnavailableError(
                f"provider returned an error: {message}", subject=self._name
            )

        choices = body.get("choices")
        if not choices:
            # Free tiers in particular return an empty choices array under load.
            # Retryable, and the message must say what actually arrived.
            raise ProviderUnavailableError(
                f"response contained no choices: {str(body)[:300]}", subject=self._name
            )

        try:
            choice = choices[0]
            content = choice["message"].get("content") or ""
        except (KeyError, IndexError, TypeError) as exc:
            raise ProviderResponseError(
                f"malformed choice ({type(exc).__name__}: {exc}): {str(choices[:1])[:300]}",
                subject=self._name,
            ) from exc

        model = body.get("model", payload["model"])
        raw_usage = body.get("usage") or {}
        usage = self._usage(raw_usage)
        # Prefer the provider's own figure; fall back to the price table only for
        # providers that do not report one.
        reported = raw_usage.get("cost")
        cost = (
            CostBreakdown(
                input_cost=Decimal(0),
                output_cost=Decimal(str(reported)),
                total_cost=Decimal(str(reported)),
            )
            if reported is not None
            else self.spec_for(model).estimate_cost(usage)
        )
        return LLMResponse(
            call_id=new_llm_call_id(),
            provider=self._name,
            model=model,
            message=Message(
                role=Role.ASSISTANT,
                content=content,
                tool_calls=_parse_tool_calls(choice["message"].get("tool_calls")),
            ),
            usage=usage,
            cost=cost,
            finish_reason=self._finish_reason(choice.get("finish_reason")),
            latency_ms=latency_ms,
        )

    def _raise_for_status(self, response: httpx.Response) -> None:
        if response.is_success:
            return

        detail = response.text[:200]
        if response.status_code in (401, 403):
            # Retrying with the same key cannot help, so this must not be retryable.
            raise ProviderAuthError(f"credentials rejected: {detail}", subject=self._name)
        if response.status_code == 429:
            retry_after = response.headers.get("retry-after")
            raise ProviderRateLimitedError(
                f"rate limited: {detail}",
                subject=self._name,
                retry_after_seconds=float(retry_after) if retry_after else None,
            )
        if response.status_code >= 500:
            raise ProviderUnavailableError(f"upstream {response.status_code}", subject=self._name)
        raise ProviderResponseError(
            f"unexpected {response.status_code}: {detail}", subject=self._name
        )

    @staticmethod
    def _usage(raw: dict[str, Any]) -> TokenUsage:
        return TokenUsage(
            input_tokens=int(raw.get("prompt_tokens") or 0),
            output_tokens=int(raw.get("completion_tokens") or 0),
        )

    @staticmethod
    def _finish_reason(raw: str | None) -> FinishReason:
        # Truncated output is a silent correctness hazard: a cut-off JSON object
        # fails to parse, but cut-off prose just looks like a complete answer.
        return {
            "stop": FinishReason.STOP,
            "length": FinishReason.LENGTH,
            "tool_calls": FinishReason.TOOL_CALLS,
            "content_filter": FinishReason.CONTENT_FILTER,
        }.get(raw or "stop", FinishReason.STOP)

    def spec_for(self, model: str) -> ModelSpec:
        prompt_price, completion_price = PRICING.get(model, (Decimal(0), Decimal(0)))
        return ModelSpec(
            provider=self._name,
            model=model,
            context_window=DEFAULT_CONTEXT_WINDOW,
            max_output_tokens=4096,
            input_price_per_mtok=prompt_price,
            output_price_per_mtok=completion_price,
        )


class EchoProvider:
    """A provider that answers without a network call.

    Lets the whole stack run with no API key — `docker compose up` produces a
    working demo on a machine that has never seen a provider credential. Also what
    the workflow tests run against, so they stay fast and deterministic.
    """

    name = "echo"

    async def complete(self, request: LLMRequest) -> LLMResponse:
        prompt = request.messages[-1].content
        usage = TokenUsage(input_tokens=len(prompt) // 4, output_tokens=16)
        return LLMResponse(
            call_id=new_llm_call_id(),
            provider=self.name,
            model="echo-1",
            message=Message(
                role=Role.ASSISTANT,
                content=f"[echo] {prompt[:500]}",
            ),
            usage=usage,
            cost=CostBreakdown.zero(),
            latency_ms=1.0,
        )

    async def aclose(self) -> None:
        return None
