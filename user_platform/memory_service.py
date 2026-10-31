"""Memory subsystem service —— propose / search / screen / verdict / decay.

记忆是一个独立子系统（见 ``docs/agent-memory/README.md``）：与 wiki/KB 完全分离，
只允许记忆经 ``ref_doc`` 单向引用 wiki/issue。本模块是记忆的全部业务逻辑，
``memory.*`` 能力面方法（``memory/methods.py``）与 HTTP 路由（``routes_memory.py``）
都只是它的薄包装。

审核状态机（闸门只在记忆侧）::

    propose → candidate
        ├─ 成员 agent 提 → 小队 owner 预筛 → pre_screened
        ├─ 对话中提     → 对话者预筛       → pre_screened
        └─ owner 自提 / 自动晋升 → 跳预筛   → pending_human
    pre_screened → pending_human →（人终审）→ confirmed / rejected
    confirmed →(90 天无复现/引用)→ stale →(再被引用)→ confirmed

读写入口：
* :func:`propose`   —— agent/对话写入，恒落 candidate（除 owner 自提 → pending_human）。
* :func:`search`    —— 按需检索（title/content 关键词 + 作用域 + 形态过滤）。
* :func:`index_rows`—— 常驻索引渲染源：confirmed + fact + 非 stale。
* :func:`screen`    —— 预筛（owner/对话者）：candidate → pre_screened。
* :func:`verdict`   —— 人终审：pre_screened/pending_human → confirmed/rejected。
* :func:`touch`     —— 复现/引用：刷新 verified_at + use_count，stale 复活。
* :func:`decay_stale`—— 90 天无复现/引用 → stale（批量，供定时调用）。
"""
from __future__ import annotations

import asyncio
import re
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from loguru import logger

from .models_memory import (
    MEMORY_CLASS_FACT,
    MEMORY_CLASSES,
    MEMORY_SCOPES,
    STATUS_CANDIDATE,
    STATUS_CONFIRMED,
    STATUS_PENDING_HUMAN,
    STATUS_PRE_SCREENED,
    STATUS_REJECTED,
    STATUS_STALE,
    Memory,
)

#: 衰减周期：confirmed 条目 90 天无复现/引用 → stale（掉出常驻，数据不丢）。
DECAY_DAYS = 90

#: 自动晋升阈值：同一 fact 被 ≥2 个不同提出者独立复现 → 跳预筛直接 pending_human。
AUTO_PROMOTE_REPRODUCTIONS = 2

#: 检索返回条数上限。
DEFAULT_SEARCH_TOP_K = 8


class MemoryError(RuntimeError):
    """记忆域业务错误（非法状态流转 / 参数不合法）。"""


async def project_for_agent(agent_id: int) -> str | None:
    """agent → 所属项目 UUID（唯一反查路径，agent 侧与能力面共用）。

    路径：agents 行取 user_id → 该 owner 的 lubricant 环境里带 project_id 的第一条。
    反查不到（平台 agent owner=NULL / 无环境 / 环境未绑项目）返回 None。
    走 Tortoise 模型（同库连接），不直连 PG 池——agent 包与 user_platform 都能调。
    """
    try:
        from db import PostgresClient

        if not PostgresClient.pool:
            return None
        async with PostgresClient.pool.acquire() as conn:
            arow = await conn.fetchrow("SELECT user_id FROM agents WHERE id=$1", int(agent_id))
        owner = arow["user_id"] if arow else None
        if not owner:
            return None
        from .models_environment import TaskEnvironment

        env = await TaskEnvironment.filter(
            user_id=owner, provider="lubricant", project_id__not_isnull=True
        ).order_by("name").first()
        return str(env.project_id) if env and env.project_id else None
    except Exception:  # noqa: BLE001 — 反查失败按「无项目」处理，绝不放行越权
        from loguru import logger

        logger.debug("[memory] project_for_agent failed agent=%s", agent_id, exc_info=True)
        return None


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _uuid_or_none(value: Any) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(value))
    except (TypeError, ValueError, AttributeError):
        return None


def _row_to_dict(row: Memory) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "scope_type": row.scope_type,
        "scope_id": str(row.scope_id),
        "class": row.class_field,
        "title": row.title,
        "content": row.content,
        "evidence": row.evidence or {},
        "source_ref": row.source_ref or {},
        "ref_doc": str(row.ref_doc) if row.ref_doc else None,
        "status": row.status,
        "proposed_by": row.proposed_by,
        "proposed_task_id": str(row.proposed_task_id) if row.proposed_task_id else None,
        "verified_at": row.verified_at.isoformat() if row.verified_at else None,
        "use_count": int(row.use_count or 0),
        "reviewed_by": str(row.reviewed_by) if row.reviewed_by else None,
        "reject_reason": row.reject_reason,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }


def _validate_scope_class(scope_type: str, memory_class: str) -> None:
    if scope_type not in MEMORY_SCOPES:
        raise MemoryError(f"scope_type 必须是 {MEMORY_SCOPES} 之一，得到 {scope_type!r}")
    if memory_class not in MEMORY_CLASSES:
        raise MemoryError(f"class 必须是 {MEMORY_CLASSES} 之一，得到 {memory_class!r}")


async def propose(
    *,
    scope_type: str,
    scope_id: Any,
    memory_class: str,
    title: str,
    content: str = "",
    evidence: Any = None,
    source_ref: Any = None,
    ref_doc: Any = None,
    proposed_by: str,
    proposed_task_id: Any = None,
    proposed_is_owner: bool = False,
) -> dict[str, Any]:
    """Agent/对话写入一条记忆，恒落 candidate。

    ``evidence`` 必填（「No Execution, No Memory」）：没有验证该经验的工具结果引用
    直接拒绝——未验证的猜测进库就是垃圾。

    ``proposed_is_owner``：提出者就是该作用域的 owner（无法自筛自批）→ 直接
    ``pending_human``，跳过预筛（预筛者不能是提出者本人）。

    自动晋升：同一 (scope, class, title) 已被 ≥2 个**不同**提出者独立复现 →
    跳预筛直接 ``pending_human``（终审权仍在人，不直接 confirmed）。
    """
    scope_type = str(scope_type or "").strip().lower()
    memory_class = str(memory_class or "").strip().lower()
    _validate_scope_class(scope_type, memory_class)

    sid = _uuid_or_none(scope_id)
    if sid is None:
        raise MemoryError("scope_id 必须是合法 UUID")

    title = str(title or "").strip()
    if not title:
        raise MemoryError("title 不能为空（记忆是原子条目，必须有一行标题）")
    if not evidence or not isinstance(evidence, (dict, list)):
        raise MemoryError(
            "evidence 必填：记忆只能沉淀被验证过的经验，"
            "请带上验证它的工具结果引用（No Execution, No Memory）"
        )

    # 同作用域内被不同提出者复现 → 提升为待终审（自动晋升只到 pending_human）。
    # 计数含 candidate（另一个作者的候选也是「独立复现」的证据），只排除 rejected。
    reproduced = await Memory.filter(
        scope_type=scope_type,
        scope_id=sid,
        class_field=memory_class,
        title=title,
    ).exclude(proposed_by=proposed_by).exclude(status=STATUS_REJECTED).count()
    auto_promoted = reproduced + 1 >= AUTO_PROMOTE_REPRODUCTIONS

    if proposed_is_owner or auto_promoted:
        status = STATUS_PENDING_HUMAN
    else:
        status = STATUS_CANDIDATE

    row = await Memory.create(
        scope_type=scope_type,
        scope_id=sid,
        class_field=memory_class,
        title=title,
        content=str(content or ""),
        evidence=evidence if isinstance(evidence, dict) else {"items": evidence},
        source_ref=source_ref if isinstance(source_ref, dict) else {},
        ref_doc=_uuid_or_none(ref_doc),
        status=status,
        proposed_by=str(proposed_by),
        proposed_task_id=_uuid_or_none(proposed_task_id),
        verified_at=_now(),
        use_count=0,
    )
    logger.info(
        "[memory] propose {} {} scope={}:{} status={}{}",
        memory_class, row.id, scope_type, sid, status,
        " (auto-promoted)" if auto_promoted else "",
    )
    return _row_to_dict(row)


async def screen(candidate_id: Any, *, screened_by: str) -> dict[str, Any]:
    """预筛：candidate → pre_screened（owner/对话者做冲突检查、归类、去重后放行）。

    预筛者不能是提出者本人（不能自筛）——owner 自提已由 ``propose`` 直接落
    pending_human，不会走到这里。
    """
    row = await _get_or_raise(candidate_id)
    if row.status != STATUS_CANDIDATE:
        raise MemoryError(f"只有 candidate 可预筛，当前状态 {row.status}")
    if str(row.proposed_by) == str(screened_by):
        raise MemoryError("预筛者不能是提出者本人（不能自筛）")
    row.status = STATUS_PRE_SCREENED
    await row.save()
    return _row_to_dict(row)


async def verdict(
    memory_id: Any,
    *,
    decision: str,
    reviewed_by: Any,
    reason: str | None = None,
) -> dict[str, Any]:
    """人终审：pre_screened / pending_human → confirmed / rejected。

    终审权只在人——``reviewed_by`` 是用户 UUID。``decision`` ∈ ``accept|reject``。
    """
    row = await _get_or_raise(memory_id)
    if row.status not in (STATUS_PRE_SCREENED, STATUS_PENDING_HUMAN):
        raise MemoryError(f"只有 pre_screened/pending_human 可终审，当前状态 {row.status}")
    decision = str(decision or "").strip().lower()
    if decision not in ("accept", "reject"):
        raise MemoryError("decision 必须是 accept | reject")
    rid = _uuid_or_none(reviewed_by)
    if rid is None:
        raise MemoryError("reviewed_by 必须是用户 UUID（终审权只在人）")
    if decision == "accept":
        row.status = STATUS_CONFIRMED
        row.verified_at = _now()
        row.reject_reason = None
    else:
        row.status = STATUS_REJECTED
        row.reject_reason = str(reason or "")
    row.reviewed_by = rid
    await row.save()
    return _row_to_dict(row)


async def touch(memory_id: Any) -> dict[str, Any]:
    """复现/引用一条记忆：刷新 verified_at + use_count；stale 复活为 confirmed。"""
    row = await _get_or_raise(memory_id)
    row.use_count = int(row.use_count or 0) + 1
    row.verified_at = _now()
    if row.status == STATUS_STALE:
        row.status = STATUS_CONFIRMED
    await row.save()
    return _row_to_dict(row)


async def search(
    *,
    scope_type: str,
    scope_id: Any,
    q: str = "",
    memory_class: str | None = None,
    include_stale: bool = False,
    top_k: int = DEFAULT_SEARCH_TOP_K,
) -> list[dict[str, Any]]:
    """按需检索：作用域内 confirmed（可选含 stale）条目，title/content 关键词匹配。

    不上向量——记忆量小、条目短，关键词/全文匹配够用；向量留给 wiki 那边。
    """
    sid = _uuid_or_none(scope_id)
    if sid is None:
        raise MemoryError("scope_id 必须是合法 UUID")
    statuses = [STATUS_CONFIRMED] + ([STATUS_STALE] if include_stale else [])
    query = Memory.filter(scope_type=scope_type, scope_id=sid, status__in=statuses)
    if memory_class:
        query = query.filter(class_field=str(memory_class).strip().lower())
    term = str(q or "").strip()
    rows = await query.order_by("-use_count", "-verified_at").limit(max(50, int(top_k) * 4)).all()
    if term:
        pattern = re.compile(re.escape(term), re.IGNORECASE)
        rows = [r for r in rows if pattern.search(r.title or "") or pattern.search(r.content or "")]
    return [_row_to_dict(r) for r in rows[: max(1, int(top_k))]]


async def index_rows(scope_type: str, scope_id: Any, *, limit: int = 200) -> list[dict[str, Any]]:
    """常驻索引渲染源：confirmed + ``fact`` + 非 stale，按 use_count/verified_at 排序。

    只有 fact 进常驻（procedure 永不常驻）——这是「22 个文件全量灌每个 agent」
    事故不复演的那条线。
    """
    sid = _uuid_or_none(scope_id)
    if sid is None:
        return []
    rows = await Memory.filter(
        scope_type=scope_type,
        scope_id=sid,
        status=STATUS_CONFIRMED,
        class_field=MEMORY_CLASS_FACT,
    ).order_by("-use_count", "-verified_at").limit(int(limit)).all()
    return [_row_to_dict(r) for r in rows]


async def list_for_review(
    *, scope_type: str | None = None, scope_id: Any = None, limit: int = 100
) -> list[dict[str, Any]]:
    """待审列表：candidate / pre_screened / pending_human（预筛队列 + 人终审队列）。"""
    query = Memory.filter(status__in=(STATUS_CANDIDATE, STATUS_PRE_SCREENED, STATUS_PENDING_HUMAN))
    if scope_type:
        query = query.filter(scope_type=scope_type)
    sid = _uuid_or_none(scope_id)
    if sid is not None:
        query = query.filter(scope_id=sid)
    rows = await query.order_by("-created_at").limit(int(limit)).all()
    return [_row_to_dict(r) for r in rows]


async def list_for_scope(
    scope_type: str,
    scope_id: Any,
    *,
    status: str | None = None,
    limit: int = 200,
) -> list[dict[str, Any]]:
    """某作用域的记忆列表（管理面/项目页/小队页用）。"""
    sid = _uuid_or_none(scope_id)
    if sid is None:
        return []
    query = Memory.filter(scope_type=scope_type, scope_id=sid)
    if status:
        query = query.filter(status=status)
    rows = await query.order_by("-updated_at").limit(int(limit)).all()
    return [_row_to_dict(r) for r in rows]


async def decay_stale(*, days: int = DECAY_DAYS, limit: int = 1000) -> int:
    """批量把超期未复现/引用的 confirmed 条目置 stale（供定时调用）。

    返回受影响行数；stale 掉出常驻索引，但数据与检索仍在，再被引用自动复活。
    """
    cutoff = _now() - timedelta(days=int(days))
    rows = await Memory.filter(
        status=STATUS_CONFIRMED,
    ).filter(verified_at__lt=cutoff).limit(int(limit)).all()
    for row in rows:
        row.status = STATUS_STALE
        row.reject_reason = f"{days} 天无复现/引用，掉出常驻索引"
    if rows:
        await Memory.bulk_update(rows, fields=["status", "reject_reason"])
    return len(rows)


#: 衰减扫描周期（秒）。90 天量级的判定，每天一轮足够。
DECAY_SCAN_INTERVAL_SECONDS = 24 * 3600


async def decay_loop() -> None:
    """后台循环：每天一轮 decay_stale。仿 ios_auto_renew.sync_loop 结构。"""
    while True:
        try:
            await asyncio.sleep(DECAY_SCAN_INTERVAL_SECONDS)
            n = await decay_stale()
            if n:
                logger.info("[memory] decay marked {} entries stale", n)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 — 循环绝不因单轮异常退出
            logger.exception("[memory] decay round failed; retry next tick")


async def _get_or_raise(memory_id: Any) -> Memory:
    mid = _uuid_or_none(memory_id)
    row = await Memory.get_or_none(id=mid) if mid else None
    if row is None:
        raise MemoryError(f"记忆条目不存在: {memory_id}")
    return row