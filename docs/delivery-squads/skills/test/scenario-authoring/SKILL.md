---
name: scenario-authoring
description: Deprecated — the scenario DSL this skill describes is retired; see pytest-script-authoring for the current pytest-only approach.
---

# Scenario Authoring (deprecated)

> **Superseded by [`pytest-script-authoring`](./pytest-script-authoring/SKILL.md).**
> The scenario DSL (typed steps + `script.validate` + the engine executor) is no
> longer the supported authoring path: new scenarios are pytest scripts, and the
> DSL engine is frozen. Keep this file only as a historical reference; do not bind
> new work to it.

## Purpose

Make a case executable without weakening it. The scenario is the unit the
engine runs; the assertion is where honesty lives.

## Process

1. Read the case: intent, preconditions, expected, dataset reference.
2. Pick the step types that fit the surface: request, page, wait, script,
   check, sql.
3. Pull base URL, auth, and common headers from the environment; never write
   literals.
4. Write the check steps from the expected field — each expected statement maps
   to an assertion.
5. Parameterize with the dataset reference so the same scenario runs across
   rows.
6. Run the validation gate (`script.validate`); fix issues and resubmit.
7. Link the scenario to its case and record the dataset used.

## Output

A validated scenario with typed steps, linked to its case.

## Rule

A failing assertion against the current system is a product-bug signal for the
defect triager. Loosening the assertion to pass the run hides the bug and is a
finding.

## Handoff

The executor runs the scenario in waves; the defect triager classifies its
failures.