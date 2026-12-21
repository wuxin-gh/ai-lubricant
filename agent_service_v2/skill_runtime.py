"""Skill 运行时：Agent ↔ Skill 绑定与物化（SOP→Skill 接桥）。

与 ``sop_service`` 同构的绑定链路，但数据源是 Skill 库（``mc_agent_skills``）：

- 绑定：``mc_agent_skill_bindings``（能力面板勾选；新建 Agent 默认绑全部内置）
- 物化：``sync_agent_skills`` 把绑定 Skill 的 SKILL.md 写进该 Agent 私有的
  ``memory/skill/<name>.md`` 并写 L1 指针——运行时模型照旧 ``file_read`` 按需读
- 列举：``list_for_agent`` 返回生效 Skill 集（绑定 + 内置默认）

旧 SOP 链路（sop_service / mc_agent_sops / memory/sop/）已退役：运行时技能唯一
来源是 Skill 库。原始 .md 仅存档在 ``agent_service_v2/sop/``（无人读取）；
``memory/sop/mcp/`` 下的 agent 蒸馏规程靠 L1 [LEARNED] 指针存活，不受影响。
"""
from __future__ import annotations

import logging
import uuid
from pathlib import Path
from typing import Any

from user_platform.models_skill import AgentSkill, AgentSkillBinding, AgentSkillVersion
from user_platform.skill_domain import _read_package_tree

logger = logging.getLogger(__name__)

# agent 私有记忆里 Skill 的物化子目录（与 memory/sop/ 并行）
SKILL_MEMORY_SUBDIR = "skill"


def _skill_md_bytes(skill: AgentSkill) -> bytes | None:
    """取一个 Skill 激活版本的 SKILL.md 正文（zip 或单 md 均可）。"""
    version_id = skill.active_version_id
    if not version_id:
        return None

    async def _load() -> bytes | None:
        version = await AgentSkillVersion.get_or_none(id=version_id)
        if version is None:
            return None
        try:
            tree = _read_package_tree(version)
        except Exception:  # noqa: BLE001 — archive 缺失按无正文处理
            return None
        # 单文件包优先根 SKILL.md；多 SKILL.md 的合集包（如 superpowers-core）
        # 这里不展开——合集包按「一个 Skill 一个 SKILL.md」的约定导入。
        raw = tree.get("SKILL.md")
        if raw is None:
            candidates = sorted(p for p in tree if Path(p).name == "SKILL.md")
            raw = tree[candidates[0]] if candidates else None
        return raw

    return _load()


def _md_text(raw: bytes | None) -> str:
    if not raw:
        return ""
    return raw.decode("utf-8", errors="replace")


async def bind_skill(agent_id: int, skill_id: str) -> None:
    await AgentSkillBinding.update_or_create(
        agent_id=agent_id,
        skill_id=uuid.UUID(str(skill_id)),
        defaults={"enabled": True},
    )


async def unbind_skill(agent_id: int, skill_id: str) -> None:
    row = await AgentSkillBinding.get_or_none(
        agent_id=agent_id, skill_id=uuid.UUID(str(skill_id))
    )
    if row is not None:
        await row.delete()


async def list_bound_skill_ids(agent_id: int) -> list[str]:
    rows = await AgentSkillBinding.filter(agent_id=agent_id, enabled=True).values("skill_id")
    return [str(r["skill_id"]) for r in rows]


async def list_for_agent(agent_id: int) -> dict[str, Any]:
    """生效 Skill 集 = 显式绑定（enabled）的目录行。

    未绑定 Skill 一律不生效——与 SOP 链路口径一致（builtin 默认绑，见
    ``bind_default_skills_for_new_agent``）。
    """
    bound_ids = await list_bound_skill_ids(agent_id)
    rows = (
        await AgentSkill.filter(id__in=bound_ids, enabled=True, is_deleted=False)
        if bound_ids
        else []
    )
    skills = []
    for row in rows:
        version = await AgentSkillVersion.get_or_none(id=row.active_version_id)
        skills.append(
            {
                "id": str(row.id),
                "name": row.name,
                "description": row.admin_description or row.description or "",
                "tags": row.admin_tags or [],
                "source_type": row.source_type,
                "version": version.version if version else "",
                "enabled": True,
                "location": f"memory/{SKILL_MEMORY_SUBDIR}/{row.name}.md",
            }
        )
    return {"available": skills, "bound_ids": bound_ids}


async def bind_default_skills_for_new_agent(agent_id: int) -> None:
    """新建 Agent 预绑全部内置 Skill（保持默认体验：不勾也能用全部内置）。"""
    builtins = await AgentSkill.filter(
        source_type="builtin", enabled=True, is_deleted=False
    )
    for row in builtins:
        await AgentSkillBinding.update_or_create(
            agent_id=agent_id, skill_id=row.id, defaults={"enabled": True}
        )


async def sync_agent_skills(agent_id: int) -> None:
    """把生效 Skill 物化进 Agent 私有记忆，并维护 L1 指针。

    GA 式增量 upsert：绑定集变化时增删 ``memory/skill/<name>.md``。存量 Agent
    一次 Skill 绑定都没有时，视作迁移，自动补绑全部内置（与新建 Agent 同口径）。
    """
    from agent_service_v2 import file_memory as fm

    bound_ids = await list_bound_skill_ids(agent_id)
    if not bound_ids:
        # 存量迁移：老 Agent 没绑过 Skill → 补绑内置（幂等）
        await bind_default_skills_for_new_agent(agent_id)
        bound_ids = await list_bound_skill_ids(agent_id)

    rows = (
        await AgentSkill.filter(id__in=bound_ids, enabled=True, is_deleted=False)
        if bound_ids
        else []
    )

    desired: set[str] = set()
    for row in rows:
        text = _md_text(await _skill_md_bytes(row))
        if not text:
            continue
        desired.add(row.name)
        fm.write_skill(agent_id, row.name, text)

    # 清理已失效的物化文件（解绑/停用/删除），保留非 Skill 来源的文件不动。
    try:
        skill_root = fm.agent_skill_root(agent_id)
    except Exception:  # noqa: BLE001 — Agent 目录可能还没建
        skill_root = None
    if skill_root and skill_root.is_dir():
        for path in sorted(skill_root.glob("*.md")):
            # desired 是裸名（无 .md）；比较用 stem，否则刚写的文件会被这里误删。
            if path.stem not in desired:
                fm.remove_skill(agent_id, path.stem)
    # L1 路由表从 memory/sop/ + memory/skill/ 磁盘重建（ensure_agent_memory 内做），
    # Skill 文件名即触发词，这里不写 [LEARNED] 指针避免与路由行重复。
    fm.ensure_agent_memory(agent_id)
