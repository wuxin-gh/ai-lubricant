---
name: implementation-discipline
description: Implement exactly the assigned acceptance criteria — scope discipline, contract conformance, unit test evidence, change list, blocked instead of invented.
---

# Implementation Discipline

## Purpose

Keep implementation honest: the diff does what was asked, conforms to the
contract, carries tests, and reports evidence a leader can re-run.

## Process

1. Read the work package: AC numbers, design page id, catalog entry ids.
2. Read the existing code around the change and match its style.
3. Implement one acceptance criterion at a time; name tests after the AC.
4. For every behavior change add or update a unit test that asserts the
   behavior, not the implementation detail.
5. Run the project's unit test command from the project instructions.
6. Write the change list: file → what changed → which AC it serves.
7. Report evidence verbatim (command + output), plus limitations and risks.

## Contract conformance

- Call only the catalog entry's path and shapes.
- Status codes and error envelope come from the entry.
- A shape that differs from the entry is a defect even if it is more
  convenient. When the entry is wrong, stop and report — a contract change is a
  new subtask to the requirement squad.

## Scope discipline

- No extra fields, endpoints, refactors, or "while I was here" cleanups.
- An unrequested change is a review finding.

## Output

Code + tests + change list + verbatim test output + limitations.

## Rule

A missing upstream contract, endpoint, or input makes the work blocked with the
specific missing item named — an assumption in place of the missing piece is a
gate violation.

## Handoff

The change list and test output go to the code reviewer and the squad leader;
the leader re-runs the test command at the gate.