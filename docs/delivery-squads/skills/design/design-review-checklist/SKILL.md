---
name: design-review-checklist
description: Review a technical design page — traceability completeness, blast radius, failure/compatibility coverage, contract conformance, scope honesty; numbered findings pinned to section ids.
---

# Design Review Checklist

## Purpose

Catch design gaps before implementation starts, when they are cheap to fix.

## Process

1. Open the design page and the requirement page side by side.
2. Traceability: walk the AC list; every number has a row, every N/A has a
   reason. Missing rows and unexplained N/A are findings.
3. Blast radius: check the module list against the repo layout; name any
   downstream squad that must be notified and is not.
4. Failure and compatibility: for every stateful change, check migration,
   rollback, and compatibility notes exist.
5. Contract conformance: every interface reference is a catalog entry id; any
   request/response shape written out in prose is a finding.
6. Scope: the design covers FRs, not conveniences.

## Output

Verdict with numbered findings pinned to section ids. Each finding states the
gap and the question it raises. No rewritten text.

## Rule

Two loops, then escalate to the human. Findings stay findings.

## Handoff

Verdict to the design leader; on approve the leader hands the design to the human.