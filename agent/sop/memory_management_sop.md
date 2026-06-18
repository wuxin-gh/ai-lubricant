# Memory Management SOP

## Purpose

Use the GenericAgent memory system to keep useful facts, task state, learned skills and session summaries in PostgreSQL instead of local text files.

## Current implementation

Memory lives in `agent/memory.py` as `MemorySystem`.

Supported layers:

| Layer | Table | Use |
| --- | --- | --- |
| L1 | `agent_insight_index` | Short, searchable insights and checkpoints |
| L2 | `agent_global_facts` | Structured facts with source, confidence and verified state |
| L3 | `agent_skills` | Skill tree entries and SOP style knowledge |
| L4 | `agent_session_archives` | Completed session summaries |

Available tools in `agent/tools.py`:

- `memory_update`, writes L1, L2, skill or archive records.
- `memory_query`, reads L1, L2, skills or archive records.

## Write rules

1. Write L1 when the agent learns a short working insight that should affect the same task or near future tasks.
2. Write L2 only for facts that can be stated clearly and have a source.
3. Write L3 only for reusable procedures, patterns or corrections that should guide future runs.
4. Write L4 at the end of meaningful sessions with summary, key insights, skills used and success state.
5. Keep entries small. Prefer one fact or insight per record.

## Read rules

1. Query L1 before acting on a task with likely prior context.
2. Query L2 before relying on project, user or environment facts.
3. Query L3 before repeating a known workflow.
4. Query L4 when resuming or comparing past sessions.

## Example tool flow

```json
{"level": "l1", "key": "ga_phase", "value": "SOP docs are phase 3", "category": "agent"}
```

```json
{"level": "skills", "category": "agent", "limit": 10}
```

## Limitations

- L0 rules are described in prompts and docs, not persisted through `MemorySystem` yet.
- `condense()` is not implemented yet, so long term memory extraction is manual.
- Reads return empty lists and writes no-op when `PostgresClient.pool` is not initialized.
- The tools are synchronous wrappers around async calls and cannot run inside an already running event loop.
