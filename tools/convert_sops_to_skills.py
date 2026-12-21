"""内置 SOP → Skill 包转换（旧 SOP 机制保留不动）。

把 ``agent_service_v2/sop/*.md`` 逐个转成带 frontmatter 的 SKILL.md，走
``skill_domain.import_skill``（与资源中心导入完全同一条路径）落进
``mc_agent_skills``，scope 提到 global 全平台可见。

- 元数据（分类/中文名/说明）取自 ``sop_service._BUILTIN_META``
- name = SOP 文件名去掉 ``_sop`` 后缀（与运行时 ``/xxx`` 触发词一致）
- 正文原样保留；原文件路径记进 frontmatter 的 ``x-sop-source`` 便于溯源
- 幂等：同名 global skill 已存在则跳过

用法（仓库根目录）：
    python tools/convert_sops_to_skills.py [--dry-run]
"""
from __future__ import annotations

import argparse
import asyncio
import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _ROOT)
sys.path.insert(0, os.path.join(_ROOT, "server"))

from dotenv_loader import load_project_env  # noqa: E402

load_project_env()

from pathlib import Path  # noqa: E402

SOP_DIR = Path(_ROOT) / "agent_service_v2" / "sop"


def _slug(stem: str) -> str:
    """browser_sop -> browser；code_review_principles 保持原名去下划线成连字符。"""
    s = stem.strip()
    if s.endswith("_sop"):
        s = s[: -len("_sop")]
    return s.replace("_", "-")


def _build_skill_md(stem: str, body: str, meta: tuple[str, str, str]) -> str:
    category, display_name, description = meta
    name = _slug(stem)
    tags = [t for t in (category, "builtin", "from-sop") if t]
    front = [
        "---",
        f"name: {name}",
        f"description: {display_name} — {description}",
        f"tags: [{', '.join(tags)}]",
        f"x-sop-source: builtin/{stem}.md",
        "---",
        "",
    ]
    return "\n".join(front) + body


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="只打印转换结果，不落库")
    args = ap.parse_args()

    from agent_service_v2.sop_service import _BUILTIN_META

    sources = [p for p in sorted(SOP_DIR.glob("*.md")) if p.stem.lower() != "readme"]
    if not sources:
        print(f"!! {SOP_DIR} 下没有 SOP 文件")
        return 1

    plans = []
    for src in sources:
        meta = _BUILTIN_META.get(src.stem)
        if meta is None:
            meta = ("", src.stem.replace("_", " ").title(), "内置技能")
        name = _slug(src.stem)
        md = _build_skill_md(src.stem, src.read_text(encoding="utf-8"), meta)
        plans.append((src, name, meta, md))

    if args.dry_run:
        for src, name, meta, md in plans:
            print(f"[{meta[0] or '-':10s}] {name:24s} <- {src.name}  ({len(md)}B)")
        print(f"\n共 {len(plans)} 个待转换（dry-run，未落库）")
        return 0

    from user_platform.database import init_database
    await init_database()

    from user_platform.deps import _EMERGENCY_ADMIN_ID
    from user_platform.models_skill import AgentSkill
    from user_platform.skill_domain import skill_domain

    imported, skipped = [], []
    for src, name, meta, md in plans:
        existing = await AgentSkill.get_or_none(name=name, is_deleted=False)
        if existing is not None:
            skipped.append(name)
            continue
        resource = await skill_domain.import_skill(
            user_id=str(_EMERGENCY_ADMIN_ID),
            data=md.encode("utf-8"),
            filename="SKILL.md",
            source_type="builtin",
            source_url=None,
            name_override=name,
            description_override=f"{meta[1]} — {meta[2]}",
            enabled=True,
            is_force_delivery=False,
        )
        row = await AgentSkill.get(id=resource["id"])
        row.scope_type = "global"
        row.scope_id = "global"
        row.admin_description = f"{meta[1]} — {meta[2]}"
        await row.save(update_fields=["scope_type", "scope_id", "admin_description", "updated_at"])
        imported.append(name)
        print(f"  + {name:24s} [{meta[0] or '-'}] {meta[1]}")

    print(f"\n转换 {len(imported)} 个内置 SOP → Skill")
    if skipped:
        print(f"跳过（同名已存在）{len(skipped)} 个：{', '.join(skipped)}")
    print("旧 SOP（mc_agent_sops / agent_service_v2/sop/）未做任何改动。")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
