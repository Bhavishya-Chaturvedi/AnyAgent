# Architecture Decision Records

One record per decision that would be expensive to reverse. Written when the
decision is made, not retrospectively — an ADR reconstructed after the fact
records the justification, not the reasoning.

Each record states the trigger that should cause it to be revisited. A decision
with no revisit condition is a decision nobody will ever reopen, however wrong it
becomes.

| # | Decision | Status |
|---|---|---|
| [0001](0001-local-first-with-public-ingress.md) | Local-first deployment with public webhook ingress | Accepted |
| [0002](0002-langgraph-with-postgres-durability.md) | LangGraph with a hand-built Postgres durability layer | Accepted |
| [0003](0003-postgres-as-the-only-datastore.md) | One Postgres, not Postgres plus Redis plus Kafka | Accepted |
| [0004](0004-defer-the-graph-database.md) | Defer the graph database behind a port | Accepted |
| [0005](0005-structural-injection-containment.md) | Prompt-injection containment is structural, not heuristic | Accepted |
| [0006](0006-agents-are-not-services.md) | Only nondeterministic LLM components are agents | Accepted |

## Revisit triggers at a glance

| ADR | Revisit when |
|---|---|
| 0001 | Sustained concurrent runs exceed ~25, or a second user needs isolation |
| 0002 | Workers span more than one host, or chaos tests find durability bugs faster than they can be fixed |
| 0003 | A second consuming service exists, or outbox lag grows under normal load |
| 0004 | Memory traversal exceeds 3 hops, p95 exceeds 100ms, or the link graph passes ~1M edges |
| 0005 | Never relaxed. Additions only. |
| 0006 | A service genuinely needs nondeterministic judgement |

## Format

Context · Problem · Options considered · Decision · Trade-offs · Consequences ·
Future revisions.

Options considered must include what was rejected and why. An ADR that lists only
the chosen option is a description, not a decision record — and the rejected
options are what a future reader actually needs.

## RFCs

RFCs live in [`../rfc/`](../rfc/) and are written only for subsystems where the
design is genuinely contested. Most decisions need a paragraph in an ADR, not a
document. Planned: RFC-001 durability layer (M1), RFC-002 plugin contract (M5),
RFC-003 memory tiers (M7).
