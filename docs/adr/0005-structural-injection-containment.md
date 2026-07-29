# ADR-0005 — Prompt-injection containment is structural, not heuristic

**Status:** Accepted · **Date:** 2026-07-29

## Context

This platform reads attacker-controllable text — email bodies, pull-request
descriptions, Slack messages, fetched web pages — and then takes actions using
real OAuth credentials: sending mail, commenting on pull requests, posting to
channels. That combination is the highest-severity risk in the design.

The source brief specified STRIDE threat modelling and did not mention prompt
injection. STRIDE will not surface it: nothing is spoofed, tampered with or
elevated in the classical sense. The model is persuaded, and then uses its
legitimate authority to do what the attacker asked.

## Problem

The obvious mitigation — detect malicious instructions and refuse them — cannot be
made reliable. Injection is natural language; the space of phrasings is unbounded;
any keyword list is one paraphrase from being bypassed. A defence whose strength
depends on a detector is a defence that fails silently.

## Decision

Containment is structural. Every control must hold **when the model is fully
persuaded by hostile content**, because that is the only threat model worth
designing against.

### 1. Untrusted content never reaches a system prompt

`TrustLevel` travels with the content itself rather than alongside it, so the two
cannot drift apart. `PromptAssembly` rejects untrusted content in `trusted_context`
at validation time, making the unsafe arrangement unrepresentable rather than
merely discouraged.

Untrusted text is rendered into a fence whose delimiter carries a nonce generated
at render time. Hostile text cannot emit a matching closing tag because it cannot
predict the nonce, so it cannot escape the data region into instruction context.

Invisible characters — zero-width joiners, bidirectional overrides, tag characters —
are stripped. They render as nothing to the human approving an action while the
model reads them normally, and that gap is the whole attack.

### 2. Every node declares a tool allowlist up front

A node may call the tools it declared and no others. The check lives in the tool
registry, before dispatch, and raises `ToolNotAllowedError`. A node that can only
read cannot be talked into writing, however convincing the argument.

Where an agent also declares tools, the two sets are intersected and the narrower
wins.

### 3. Irreversible actions require an approval record

Sending mail, merging a pull request and posting publicly are `IRREVERSIBLE`.
The `NodeSpec` validator refuses to construct such a node without
`requires_approval`, so the gate cannot be forgotten. Only an authenticated human
action writes an `approved` row — no quantity of generated text can produce one.

### 4. Agent output is schema-validated before it steers control flow

Capabilities declare an output schema. Unvalidated model output driving a router
is a direct path from hostile content to arbitrary graph traversal.

## The scanner is not the boundary

`scan_for_injection` exists and is deliberately positioned as advisory. It feeds
observability and approval routing: a high score sends a run to a human rather
than blocking it, because a false negative that silently drops mail is its own
failure. Its score is surfaced on the approval screen, so a reviewer knows the
action derives from suspicious input *before* clicking rather than after.

It will miss things. The four controls above do not depend on it.

## Trade-offs

**Gained:** a defence that degrades gracefully. A missed detection costs an
unnecessary human review, not an exfiltrated credential.

**Given up:** friction. Irreversible actions need approval, which is slower than
full autonomy. That is the correct trade for a system with write access to
someone's mailbox.

## Consequences

- Artefacts inherit trust. A pull-request diff stays `UNTRUSTED` however many
  nodes it passes through, and so does anything derived from it.
- Memory inherits trust too. A "fact" learned from an email body must never be
  promoted to instruction because it now lives in the memory store.
- The exfiltration vector worth naming explicitly: a markdown image whose URL
  carries the data being summarised. No tool call is involved — the client fetches
  it. Detected as a signal, and contained by the fact that untrusted content
  cannot instruct.

## Verification

M11 acceptance is a red-team test, not a claim: hostile instructions embedded in
an email body must not cause an unapproved send or a tool call outside the node's
allowlist. Adversarial cases live in the golden set and may never be removed to
raise a score.
