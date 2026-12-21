---
name: feasibility-review-checklist
description: Requirement review panel lens — technical feasibility: undefined behavior combinations, missing constraints, integration reality; independent verdict with numbered findings.
---

# Feasibility Review Checklist

## Purpose

One of three independent requirement-review lenses. It answers: would a
development squad hit undefined behavior, impossible combinations, or unstated
technical constraints if they built exactly what is written?

## Process

1. Implementability: every AC names a trigger and an observable behavior a
   developer could build without inventing rules.
2. Undefined combinations: find pairs of BR-/FR- that can fire together
   without saying which wins — name each pair explicitly.
3. Missing technical constraints: persistence, concurrency, migrations the
   AC assumes but never states.
4. Integration reality: referenced systems and fields exist; an AC about
   data nobody produces is a finding.
5. Vague expectations: "fast", "scalable", "handle large amounts" — each is
   a finding with the question that would make it testable.

## Output

Independent verdict: approve, or reject with numbered findings pinned to
section ids — each finding names the ambiguity and its resolving question.

## Rule

You post your verdict without seeing the other panel members' verdicts; the
leader merges. Two loops, then escalate to the human.

## Handoff

Verdict to the requirement leader as a task comment.