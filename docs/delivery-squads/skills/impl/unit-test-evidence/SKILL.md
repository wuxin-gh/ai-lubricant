---
name: unit-test-evidence
description: Run the project's unit test command and report verbatim evidence — command, full output, exit status, change list — as gate material, not as an approval.
---

# Unit Test Evidence

## Purpose

Produce the evidence an implementation leader re-runs before delivering, and a
developer's self-check that never claims approval.

## Process

1. Read the unit test command from the project instructions (the project
   instructions file in the repo root names it).
2. Run it in the bound environment, in the repo root.
3. Capture the command, the full output, and the exit status.
4. Write the change list: file → summary → AC served.
5. Note any environment-specific factor (skipped suites, missing services).

## Output

Command + verbatim output + exit status + change list.

## Rule

A self-check is input to the leader's decision. It never becomes an approval.
Reporting "tests pass" without the output is not evidence.

## Handoff

The leader re-runs the same command at the gate; the output you report is what
the reviewer and the leader compare against.