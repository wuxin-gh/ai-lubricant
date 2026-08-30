import asyncio
import importlib
import json
import sys
from types import ModuleType

# Project prompt managed-section logic is a pure text operation; use a small
# in-process harness that avoids starting Postgres/node services.
mw = importlib.import_module("monkeycode_compat.routes_editors_workspace")


def run(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


def check(name, condition):
    if not condition:
        raise AssertionError(name)
    print("PASS", name)


existing = "# 项目规范\n\n用户手写内容。\n"
merged = mw.merge_managed_prompt(existing, "## 团队规范")
check("adds managed section", "ai-lubricant:project-prompt:start" in merged)
print(merged)
merged2 = mw.merge_managed_prompt(merged, "## 新提示")
check("replaces managed no duplicate", merged.count("ai-lubricant:project-prompt:start") == 1 and merged2.count("ai-lubricant:project-prompt:start") == 1)
check("preserves user content", "用户手写内容" in merged2)
check("new content included", "## 新提示" in merged2)

# Marketplace prompt schema
validator = importlib.import_module("monkeycode_compat.marketplace.validator")
manifest = {
    "id": "acme.backend",
    "name": "backend",
    "display_name": "后端规范",
    "summary": "后端项目规范",
    "version": "1.0.0",
    "kind": "project_prompt",
    "resource": {"type":"project_prompt","content":"# 规范","providers":["claude"],"target_files":["CLAUDE.md"]},
}
check("valid prompt manifest", validator.validate_manifest("prompts", manifest) == [])
for bad in (
    {**manifest, "kind":"skill"},
    {**manifest, "resource": {"type":"project_prompt","content":"","providers":["claude"]}},
    {**manifest, "resource": {"type":"project_prompt","content":"x","providers":["bad"]}},
    {**manifest, "resource": {"type":"project_prompt","content":"x","providers":["claude"],"target_files":["../x"]}},
):
    check("rejects bad manifest", validator.validate_manifest("prompts", bad) != [])

print("ALL OK")
sys.exit(0)
