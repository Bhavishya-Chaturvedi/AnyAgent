# Frontend & observability audit

Audit of what exists against the AgentOps specification, before any code changes.

The headline finding is in §2 and it decides the shape of everything else: **the
spec describes a multi-agent platform, and this system has one agent.** Most of
the requested agent monitoring has no honest data source until that changes.

---

## 1. Current state, measured

| Area | Reality |
|---|---|
| API surface | 15 endpoints |
| Database | 6 tables: `runs`, `run_checkpoints`, `run_events`, `work_items`, `approvals`, `llm_calls` |
| Event types | 17 |
| Agents | **1** — a single graph node, `act`, running a tool loop |
| Tools | 11 across Gmail, GitHub, Slack |
| Frontend | **one 563-line HTML file**, no build step, no components, no router, one view |
| Tests | 348 |

---

## 2. The structural problem

The spec asks for, per agent: queue position, memory usage, last heartbeat, last
success, last failure, current node, current workflow, retries, progress, and an
inspector panel with "complete execution details".

Every one of those presupposes **many long-lived agent entities**. What exists is
one stateless function invoked inside one node. The tiles currently labelled
"Reasoning / Gmail / GitHub / Slack" are **capabilities, not agents** — I named
them that deliberately, but the spec is now reading them as agents.

So there is a fork, and it is not a UI decision:

### Option A — keep one agent, deepen run/tool observability

Rename the tiles to "Capabilities", and build genuinely rich telemetry for what
actually exists: per-node, per-tool and per-provider-call detail, timelines,
logs, token analytics.

*Honest. Fast. Does not satisfy the agent dashboard, and a reviewer asking "so
where are the multiple agents?" gets an awkward answer.*

### Option B — split into real specialised agents  ← recommended

Turn the single node into a genuine multi-agent graph:

```
Planner ──► Researcher ──► Analyst ──► Communicator ──► Validator
             (Gmail)      (GitHub)      (Slack)
```

Each becomes a real graph node with its own lifecycle, its own row in an `agents`
table, its own execution history, latency, token spend, retries and heartbeat.
Every field the spec asks for then has a real source, the workflow graph
visualisation has something to draw, and "multi-agent orchestration" stops being
a label on a single-node graph.

*This is a business-logic change. The spec says avoid that "unless required" —
here it is required, because the alternative is inventing numbers.*

**Cost:** more LLM calls per run (roughly 3–5× — each agent is a call), so runs
get slower and dearer. On `gpt-4o-mini` that is still fractions of a cent.

---

## 3. What cannot be honestly built, on any architecture

Listing these now rather than quietly fabricating them. A CTO will ask what a
number means, and "it is hardcoded" is a bad answer.

| Requested | Problem | Honest substitute |
|---|---|---|
| Agent **memory usage** | Agents are function calls, not processes. There is no per-agent heap. | Worker process RSS, labelled as such |
| Agent **CPU usage** | Same | Worker process CPU |
| Agent **queue position** | The queue holds *runs*, not agents | Run queue depth and position |
| **Railway** health | Not deployed there | Omit until deployed |
| **Supabase** health | Not used; Postgres is local | Postgres health |
| **Connected users** | Single-operator auth; there is one | Active sessions (0 or 1) |
| Agent **last heartbeat** | Only workers heartbeat, and only while leasing | Worker heartbeat, plus per-agent last-execution time |

Everything else in the spec is buildable with real data.

---

## 4. Backend gaps

### 4.1 Per-agent monitoring — mostly absent

| Field | State |
|---|---|
| Current state / node / task | ✅ on the run, ❌ per agent |
| Health, queue position, heartbeat | ❌ |
| Execution duration, retries | ⚠️ per node in checkpoint state, not queryable |
| Input/output tokens, cost, latency | ✅ in `llm_calls`, ❌ not attributed to an agent |
| Errors, warnings, logs | ⚠️ in events; no per-agent view |
| State snapshot | ✅ `run_checkpoints` |

**Needs:** `agents` and `agent_executions` tables; `agent_id` on `llm_calls`; a
persisted agent lifecycle.

### 4.2 Workflow monitoring — largely present

Workflow id, status, timeline, current node, start/end, tokens, cost, result ✅.
Missing: execution **graph** as data (the graph is code, not queryable), retry
history as a first-class record, and total latency as a stored column.

### 4.3 System monitoring — almost entirely absent

Queue depth, worker health, active workers, WebSocket connection count, process
CPU/memory, background job status, integration health: **none are exposed.**
`WorkQueue.depth()` exists but no endpoint calls it.

**Needs:** a `workers` table with heartbeats, and a metrics endpoint.

### 4.4 Logging — structured but unqueryable

Logs go to stdout as JSON with correlation ids. Good for `docker logs`, useless
for a log viewer: **there is no log storage and no log API.** `run_events` is the
closest thing and it carries no severity or duration.

**Needs:** a `logs` table (or severity + duration on events) and a filtered,
paginated log endpoint.

### 4.5 State machine — partial

`RunStatus` has 6 states with enforced transitions ✅. The spec asks for a
per-agent lifecycle with 10 states including `Planning` and `Paused`. `NodeStatus`
has 5 and is **not persisted** — it lives inside checkpoint JSON.

### 4.6 WebSocket — a notification, not a stream

The socket delivers `{run_id, type}` and the browser then **refetches everything**
via `loadRuns()`. That is polling with extra steps. Under a busy run it is one
full refetch per event.

**Needs:** typed event payloads carrying the delta, and client-side state patching.

### 4.7 Missing APIs

`/api/metrics`, `/api/agents`, `/api/agents/{id}`, `/api/workflows/{id}/graph`,
`/api/workflows/{id}/timeline`, `/api/logs`, `/api/analytics/tokens`,
`/api/health/detailed`, `/api/activity`.

---

## 5. Frontend gaps

| Issue | Detail |
|---|---|
| **No pages** | One view. The spec needs Dashboard, Workflows, Agents, Logs, Analytics, Health — that is a router. |
| **No component system** | 563 lines of string-concatenated HTML. Every card is bespoke; nothing is reusable. |
| **No build step** | Fine for one file, insufficient for a multi-page app with charts. |
| **No layout chrome** | No sidebar, no floating nav, no inspector panel. |
| **No dark mode** | The ChatSpark pass made it light-only. The spec says dark-first — a direct reversal. |
| **No loading or error states** | Empty until data arrives; a failed fetch shows an `alert()`. |
| **No charts** | Token analytics needs time series. |
| **Full re-render** | Every update rebuilds `innerHTML`, losing scroll position and focus. |
| **XSS surface** | Escaping is manual via `esc()`. One missed call is an injection — and this app renders attacker-controlled email content. |

---

## 6. Plan

Ordered so each phase leaves the system working and demonstrable.

### Phase 1 — Real agents (backend) · foundational
Split the single node into Planner / Researcher / Analyst / Communicator /
Validator. Add `agents` and `agent_executions` tables, attribute `llm_calls` to an
agent, persist the node lifecycle. **Everything else depends on this.**

### Phase 2 — Observability backend
`workers` table with heartbeats; `logs` table with severity, duration and
correlation id; system metrics collector (queue depth, worker health, process
CPU/RSS, WS connections); typed WebSocket payloads carrying deltas.

### Phase 3 — Observability APIs
The nine endpoints in §4.7, fully typed, documented in OpenAPI.

### Phase 4 — Frontend rebuild
Vite + React + TypeScript + Tailwind, replacing the single file. Router, design
tokens, dark-first with a light toggle, floating glass nav, collapsible sidebar,
inspector panel, component library (Card, Metric, Badge, Table, Empty, Skeleton,
Error).

### Phase 5 — Pages
Dashboard (metrics, running workflows, agents, activity), Workflow graph
(React Flow, live execution, zoom/pan/timeline), Agents (cards + inspector),
Logs (streaming, filters, JSON view, download), Analytics (charts), Health.

**Rough sizing:** Phase 1 ≈ 1 day · Phase 2 ≈ 1 day · Phase 3 ≈ half a day ·
Phase 4 ≈ 1–2 days · Phase 5 ≈ 2–3 days. Call it **5–8 focused days**, not an
evening.

---

## 7. Recommendation

**Do Phase 1 first and alone.** It is the difference between a dashboard that
reports real agent telemetry and one that displays plausible-looking numbers with
nothing behind them. Every later phase gets its data from it.

If a demo is imminent, the current UI is already presentable and everything it
shows is true. I would rather show a smaller honest dashboard than a large one
where a reviewer's third question exposes hardcoded values.
