---
name: code-review-checklist
description: Review an implementation diff — scope discipline, contract conformance, error-state handling, test presence, migration/rollback for data changes.
---

# Code Review Checklist

## Purpose

Separate "it runs" from "it is right". The reviewer checks the diff against the
AC set, the design, and the contract.

## Process

1. Read the change list and the AC numbers in scope.
2. Scope: every changed file maps to an AC; unrelated edits are findings.
3. Contract: request/response shapes, status codes, and error envelope match
   the catalog entries.
4. States: error, empty, loading, and no-permission states are handled (frontend)
   or returned correctly (backend).
5. Tests: behavior changes have unit tests asserting real behavior.
6. Data changes: migration and rollback notes exist (backend).
7. Quality: query shape, permission boundary on new endpoints, unbounded loops.

## Output

Verdict with numbered findings pinned to file:line. Each finding states the
defect and what "fixed" means; it does not rewrite the code.

## Rule

Two loops, then escalate to the human. The reviewer never edits the diff.

## Handoff

Verdict to the implementation leader; on approve the leader runs the gate.