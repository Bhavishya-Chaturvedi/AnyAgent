# Public deployment plan — Vercel · Render · Supabase · OpenRouter

Target: a public HTTPS URL a reviewer opens, signs into, and uses to watch real
multi-agent orchestration — no local setup, free tier where genuinely free.

Read §1 first. One item in it decides the whole topology.

---

## 1. The one thing that shapes everything

**Render's free tier has no background workers.** Background Workers are a paid
service type; the free tier covers web services only, and those **spin down after
~15 minutes idle** and take roughly 50 seconds to wake.

That matters because this system has a worker that holds leases and heartbeats. A
sleeping worker processes nothing, and a queue silently backs up.

*(Verify current terms yourself before committing — provider pricing moves, and I
would rather you check than trust a plan.)*

### Resolution: run the worker inside the API process

One Render web service, two asyncio tasks: the FastAPI app and the worker loop.

```
Render Web Service (free)
├── FastAPI  — REST, WebSocket, dashboard API
└── worker   — claim → execute → commit, + reaper + heartbeat
```

This is not a compromise dressed up as a design. At this scale one worker is
ample, and the durability layer already handles the failure mode: if the service
spins down mid-run, the lease expires, and when it wakes the reaper reclaims the
item and the run resumes from its last checkpoint. **Spin-down degrades into
exactly the crash-recovery path the system was built for.**

Trade-off stated plainly: a cold link takes ~50s to answer, and a run started
just before spin-down pauses until someone next visits. A GitHub Actions
keep-alive largely removes both.

Splitting them out later is a Render config change plus `RUN_WORKER=false`, not a
code change.

---

## 2. Architecture

```mermaid
flowchart TB
  subgraph V[Vercel · free]
    UI[Dashboard · static]
  end
  subgraph R[Render · free web service]
    API[FastAPI + WebSocket]
    WRK[worker loop · in-process]
  end
  subgraph S[Supabase · free]
    PG[(Postgres · state, queue, LISTEN/NOTIFY)]
  end
  OR[OpenRouter · nvidia/nemotron]

  UI -->|HTTPS| API
  UI -->|WSS| API
  API <--> PG
  WRK <--> PG
  WRK --> OR
  WRK -->|per-user credentials| EXT[Gmail · GitHub · Slack]
  GH[GitHub Actions cron] -->|keep-alive every 10 min| API
```

**Model:** `nvidia/nemotron-3-ultra-550b-a55b:free` via OpenRouter — free, and
already proven to handle tool calling here. It is slow (~20–30 s per reasoning
step), so the dashboard's live progress events matter: a reviewer must see the
agent working rather than a spinner. Budget a paid fallback (`gpt-4o-mini`,
≈$0.0002/run) if the free tier rate-limits during a demo.

---

## 3. Credential vault

Replacing environment-variable connectors, which are single-tenant by
construction and put the operator's tokens in the process environment of a
public service.

### Encryption

Envelope encryption, AES-256-GCM throughout:

```
root key (KEK)  ── from ANYAGENT_SECURITY__CREDENTIAL_ENCRYPTION_KEY
   └─ wraps ─► data key (DEK, random 256-bit, one per credential)
                  └─ encrypts ─► the secret
```

Stored per credential: `ciphertext`, `nonce`, `wrapped_dek`, `dek_nonce`,
`key_version`.

Why envelope rather than encrypting directly under the root:

- **Rotation is cheap.** Rotating the root re-wraps a handful of 32-byte keys
  instead of decrypting and re-encrypting every secret. Rotation you can afford
  to run is rotation that actually happens.
- **Blast radius.** A leaked DEK exposes one credential, not all of them.
- **Resumable.** `key_version` per row means an interrupted rotation leaves a
  coherent mix of versions, and re-running finishes the job.

GCM is authenticated: tampering with stored ciphertext fails to decrypt rather
than yielding attacker-chosen plaintext. The org id is bound in as associated
data, so a row copied between tenants will not decrypt.

### Lifecycle

| Stage | Behaviour |
|---|---|
| Create | Written encrypted, then immediately probed with a read-only call. A credential that cannot be verified is stored `unverified`, never silently accepted. |
| Read | Only the worker decrypts, only at tool-registry construction. The API returns metadata — plugin, account, scopes, verified-at — and **never** the secret. |
| Use | Registry is built per run from that run's credentials. One tenant's token is never in another's registry. |
| Rotate | `rotate_root_key` re-wraps DEKs; both versions valid during the pass. |
| Revoke | Deleted locally; upstream revocation where the provider supports it. Local-only revocation leaves a live token everyone believes is gone. |
| Purge | Removed with the owning org. |

### Least privilege, documented in the UI

| Connector | Minimum scope | Grants |
|---|---|---|
| GitHub | `repo` (or `public_repo`) | read repos and PRs, comment |
| Slack | `channels:read`, `channels:history`, `chat:write` | read and post in channels the bot joins |
| Gmail | app password | **full mailbox** — cannot be scoped down; the real cost of skipping OAuth |

The Gmail limitation is shown in the connect UI, not buried here.

### OAuth later, without touching the engine

Tools resolve credentials through the `CredentialVault` port. A static token and
an OAuth token with refresh are both "return a usable secret". Swapping them is a
new adapter plus a callback route; the orchestrator never learns the difference.

---

## 4. Rate limits and spend ceilings

A public URL with an LLM behind it is an open tap. Layered, all enforced
server-side:

| Layer | Limit | Why |
|---|---|---|
| Login attempts | 10 / 15 min / IP | Throttles guessing. Today there is only a constant-time delay. |
| Run submission | 20 / hour / IP | Already built. |
| Global daily runs | 200 / day | One IP is not the only way to spend money. |
| Global daily cost | $2 / day, hard stop | The ceiling that actually protects the balance. |
| Per run | 120k tokens, 25 provider calls | Already enforced pre-dispatch. |
| Per agent | iteration ceiling per spec | Bounds a model that loops. |
| WebSocket | 5 concurrent / IP | Cheap to open, not free to serve. |

Global ceilings are counted in Postgres, not in process memory, so they survive a
restart and hold across replicas.

---

## 5. Environment variables

**Vercel** (public by design):

| Variable | Example |
|---|---|
| `VITE_API_URL` | `https://anyagent-api.onrender.com` |

**Render** (secret):

| Variable | Notes |
|---|---|
| `ANYAGENT_ENVIRONMENT` | `production` — enables the hardening validator |
| `ANYAGENT_DATABASE__DSN` | Supabase **pooler**, port 6543, `postgresql+asyncpg://` |
| `ANYAGENT_SECURITY__ACCESS_PASSWORD` | the gate |
| `ANYAGENT_SECURITY__JWT_SECRET` | 48-byte random |
| `ANYAGENT_SECURITY__CREDENTIAL_ENCRYPTION_KEY` | 48-byte random — **back this up; losing it orphans every stored credential** |
| `ANYAGENT_SECURITY__PUBLIC_BASE_URL` | the Vercel origin (https enforced in production) |
| `ANYAGENT_SECURITY__CORS_ORIGINS` | the Vercel origin only; wildcard rejected in production |
| `ANYAGENT_PROVIDERS__DEFAULT_PROVIDER` | `openrouter` |
| `ANYAGENT_PROVIDERS__OPENROUTER_API_KEY` | |
| `ANYAGENT_PROVIDERS__OPENROUTER_MODEL` | `nvidia/nemotron-3-ultra-550b-a55b:free` |
| `ANYAGENT_BUDGET__*` | ceilings from §4 |
| `RUN_WORKER` | `true` — runs the worker in-process |

**Never set in production:** `ANYAGENT_CONNECTORS__*`. Those are the local
single-tenant path; leaving them set is a live backdoor to the operator's
accounts.

Supabase free allows few direct connections — use the transaction pooler and keep
`pool_size` at 5.

---

## 6. Service configuration

**Vercel** — static only, root `apps/web`, no serverless functions. Preview
deploys per PR come free.

**Render** — one web service from `deploy/Dockerfile`, health check `/health`,
pre-deploy command `alembic upgrade head` (not the entrypoint: replicas would
race the same migration).

**Supabase** — Postgres only. Apply `0001`. Enable RLS once multi-user lands;
`org_id` is already on every scoped table, so each policy is one predicate.
Keep-alive cron defeats the 7-day pause.

---

## 7. CI/CD

```
push to main
  ├─ gate: format · lint · types · boundaries · 355 tests · migrations up+down
  ├─ deploy API → Render (deploy hook)
  ├─ deploy web → Vercel
  └─ smoke: /health · login · create run · poll to completion · Playwright E2E
```

Deploy only on green; a failed smoke rolls back to the previous Render deploy.

---

## 8. Cost

| Item | Free tier | Realistic |
|---|---|---|
| Vercel | static hosting | **$0** |
| Supabase | 500 MB Postgres | **$0** with keep-alive |
| Render | web service, spins down when idle | **$0** — or $7/mo to remove spin-down |
| OpenRouter | `:free` model | **$0**, rate-limited |
| **Total** | | **$0**, with a ~50 s cold start |

Genuinely free on this stack, unlike the Railway variant. The cost is latency,
not money. $7/mo on Render removes the cold start if a demo needs to be instant.

---

## 9. Work remaining

| # | Work | Size |
|---|---|---|
| 1 | Credential vault: schema, envelope encryption, connect/verify/revoke API + UI | large |
| 2 | Global rate limits and daily spend ceiling in Postgres | medium |
| 3 | Login attempt throttling | small |
| 4 | `RUN_WORKER` in-process worker mode | small |
| 5 | Split dashboard to `apps/web/` for Vercel | small |
| 6 | Supabase pooler config + keep-alive workflow | small |
| 7 | Render service + pre-deploy migration | small |
| 8 | Playwright E2E + CD workflow | medium |

Items 1–3 are security and must land before the URL is public. Items 4–7 are a
day. Item 8 is what proves the deployment actually works rather than merely
starting.
