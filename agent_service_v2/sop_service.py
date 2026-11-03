"""Independent SOP catalog + file CRUD.

SOP bodies are Markdown files under a controlled source directory. Catalog rows
exist only for platform management; the GenericAgent runtime copies the *effective*
SOP set into each Agent's private GA memory directory.

Effective SOPs for one Agent = every built-in catalog SOP (unconditional runtime
default, needs no user install) + custom catalog SOPs explicitly bound to that
Agent via ``AgentSopBinding`` + Agent-private distilled SOPs under
``memory/sop/`` (written by ``start_long_term_update`` or seeded on first MCP
use, never stored in the catalog).

There is no "enabled = installed for all Agents" global semantic: a custom SOP
is synced to an Agent only when an ``AgentSopBinding`` row exists for that
(agent_id, sop_id) pair. The resource page's per-Agent install interaction is
not wired yet — the binding helpers below are the backend capability future UIs
will call. Built-in SOPs remain auto-effective for every Agent.
"""
from __future__ import annotations

import os
import re
import tempfile
import uuid
from pathlib import Path
from typing import Any

from user_platform.models_skill import AgentSop, AgentSopBinding

_SOP_SOURCE_ROOT = Path(os.getenv("GENERIC_AGENT_SOP_SOURCE_ROOT", "data/agent-sops")).resolve()
_BUILTIN_ROOT = Path(__file__).resolve().parent / "sop"
_MAX_SOP_BYTES = 512 * 1024


def _slug(value: str) -> str:
    result = re.sub(r"[^a-zA-Z0-9._-]+", "-", str(value or "").strip()).strip(".-")
    return result or "sop"


def _source_path(file_ref: str) -> Path:
    ref = str(file_ref or "").replace("\\", "/").strip()
    path = Path(ref)
    if not ref or path.is_absolute() or ".." in path.parts or path.suffix.lower() != ".md":
        raise PermissionError("Invalid SOP file reference")
    target = (_SOP_SOURCE_ROOT / path).resolve()
    if not target.is_relative_to(_SOP_SOURCE_ROOT):
        raise PermissionError("SOP file escapes source directory")
    return target


def _atomic_write(path: Path, content: str) -> None:
    data = content.encode("utf-8")
    if len(data) > _MAX_SOP_BYTES:
        raise ValueError("SOP is too large")
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("wb", dir=str(path.parent), delete=False) as handle:
        handle.write(data)
        temp = handle.name
    os.replace(temp, path)


def _present(row: AgentSop) -> dict[str, Any]:
    path = _source_path(row.file_ref)
    return {
        "id": str(row.id),
        "name": row.name,
        "description": row.description or "",
        "filename": row.file_ref,
        "category": getattr(row, "category", "") or "",
        "enabled": bool(row.enabled),
        "is_builtin": bool(row.is_builtin),
        "revision": int(row.revision or 1),
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
        "exists": path.is_file(),
    }


# 内置技能元数据：文件名 stem → (分类, 展示名, 备注)。
# 展示名用中文（不暴露内部 "sop" 命名）；能力面板按分类分组、显示备注。
# README 是索引不是技能，ensure_builtin_sops 跳过它。
_BUILTIN_META: dict[str, tuple[str, str, str]] = {
    "browser_sop": ("browser", "网页操作", "网页读取、抓包、截图、点击填写的操作规范（按「想知道什么」选工具）"),
    "web_setup_sop": ("browser", "浏览器环境准备", "首次使用浏览器能力前的环境准备（扩展/代理/登录态）"),
    "memory_management_sop": ("memory", "记忆管理", "长期记忆的写入、检索、索引规则（写记忆前先读本技能）"),
    "memory_cleanup_sop": ("memory", "记忆清理", "记忆索引膨胀或过期条目的清理"),
    "mcp_usage_sop": ("mcp", "MCP 服务调用", "外部能力（MCP 服务）的发现与调用方式"),
    "skill_search_sop": ("mcp", "技能检索", "没有现成流程时，如何检索可复用技能"),
    "code_review_principles": ("review", "代码评审原则", "代码质量的评判原则（可读性/边界/一致性）"),
    "review_sop": ("review", "代码评审", "对抗式代码评审：先证伪再给结论，带误报闸门"),
    "deliverable_audit_sop": ("review", "交付物验收", "交付物验收：必须实跑验证，不能只看代码"),
    "subagent_sop": ("delegation", "子智能体委派", "什么时候把独立调查/构建任务派给子智能体"),
    "supervisor_sop": ("delegation", "子智能体监管", "监管子智能体进度，不抢它的活"),
    "plan_sop": ("planning", "多步计划", "有依赖关系的多步骤计划怎么拆"),
    "goal_mode_sop": ("planning", "目标模式", "开放目标 + 时间预算模式"),
    "autonomous_operation_sop": ("planning", "自主推进", "空闲时按 TODO 队列自主推进"),
    "reflect_mode_sop": ("planning", "反思模式", "定时检查后派发下一轮"),
    "scheduled_task_sop": ("automation", "定时任务", "定时/周期任务的创建与管理"),
    "workflow_sop": ("automation", "工作流", "管理工作流 / 触发自动化图（写操作需审批）"),
    "site_service_sop": ("automation", "站点封装", "把网站封装成 API/站点定义"),
    "keychain_sop": ("ops", "凭证管理", "凭证管理规则：凭证不得进入记忆"),
    "ocr_sop": ("ops", "图片文字提取", "图片里的文字提取"),
    "failure_escalation_sop": ("failure", "失败升级", "同一失败重复出现时的升级处理"),
}


async def ensure_builtin_sops() -> None:
    """Seed existing ``agent/sop/*.md`` into the independent SOP catalog.

    Built-in SOPs are authoritative defaults sourced from ``agent/sop/*.md``.
    On each startup we refresh the catalog copies from the source so renamed
    tools / new SOPs propagate without requiring a manual reset. Administrator
    edits live on catalog rows created via ``create_sop`` (file_ref under
    ``custom/...``), never under ``builtin/``, so this refresh is safe.

    README.md is a navigation index, not a skill — skipped.

    源文件已删除的内置行会被**停用**（不删行——绑定历史保留，用户可在管理端看到
    它为什么消失）。停用后 ``list_catalog(include_disabled=False)`` 不再返回它，
    能力面板也就不会出现一个点开没有正文的死项。
    """
    _SOP_SOURCE_ROOT.mkdir(parents=True, exist_ok=True)
    if not _BUILTIN_ROOT.is_dir():
        return
    seeded: set[str] = set()
    for source in sorted(_BUILTIN_ROOT.glob("*.md")):
        if source.stem.lower() == "readme":
            continue
        file_ref = f"builtin/{source.name}"
        seeded.add(file_ref)
        destination = _source_path(file_ref)
        _atomic_write(destination, source.read_text(encoding="utf-8"))
        meta = _BUILTIN_META.get(source.stem, ("", source.stem.replace("_", " ").title(), "内置技能"))
        await AgentSop.update_or_create(
            defaults={
                "name": meta[1],
                "description": meta[2],
                "category": meta[0],
                "scope_type": "global",
                "scope_id": "global",
                "enabled": True,
                "is_builtin": True,
            },
            file_ref=file_ref,
        )
    # 源文件已不存在的内置行 → 停用（幂等；自定义技能行从不在此处理）。
    stale = await AgentSop.filter(is_builtin=True, enabled=True)
    stale = [row for row in stale if row.file_ref not in seeded]
    for row in stale:
        row.enabled = False
        await row.save()


async def list_catalog(*, include_disabled: bool = True) -> list[dict[str, Any]]:
    query = AgentSop.all().order_by("is_builtin", "name")
    if not include_disabled:
        query = query.filter(enabled=True)
    rows = await query
    return [_present(row) for row in rows if _source_path(row.file_ref).is_file()]


async def create_sop(name: str, description: str, content: str, *, created_by: str | None = None) -> dict[str, Any]:
    ref = f"custom/{_slug(name)}-{uuid.uuid4().hex[:8]}.md"
    _atomic_write(_source_path(ref), content)
    row = await AgentSop.create(
        name=name.strip(), description=description.strip(), file_ref=ref,
        scope_type="global", scope_id="global",
        created_by=uuid.UUID(created_by) if created_by else None,
        enabled=True, is_builtin=False,
    )
    return _present(row)


async def update_sop(sop_id: str, patch: dict[str, Any]) -> dict[str, Any]:
    row = await AgentSop.get_or_none(id=uuid.UUID(str(sop_id)))
    if row is None:
        raise FileNotFoundError("SOP not found")
    expected = patch.get("expected_revision")
    if expected is not None and int(expected) != int(row.revision or 1):
        raise ValueError("SOP revision conflict")
    if "content" in patch and patch["content"] is not None:
        _atomic_write(_source_path(row.file_ref), str(patch["content"]))
    for field in ("name", "description", "enabled"):
        if field in patch and patch[field] is not None:
            setattr(row, field, patch[field])
    row.revision = int(row.revision or 1) + 1
    await row.save()
    return _present(row)


async def delete_sop(sop_id: str) -> bool:
    row = await AgentSop.get_or_none(id=uuid.UUID(str(sop_id)))
    if row is None:
        return False
    if row.is_builtin:
        raise ValueError("Built-in SOP cannot be deleted")
    path = _source_path(row.file_ref)
    if path.exists():
        path.unlink()
    await row.delete()
    return True


async def get_content(sop_id: str) -> str:
    row = await AgentSop.get_or_none(id=uuid.UUID(str(sop_id)))
    if row is None:
        raise FileNotFoundError("SOP not found")
    path = _source_path(row.file_ref)
    if not path.is_file():
        raise FileNotFoundError("SOP file not found")
    return path.read_text(encoding="utf-8")


async def list_for_agent(agent_id: int) -> dict[str, Any]:
    """Read-only view of the SOPs in effect for one Agent.

    Effective SOPs = catalog SOPs explicitly bound to this Agent via
    ``AgentSopBinding``（内置与自定义同一条绑定链路，用户在能力面板勾选）
    + Agent-private distilled SOPs under ``memory/sop/`` (written on first MCP
    use, never stored in the catalog). Unbound skills are NOT effective.
    """
    from agent_service_v2 import file_memory as fm

    bindings = await AgentSopBinding.filter(agent_id=agent_id, enabled=True).values("sop_id")
    bound_ids = [binding["sop_id"] for binding in bindings]
    bound_rows = (
        await AgentSop.filter(id__in=bound_ids, enabled=True) if bound_ids else []
    )
    effective: list[dict[str, Any]] = [
        _present(row) for row in bound_rows if _source_path(row.file_ref).is_file()
    ]

    # Discover private distilled SOPs: files in memory/sop/ whose name is not a
    # catalog SOP filename. Catalog filenames are like "builtin/x.md" /
    # "custom/x.md"; the on-disk name is the basename only.
    catalog_names = {Path(row["filename"]).name for row in effective}
    try:
        sop_root = fm.agent_sop_root(agent_id)
    except Exception:  # noqa: BLE001 — Agent dir may not exist yet
        sop_root = None
    if sop_root and sop_root.is_dir():
        for path in sorted(sop_root.glob("*.md")):
            if path.name in catalog_names:
                continue
            effective.append({
                "id": f"private:{path.name}",
                "name": path.stem.replace("_", " "),
                "description": "Agent 私有蒸馏 SOP",
                "filename": f"private/{path.name}",
                "category": "",
                "enabled": True,
                "is_builtin": False,
                "revision": 1,
                "updated_at": None,
                "exists": True,
            })
    return {"available": effective}


async def list_bound_sop_ids(agent_id: int) -> list[str]:
    """SOP ids explicitly bound to one Agent (backend capability for future install UI)."""
    bindings = await AgentSopBinding.filter(agent_id=agent_id, enabled=True).values("sop_id")
    return [str(binding["sop_id"]) for binding in bindings]


async def bind_sop(agent_id: int, sop_id: str) -> None:
    """Bind one skill (catalog SOP) to an Agent.

    内置与自定义同一条绑定链路：内置技能不再是「全员自动生效」，用户在能力面板
    勾选才生效（默认勾上全部内置保持原体验）。新建 Agent 时由 create_agent 预绑
    全部内置；这里只做单条增/启用。
    """
    row = await AgentSop.get_or_none(id=uuid.UUID(str(sop_id)))
    if row is None:
        raise FileNotFoundError("SOP not found")
    await AgentSopBinding.update_or_create(
        agent_id=agent_id, sop_id=row.id, defaults={"enabled": True}
    )


async def unbind_sop(agent_id: int, sop_id: str) -> bool:
    """Remove an Agent ↔ skill binding. Returns False if no binding existed."""
    binding = await AgentSopBinding.filter(
        agent_id=agent_id, sop_id=uuid.UUID(str(sop_id))
    ).first()
    if binding is None:
        return False
    await binding.delete()
    return True


async def sync_agent_sops(agent_id: int) -> None:
    """Copy the effective skill set into the Agent-private L3 directory and refresh L1.

    GA-style incremental upsert (not a full rebuild). Effective skills = catalog
    SOPs explicitly bound to this Agent via ``AgentSopBinding``（内置与自定义同一条
    链路；``enabled`` catalog flag must also be true）.

    Agent-private distilled SOPs under ``memory/sop/mcp/`` (seeded on first MCP
    use) are preserved. Only catalog SOP files that are no longer effective
    (unbound / disabled / removed from catalog) are removed.
    """
    from agent_service_v2 import file_memory as fm

    bindings = await AgentSopBinding.filter(agent_id=agent_id, enabled=True).values("sop_id")
    bound_ids = [binding["sop_id"] for binding in bindings]
    bound_rows = (
        await AgentSop.filter(id__in=bound_ids, enabled=True) if bound_ids else []
    )
    desired: set[str] = set()
    for row in bound_rows:
        source = _source_path(row.file_ref)
        if not source.is_file():
            continue
        name = Path(row.file_ref).name
        desired.add(name)
        fm.write_sop(agent_id, name, source.read_text(encoding="utf-8"))
        # Managed SOP pointers use the SOP name as key; description stays in the
        # file body (L1 only stores existence + path).
        fm.upsert_l1_pointer(agent_id, row.name, f"memory/sop/{name}")
    # Remove catalog SOP files that are no longer effective. Leave private
    # distilled SOPs (under mcp/) and any file whose name is not a catalog
    # basename untouched.
    try:
        sop_root = fm.agent_sop_root(agent_id)
    except Exception:  # noqa: BLE001
        sop_root = None
    if sop_root and sop_root.is_dir():
        catalog_rows = await AgentSop.all()
        catalog_basenames = {Path(row.file_ref).name for row in catalog_rows}
        for path in sop_root.glob("*.md"):
            if path.name in catalog_basenames and path.name not in desired:
                path.unlink()
    # 文件集定稿后重建 L1（路由表从 memory/sop/ 现状生成）——开头那次 ensure 之前
    # 目录还是旧状态。
    fm.ensure_agent_memory(agent_id)


async def bind_default_skills_for_new_agent(agent_id: int) -> None:
    """新建 Agent 时预绑全部内置技能（保持默认体验：不勾也能用全部内置）。

    用户随后可在能力面板取消任意内置技能——取消后 sync_agent_sops 会把对应文件
    从 L3 目录移除。内置与自定义同一条绑定链路，没有特殊分支。
    """
    builtin_rows = await AgentSop.filter(is_builtin=True, enabled=True)
    for row in builtin_rows:
        await AgentSopBinding.update_or_create(
            agent_id=agent_id, sop_id=row.id, defaults={"enabled": True}
        )


__all__ = [
    "bind_sop", "create_sop", "delete_sop", "ensure_builtin_sops", "get_content",
    "list_bound_sop_ids", "list_catalog", "list_for_agent", "sync_agent_sops",
    "unbind_sop", "update_sop",
]
