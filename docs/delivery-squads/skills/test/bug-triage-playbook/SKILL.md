---
name: bug-triage-playbook
description: Classify run failures into four buckets, confirm or reject auto-created bugs, route non-product failures to their owner, and require an evidence chain for root cause.
---

# Bug Triage Playbook

## Purpose

Send every failure to the right place the first time. Misclassification is the
most expensive testing defect.

## Classification

| Class | Meaning | Route |
| --- | --- | --- |
| product_bug | product behaves against the case expected | confirm bug, severity, link run |
| script_issue | the automation step is wrong | finding to the automation coder |
| case_outdated | the case no longer matches agreed behavior | finding to the case designer |
| env_flaky | environment instability | record, hold for retry plan |

## Process

1. Read the failure with its classification and the failing step output.
2. Re-check the case expected field against the contract and requirement. A case
   that contradicts an agreed contract change is case_outdated, not a bug.
3. For product bugs: confirm the auto-created bug, set severity, link the run,
   and write the reproduction path.
4. For every other class, write the finding to the owning role with the failing
   run id and step.
5. Write root cause only when an evidence chain exists (log lines, trace, diff,
   data state). Cite it.

## Output

One disposition per failure, plus root-cause notes where evidence supports them.

## Rule

An untriaged failure blocks the testing handoff. A root cause without an evidence chain is
an opinion and stays out.

## Handoff

Confirmed bugs drive the fix loop; the open-bug count is testing-completion evidence.