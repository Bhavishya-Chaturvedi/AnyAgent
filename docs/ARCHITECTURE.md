# Architecture

How Anyagent is put together and why. Decisions are recorded as ADRs in
[`adr/`](adr/); this document describes the resulting system.

## 1. System context

```mermaid
flowchart LR
  operator([Operator]) -->|submits tasks, approves actions| anyagent
  slack[Slack] -->|Socket Mode| anyagent
  github[GitHub] -->|webhooks| anyagent
  gmail[Gmail] -->|polled| anyagent
  anyagent[Anyagent] -->|messages, PR comments, replies| slack & github & gmail
  anyagent -->|completions| llm[LLM providers<br/>NVIDIA · Anthropic · OpenAI · Ollama]
```

The operator is a single human. The three integrations are both event sources and
action targets, which is what makes the approval gate necessary: the system acts
on their behalf, in their name.

## 2. Containers

```mermaid
flowchart TB
  subgraph ingress[Ingress]
    TUN[cloudflared tunnel]
    WH[Webhook receiver<br/>HMAC · replay window · dedupe]
    SOCK[Slack Socket Mode]
    POLL[Poll workers<br/>Gmail · GitHub cursors]
  end

  subgraph app[Application]
    API[api<br/>FastAPI: REST + WebSocket]
    WRK[worker<br/>leased graph execution]
    SCH[scheduler<br/>timers · cron · lease reaper]
    SBX[sandbox<br/>Playwright · git]
  end

  DB[(PostgreSQL 16 + pgvector<br/>state · queue · outbox · vectors)]
  WEB[web<br/>React dashboard]

  GH[GitHub] --> TUN --> WH
  SL[Slack] --> SOCK
  GM[Gmail] --> POLL
  WH & SOCK & POLL --> DB
  API <--> DB
  WRK <--> DB
  SCH <--> DB
  WRK --> SBX
  DB -.LISTEN/NOTIFY.-> API -.WebSocket.-> WEB
  WEB -->|REST| API
```

Three processes share one image; the entrypoint differs. One Postgres serves as
relational store, work queue, pub/sub bus and vector store — see ADR-0003.

## 3. Layers

Enforced by `import-linter`, not by convention. A violating import fails CI.

```
apps/api · apps/worker · apps/scheduler      composition roots
  ↓
agents · plugins                             concrete LLM agents and integrations
  ↓
memory
  ↓
providers · tools
  ↓
orchestrator                                 the engine. Ports only.
  ↓
eventbus
  ↓
persistence
  ↓
observability
  ↓
core                                         models and ports. Imports nothing.
```

Two contracts carry most of the weight:

- **`core` imports nothing else.** The moment a port imports an implementation,
  the plugin architecture stops being real.
- **`orchestrator` never imports a concrete agent, provider, tool or plugin.** It
  resolves everything through ports; the composition root injects the rest. If the
  engine ever names a specific plugin, "drop in a package" has quietly stopped
  being true.

## 4. Durability

Six mechanisms make "kill a worker mid-node and the run resumes elsewhere with no
duplicated side effects" a property rather than a hope. ADR-0002 has the rationale.

```mermaid
sequenceDiagram
  participant W1 as Worker A
  participant DB as Postgres
  participant W2 as Worker B

  W1->>DB: claim (FOR UPDATE SKIP LOCKED)
  DB-->>W1: work item + lease (fencing token 7)
  W1->>DB: heartbeat (extends locked_until)
  Note over W1: crashes mid-node
  Note over DB: lease expires after TTL (30s)
  W2->>DB: reaper reclaims expired lease
  W2->>DB: claim same item
  DB-->>W2: lease (fencing token 8)
  W2->>DB: load latest checkpoint
  W2->>DB: BEGIN · state + checkpoint(seq n+1) + outbox event · COMMIT
  Note over W1: revives, tries to write with token 7
  W1->>DB: write rejected — stale fencing token
```

| Mechanism | Guarantee |
|---|---|
| Worker lease | A dead worker costs at most one lease TTL before its work is picked up. |
| Fencing token | A reaped worker that revives cannot overwrite its successor's state. |
| Checkpoint per transition | `(run_id, seq)` unique — two workers cannot interleave one run's history. |
| Transactional outbox | An event exists if and only if its change committed. |
| Durable timers | Every wait is a row. A three-day approval occupies no worker. |
| Idempotency keys | Claimed and recorded in the same transaction as the effect. |

The heartbeat interval is validated at startup to be at most one third of the
lease TTL, so a single missed beat cannot lose a lease and duplicate work.

## 5. Run lifecycle

```mermaid
stateDiagram-v2
  [*] --> pending
  pending --> running
  running --> waiting: approval or timer
  waiting --> running: timer fires / human decides
  running --> retrying: retryable failure
  retrying --> running
  running --> parked: budget ceiling reached
  parked --> running: ceiling raised
  running --> succeeded
  running --> failed
  running --> cancelled
  running --> timed_out
  succeeded --> [*]
  failed --> [*]
  cancelled --> [*]
  timed_out --> [*]
```

Two states are worth calling out. `waiting` consumes no worker capacity — it is a
row with a `fire_at`. `parked` is distinct from `failed`: a budget breach halts the
run but keeps everything already done, so a human can raise the ceiling and resume
rather than starting over.

Terminal states have no outgoing transitions. A worker waking with stale state
cannot resurrect a finished run; the transition map refuses it.

## 6. Trust boundary

```mermaid
flowchart LR
  subgraph untrusted[UNTRUSTED — treated as data]
    EM[email bodies]
    PR[PR descriptions]
    SM[Slack messages]
  end
  subgraph trusted[TRUSTED — treated as instruction]
    SP[system prompts]
    WF[workflow definitions]
    OC[operator config]
  end
  EM & PR & SM -->|nonce-fenced<br/>user-role block| PROMPT[Assembled prompt]
  SP & WF & OC -->|system role| PROMPT
  PROMPT --> MODEL[Model]
  MODEL -->|tool call| GATE{allowlist +<br/>approval check}
  GATE -->|permitted| EFFECT[External effect]
  GATE -->|refused| ERR[ToolNotAllowedError]
```

`PromptAssembly` rejects untrusted content in trusted context at validation time,
which makes the unsafe arrangement unrepresentable rather than merely discouraged.
The fence nonce is generated per render, so hostile text cannot forge a closing
tag and escape into instruction context. ADR-0005 has the full reasoning.

## 7. Data model

```mermaid
erDiagram
  organizations ||--o{ users : has
  organizations ||--o{ credentials : holds
  organizations ||--o{ runs : owns
  workflow_defs ||--o{ workflow_versions : versions
  workflow_defs ||--o{ runs : instantiates
  runs ||--o{ run_checkpoints : snapshots
  runs ||--o{ run_events : logs
  runs ||--o{ work_items : queues
  runs ||--o{ timers : schedules
  runs ||--o{ approvals : gates
  runs ||--o{ llm_calls : bills
  runs ||--o{ tool_calls : records
  runs ||--o{ idempotency_keys : guards
  agents ||--o{ agent_versions : versions
  agents }o--o{ capabilities : advertises
  agent_versions ||--o{ eval_runs : gated_by
  agent_versions ||--o{ agent_outcome_stats : scored_by
  memory_items ||--o{ memory_links : relates
```

31 tables. The ones that carry design weight:

- **`work_items`** — the leased queue. Its partial index (`WHERE status = 'ready'`)
  is the most performance-critical object in the schema: it is consulted on every
  worker poll, and without the predicate the scan degrades as completed history
  accumulates.
- **`run_checkpoints`** — `(run_id, seq)` unique. The concurrency guard.
- **`outbox`** — written in the same transaction as the change it describes.
- **`idempotency_keys`** — the key *is* the primary key, so claiming is an insert
  and uniqueness is enforced by the index rather than by application logic.
- **`agent_versions`** — a partial unique index permits exactly one active version
  per agent, and a check constraint forbids activating an unevaluated one.

Every tenant-scoped table carries `org_id` from the first migration, so enabling
multi-tenancy later is an authorisation change rather than a backfill.

Money is `NUMERIC(18,8)`, never float. These rows are summed over millions of calls,
and a dashboard number that does not reconcile poisons trust in every number
beside it.

## 8. Performance budgets

| Metric | Target |
|---|---|
| Dashboard first contentful paint | < 1.5s |
| Accept → first node running (p95) | < 500ms |
| Node transition overhead, excluding provider time (p95) | < 50ms |
| Event → WebSocket delivery (p95) | < 250ms |
| Webhook acknowledgement | < 100ms |
| Sustained concurrent runs | 25 active / 500 queued |
| Crash recovery | resumes within the 30s lease TTL, no state loss |
| Token accounting visible in UI | < 2s after the call completes |

The webhook budget is the one with teeth: sources retry aggressively when
acknowledgement is slow, so a regression there shows up as duplicate inbound
traffic rather than as a latency graph.

## 9. Testing

| Layer | What it covers |
|---|---|
| Static | ruff, mypy strict, `import-linter` boundary contracts |
| Unit | domain invariants, state machines, the trust boundary |
| Schema | DDL compiled against the Postgres dialect — partial indexes, constraints, tz-aware timestamps |
| Contract | one conformance suite run against every adapter of a port |
| Integration | real Postgres in a container; the database is never mocked |
| Workflow | full graph execution with a stubbed LLM |
| Chaos | worker death, provider outage, lease expiry |
| E2E | Playwright against the running stack |

Contract tests matter more than they look. An adapter that raises
`httpx.HTTPStatusError` instead of `ProviderRateLimitedError` breaks the retry
service silently, and only a conformance suite catches it.

## 10. What is deliberately absent

| Not built | Why | Revisit when |
|---|---|---|
| Kafka / Redis | Postgres covers queue and pub/sub, and keeps the outbox atomic (ADR-0003) | a second consuming service exists |
| Neo4j | nothing here needs deep traversal (ADR-0004) | link traversal exceeds 3 hops or 1M edges |
| Temporal | the durability layer is the demonstration (ADR-0002) | workers span more than one host |
| Kubernetes | one host, one compose file (ADR-0001) | availability requirements exceed "restart it" |
| RBAC | schema is ready, enforcement is not | a second user needs isolation |
