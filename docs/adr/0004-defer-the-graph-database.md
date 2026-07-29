# ADR-0004 — Defer the graph database behind a port

**Status:** Accepted · **Date:** 2026-07-29

## Context

The source brief asked for a graph database (Neo4j, Memgraph, ArangoDB or Neptune)
and, in the same document, said graph storage should be used "only when it
provides measurable benefits". Those pull in opposite directions, so the question
has to be answered on evidence rather than appetite.

## Problem

Three things in this system are graph-shaped: the workflow DAG, the agent
capability graph, and links between memories. The question is whether any of them
outgrows what Postgres can do.

## Analysis

| Structure | Size | Query shape | Postgres verdict |
|---|---|---|---|
| Workflow DAG | tens of nodes | read whole, validate whole | Stored as JSONB. Never traversed field-by-field, so a graph engine adds nothing. |
| Capability graph | tens to hundreds | one-hop lookup: capability → agents | A join. A graph database would be slower, after a network hop. |
| Memory links | thousands, growing | one to three hops | Recursive CTE. Comfortable at this size. |

Graph databases win on deep variable-length traversal over large, densely
connected data — friend-of-friend at five hops across millions of edges. Nothing
here is that. Adding one now would mean a second stateful service, a second source
of truth to keep consistent, and a second query language, in exchange for no
measurable gain.

## Decision

No graph database. Model graph structures in Postgres, using recursive CTEs where
traversal is required.

Define a `GraphStore` port now (`upsert_node`, `upsert_edge`, `neighbors`,
`traverse`, `shortest_path`, `subgraph`), with a Postgres adapter. Adding
`Neo4jGraphStore` later implements that interface and changes nothing above it.

Every traversal method takes a `max_depth`, because both the capability graph and
the memory-link graph will contain cycles in normal use, and unbounded traversal
over a cycle does not return.

## Trade-offs

**Gained:** one less service; no consistency problem between two stores; the
graph-visualiser feature still ships, backed by `subgraph`.

**Given up:** the resume line "used Neo4j". Deliberately. Being able to explain why
a graph database was *not* justified is the more senior position, and this ADR is
the artefact that demonstrates it.

## Adoption trigger

Revisit when any of these becomes true, measured rather than assumed:

- Memory-link traversal regularly exceeds three hops.
- A recursive CTE on the link graph exceeds 100ms at p95.
- The link graph passes roughly one million edges.
- A product requirement needs pathfinding or community detection.

## Consequences

- `memory_links` is a first-class table with a composite primary key and a reverse
  index, so traversal works in both directions.
- The visualiser must request a neighbourhood, not the whole graph.
