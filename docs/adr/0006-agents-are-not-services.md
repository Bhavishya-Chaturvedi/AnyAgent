# ADR-0006 — Only nondeterministic LLM components are agents

**Status:** Accepted · **Date:** 2026-07-29

## Context

The source brief listed 23 "agents", including Logging, Metrics, Health Monitor,
Credential Manager, Retry and Scheduler.

## Problem

Most of those are not agents. They are deterministic infrastructure. Modelling
them as agents would give each one a prompt, a model call, a token cost, a latency
budget and a nondeterministic failure mode — for work that is a function call.

It also corrupts the vocabulary. If everything is an agent, "agent" stops carrying
information, and the genuinely hard questions about the real agents — how do we
version them, evaluate them, roll them back, bound their cost — get diluted across
components that have none of those problems.

## Decision

Two categories, with different rules.

### Agents — nondeterministic, LLM-backed

Intake/Classifier · Planner · Email Responder · GitHub Reviewer · Research ·
Validator/Critic · Playwright QA

Every agent has: a versioned prompt, a pinned provider and model, a declared
capability, a tool allowlist, a token and cost budget, an evaluation score, and a
single active version enforced by a partial unique index.

An agent version cannot be activated until it has been evaluated — enforced by a
check constraint, not by convention.

### Services — deterministic, ordinary code

Router / Capability Matcher · Memory · Logging · Metrics · Token Accountant ·
Feedback Collector · Policy Enforcement · Health Monitor · Retry Policy ·
Credential Manager · Approval · Scheduler

Plain unit-testable code. No prompt, no model, no token cost, no eval gate.

## The router is deliberately a service

Routing every task through a model would be slow, expensive, and untestable — and
it would put a nondeterministic component on the path of every single execution.

The router is deterministic policy over the capability registry: filter candidates
by capability and permitted side effect, then score by rolling success rate, p95
latency and cost. An LLM is consulted only when no candidate clears the confidence
threshold, and that fallback is recorded on the `RoutingDecision` so a surprising
route can be explained afterwards rather than guessed at.

## Trade-offs

**Gained:** infrastructure that is boring, fast and deterministic. Cost is
concentrated where it produces value. "Agent" keeps its meaning.

**Given up:** a larger agent count. The system has seven agents rather than
twenty-three, which is a more honest description of what it does.

## Consequences

- The `agents` table holds only real agents. Services are modules.
- `AgentOutcomeStats.success_rate` is Laplace-smoothed, so one lucky success does
  not outrank a proven agent with 950 of 1000 — otherwise the router chases noise.
- Routing statistics are pre-aggregated, because routing must decide in
  single-digit milliseconds and cannot scan execution history to do it.
