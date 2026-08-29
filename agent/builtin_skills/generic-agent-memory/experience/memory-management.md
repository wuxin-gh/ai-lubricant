# Memory operating experience

- Keep L1 as existence-only indexing; avoid copying full Skill or SOP content into prompts.
- L2 Redis facts expire unless refreshed. Anything that must survive Redis loss belongs in a managed Skill, L1 database index, or ClickHouse history.
- Before relying on a Skill, confirm it is listed in the current Agent's Available Skills index.
- When a long task depends on an SOP, save `{skill_id, sop_ref}` in the working checkpoint so the anchor can request a re-read after context compression.
- Do not invent installed Skills from directories. The database binding is authoritative.
