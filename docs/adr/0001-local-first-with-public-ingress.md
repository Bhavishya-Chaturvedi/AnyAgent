# ADR-0001 — Local-first deployment with public webhook ingress

**Status:** Accepted · **Date:** 2026-07-29

## Context

The platform must accept events from Slack, Gmail and GitHub, run long workflows,
and stay maintainable by one person. The source brief assumed "thousands of
concurrent workflows, multiple organisations, production traffic" and specified
infrastructure to match: Kubernetes, Kafka, a Temporal cluster, HA Postgres.

## Problem

That infrastructure has a real operating cost and a real cognitive cost. Sized for
a solo build it consumes the entire budget before any feature exists, and the
result is less impressive than a smaller system that actually works.

## Requirements

- Runs on one machine with `docker compose up`.
- Reachable from the public internet, because GitHub webhooks push to a URL.
- Real durability: a crash must not lose or duplicate work.
- Scale-out seams documented, so growth is a change of adapter rather than a rewrite.

## Options considered

| Option | Verdict |
|---|---|
| Full multi-tenant SaaS on Kubernetes | Rejected. Three to six times longer to a working demo, with ongoing cost and ops. |
| Local-only, no inbound network | Rejected. Slack Socket Mode and Gmail polling work, but GitHub webhooks do not, and webhook handling is a core competency to demonstrate. |
| **Local-first, publicly reachable through a tunnel** | **Chosen.** |

## Decision

Deploy via `docker compose` on a single host. Expose the webhook receiver through
a `cloudflared` tunnel behind an opt-in compose profile, so publishing a port to
the internet is never a side effect of `up`.

Build the ingress layer as though it were internet-facing from day one — per-provider
HMAC verification, a timestamp replay window, delivery-ID deduplication, fast
acknowledgement with asynchronous processing — because it is.

Multi-tenancy is carried in the schema (`org_id` on every scoped table) but not
enforced. Enabling it later becomes an authorisation change rather than a backfill
across thirty populated tables.

## Trade-offs

**Gained:** no infrastructure cost; a demo that runs anywhere; a system one person
can hold in their head; genuine webhook handling.

**Given up:** horizontal scale beyond one host, and availability. Concurrency is
bounded by one Postgres and a few worker processes — roughly 25 sustained
concurrent runs, far beyond what a single user generates.

## Consequences

- Ingress must support three modes (webhook, poll, socket) because the sources
  genuinely differ. Captured in the `Ingress` port.
- The public endpoint is an attack surface. Rejections are expected steady-state
  traffic and are recorded in full rather than merely counted, because telling
  background scanning apart from a targeted attempt needs the detail.
- `ANYAGENT_PUBLIC_BASE_URL` must be https once publicly reachable; the settings
  validator refuses to boot in production otherwise.

## Future revisions

Revisit when sustained concurrent runs exceed roughly 25, a second user needs
isolation, or availability requirements exceed "restart it". The migration path is
Postgres to managed Postgres, compose to ECS or Fly, and the tunnel to a load
balancer.
