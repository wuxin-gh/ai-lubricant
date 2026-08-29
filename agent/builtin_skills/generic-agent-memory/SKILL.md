---
name: generic-agent-memory
description: Manage GenericAgent L1-L4 memory consistently with managed Skills.
tags: [memory, skill]
---

# GenericAgent Memory

Use this Skill when deciding what should be remembered, recovered, or converted into a reusable Skill.

## Layers

- **L1 (PostgreSQL):** compact existence index. Keep it short; it tells the Agent what knowledge/Skills exist, not their full content.
- **L2 (Redis):** high-frequency working facts with a 30-day refreshed TTL. It may be rebuilt and is not the only durable truth.
- **L3 (managed Skill directories):** complete Skill packages, including SOP experience and scripts. Database bindings decide what is installed.
- **L4 (ClickHouse):** complete conversations and messages, including tool calls/results, ownership, soft deletion and retention TTL.

## Write rules

1. Remember only after a successful action or verified observation.
2. Do not store transient process ids, temporary timestamps, raw secrets, or claims without a source.
3. Put a compact pointer in L1, working facts in L2, reusable procedures in a managed Skill, and conversation history in ClickHouse.
4. When a procedure is worth keeping, follow the `skill-management` Skill to package, validate and install it.
5. Do not maintain a separate free-floating SOP directory. SOP experience belongs to the relevant Skill's `experience/` tree.
