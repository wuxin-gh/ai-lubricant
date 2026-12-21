---
name: wave-execution-ops
description: Read wave semantics (explore gate, batch tiers, flaky isolation, smoke hard-stop, retry plan) and report runs truthfully.
---

# Wave Execution Ops

## Purpose

Run the right scenarios in the right order, and report what the engine produced
without smoothing it.

## Process

1. Confirm the environment URL and version are verified (the release squad's handoff).
2. Order the wave plan smoke first, then batch tiers, with flaky cases isolated.
3. Trigger `run.execute_waves`; monitor `run.get` until terminal.
4. Read the summary from `run.get` (it carries status + summary):
   pass/fail/error/flaky/skipped counts, wave gates,
   held-out and quarantined sets, retry plan.
5. Report failures with their classification and originating wave.

## Output

A run report: run id, counts, failure classification, wave gate outcomes.

## Rule

Smoke failure stops later waves by design — report the stop, do not force the
queue. A suspected flake is reported with its classification rather than
retried silently.

## Handoff

Failures go to the defect triager; counts and run ids go to the testing leader
for the testing handoff.