# ADR-0003 — One Postgres, not Postgres plus Redis plus Kafka

**Status:** Accepted · **Date:** 2026-07-29

## Context

The source brief specified an event bus (Kafka, RabbitMQ, NATS or Redis Streams),
a cache and queue (Redis), a vector store, and a relational store — four systems
to run, back up and reason about.

## Problem

Each additional datastore is a second source of truth, another failure mode,
another backup story and another daemon. At this scale none of them earns that
cost, and one of them actively makes correctness harder.

## Decision

Postgres serves four roles:

| Role | Mechanism |
|---|---|
| Relational store | ordinary tables |
| Work queue | `FOR UPDATE SKIP LOCKED` with leases |
| Pub/sub | `LISTEN/NOTIFY`, with a polling fallback that bounds latency if a notification is missed |
| Vector store | `pgvector`, from M7 |

The decisive argument is the transactional outbox. Because the queue and the event
log live in the same database as the domain state, a state change and its event
commit in **one transaction**. With a separate broker that becomes a dual write,
and dual writes fail in precisely the ways that are hardest to detect: an event
published for a change that rolled back, or a committed change whose event was
never sent. Both are silent, and both surface far from their cause.

An `EventBus` port keeps the broker decision reversible.

## Trade-offs

**Gained:** one service; genuine atomicity between state and events; one backup
procedure; one set of operational behaviour to learn.

**Given up:** throughput. `LISTEN/NOTIFY` payloads are capped at 8000 bytes, and a
Postgres-backed queue tops out well below Kafka. Both ceilings are orders of
magnitude above this workload.

## Consequences

- Notification payloads carry identifiers only; consumers read the row. This keeps
  us clear of the payload cap and avoids duplicating content into the notification.
- The queue claim query depends on a partial index restricted to ready rows.
  Without it the scan degrades as completed history accumulates — fine in
  development, and a problem three weeks in.
- Postgres is a single point of failure. Accepted under ADR-0001.

## Future revisions

Introduce a broker when a second consuming service exists, or when outbox lag
grows under normal load. Introduce Redis only for a genuine cache-aside pattern —
not for queueing, which Postgres already does here with stronger guarantees.
