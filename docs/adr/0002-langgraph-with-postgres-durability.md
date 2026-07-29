# ADR-0002 — LangGraph with a hand-built Postgres durability layer

**Status:** Accepted · **Date:** 2026-07-29

## Context

Workflows run for days, pause for human approval, retry, time out, and must resume
after a crash on a different worker. That is a durable-execution problem, and
durable execution is the part of this system most likely to be subtly wrong.

## Problem

LangGraph supplies graph semantics, `interrupt()` and checkpointing, but not a
distributed worker fleet, durable timers, fencing, or exactly-once side effects.
Temporal supplies all of those — along with a server to operate and determinism
constraints that sit awkwardly around LLM calls.

## Options considered

| Option | Verdict |
|---|---|
| Temporal with LangGraph inside activities | Strongest correctness story. Rejected for now: an extra stateful service, a steep learning curve, and determinism rules that make nondeterministic LLM calls awkward to express. |
| A wholly custom engine | Rejected. Re-invents graph semantics LangGraph already provides well. |
| **LangGraph plus an explicit Postgres durability layer** | **Chosen.** |

## Decision

Use LangGraph for node and edge semantics. Build the durability layer explicitly
on Postgres, as six mechanisms:

1. **Worker leases** — `SELECT … FOR UPDATE SKIP LOCKED` with `locked_until`, a
   heartbeat, and a reaper. Crash recovery costs at most one lease TTL (30s).
2. **Fencing tokens** — monotonic per work item. A worker that stalls past its
   TTL, gets reaped, then wakes and tries to write presents a stale token and is
   refused. Without this it would overwrite state its successor has already
   advanced — the classic distributed-lock failure, and one that only appears
   under the conditions that make it hardest to reproduce.
3. **Checkpoint per transition** — `(run_id, seq)` unique, written in the same
   transaction as the state change it describes.
4. **Transactional outbox** — an event exists if and only if its change committed.
5. **Durable timers** — every wait is a row with a `fire_at`. A three-day approval
   consumes no worker capacity and survives any number of restarts.
6. **Idempotency keys** — claimed and recorded in the same transaction as the
   external effect, so "crashed after sending, before recording" cannot happen.

## Trade-offs

**Gained:** no extra stateful service; complete visibility into the mechanism;
durability semantics tuned to this workload rather than to a general one.

**Given up:** we own the correctness of code Temporal has already hardened over a
decade. The mitigation is that each mechanism is small and independently testable,
and each is covered by a chaos test that kills a worker mid-node and asserts the
outcome rather than assuming it.

## Consequences

- The durability layer sits behind ports (`Checkpointer`, `WorkQueue`,
  `TimerStore`, `IdempotencyStore`, `UnitOfWork`) precisely because it is the part
  most likely to be replaced.
- The heartbeat interval is validated at startup to be at most one third of the
  lease TTL, so a single missed beat cannot lose a lease and duplicate work.
- Losing a lease is not retryable. A worker that discovers it no longer holds one
  must abandon the work *without writing*, because another worker now owns it.

## Future revisions

Migrate to Temporal when more than one host runs workers, when workflows need
cross-service orchestration, or when the chaos suite starts finding durability
bugs faster than they can be fixed. The port boundary makes that an adapter swap
rather than a rewrite.
