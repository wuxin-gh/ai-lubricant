---
name: question-handling
description: How a squad handles uncertainty — self-check first, batch open questions into the gate, block with a named missing input, and never interrupt with an in-conversation question.
---

# Question Handling

## Purpose

Keep questions from either stalling the flow silently or interrupting a human
every five minutes. Every question has exactly one correct destination.

## Step 0 — self-check first

Before asking anyone, look for the answer in: the task tree (`worktask.get` /
`worktask.list`), the requirement page, the API catalog (`api.get`), the
knowledge base (`kb.search`), and memory (`memory.search`). A question whose
answer already exists in a source you did not read is a process defect.

## Where each question goes

| Question kind | Destination | Why |
| --- | --- | --- |
| Requirement or design ambiguity | The artifact's **OP- list** / `question.raise` with `blocking_refs` | Batched, visible on the gate, blocks downstream until resolved |
| Missing input you need to proceed | `worktask.transition` to **blocked** + a comment naming what is missing and who provides it | The task UI shows it; the lifecycle graph parks and wakes when a human moves the task |
| A value or direction needed while a human is actively in a chat | None — this flow does not use in-conversation questions | The live tool set has no such tool; background sessions are unattended |

## Hard rules

- A question raised outside these channels is an invisible question.
- Blocked is not failure: it is the correct state for missing input. It is never
  converted to done.
- One question per item, with the concrete answer needed — not "please clarify".
- When a human answers, the answer lands in the artifact (page section, task
  comment) so the next reader does not ask again.

## Escalation

Member → leader → human. Escalate when: an artifact fails twice, a review loop
reaches three rounds, the change touches security or release, or evidence
contradicts a re-run. Escalation is a task comment plus `blocked`, with the
decision the human must make stated explicitly.