# Memory Management SOP

## Purpose

Use GenericAgent's private GA-style memory files without copying full knowledge into every model request.

## Layers

| Layer | Location | Use |
| --- | --- | --- |
| L1 | `global_mem_insight.txt` | Bounded existence index injected into system |
| L2 | `global_mem.txt` | Verified environment facts such as paths, configuration and user preferences |
| L3 | `sop/` | Reusable SOP Markdown and stable scripts, loaded only when needed |
| L4 | ClickHouse conversations/messages | Complete archived history and tool events |

## Always-on versus on-demand

Every model turn receives a compact meta-memory summary, L1, the working-memory anchor and the tool schemas. L2 and complete SOP bodies are read only when needed. Never copy a full SOP into L1.

## Write rules

1. **No Execution, No Memory.** Write long-term memory only after a tool result or direct observation verified it.
2. Use `update_working_checkpoint` for current-task progress and constraints. It is temporary working memory and is not promoted automatically.
3. Use `distill_experience` with `kind=fact` for a stable verified environment fact. It writes L2 and adds a short L1 pointer.
4. Use `distill_experience` with `kind=procedure` for a reusable successful workflow. It writes a Markdown SOP under L3 and adds a short L1 pointer.
5. Do not store timestamps, process IDs, temporary handles, secrets or unverified guesses as long-term memory.
6. Existing verified data must be migrated rather than silently deleted.

## Read rules

1. Check the injected L1 index before exploring from scratch.
2. Call `memory_read()` to see the Agent's L1 and SOP list.
3. Call `memory_read(sop_ref="...")` to load one SOP body on demand.
4. Call `memory_read(query="...")` to search L2 facts and SOP titles.
5. Use L4 only when restoring or auditing a past conversation.

## Long tasks

Save key conclusions with `update_working_checkpoint`. When one SOP governs the task, set `related_sop.sop_ref`; the loop's anchor will remind the model to read the same file again after earlier context is compressed.

## Evolution

What evolves is strategy, not the tool set. A task should progress from exploration, to a verified text SOP, and only after repeated stability to a script. Failed paths are not SOPs.

## Limitations

- This SOP only documents the file-based memory model; it does not grant new capabilities.
- Only `distill_experience` may write L2/L3 long-term memory; ad-hoc file writes to `sop/` outside that flow are not indexed.
- L1 is bounded by design and never copies full SOP bodies.

