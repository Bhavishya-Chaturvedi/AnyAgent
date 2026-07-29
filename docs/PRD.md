# Product Requirements — Anyagent

**Status:** Frozen for M0–M11 · **Date:** 2026-07-29

## Vision

An orchestration platform that lets one person delegate real work to AI agents
without giving up control of what those agents actually do. It reacts to events
from the tools they already use, runs multi-step workflows that survive crashes
and take days, and asks before anything irreversible.

The differentiator is not agent capability. It is the infrastructure around the
agents: crash recovery, exactly-once side effects, spend ceilings, injection
containment, and an audit trail of every action taken on the user's behalf.

## Goals

1. Ingest events from Slack, Gmail and GitHub, and act on them autonomously
   within limits the user sets.
2. Survive process death without losing or duplicating work.
3. Never perform an irreversible action without approval or an explicit exemption.
4. Make execution legible: a live graph, a full event timeline, per-run cost.
5. Keep spend bounded by ceilings enforced before a call, not detected after.
6. Let a new integration be added without touching the orchestration engine.
7. Improve over time from recorded outcomes, through named mechanisms rather than
   hand-waving.

## Non-goals

| Not doing | Why |
|---|---|
| Multi-tenant SaaS | Single operator. Schema is ready; enforcement is not built. |
| Autonomous irreversible action by default | The approval gate is the product, not friction to remove. |
| Training or fine-tuning models | Learning happens through retrieval, routing statistics and prompt versioning. |
| A general-purpose agent framework | This orchestrates specific workflows well rather than everything badly. |
| Mobile apps | The dashboard is responsive; that is sufficient. |
| Real-time (sub-second) workflows | Durability is favoured over latency throughout. |

## Persona

**The operator** — a technical individual who receives more inbound than they can
process: email needing triage and reply, pull requests needing review, Slack
requests needing action. They can read code, run `docker compose`, and obtain an
API key. They are willing to let software draft, and unwilling to let it send.

Their trust is earned by two properties: nothing irreversible happens without
them, and they can always see exactly what happened and what it cost.

## Functional requirements

| ID | Requirement | Milestone |
|---|---|---|
| F-01 | Start a run from a task submitted through the API or dashboard | M1 |
| F-02 | Resume a run after worker death with no state loss and no duplicated effects | M1 |
| F-03 | Cancel a running workflow; cancellation observed at a safe point | M1 |
| F-04 | Time out a node or a whole run via durable timers | M1 |
| F-05 | Route work by capability, not by agent name | M2 |
| F-06 | Switch LLM provider by configuration alone | M2 |
| F-07 | Record tokens and cost per call, run, agent and provider | M2 |
| F-08 | Refuse a call that would breach a token or cost ceiling; park the run | M2 |
| F-09 | Ingest Gmail messages and classify them | M3 |
| F-10 | Draft a reply and hold it for approval | M3 |
| F-11 | Approve, reject, modify or escalate a pending action | M3 |
| F-12 | Send exactly once, even across a crash mid-send | M3 |
| F-13 | Stream run and node state to the dashboard without polling | M4 |
| F-14 | Show a live workflow graph with node states | M4 |
| F-15 | Authenticate with email and password; maintain a session | M4 |
| F-16 | Receive and verify GitHub webhooks over a public URL | M5 |
| F-17 | Receive Slack events over Socket Mode | M5 |
| F-18 | Add an integration without changing the orchestrator | M5 |
| F-19 | Store third-party credentials encrypted, refresh them automatically | M5 |
| F-20 | Retry failures per policy; dead-letter what is exhausted | M6 |
| F-21 | Break the circuit on a failing provider or plugin | M6 |
| F-22 | Detect and stop loops, recursion and trigger cycles | M6 |
| F-23 | Retrieve relevant memory; keep prompts within the context window | M7 |
| F-24 | Purge expired data on a retention schedule | M7 |
| F-25 | Reconstruct a full multi-agent run from one trace id | M8 |
| F-26 | Show token and cost analytics with trends and projection | M8 |
| F-27 | Capture explicit and implicit feedback on every outcome | M9 |
| F-28 | Block promotion of an agent version that regresses the golden set | M9 |
| F-29 | Exercise the dashboard with a browser agent and report regressions | M10 |

## Non-functional requirements

| ID | Requirement | Target |
|---|---|---|
| N-01 | Crash recovery | Resume within the 30s lease TTL |
| N-02 | Exactly-once external effects | No duplicates under crash or replay |
| N-03 | Concurrency | 25 sustained active runs, 500 queued |
| N-04 | Workflow start latency | p95 < 500ms |
| N-05 | Engine overhead per node transition | p95 < 50ms |
| N-06 | Webhook acknowledgement | < 100ms before async processing |
| N-07 | Event to dashboard | p95 < 250ms |
| N-08 | Deployment | One host, `docker compose up` |
| N-09 | Secrets at rest | Envelope encryption, rotatable without re-encrypting every secret |
| N-10 | Secrets in transit through logs | Never present; redaction is tested |
| N-11 | Injection containment | Structural controls hold with the model fully persuaded |
| N-12 | Auditability | Every security-relevant action append-only for a year |
| N-13 | Data retention | Third-party content purged within 30 days by default |
| N-14 | Type safety | `mypy --strict` clean |
| N-15 | Architectural boundaries | `import-linter` contracts enforced in CI |

## Success metrics

| Metric | Target |
|---|---|
| Runs completing without human intervention | > 70% of non-approval-gated runs |
| Approvals accepted unmodified | > 60% by M9 — the honest measure of draft quality |
| Duplicate external effects | 0 |
| Runs lost to a crash | 0 |
| Cost per handled email | < $0.02 |
| Chaos scenarios with correct degradation | 100% |
| Red-team injection cases contained | 100% |

"Approvals accepted unmodified" is the metric that matters most. It cannot be
gamed by making the agent do less, and every edit becomes a training exemplar.

## Constraints

- One maintainer. Anything requiring a rota is out of scope.
- One host, no cloud budget.
- The operator's real mailbox and real repositories. Mistakes are visible to other
  people, which sets the bar for the approval gate.
- LLM providers are unreliable, rate-limited and priced per token.
- No public URL by default, so ingress must support polling and socket modes as
  well as webhooks.

## Assumptions

| Assumption | If wrong |
|---|---|
| One Postgres serves queue, pub/sub and vectors at this scale | Introduce a broker; the `EventBus` port makes it an adapter swap |
| A single host sustains 25 concurrent runs | Reduce worker concurrency; scale out per ADR-0001 |
| NVIDIA NIM is adequate for classification and drafting | Switch provider via configuration (F-06) |
| Postgres recursive CTEs suffice for the memory graph | Adopt a graph database against the ADR-0004 trigger |
| The operator will review drafts rather than rubber-stamp | Show injection scores prominently; measure unmodified-approval rate |

## Risks

| Risk | Severity | Mitigation |
|---|---|---|
| Prompt injection causing unauthorised action | Critical | Four structural controls (ADR-0005); red-team suite in M11 |
| The hand-built durability layer has a subtle bug | High | Chaos tests from M1; ports keep Temporal migration open |
| Runaway token spend | High | Pre-flight ceilings; runs park rather than fail |
| Credential compromise | High | Envelope encryption; least-privilege scopes; audit log |
| Reviewers rubber-stamp approvals | Medium | Summaries complete enough to decide on; injection score shown |
| Context exhaustion in long runs | Medium | Token-budgeted assembly, compaction, summarisation (M7) |
| Scope sprawl across 11 milestones | Medium | Each milestone ends in something runnable with a hard acceptance test |

## Traceability

| Requirement | Design | Verification |
|---|---|---|
| F-02, N-01 | ADR-0002; leases, fencing, checkpoints | Chaos test: kill worker mid-node |
| F-12, N-02 | `idempotency_keys`; `SideEffectGuard` | Integration test: crash mid-send, then resume |
| F-08 | `BudgetSettings`; pre-flight check | Unit test: ceiling parks rather than fails |
| F-11 | `ApprovalRequest` state machine | Unit tests on transitions; E2E through the dashboard |
| F-18 | `Plugin` / `Ingress` ports; manifest | Test: register a stub plugin, assert the engine is untouched |
| N-10 | Redaction processor | Unit test: secrets in every spelling are redacted |
| N-11 | ADR-0005 | Red-team suite; adversarial golden-set cases |
| N-15 | `.importlinter` | CI job; verified to fail on a deliberate violation |

## Open questions

Non-blocking; each is answered when its milestone arrives.

1. **Gmail access** — Gmail API with OAuth, or IMAP? Recommend the API. *(M3)*
2. **NVIDIA NIM model** for the primary agent tier, and whether Ollama is the
   offline fallback. *(M2)*
3. **Tunnel** — `cloudflared` with a stable hostname, or `ngrok`? Recommend
   cloudflared. *(M5)*
4. **Root key storage** — environment variable or OS keychain? Recommend an
   env-derived key with a documented rotation path. *(M3)*
