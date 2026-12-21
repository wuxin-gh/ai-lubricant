---
name: requirement-structuring
description: Turn raw input into a numbered requirement page (G-/KPI-/U-/FR-/BR-/AC-/RISK-/OP-) with stable headings, sourced claims, and a zero-open-question gate discipline.
---

# Requirement Structuring

## Purpose

Produce a requirement page a downstream squad can split into tasks without
asking clarifying questions the source already answered. The page is the single
fact source for design, implementation, and testing.

## Process

1. Read all linked sources before writing. Note conflicts between sources
   instead of silently picking one.
2. Identify goals (G-) and measurable success criteria (KPI-).
3. Enumerate user roles (U-) and their permission boundaries.
4. Split scope into in-scope and explicitly out-of-scope.
5. Write functional requirements (FR-), one requirement per behavior.
6. Write business rules (BR-) for constraints that span features.
7. Derive acceptance criteria (AC-) from FRs — every FR maps to at least one
   AC, and every AC is independently testable.
8. Name empty / error / no-permission states explicitly.
9. Collect everything uncertain into OP- with a concrete question and the
   person expected to answer it.
10. List risks (RISK-) with their blast radius.
11. Add a revision history row.

## AI-readable discipline

- Heading names stay stable across revisions (the AC section is always "AC-").
- Table columns stay stable: name / type / required / description.
- Rules carry numbers; prose without a number is not a rule.
- All uncertainty lives in OP-, never inline as "probably".
- Sources link to each other; references point at named sections, not "above".

## Output

One wiki page (`kb.doc.create` / `kb.doc.update` (publishing happens when the human approves the gate)) with the
section table from the agent instructions, plus a report to the squad leader
carrying: page id, AC count, OP- count, and any conflict you had to arbitrate.

## Rule

A missing fact that would change a functional requirement blocks the gate:
raise it through `question.raise` or the OP- list rather than filling the gap
with an assumption.

## Handoff

Requirement page id goes to the API Contract Designer and the Product Reviewer.
After the human confirms the requirement, the page id plus in-scope AC numbers go into every downstream
subtask description.