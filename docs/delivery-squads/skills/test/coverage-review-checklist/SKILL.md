---
name: coverage-review-checklist
description: Judge testing completeness from the coverage matrix — every in-scope AC lit or explicit N/A, no untriaged bug, flaky count within tolerance; verdict by AC number.
---

# Coverage Review Checklist

## Purpose

Answer "is this actually tested?" from platform facts, not from a narrative
report.

## Process

1. Open the coverage summary for the requirement and version in scope.
2. Walk the AC list: every criterion has lit cells or an explicit N/A with a
   reason. A gap cell is a finding.
3. Check the surface coverage: a criterion with an API surface needs API-axis
   cells; a criterion with UI needs UI-axis cells.
4. Read the open bug list: no product bug untriaged; deferred bugs carry the
   human's deferral note.
5. Check the flaky count against the strategy tolerance.

## Output

Verdict in the task comment: approve, or reject with gaps listed by AC number
and coverage axis.

## Rule

Verdicts quote cell states, not impressions. Two loops, then escalate.

## Handoff

Verdict to the testing leader for the testing handoff; the report is generated from the same
matrix.