"""The worker: claim, execute one node, commit, repeat.

Also runs the reaper, which is what turns a killed worker into a recoverable one.
In the MVP both live in this process; splitting them out is a compose change, not
a code change.

Shutdown is graceful on SIGTERM: the in-flight node finishes and commits before
the process exits. Dropping it instead would work — the lease expires and another
worker retries — but it would waste a model call on every deploy.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import secrets
import signal
import socket
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import text

try:  # pragma: no cover - psutil is optional; metrics degrade to zero without it
    import psutil
except ImportError:  # pragma: no cover
    psutil = None

from anyagent.agents.task_agent import build_graph
from anyagent.core.config import Settings, get_settings
from anyagent.core.errors import LeaseLostError
from anyagent.observability import configure_logging, get_logger, set_worker_id
from anyagent.orchestrator.engine import Engine
from anyagent.orchestrator.queue import PostgresWorkQueue
from anyagent.persistence import create_engine, create_session_factory
from anyagent.providers.fallback import FallbackProvider
from anyagent.providers.openai_compatible import EchoProvider, OpenAICompatibleProvider
from anyagent.tools import build_registry

log = get_logger("anyagent.worker")

#: Backoff bounds for retryable failures. The upper bound is deliberately well
#: under the run timeout, so a run retries several times before giving up.
RETRY_BASE_SECONDS = 4.0
RETRY_MAX_SECONDS = 120.0


def build_provider(settings: Settings) -> tuple[object, str]:
    """Pick a provider from configuration. Returns the provider and its model.

    With no usable credential we fall back to the echo provider rather than
    refusing to start, so `docker compose up` still demonstrates on a machine
    that has never seen an API key. Echo cannot call tools, and says so.
    """
    resolved = settings.providers.resolve()
    if not resolved.usable:
        log.warning("no_provider_key_configured", provider=resolved.name, using="echo")
        return EchoProvider(), "echo-1"

    primary = OpenAICompatibleProvider(
        name=resolved.name,
        base_url=resolved.base_url,
        api_key=resolved.api_key.get_secret_value(),
        default_model=resolved.model,
        timeout_seconds=settings.providers.request_timeout_seconds,
        extra_headers=resolved.extra_headers,
    )

    # A free model that rate-limits under normal load turns a demo into a failed
    # run. One configured fallback removes that whole failure mode.
    fallback = settings.providers.fallback_model
    if not fallback or fallback == resolved.model:
        return primary, resolved.model

    log.info("provider_fallback_configured", primary=resolved.model, fallback=fallback)
    return FallbackProvider([(primary, resolved.model), (primary, fallback)]), resolved.model


def _backoff_until(exc: BaseException, attempt: int) -> datetime | None:
    """When this item may next be attempted.

    Retrying immediately is the wrong response to almost every failure, and the
    catastrophically wrong response to a rate limit: the provider has just said
    it is saturated, and three instant retries make that worse while burning the
    attempt budget in under a second.

    A provider-supplied ``Retry-After`` wins — it knows. Otherwise exponential
    backoff with jitter, so several workers failing on one outage do not retry
    in lockstep and re-saturate it the moment it recovers.
    """
    retry_after = getattr(exc, "retry_after_seconds", None)
    if retry_after is not None:
        return datetime.now(UTC) + timedelta(seconds=float(retry_after))

    if not getattr(exc, "retryable", False):
        # Not retryable: let it exhaust its attempts immediately rather than
        # holding a slot for a failure that cannot improve.
        return None

    delay = min(RETRY_BASE_SECONDS * (2 ** max(0, attempt - 1)), RETRY_MAX_SECONDS)
    jittered = delay * (0.5 + secrets.randbelow(1000) / 2000)
    return datetime.now(UTC) + timedelta(seconds=jittered)


async def heartbeat_loop(
    session_factory: Any, owner: str, stopping: asyncio.Event, interval: float = 10.0
) -> None:
    """Record that this worker is alive, with real process metrics.

    Lets the health dashboard tell "no work queued" apart from "nothing is
    running" — indistinguishable from the queue alone, and opposite in meaning.

    RSS and CPU are sampled from the process, so they are genuine numbers. There
    is deliberately no per-agent memory figure: agents are function calls, not
    processes, and inventing one would be a number nobody could explain.
    """
    process = psutil.Process(os.getpid()) if psutil else None
    started = datetime.now(UTC)
    if process is not None:
        process.cpu_percent(None)  # prime the sampler; the first read is always 0

    while not stopping.is_set():
        try:
            rss = process.memory_info().rss / 1_048_576 if process else 0.0
            cpu = process.cpu_percent(None) if process else 0.0
            async with session_factory() as session, session.begin():
                await session.execute(
                    text("""
                        INSERT INTO workers (id, hostname, pid, started_at,
                                             last_heartbeat, rss_mb, cpu_percent)
                        VALUES (:id, :hostname, :pid, :started, now(), :rss, :cpu)
                        ON CONFLICT (id) DO UPDATE SET
                            last_heartbeat = now(), rss_mb = :rss, cpu_percent = :cpu
                    """),
                    {
                        "id": owner,
                        "hostname": socket.gethostname(),
                        "pid": os.getpid(),
                        "started": started,
                        "rss": round(rss, 1),
                        "cpu": round(cpu, 1),
                    },
                )
        except Exception as exc:
            log.warning("heartbeat_failed", exc_info=exc)

        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stopping.wait(), timeout=interval)


async def reaper_loop(queue: PostgresWorkQueue, interval: float, stopping: asyncio.Event) -> None:
    """Reclaim leases from workers that died holding them."""
    while not stopping.is_set():
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stopping.wait(), timeout=interval)
        if stopping.is_set():
            return
        try:
            if reclaimed := await queue.reap_expired():
                log.info("leases_reclaimed", count=reclaimed)
        except Exception as exc:
            log.error("reaper_failed", exc_info=exc)


async def worker_loop(
    engine: Engine,
    queue: PostgresWorkQueue,
    settings: Settings,
    stopping: asyncio.Event,
    owner: str,
) -> None:
    """Claim and execute until told to stop."""
    idle_poll = settings.orchestrator.queue_poll_interval_seconds

    while not stopping.is_set():
        try:
            lease = await queue.claim(
                owner=owner, lease_seconds=settings.orchestrator.lease_ttl_seconds
            )
        except Exception as exc:
            log.error("claim_failed", exc_info=exc)
            await asyncio.sleep(idle_poll)
            continue

        if lease is None:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stopping.wait(), timeout=idle_poll)
            continue

        try:
            await engine.advance(lease)
        except LeaseLostError:
            # Another worker owns this item and has already moved the run on.
            # Abandon silently — the engine deliberately wrote nothing.
            log.warning("lease_lost", work_item_id=str(lease.work_item_id))
        except Exception as exc:
            log.error("node_execution_failed", exc_info=exc)
            with contextlib.suppress(Exception):
                died = await queue.fail(
                    lease,
                    error=f"{type(exc).__name__}: {exc}",
                    retry_at=_backoff_until(exc, lease.attempts),
                )
                if died:
                    # Retries are exhausted. queue.fail has already failed the run,
                    # so the dashboard shows why rather than a task stuck at
                    # "running" with the reason only in a log.
                    log.error("run_failed_permanently", run_id=str(lease.run_id))


async def main() -> None:
    settings = get_settings()
    configure_logging(
        level=settings.observability.log_level,
        json_logs=settings.observability.json_logs,
        redact_keys=frozenset(settings.observability.redact_keys),
        service_name="anyagent-worker",
    )

    owner = f"{socket.gethostname()}:{os.getpid()}"
    set_worker_id(owner)

    db = create_engine(settings.database)
    session_factory = create_session_factory(db)
    queue = PostgresWorkQueue(session_factory)
    provider, model = build_provider(settings)

    connectors = settings.connectors
    registry, closeables = build_registry(
        slack_bot_token=connectors.slack_bot_token.get_secret_value(),
        gmail_address=connectors.gmail_address,
        gmail_app_password=connectors.gmail_app_password.get_secret_value(),
        github_token=connectors.github_token.get_secret_value(),
    )
    # No connectors configured means no tool layer at all, rather than an empty
    # one: the agent then answers from the model and the stack still works on a
    # bare checkout.
    tools = registry if registry.all_names else None

    engine = Engine(
        graph=build_graph(),
        queue=queue,
        session_factory=session_factory,
        llm=provider,  # type: ignore[arg-type]
        model=model,
        tools=tools,
        max_tool_iterations=connectors.max_tool_iterations,
        max_tokens_per_run=settings.budget.max_tokens_per_run if settings.budget.enforce else 0,
        max_llm_calls_per_run=settings.budget.max_llm_calls_per_run
        if settings.budget.enforce
        else 0,
        heartbeat_interval=settings.orchestrator.heartbeat_interval_seconds,
        lease_seconds=settings.orchestrator.lease_ttl_seconds,
        max_visits=settings.orchestrator.max_node_visits,
    )

    stopping = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        with contextlib.suppress(NotImplementedError):  # Windows lacks add_signal_handler
            loop.add_signal_handler(sig, stopping.set)

    log.info(
        "worker_started",
        owner=owner,
        provider=getattr(provider, "name", "unknown"),
        model=model,
        connectors=connectors.enabled,
        tools=sorted(registry.all_names),
    )

    try:
        await asyncio.gather(
            worker_loop(engine, queue, settings, stopping, owner),
            reaper_loop(queue, settings.orchestrator.reaper_interval_seconds, stopping),
            heartbeat_loop(session_factory, owner, stopping),
        )
    finally:
        for closeable in closeables:
            aclose = getattr(closeable, "aclose", None)
            if aclose is not None:
                await aclose()
        await provider.aclose()  # type: ignore[attr-defined]
        await db.dispose()
        log.info("worker_stopped", owner=owner)


if __name__ == "__main__":
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(main())
