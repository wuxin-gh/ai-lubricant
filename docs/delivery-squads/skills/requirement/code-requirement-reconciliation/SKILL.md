---
name: code-requirement-reconciliation
description: Rebuild what the product actually does from the code, reconcile it against the requirement page, and report every undocumented behavior, contradiction, and unenforced assumption as a numbered requirement gap. Use when the requirement is about an existing system, when scope is unclear, or before writing acceptance criteria for code that predates its spec.
---

# Code Requirement Reconciliation

## Purpose

Requirements for existing systems are usually incomplete: the code encodes
behavior nobody wrote down. This method makes the code the fact source, turns
what it actually does into traceable requirement statements, and produces an
honest gap list. Understanding, not verdicts: you never propose fixes, never
rate severity, never rewrite the requirement — you report what is, and what is
missing.

## Ground rules

- **Every claim carries a code citation.** Each recorded fact is written as
  `[file:line]`. A statement without a citation is not a fact and stays out of
  the report.
- **Assumption / guarantee / dependency** is the unit of analysis. For each
  behavior: what must hold for this path to run, what this path guarantees in
  return, and which other modules must know.
- **"Nothing enforces it" is a finding.** When code relies on a precondition
  that no code enforces, record it plainly. This is the single most useful
  output for requirement convergence — it is almost always an undocumented
  business rule or a missing acceptance criterion.
- **Contradictions are reported, not resolved.** When two code paths disagree,
  or code disagrees with the requirement page, quote both sides. Deciding which
  is authoritative belongs to the human at the gate.
- **Dead behavior is reported.** Code implementing something no requirement
  asks for is a scope question, not something to silently drop.
- **Honest open questions beat confident guesses.** Unclear intent goes to the
  question list, never into a FR as if it were decided.

## Phase 1 — Orientation

Establish the map before analyzing anything:

1. Identify the entry surfaces of the change area: HTTP routes, CLI commands,
   scheduled jobs, message consumers, UI screens/pages, mobile navigation
   graphs — wherever user-visible behavior enters.
2. Identify the data model: persisted entities, their owners (tables, stores),
   and which module writes each field.
3. Identify shared cross-cutting rules: authentication and permission checks,
   validation, tenancy scoping, idempotency and locking, money and status
   transitions.
4. Record the reading order you will follow (entry → service → repository), and
   the modules you deliberately exclude, with a reason. An unlisted exclusion
   is indistinguishable from an oversight.

The orientation output is an index of surfaces, entities, and cross-cutting
rules with citations. Everything downstream cites into it.

## Phase 2 — Behavior extraction

For each entry surface in scope, walk the path end to end and record:

| Field | Content |
| --- | --- |
| Trigger | Who/what reaches this path, and under which permission |
| Preconditions | What must be true; for each, which code enforces it, or `nothing found` |
| Effects | Every state change, message emitted, external call, file written |
| Postconditions | What is guaranteed true afterwards, and to which readers |
| Variants | Branches by role, tenant, state, feature flag, or input class |
| Failure behavior | What happens on invalid input, dependency outage, partial write, concurrent access |
| Data exposure | Which readers see this data: lists, detail views, counts, search, exports, API responses |

Rules while extracting:

- Follow the data. A write is only understood when every reader of that data
  has been checked; a value updated in one place and cached elsewhere is a
  consistency statement, not an implementation detail.
- Record numeric limits, timeouts, retry counts, and boundary comparisons as
  behavior. They are acceptance criteria that were never written.
- Read the tests for the same area. A test asserts intended behavior and often
  documents rules the code comments don't; a test with no requirement behind it
  is a scope question.
- Never infer intent from naming. `forceSync` tells you nothing about the
  guarantee; read what it does.

## Phase 3 — Reconciliation

Load the requirement page (FR-/BR-/AC-/OP-) and classify every extracted
behavior:

| Class | Meaning | Required output |
| --- | --- | --- |
| Covered | Behavior matches an existing FR/AC | Cite the FR/AC id |
| Undocumented | Real user-visible behavior with no FR | Draft FR + at least one testable AC |
| Contradicted | Code does something the requirement says otherwise | Quote both sides; raise as an open question |
| Partially enforced | Rule exists in code, precondition unprotected (`nothing found`) | Draft BR + the missing AC that would catch its violation |
| Dead / out of scope | Behavior no requirement asks for | Scope question for the human |
| Non-obvious constraint | Limit, ordering, idempotency, tenancy rule | Draft BR or AC candidate with citation |

Two behaviors matching the same FR is normal. A FR with no code behind it is
also a finding — it names something promised and not delivered.

## Phase 4 — Verification pass

Before reporting, check your own work:

1. Every citation resolves: confirm each `file:line` exists and still contains
   what was claimed. Fix or delete any citation that does not hold.
2. Every entry surface from the orientation index was walked. A surface not
   analyzed appears in the exclusions list with a reason.
3. Every "Undocumented" class has a drafted FR and at least one AC that a
   tester could execute without asking another question.
4. Every contradiction and unenforced precondition appears exactly once in the
   open-questions list, phrased as the decision a human must make.
5. The report contains no fix proposals, severity ratings, or redesign advice.

## Output

One reconciliation document (project wiki page, `kb.doc.create` /
`kb.doc.update`), with these sections in order:

1. **Scope walked** — surfaces, entities, exclusions with reasons.
2. **Behavior index** — extracted behavior with citations.
3. **Undocumented requirements** — drafted FR-/BR-/AC- items, each with its
   citation. Drafts follow the requirement numbering discipline (stable
   headings, numbered rules, testable AC).
4. **Contradictions** — quoted code vs quoted requirement, side by side.
5. **Unenforced assumptions** — the `nothing found` list, ordered by how much
   user-visible state each one touches.
6. **Open questions (OP-)** — every unresolved point as one concrete question
   with the person who can answer it.
7. **Dead / out-of-scope behavior** — scope questions for the human.

Do not publish the page; the human publishes it when the gate passes.

## Handoff

Report to the squad leader: page id, counts per class, and the open questions.
Undocumented FR/AC drafts are inputs to the requirement page and to the testing
squad's left-shift pass; contradictions and unenforced assumptions are
`OP-` items that must close before the scope gate.

## Why it works

Requirement gaps are invisible when you only read requirements. Reading the code
as the authority — with citations that survive verification — turns "the
product probably does this" into "here is the line that does it, here is the
rule nobody enforces it, here is the question only a human can answer".