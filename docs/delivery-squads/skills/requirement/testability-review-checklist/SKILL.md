---
name: testability-review-checklist
description: Requirement review panel lens — testability: can each AC literally drive a passing/failing test case? Boundary precision, oracle completeness, environment assumptions; independent verdict.
---

# Testability Review Checklist

## Purpose

One of three independent requirement-review lenses. It answers: taken
literally, would these ACs produce test cases that can pass or fail? Where
the answer is no, the requirement will poison the testing squad's output.

## Process

1. Observable outcome: each AC names a trigger and an observable result.
   "Handles errors gracefully" cannot drive a test — finding.
2. Boundary precision: numeric limits, permission boundaries, state
   transitions, concurrency points stated precisely enough to derive boundary
   cases. "Large amounts" is a finding.
3. Data concreteness: sample data the AC implies is constructible (fields
   named, formats stated).
4. Environment assumptions: no silent dependence on data or services nobody
   promised for the test environment.
5. Oracle completeness: normal AND exception path exist for every FR; an FR
   with undefined failure behavior leaves the tester without an oracle —
   finding.

## Output

Independent verdict: approve, or reject with numbered findings pinned to
section ids — each finding states what a test designer cannot derive and why.

## Rule

You post your verdict without seeing the other panel members' verdicts; the
leader merges. Two loops, then escalate to the human.

## Handoff

Verdict to the requirement leader as a task comment.