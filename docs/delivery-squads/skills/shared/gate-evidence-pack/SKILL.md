---
name: gate-evidence-pack
description: The evidence each delivery stage must cite — page ids, contract entry ids, test command output, run ids, coverage cells, report id, URL probe — and the rule that a claim is never evidence.
---

# Delivery Evidence Pack

## Purpose

Give every squad leader one reference for what "evidence" means at its own
delivery point, so handoffs are decided on platform facts.

## Evidence by delivery point

| Delivery | Owner | Evidence that must be cited |
| --- | --- | --- |
| Requirement confirmed | requirement leader | requirement page id, OP- count (zero), contract entry ids, target environment/branch |
| Design reviewed | design leader | design page id, traceability row count, N/A list with reasons |
| Implementation done | implementation leader | verbatim unit test command output, change list scoped to the AC set |
| Environment ready | release leader | reachable URL per service, observed version vs expected |
| Testing done | testing leader | run ids and counts, coverage cells lit/gap/N-A per AC, open product bug count, report id |
| Human acceptance | human | the testing report plus the risk list |

## Rules

- A claim is never evidence. The leader cites the artifact id or the command
  output.
- A member's self-check is input to the leader's decision, never the decision.
- When an upstream artifact changes, deliverables downstream of it are invalid
  and must be re-checked. This applies to design and contract changes, not only
  code.
- Every delivery verdict has three outcomes: approve, reject (with findings and
  an owner), and blocked (with the missing input named). Blocked is never
  converted to approve.

## Stage advancement

The task's stage attribute (project-defined) marks where the work stands; each
squad reads only its own stages from its squad instructions.

Two rules keep it consistent:

- **A squad advances the stage only at its own delivery points, exactly as its
  squad instructions describe.** After the human confirms the squad's
  deliverable, that squad's leader sets the stage on the **root task** to the
  next value named in its own squad instructions — a squad never sets a stage
  it does not own and never moves the stage backwards.
- **Leaders mark their working stage when dispatching.** When a squad's first
  member of a stage is dispatched, that squad's leader sets the root task's
  stage to that squad's working value — unless its own instructions already set
  it. When two stages run in parallel (contract ∥ cases, frontend ∥ backend,
  waves ∥ exploration), the leader sets the one its own instructions name; the
  parallel detail lives in the task tree, not in the stage attribute.

A reject leaves the stage where it is — the flow did not advance. Rework stays
inside the current stage's value.

## Handoff

Each leader writes the evidence for its own delivery point into the task
comment, advances the stage per its own squad instructions when the human
confirmed, then transitions the task to `in_review`.
