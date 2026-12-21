---
name: release-readiness
description: Make a change testable — start/restore services, expose a reachable URL, prove reachability and version match before the testing gate opens; rollback on mid-run breakage.
---

# Release Readiness

## Purpose

Turn a merged change into an environment the testing squad can execute against,
with evidence, not promises.

## Process

1. Read the change list to learn which services changed.
2. Take the target environment and the previous known-good version.
3. Start or restore each changed service per the project instructions.
4. Open or update the public exposure when a reachable address is required
   (tunnel binding / space deploy).
5. Probe each URL: HTTP status, version marker, response excerpt.
6. Compare observed version with expected version for this change.
7. Record commands, timestamps, and observed values.

## Output

Per service: URL, version, probe evidence, match/mismatch verdict.

## Rule

"Process started" is not "responsive". Only a probe establishes reachability.
A mismatch or timeout is a FAIL with the observed state quoted.

## Handoff

The evidence goes to the release leader, who hands the environment to the testing squad;
then executes against the URL.