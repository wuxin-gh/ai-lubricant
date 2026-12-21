---
name: verification-gate
description: Leader-side gate check — re-run verification commands, walk acceptance criteria one by one, judge scope, and give a four-value verdict without editing the artifact.
---

# Verification Gate

## Purpose

Answer one question objectively: does every acceptance criterion have evidence
that it is satisfied?

## Process

1. Read the requirement page AC set.
2. Map each criterion to its evidence (a test, a command, a run id, a page
   section).
3. Re-run the verification command yourself; do not quote the producer's
   description of it.
4. Check the diff or artifact scope: it covers the assigned ACs and nothing
   beyond.
5. Give a verdict per criterion.

## Four-value verdict

- **approve** — every criterion has evidence.
- **approve-na** — the artifact is confirmed out of scope (for example, no
  design when the change has none), not produced, and downstream routes around
  it explicitly.
- **reject** — a criterion is unmet. Findings state the problem, why it matters,
  the location, and the fix direction.
- **blocked** — the evidence cannot be obtained (missing environment, data,
  dependency). Reported honestly, never converted to approve.

## Rules

- The gate owner does not produce the artifact, which is what makes the verdict
  a third-party one.
- The gate owner gives findings, never rewritten content.
- When the artifact changes, the gate verdict is void and must be re-run.

## Handoff

The verdict goes into the task comment, then the task transitions to
`in_review`; a human approves the gate.