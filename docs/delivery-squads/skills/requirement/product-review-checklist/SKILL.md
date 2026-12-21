---
name: product-review-checklist
description: Requirement review panel lens — scope and value only: the page delivers what the raw ask wanted, goals are measurable, FRs cover the journeys, boundaries explicit; independent verdict.
---

# Product Review Checklist

## Purpose

Gate the requirement page before it reaches downstream squads. The reviewer
checks; the reviewer never rewrites.

## Process

1. Read the raw input and the draft page side by side.
2. Check ask coverage: every user journey the raw ask implies has functional
   requirements; a dropped step is a finding.
3. Check FR→AC mapping: every FR- maps to at least one AC-.
4. Check the numbering: section prefixes and rule numbers are stable and
   complete.
5. Check open questions: the OP- list carries every unresolved fact; an
   uncertainty written inline as prose is a finding.
6. Check scope: in-scope and out-of-scope are explicit; a silent assumption
   about scope is a finding.
7. Check states: empty / error / no-permission states are named, not implied.

## Output

A verdict in the task comment:
- **approve** — with the checked items listed.
- **reject** — with numbered findings, each pinned to a section id and phrased
  as the question the author must answer.

## Rule

Two review loops per gate, then escalate to the human via `blocked`. Findings
reference section ids; they never propose rewritten text.

## Handoff

The verdict goes to the requirement leader as a task comment. On approve, the
leader hands the requirement to the human for confirmation.