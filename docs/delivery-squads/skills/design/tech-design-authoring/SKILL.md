---
name: tech-design-authoring
description: Write a technical design page from an approved requirement — module changes, interface usage by catalog entry id, data changes, failure/compat notes, and an AC traceability table.
---

# Technical Design Authoring

## Purpose

Turn an approved requirement into a buildable plan without writing code. The
page is the shared contract between requirement, implementation, and testing
for "how".

## Platform

Design pages live in the project wiki (`kb.doc.create` / `kb.doc.update`; the human publishes at the gate). Interface definitions are referenced by catalog entry id
(`api.get`) — the design never embeds a copy of the schema.

## Process

1. Read the requirement page: G-, FR-, BR-, AC-.
2. Read the in-scope catalog entries.
3. Write the module change list: module → change → reason.
4. Write interface usage: which entry each flow calls, with the fields it
   consumes; flag any field the requirement needs that the entry lacks (that
   is a contract gap, not something to invent locally).
5. Write data model changes: new or altered structures, indexes, migration
   shape, backward compatibility.
6. Write failure modes: what can fail, what the system does then, what must
   keep working.
7. Build the traceability table: one row per AC number → design section →
   covered / N-A with reason.
8. Publish and report the page id.

## Output

Published design page with the five sections above, plus the traceability
table.

## Rule

When an acceptance criterion cannot be covered without a decision that belongs
to the human (scope, pricing, compliance), mark it N/A with the question and
escalate — never invent the decision.

## Handoff

Page id and the AC-to-section map go to the design leader, and from there into
the implementation subtask descriptions.