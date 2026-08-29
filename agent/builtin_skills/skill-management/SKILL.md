---
name: skill-management
description: Create, search, validate, migrate, install and improve managed Skills safely.
tags: [skill, management, migration]
---

# Skill Management

Use this Skill when the user asks to create, find, import, migrate, install, update, or improve a Skill.

## Principles

1. A Skill is a complete package. Preserve `SKILL.md`, `experience/`, `scripts/`, `references/`, `assets/`, and `examples/` when present.
2. Database registration and Agent binding are authoritative. Copying a directory alone does not install a Skill.
3. Treat external packages as untrusted. Inspect scripts, dependencies, network access, credentials, absolute paths, and environment assumptions before installation.
4. Validate in small steps. Do not publish learned experience until the underlying action has succeeded.
5. SOP experience is stored under `experience/*.md`; it is indexed at Agent startup and read only when relevant.
6. Never edit a materialized Agent Skill directory directly. Submit changes through platform Skill resource operations so version, digest, bindings, and synchronization remain consistent.

## Create or improve a Skill

1. Identify a reusable task that required trial and error or will recur.
2. Write a concise `SKILL.md` with purpose, trigger conditions, prerequisites, and navigation to experience/references/scripts.
3. Put stable operating experience in `experience/`; implementation helpers in `scripts/`; detailed background in `references/`.
4. Remove secrets, machine-specific paths, transient ids, timestamps, and unsupported tool assumptions.
5. Inspect every executable file. Explain the risk and request confirmation before executing scripts.
6. Submit the package through the platform Skill resource API/MCP, then bind it to the current Agent and verify synchronization.

## Search and migrate

1. Search by capability and environment, not by a local filename alone.
2. Read the entire source package, including nested scripts and references.
3. Rewrite foreign-agent paths and tool names to the current GenericAgent environment.
4. Run the smallest safe validation task.
5. Only after success, publish it as a managed Skill and add SOP experience discovered during validation.

## Updating SOP experience

Use the platform experience endpoints to create, update, or delete Markdown under `experience/`. Saving an SOP republishes the Skill package, changes its digest/version, and marks installed Agent bindings for synchronization. Do not write directly to the installed directory.
