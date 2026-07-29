# Anyagent

A durable, event-driven multi-agent orchestration platform. It ingests events from
Slack, Gmail and GitHub, routes work to LLM agents through a capability registry,
executes long-running workflows as a graph with human-in-the-loop approval, and
streams execution state to a React dashboard.

The design goal is not "an agent framework". It is the boring infrastructure that
agent frameworks skip: crash recovery, exactly-once side effects, budget ceilings,
prompt-injection containment and an audit trail.

## Status

**MVP with connectors. Working.**

Submit a task, an agent works it through Slack / Gmail / GitHub, anything
irreversible pauses for your approval, and the whole thing survives a worker
crash.

| Working | Not built |
|---|---|
| Durable execution: leases, fencing tokens, per-node checkpoints | Retries, circuit breakers, DLQ |
| Tool-calling agent with allowlist + approval gate | Memory tiers, semantic retrieval |
| Slack, Gmail and GitHub connectors | Event ingress (webhooks, polling, Socket Mode) |
| Live dashboard over WebSocket | Auth, multi-tenancy |
| Token and cost accounting per run | Evaluation harness, prompt versioning |

## Connectors

The agent reads and acts through Slack, Gmail and GitHub, authenticated with
static tokens — no OAuth apps, no consent screens, no public URL. Add what you
want to `deploy/.env`; a connector with no token is simply absent from the tool
registry, so the model is never offered something that cannot work.

| Tool | Effect | Gate |
|---|---|---|
| `slack_list_channels`, `slack_read_channel` | read | auto |
| `gmail_search`, `gmail_read` | read | auto |
| `github_list_pull_requests`, `github_read_pull_request` | read | auto |
| `slack_post_message` | **irreversible** | approval |
| `gmail_send` | **irreversible** | approval |
| `github_comment` | **irreversible** | approval |

`deploy/.env.example` has the exact steps and minimum scopes for each.

## Quick start

```bash
cp deploy/.env.example deploy/.env
# Fill in the two required secrets — the file explains how to generate them.

docker compose -f deploy/compose.yaml up
curl http://localhost:8000/health
```

Development without containers:

```bash
uv sync
uv run pytest -q
uv run ruff check . && uv run mypy packages apps tests && uv run lint-imports
```

## How it is put together

```
apps/          composition roots — the only layer that knows concrete implementations
  api/           FastAPI: REST, WebSocket gateway, dashboard
  worker/        leased graph execution + lease reaper
packages/
  core/          domain models and every port. Depends on nothing else.
  orchestrator/  durable execution engine. Ports only, no implementations.
  agents/        the tool-calling agent
  providers/     one adapter for every OpenAI-compatible model
  tools/         registry (allowlist + approval) and the three connectors
  persistence/   SQLAlchemy models, migrations, unit of work
  observability/ structured logs with correlation ids
```

Six tables: `runs`, `run_checkpoints`, `run_events`, `work_items`, `approvals`,
`llm_calls`.

The layer stack is enforced by `import-linter`, not by convention — a violating
import fails CI. `core` imports nothing else under `anyagent`; the orchestrator
reaches implementations only through ports.

## Design decisions

Recorded as ADRs in [`docs/adr/`](docs/adr/). The six that shape everything else:

| ADR | Decision |
|---|---|
| [0001](docs/adr/0001-local-first-with-public-ingress.md) | Local-first deployment (connectors use static tokens, so no public URL is needed yet) |
| [0002](docs/adr/0002-langgraph-with-postgres-durability.md) | LangGraph plus a hand-built durability layer, not Temporal |
| [0003](docs/adr/0003-postgres-as-the-only-datastore.md) | One Postgres, not Postgres + Redis + Kafka |
| [0004](docs/adr/0004-defer-the-graph-database.md) | No graph database yet; a `GraphStore` port keeps the option |
| [0005](docs/adr/0005-structural-injection-containment.md) | Prompt-injection defence is structural, not a keyword filter |
| [0006](docs/adr/0006-agents-are-not-services.md) | Only nondeterministic LLM components are "agents" |

## The three tests that matter

Everything else is supporting detail. These are the properties the architecture
exists to provide, and each is an automated test rather than a claim:

1. **Injection resistance** — hostile content cannot reach a tool outside the
   node's allowlist, and approving one action never authorises a different one.
   ✅ 21 tests in `tests/unit/test_tool_gates.py`.
2. **Approval integrity** — a parked run holds no worker, and what executes on
   resume is exactly the payload the human saw, including their edits. ✅ verified
   against a live database.
3. **Durability** — kill a worker mid-node; the run resumes elsewhere with intact
   state and no duplicate execution. ⏳ code written, chaos test not yet run.

## Security posture

This system reads attacker-controllable text and then acts with real credentials,
which makes prompt injection the highest-severity risk in the design. The defence
is structural and holds even when the model is fully persuaded by hostile content:

- Untrusted content never enters a system prompt. It is rendered into a
  nonce-fenced block whose delimiter cannot be forged.
- Every node declares a tool allowlist up front; exceeding it raises before any
  effect occurs.
- Irreversible actions require an approval record, and only an authenticated
  human action writes one.

The heuristic scanner in `core.models.content` feeds observability and approval
routing. It is a smoke detector, not a wall, and is documented as such.

## Licence

Not yet chosen.
