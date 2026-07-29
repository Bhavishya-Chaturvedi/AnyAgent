# Anyagent — Review Guide

A durable multi-agent orchestration platform. It reads your Gmail, GitHub and Slack,
reasons over them with four specialised agents, and takes actions in the outside
world — with every irreversible action stopped for human approval first.

Built solo. Runs with one command. This page is written to be skimmed.

---

## Run it

```bash
git clone <repo> && cd Anyagent
cp deploy/.env.example deploy/.env     # add your keys — see the file's comments
docker compose -f deploy/compose.yaml up
open http://localhost:8000
```

Three containers: Postgres, API, worker. Nothing else to install. Without an API key
it still starts — the worker falls back to an echo provider so the stack is
demonstrable on a bare checkout.

---

## Status of each capability

| Capability | Status | Notes |
|---|---|---|
| Review GitHub PRs | **Working** | Resolves the repo itself, reads the diff, writes a real review |
| Post the review back to GitHub | **Working, approval-gated** | `github_comment` on a PR or issue |
| Send email — one or many recipients | **Working** | Multiple addresses go in `to`, comma-separated |
| Read Gmail and summarise | **Working** | Search, read, summarise across threads |
| Push commits/branches to GitHub | **Not built** | The GitHub tools read and comment; there is no git write path |
| Read Slack and summarise | **Working — needs the bot invited to a channel** | See below |
| Gmail → summary → post to Slack | **Working — needs the bot invited to a channel** | See below |

### The one setup step

Slack refuses to let a bot read or post in a channel it has not joined — including
channels it can otherwise see. Run this once, inside whichever channel you want to
test:

```
/invite @anyagent
```

Alternatively, grant the app the `channels:join` scope and reinstall it; the code
then joins public channels by itself. Either way works. Until one of them is done,
both Slack workflows fail with a message telling you exactly this.

---

## The agents

Four agents, not one. Each is a real graph node with its own execution record,
latency and token spend.

```
Planner ──► Researcher ──► Operator? ──► Validator
```

| Agent | Role | Tools it holds |
|---|---|---|
| **Planner** | Reads the task, decides what to gather and whether any action is needed | **None.** Reasons only |
| **Researcher** | Gathers everything the task needs. Resolves loose references — "the fitness tracker repo" — by searching | **Read-only.** 8 tools across Gmail, GitHub, Slack |
| **Operator** | Performs actions others can see: send email, post to Slack, comment on GitHub | Read tools **+ 3 write tools** |
| **Validator** | Reviews what happened and writes the final answer | **None.** Cannot change anything |

The Operator is skipped entirely when the plan says no action is needed, so a
read-only task never pays for it.

**Why four and not one.** The Researcher is the agent that reads attacker-controlled
text — email bodies, PR descriptions, Slack messages. It holds no tool that can
write. Hostile instructions inside an email cannot talk it into sending one, because
the tool does not exist in its allowlist and the attempt is refused before any tool
is reached. That is a stronger guarantee than one agent holding every tool and being
asked nicely to behave. You can see the boundary in the UI: open the Researcher tile
and it lists `gmail_search`; open the Operator and it lists `gmail_send`.

---

## The 11 tools

| Gmail | GitHub | Slack |
|---|---|---|
| `gmail_search` | `github_list_repositories` | `slack_list_channels` |
| `gmail_read` | `github_read_repository` | `slack_read_channel` |
| `gmail_send` ⚠️ | `github_list_pull_requests` | `slack_post_message` ⚠️ |
| | `github_read_pull_request` | |
| | `github_comment` ⚠️ | |

⚠️ = irreversible, requires human approval.

Tools whose credentials are absent are never registered, so the model is never
offered something that cannot work.

---

## Human approval

Every irreversible action parks the run and waits. The run does not hold a worker
while it waits — it is a database row, so it can wait for days at zero cost.

What matters is the resume path: on approval the system executes **exactly the
payload the human saw**. It does not re-prompt the model, which could produce a
different action than the one that was approved. Reject and the run is cancelled
with the reason recorded.

---

## The model provider

Primary is **NVIDIA Nemotron on OpenRouter's free tier** — chosen so the whole
system can be demonstrated at zero cost.

Free tiers rate-limit hard, so there is a configured failover: on a *retryable*
error the request is retried against a second model, and the worker backs off
exponentially with jitter, honouring any `Retry-After` the provider sends.
Authentication failures and malformed requests do **not** fail over — they fail
identically everywhere, so trying again would spend three times the quota to learn
nothing.

**Swapping providers is one config line**, because everything speaks the OpenAI wire
format behind a single `LLMProvider` port:

```yaml
ANYAGENT_PROVIDERS__DEFAULT_PROVIDER: openrouter   # or nvidia | openai | groq | ollama
```

- **OpenAI, Groq, NVIDIA, Ollama** — first-class, each with its own settings block.
- **Claude and Gemini** — work today through OpenRouter by naming the model
  (`anthropic/claude-...`, `google/gemini-...`).
- **Direct Anthropic / Gemini SDKs** — would need a small adapter; the port is there
  for it, but I have not written one, and I would rather say so than imply otherwise.

Ollama is supported for fully local, zero-egress operation.

---

## Observability

Everything below is real data from the running system, not a mock.

**Six dashboard views** — Runs, Agents, Logs, Analytics, Health, and a live run detail
with an animated execution graph. The agent currently working glows; it is the only
thing in the product that animates, so it always reads as "this is happening now".

**Live, not polled.** Postgres `LISTEN/NOTIFY` fans out to a WebSocket, so node
transitions appear as they happen.

**Health** — `/health` (liveness), `/health/ready` (readiness),
`/api/health/detailed` (per-connector). Connectors report as *configured*, never as
*healthy*: holding a token is not proof it works, and the dashboard does not claim
otherwise.

**Metrics** — queue depth, lease age, worker RSS and CPU sampled from the real
process, run throughput, success rate, per-agent latency and token spend.

**Token and cost analytics** — every provider call is recorded with usage, cost,
latency and the model that actually answered, so a failover is visible in the data
rather than hidden.

**Logs** — structured `structlog` output with correlation IDs, and automatic
redaction of anything that looks like a secret (including camelCase keys such as
`accessToken`).

**API surface** — 21 endpoints. Every data route requires an authenticated session.

---

## Durability

The system is built to survive being killed. This is the part I would most want a
reviewer to look at.

- **Leases.** Work is claimed with `SELECT ... FOR UPDATE SKIP LOCKED`, with a
  heartbeat and a fencing token. Workers skip rows other workers hold rather than
  contending for them, so `--scale worker=3` is safe.
- **A reaper** reclaims leases from workers that died holding them.
- **Checkpoint per node.** Every transition writes state, run header, events, token
  accounting and the next work item in **one transaction**. Accounting cannot drift
  from execution because there is no way to commit one without the other.
- **Graceful shutdown.** SIGTERM lets the in-flight node finish and commit rather
  than wasting a model call on every deploy.
- **Bounded everything** — node-visit ceilings, tool-iteration ceilings, per-run
  token and call budgets enforced *before* dispatch, not detected after.

---

## Security

- **Access gate** — argon2 password hashing, JWT in an httpOnly cookie. Enforced at
  the API, not just hidden in the UI; anonymous calls to data routes get 401.
- **Login throttling** that charges *failed* attempts only, so a legitimate user is
  never locked out by their own successful logins.
- **Credential vault** — AES-256-GCM envelope encryption. A root key wraps a
  per-credential data key; the tenant id is bound in as associated data, so a row
  copied between tenants will not decrypt. Rotation re-wraps 32-byte keys rather
  than re-encrypting every secret, which is what makes rotation cheap enough to
  actually happen. Credentials are never stored in plaintext.
- **Prompt-injection containment** — untrusted content is wrapped in
  nonce-delimited fences, so it cannot close its own block and escape into
  instruction context. Per-agent tool allowlists are the real boundary, and they are
  enforced in the tool registry rather than requested in a prompt.
- **Secret redaction** in every log line.

---

## Engineering

| | |
|---|---|
| Tests | **377 unit + integration, 15 Playwright** driving a real browser |
| Types | `mypy --strict` clean across 67 source files |
| Lint | `ruff` clean |
| Architecture | **3 import-linter contracts** enforced in CI — the orchestrator physically cannot import a concrete provider or tool, only ports |
| Structure | uv workspace, 8 distributions, PEP 420 namespace packages |
| Schema | 12 tables, Alembic migrations |
| Docs | 6 ADRs recording the decisions and their trade-offs |

The Playwright suite is the interesting one: it drives the actual browser against
the actual stack, so it catches what unit tests structurally cannot — that the login
gate really blocks, that the WebSocket really connects, and that the approval card
really appears before anything irreversible happens.

### Deliberate trade-offs

Recorded properly in `docs/adr/`, but in short: no Kafka, no Redis, no Neo4j, no
Temporal, no Kubernetes. One Postgres serves as relational store, work queue and
pub/sub bus. Each of those tools earns its keep at a scale this system is not at,
and each would be a second source of truth and another daemon to operate. They sit
behind ports, so adopting one later is a config change rather than a rewrite.

Building the durability layer by hand instead of adopting Temporal was the one place
I deliberately chose more work: it is the part of the system worth demonstrating.

---

## In progress

- Public deployment on **Vercel + Render + Supabase**
- Wiring the credential vault into the worker and API — it is built, encrypted and
  tested, but the connectors still read environment variables
- A connect/verify/revoke UI for credentials
- A database-backed global daily cost ceiling — the tables exist, enforcement does not
