"""任务动态（activity）服务 —— 记录与查询任务上的客观事实（2026-11-23）。

设计来源：multica ``activity_log`` + ``ListTimeline``（评论与活动两源按
``(created_at, id)`` 合并成一条时间线）。我们的旧做法把同一件事实写两三遍
（``custom_props.reviews`` 轨迹 + blocked 自动评论 + agent 自己的评论），且
纯 backlog→todo→in_progress 这类无 reason 流转压根不落。本模块把「事实」抽成
独立一张表，评论只留人说出来的话。

写入纪律（对 fact 表而言）：

* **best-effort**：任何写入失败只记日志，绝不反向炸掉业务流程（状态流转 /
  创建 / 改派都必须成功）。
* **actor 解析**：传进来的 ``actor_type/actor_id`` 由调用方定；需要 agent
  身份时调用方先经 :mod:`user_platform.agent_identity` 解析（principal 票
  也能反查出真实 agent，不会再落成属主 / 超级管理员）。
* **created_at 写入用 naive 本地墙钟**（2026-11-23 修正）：Tortoise
  ``use_tz=False`` 在 Model 实例化时把 aware datetime 直接 ``replace(tzinfo=None)``
  （**不换算**），随后 asyncpg 对 timestamptz 的 naive 值按**进程本地时区**编码
  ——aware UTC 因此被当成本地墙钟落库，整整早 8 小时（评论/动态时间是 8 小时前
  的元凶）。写入走 :func:`to_db_datetime` 转本地墙钟，内存值再覆盖回 aware UTC
  供序列化（读回的 naive 值本身是 UTC，见 :func:`iso_utc`）。
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any

from loguru import logger

from .models_collab import TaskActivity

__all__ = [
    "ACTIVITY_ACTIONS",
    "record_activity",
    "list_activities",
    "activity_dict",
    "iso_utc",
    "to_db_datetime",
    "aware_utc_now",
]


#: 已知 action（前端据此选图标/文案；**不在表里的 action 前端也必须渲染原文**，
#: 不许静默丢行）。新增 action 时同步前端映射表。
ACTIVITY_ACTIONS: tuple[str, ...] = (
    "created",            # 任务创建。details={status, assignee_type, assignee_id}
    "status_changed",     # 状态流转。details={from, to, reason}
    "assignee_changed",   # 改派/清空。details={from_type, from_id, to_type, to_id}
    "deliverable_added",  # 产物上传。details={name, kind, version, uri}
    "dispatch_failed",    # 派发失败。details={reason}
    "run_failed",         # 运行失败（看门狗收口等）。details={reason}
    "stage_advanced",     # 父任务批次推进。details={stage, progress}
    "squad_evaluated",    # 队长评估。details={outcome, reason}
    "duplicate_marked",   # 被标/标记重复。details={original_id, direction}
    "node_wait",          # 节点离线/升级，任务挂起等待。details={reason}
    "node_recovered",     # 节点恢复，环境重建。details={reason}
)


def iso_utc(value: Any) -> str | None:
    """datetime → 带时区后缀的 ISO 字符串（前端 ``new Date`` 才按 UTC 解析）。

    naive 值一律按 **UTC** 处理（本域 DB 列全是 TIMESTAMPTZ，Tortoise
    ``use_tz=False`` 读回的是剥了 tzinfo 的 UTC）。None / 非 datetime 原样返回。

    与 ``service_work_task._iso_utc`` 同口径（那份补 ``Z``、这份补 ``+00:00``，
    前端两者都认）；新代码优先用本 helper，避免第三份实现。
    """
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.isoformat()
    return value


def to_db_datetime(value: datetime | None = None) -> datetime:
    """instant → 写库用的 **naive 本地墙钟**（Tortoise/asyncpg 链路的唯一正解）。

    asyncpg 对 timestamptz 的 naive datetime 按**进程本地时区**解释（见
    ``user_platform/database.py`` 注释，与 PG 会话 timezone 无关）；而 Tortoise
    ``use_tz=False`` 在 Model 实例化时把 aware datetime ``replace(tzinfo=None)``
    ——aware UTC 会被当成本地墙钟落库，实际 instant 早 8 小时。传入 naive 本地
    墙钟，asyncpg 再按本地时区编码，才能落对 instant。

    naive 入参按 **UTC** 解释（本域读回值口径）。None → 当前时刻。
    """
    if value is None:
        return datetime.now()
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone().replace(tzinfo=None)


def aware_utc_now() -> datetime:
    """当前 aware UTC（写库后回填内存值，供 ``iso_utc`` 序列化）。"""
    return datetime.now(timezone.utc)


def _jsonb_dict(value: Any) -> dict:
    """asyncpg 无 codec 时 JSONB 可能回成 JSON 文本，归一成 dict。"""
    if isinstance(value, str):
        import json

        try:
            value = json.loads(value)
        except (ValueError, TypeError):
            return {}
    return value if isinstance(value, dict) else {}


async def record_activity(
    *,
    task_id: Any,
    action: str,
    actor_type: str = "system",
    actor_id: Any = "",
    details: dict[str, Any] | None = None,
    created_at: datetime | None = None,
) -> dict[str, Any] | None:
    """写一条任务动态（best-effort，失败返回 None 不抛）。

    :param task_id: ``mc_work_task.id``（UUID 或其字符串）。
    :param action: 机器键（见 :data:`ACTIVITY_ACTIONS`）。
    :param actor_type: member / agent / system。
    :param actor_id: member→users.id / agent→agents.id（str）/ system→固定占位。
    :param details: 该事实的增量字段（JSON 可序列化）。
    :param created_at: 不传则用当前时刻；aware / naive UTC 均可。**写库前**统一
        转本地墙钟（见 :func:`to_db_datetime`），否则 asyncpg 会把 aware UTC 当
        本地时区编码，落库早 8 小时。
    """
    if not str(action or "").strip():
        return None
    try:
        tid = uuid.UUID(str(task_id))
    except (TypeError, ValueError, AttributeError):
        logger.debug("[activity] invalid task_id={!r}", task_id)
        return None
    instant = created_at or datetime.now(timezone.utc)
    if instant.tzinfo is None:  # 本域 naive = UTC（读回口径）
        instant = instant.replace(tzinfo=timezone.utc)
    try:
        row = await TaskActivity.create(
            id=uuid.uuid4(),
            task_id=tid,
            actor_type=(str(actor_type or "system") or "system")[:16],
            actor_id=str(actor_id or "")[:64],
            action=str(action).strip()[:64],
            details=details or {},
            created_at=to_db_datetime(instant),
        )
    except Exception as exc:  # noqa: BLE001 — 动态是增值路径，失败不炸业务
        logger.warning("[activity] record failed task={} action={}: {}", task_id, action, exc)
        return None
    # Tortoise 内存值仍是 naive 本地墙钟；覆盖成 aware UTC，序列化才不回偏 8h。
    row.created_at = instant
    return row


def activity_dict(row: TaskActivity) -> dict[str, Any]:
    """``TaskActivity`` → 前端契约 dict（时间带时区后缀）。"""
    return {
        "id": str(row.id),
        "task_id": str(row.task_id),
        "actor_type": row.actor_type,
        "actor_id": row.actor_id,
        "action": row.action,
        "details": _jsonb_dict(row.details),
        "created_at": iso_utc(row.created_at),
    }


async def list_activities(task_id: Any) -> list[TaskActivity]:
    """某任务的全部动态（时间正序）。调用方负责归属校验。"""
    try:
        tid = uuid.UUID(str(task_id))
    except (TypeError, ValueError, AttributeError):
        return []
    return await TaskActivity.filter(task_id=tid).order_by("created_at", "action")
