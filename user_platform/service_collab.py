"""Collaboration domain service（D12 收件箱 + D13 评论/产物/关系）。

围绕 ``mc_work_task``（A2 域）旁挂，不 import A2 的模块——任务归属校验
（task 是否属于当前用户）通过**直接读 ``WorkTask`` 模型行**完成（只读，
不写它的表），与 routes 层的 user_id 隔离口径一致。

收件箱写入路径（确定性铃铛填充）：
1. 订阅者/被提及者的站内通知 → ``PostgresClient.upsert_notification``
   （owner_type='user'，event_type 用 ``collab.*`` 族，dedupe 防刷屏）。
2. 外部通道（钉钉/飞书/企微/webhook/Expo）→ ``notify_core.emit_notification``
   outbox（owner_type='user'），按既有事件订阅规则分发；失败不挡主路径。

@mention 派发：
* ``@agent:<id>`` → 进程内 ASGITransport 起 agent 会话（同 service_squad
  ``_dispatch_to_leader`` 手法）发一条「任务 id + 评论原文」消息——best-effort，
  失败只记日志，评论本身照常落库。
* ``@member:<uuid>`` → 该成员通知中心 + 自动订阅（reason='mentioned'）。
"""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from typing import Any, Iterable

from loguru import logger
from tortoise import Tortoise

from .models_collab import (
    COMMENT_AUTHOR_TYPES,
    DELIVERABLE_KINDS,
    RELATION_BLOCKED_BY,
    RELATION_TYPES,
    SUBSCRIPTION_REASONS,
    TaskActivity,
    TaskComment,
    TaskDeliverable,
    TaskRelation,
    TaskSubscription,
    parse_mentions,
)
from .service_task_activity import (
    activity_dict,
    iso_utc as _iso_utc,
    list_activities,
    to_db_datetime,
)

__all__ = [
    "CollabError",
    "TaskNotFound",
    "COLLAB_EVENTS",
    "CollabService",
    "collab_service",
    "activity_notify",
]

#: 收件箱事件类型（event_type 落 notifications / 外部 outbox 同名）。
COLLAB_EVENTS: tuple[str, ...] = (
    "collab.comment",        # 任务有新评论
    "collab.mention",        # 你被 @mention
    "collab.status_changed", # 订阅的任务状态变更
    "collab.assigned",       # 你被指派任务
    "collab.deliverable",    # 任务有新产物
)


class CollabError(Exception):
    """协作域业务错误（路由层映射 400/404）。"""


class TaskNotFound(CollabError):
    """任务不存在或不属于当前用户（404）。"""


# --------------------------------------------------------------------------
# 任务归属（只读 A2 的表；不写）
# --------------------------------------------------------------------------


async def _load_task(task_id: Any) -> dict[str, Any]:
    """读任务行（只读）。不存在抛 TaskNotFound。"""
    from .models_work_task import WorkTask

    try:
        tid = uuid.UUID(str(task_id))
    except (TypeError, ValueError):
        raise TaskNotFound("task_id 非法")
    row = await WorkTask.get_or_none(id=tid)
    if row is None:
        raise TaskNotFound("任务不存在")
    return {
        "id": str(row.id),
        "code": row.code,
        "user_id": str(row.user_id),
        "title": row.title,
        "status": row.status,
        "assignee_type": row.assignee_type,
        "assignee_id": row.assignee_id,
        "created_by": str(row.created_by),
        # 子任务判定：通知闸门（activity_notify）用——子任务的流转/受阻不进人
        # 的收件箱与外发通道，只有主任务才通知（2026-11-19 用户定版）。
        "parent_task_id": str(row.parent_task_id) if row.parent_task_id else None,
    }


# --------------------------------------------------------------------------
# 收件箱写入（D12 核心）
# --------------------------------------------------------------------------


async def _inbox_write(
    *,
    user_id: str,
    event_type: str,
    title: str,
    message: str,
    detail: str = "",
    severity: str = "info",
    task_id: str | None = None,
    task_code: str | None = None,
    to_status: str | None = None,
) -> None:
    """给一个成员的**通知中心**确定性写一行（owner_type='user'）。

    直走 ``PostgresClient.upsert_notification``——铃铛/收件箱不依赖事件-渠道
    配置就能填充。失败只记日志（通知不是主路径）。

    ``to_status``：状态变更类事件（``collab.status_changed``）的流转目标态，
    落进 ``metadata['to_status']``，供收件箱按状态筛选（无则不带该键）。
    """
    try:
        from db import PostgresClient

        metadata: dict[str, Any] = {}
        if task_id:
            metadata["task_id"] = str(task_id)
        if task_code:
            metadata["task_code"] = str(task_code)
        if to_status:
            metadata["to_status"] = str(to_status)
        await PostgresClient.upsert_notification(
            {
                "severity": severity,
                "kind": "collab",
                "source": event_type,
                "title": title,
                "message": message,
                "detail": detail,
                "event_type": event_type,
                "owner_type": "user",
                "user_id": str(user_id),
                "metadata": metadata,
                # 同任务同事件 5 分钟内去重（高活跃任务不刷屏）
                "dedupe_key": f"{event_type}:{task_id}:{user_id}",
                "dedupe_window_seconds": 300,
            }
        )
    except Exception:  # noqa: BLE001
        logger.exception("[collab] inbox write failed: {} user={}", event_type, user_id)


def _external_notify(
    *,
    event_type: str,
    user_id: str,
    title: str,
    message: str,
    task_id: str | None = None,
) -> None:
    """外部通道（四通道+Expo）outbox 一行——按既有订阅规则分发。best-effort。"""
    try:
        from .notify_core import emit_notification_background

        emit_notification_background(
            event_type,
            params={"task_id": str(task_id) if task_id else None},
            owner_type="user",
            owner_id=user_id,
            kind="collab",
            source=event_type,
            title=title,
            message=message,
        )
    except Exception:  # noqa: BLE001
        logger.debug("[collab] external notify skipped for {}", event_type)


async def _notify_subscribers(
    *,
    task: dict[str, Any],
    event_type: str,
    title: str,
    message: str,
    exclude_user_ids: Iterable[str] = (),
    detail: str = "",
    to_status: str | None = None,
    severity: str = "info",
) -> int:
    """任务活动 → 所有订阅者的收件箱 + 外部通道。返回通知人数。

    子任务闸门（2026-11-19 用户定版）：**子任务的流转/受阻不进人的收件箱与
    外发通道**——子任务的进展由队长的 agent 域流程（评论汇报 + lifecycle
    workflow）带走；人的通知面只出现在主任务（parent_task_id 为空）。没带
    ``parent_task_id`` 键的调用方（历史 dict 构造）按主任务放行。

    **例外（2026-11-21 复跑实证修订）**：子任务 **blocked** 直通——闸门的初衷
    是挡"进展类"噪音，而 blocked 是"管理者必须知情并决策"的失败信号（用户
    复盘诉求 3：子任务 blocked 管理员不做处理就直接卡死）。同一事件仍在
    task 上落评论 + 唤醒规则层走队长决策链，收件箱行只是给人的兜底可见性。
    """
    if task.get("parent_task_id") and to_status != "blocked":
        return 0
    exclude = {str(u) for u in exclude_user_ids if u}
    subs = await TaskSubscription.filter(task_id=uuid.UUID(task["id"]))
    notified = 0
    for sub in subs:
        uid = str(sub.user_id)
        if uid in exclude:
            continue
        await _inbox_write(
            user_id=uid,
            event_type=event_type,
            title=title,
            message=message,
            detail=detail,
            severity=severity,
            task_id=task["id"],
            task_code=task["code"],
            to_status=to_status,
        )
        _external_notify(
            event_type=event_type, user_id=uid, title=title, message=message, task_id=task["id"]
        )
        notified += 1
    return notified


async def _auto_subscribe(task_id: str, user_id: str, reason: str) -> None:
    """自动订阅（creator/assignee/commenter/mentioned）；已有订阅则不覆盖 reason。"""
    if reason not in SUBSCRIPTION_REASONS:
        reason = "manual"
    try:
        tid = uuid.UUID(str(task_id))
        uid = uuid.UUID(str(user_id))
    except (TypeError, ValueError):
        return
    exists = await TaskSubscription.get_or_none(task_id=tid, user_id=uid)
    if exists:
        return
    await TaskSubscription.create(id=uuid.uuid4(), task_id=tid, user_id=uid, reason=reason)


async def ensure_core_subscribers(task: dict[str, Any]) -> None:
    """任务的核心订阅者：创建人 + assignee 是 member 时本人（creator/assignee）。"""
    await _auto_subscribe(task["id"], task["created_by"], "creator")
    if task.get("assignee_type") == "member" and task.get("assignee_id"):
        await _auto_subscribe(task["id"], task["assignee_id"], "assignee")


async def activity_notify(
    *,
    task_id: str,
    event_type: str,
    title: str,
    message: str,
    actor_user_id: str | None = None,
    detail: str = "",
    to_status: str | None = None,
    severity: str | None = None,
) -> int:
    """给外部域（A2 transition / squad assign 等）调用：任务活动 → 订阅者收件箱。

    供 A2 的 ``transition`` hook 调 status_changed、A3 的 squad 派发调 assigned。
    不抛异常（通知失败不影响主路径）。返回通知人数。

    ``to_status``：状态变更类事件（``collab.status_changed``）的流转目标态，
    落进通知 ``metadata['to_status']``（无则不带该键），供收件箱按状态筛选。

    ``severity``：缺省按事件类型推断（task_failed → action_required，对齐
    multica 的失败通知 severity；其余 info）。
    """
    if severity is None:
        severity = "action_required" if event_type == "collab.task_failed" else "info"
    try:
        task = await _load_task(task_id)
    except TaskNotFound:
        return 0
    return await _notify_subscribers(
        task=task,
        event_type=event_type,
        title=title,
        message=message,
        exclude_user_ids=[actor_user_id] if actor_user_id else (),
        detail=detail,
        to_status=to_status,
        severity=severity,
    )


# --------------------------------------------------------------------------
# @mention 派发（D12）
# --------------------------------------------------------------------------


async def _dispatch_agent_mention(
    *, agent_id: str, task: dict[str, Any], comment: TaskComment, caller_user_id: str
) -> None:
    """``@agent:<id>`` → 给该智能体起一轮简报会话（走正常任务派发）。

    与本小队队长唤醒同一条正路（``agent_dispatch.start_agent_brief``）：
    智能体用自己的环境/Key/模型跑，system_prompt 缺省=它自己的 instructions。
    旧实现手搓 ``/agent/conversations`` + Bearer uid，会先撞 422 再撞 401。
    """
    try:
        aid = int(agent_id)
    except (TypeError, ValueError):
        return
    if aid <= 0:
        return

    from .agent_dispatch import start_agent_brief

    # 截断要明示（否则被截断的评论读起来像完整原文，agent 可能照着残文行动）。
    _TRUNCATED_NOTE = (
        "\n\n…(truncated — read the full comment with the `collab.comment.list` tool, "
        f"task_id={task['id']})"
    )
    body_snippet = comment.body[:2000]
    if len(comment.body) > 2000:
        body_snippet += _TRUNCATED_NOTE

    try:
        out = await start_agent_brief(
            agent_id=aid,
            owner_user_id=str(caller_user_id),
            content=(
                f"A new comment mentions you on task {task['id']}.\n\n"
                "Read the task (title, description, comments, custom attributes) with the "
                f"worktask tools first — `worktask.get` takes this id as `task_id`.\n\n"
                + body_snippet
            ),
            title=f"被提及：{task['code']}",
            extra={"issue_id": task["id"]},
        )
        # 执行记录归属：把会话挂进任务 session_ids（与 dispatch_existing /
        # 队长唤醒同口径），否则任务详情「执行记录」按 session_ids 正向渲染时
        # 看不到 @mention 触发的会话（2026-11-19 修，multica issue 执行日志
        # 按 issue 列全部 run 的口径）。
        # 归属校验（2026-11-21 修）：只挂**为本任务新起**的会话——deduped 命中的
        # 可能是同 agent 在**另一任务**上的在途会话（放宽段），无条件挂会把别
        # 任务的会话写进本任务 session_ids（TASK-011 实证：子任务列表混入
        # leader 会话）。会话域已把内容投进那个会话，执行记录按会话自己的
        # issue_id 归属。
        out_action = str((out or {}).get("action") or "")
        session_id = str((out or {}).get("session_id") or "")
        if session_id and out_action == "start_session":
            from .service_work_task import WorkTaskService

            # 触发评论盖章（agent 回复接话依据）：只盖本次新建的会话——deduped
            # 命中的是别的触发源建立的会话，不能覆盖它的指纹。
            await _stamp_trigger_comment(
                session_id=session_id, comment_id=str(comment.id)
            )
            try:
                await WorkTaskService().attach_session(
                    task_id=str(task["id"]), session_id=session_id
                )
            except Exception as exc:  # noqa: BLE001 — 归属回写失败不影响已派发
                logger.debug("[collab] attach mention session failed task={}: {}", task["id"], exc)
    except Exception as exc:  # noqa: BLE001 — 提及派发是 best-effort，不炸评论主流程
        logger.warning("[collab] @agent:{} dispatch failed: {}", agent_id, exc)


async def _resolve_agent_trigger_comment(
    *, task_id: str, agent_id: str, session_id: str
) -> uuid.UUID | None:
    """agent 回复的触发评论解析（对齐 multica TriggerCommentID 语义，服务端兜底）。

    优先级：
    1. source 会话在 mc_tasks 上的 ``config_snapshot.trigger_comment_id``（派发
       时盖上的触发源指纹，最准）；
    2. 兜底：该任务上**最近一条用户评论**（member 作者）——用户评论唤 agent、
       agent 回话的最常见形态。找不到（如队长代发）返回 None，不猜。
    """
    from db import PostgresClient

    try:
        if session_id and PostgresClient.pool:
            async with PostgresClient.pool.acquire() as conn:
                row = await conn.fetchrow(
                    "SELECT config_snapshot->>'trigger_comment_id' AS tc FROM mc_tasks WHERE id=$1",
                    uuid.UUID(session_id),
                )
                if row and row["tc"]:
                    return uuid.UUID(str(row["tc"]))
    except Exception:  # noqa: BLE001 — 兜底解析失败不炸评论
        pass
    if not agent_id:
        return None
    try:
        # 兜底扩展（2026-11-21 实跑修正）：最近一条**非本人**评论（member 或
        # 其它 agent）——"agent 31 战报 @leader → leader 接话"的触发者是
        # agent，只查 member 会漏掉 agent→agent 的接话链（TASK-016 复跑实
        # 证）。找不到才平铺，不猜。
        rows = (
            await TaskComment.filter(task_id=uuid.UUID(task_id))
            .order_by("-created_at")
            .limit(10)
        )
        for row in rows:
            if row.author_type in ("member", "agent") and str(row.author_id) != str(agent_id):
                return row.id
        return None
    except Exception:  # noqa: BLE001
        return None


async def _per_target_receipts(
    *, task: dict[str, Any], mentions: list[dict[str, str]], note: bool
) -> list[dict[str, str]]:
    """mention 派发的逐目标回执（对齐 multica trigger_outcomes 最小形态）。

    每个目标一行 ``{type, id, status, reason}``：status ∈ dispatched/notified/
    skipped。派发成败在 _dispatch_mentions 内部已 best-effort，这里按目标类型
    给出确定性的受理态（不重复派发）。
    """
    if note:
        return []
    out: list[dict[str, str]] = []
    for m in mentions:
        mtype, mid = str(m.get("type") or ""), str(m.get("id") or "")
        if not mtype or not mid:
            continue
        status = "dispatched" if mtype == "agent" else "notified"
        out.append({"type": mtype, "id": mid, "status": status, "reason": ""})
    return out


async def _stamp_trigger_comment(*, session_id: str, comment_id: str) -> None:
    """把触发评论 id 盖进会话 config_snapshot（agent 回复接话的解析依据）。

    best-effort：会话可能已不存在（投递进别的会话时盖到那个会话上会误导，所以
    只盖本次新建的 session_id）；失败不影响评论主流程。
    """
    from db import PostgresClient

    if not session_id or not comment_id or not PostgresClient.pool:
        return
    try:
        async with PostgresClient.pool.acquire() as conn:
            await conn.execute(
                "UPDATE mc_tasks SET config_snapshot = "
                "COALESCE(config_snapshot, '{}'::jsonb) || "
                "jsonb_build_object('trigger_comment_id', $2) "
                "WHERE id=$1 AND config_snapshot->>'trigger_comment_id' IS NULL",
                uuid.UUID(session_id),
                str(comment_id),
            )
    except Exception as exc:  # noqa: BLE001
        logger.debug("[collab] stamp trigger_comment failed session={}: {}", session_id, exc)


async def _dispatch_mentions(
    *, task: dict[str, Any], comment: TaskComment, mentions: list[dict[str, str]], actor_user_id: str
) -> dict[str, int]:
    """分派 @mention：agent 起 run（best-effort）、member 进收件箱+自动订阅。

    返回 ``{agents_dispatched, members_notified}``。
    """
    agents_dispatched = 0
    members_notified = 0
    # 等人/终态任务：只允许**人**的 @ 唤醒 agent（人回话是解除阻塞的正路）；
    # agent 之间的 @ 一律不派发。否则 blocked 的任务会被成员之间互相 @ 无限
    # 唤醒——每条回复都开一轮付费 run，任务却停在等人（TASK-005 实证）。
    status = str(task.get("status") or "")
    from .models_work_task import TERMINAL_STATUSES

    paused_for_agents = status == "blocked" or status in TERMINAL_STATUSES
    agent_author = str(getattr(comment, "author_type", "") or "") == "agent"
    for m in mentions:
        mtype, mid = str(m.get("type") or ""), str(m.get("id") or "")
        if not mtype or not mid:
            continue
        if mtype == "agent":
            if paused_for_agents and agent_author:
                logger.debug(
                    "[collab] skip agent mention on paused task {} (author=agent:{})",
                    task.get("id"), getattr(comment, "author_id", ""),
                )
                continue
            try:
                await _dispatch_agent_mention(
                    agent_id=mid, task=task, comment=comment, caller_user_id=actor_user_id
                )
                agents_dispatched += 1
            except Exception:  # noqa: BLE001
                logger.exception("[collab] @agent dispatch failed id={}", mid)
        elif mtype == "member":
            try:
                uuid.UUID(mid)  # 校验是用户 UUID
            except (TypeError, ValueError):
                continue
            await _inbox_write(
                user_id=mid,
                event_type="collab.mention",
                title=f"你在 {task['code']} 中被提及",
                message=comment.body[:500],
                task_id=task["id"],
                task_code=task["code"],
            )
            _external_notify(
                event_type="collab.mention", user_id=mid,
                title=f"你在 {task['code']} 中被提及", message=comment.body[:200], task_id=task["id"],
            )
            await _auto_subscribe(task["id"], mid, "mentioned")
            members_notified += 1
    return {"agents_dispatched": agents_dispatched, "members_notified": members_notified}


# --------------------------------------------------------------------------
# Service
# --------------------------------------------------------------------------


class CollabService:
    """评论 / 产物 / 关系 / 订阅 的落库与收件箱联动。"""

    # ── Comments ──────────────────────────────────────────────────────

    async def add_comment(
        self,
        *,
        user_id: str,
        task_id: str,
        body: str,
        author_type: str = "member",
        author_id: str | None = None,
        mentions: list[dict[str, str]] | None = None,
        parent_id: str | None = None,
        source_session_id: str | None = None,
    ) -> dict[str, Any]:
        """发评论：落库 → 合并解析 mention → 订阅者收件箱 → @agent 起 run。

        ``mentions`` 显式传参优先；否则从正文 ``@agent:…/@member:…`` 解析。

        线程（2026-11-21，对齐 multica）：``parent_id`` = 被回复的评论 id；回复
        继承线程顶楼 ``root_id``。``/note`` 前缀（首 token）= 纯记录，不触发任何
        派发/兜底唤醒（对齐 multica /note 语义）。agent 作者的回复被服务端强制
        挂到触发上下文的评论下（``parent_id`` 缺省取 source 会话绑定的触发评论；
        服务端兜底，不靠 agent 自觉）。

        ``source_session_id``：agent 评论的来源会话（血缘，前端/排障用）。
        """
        if not body or not body.strip():
            raise CollabError("评论内容不能为空")
        if author_type not in COMMENT_AUTHOR_TYPES:
            raise CollabError(f"author_type 必须是 {COMMENT_AUTHOR_TYPES}")
        task = await _load_task(task_id)

        # /note 前缀（2026-11-21）：首 token 是 /note → 纯记录评论，落库但不
        # 触发任何派发/兜底唤醒/规则评估（对齐 multica comment.go 的 /note）。
        first_token = body.strip().split(None, 1)[0].lower()
        is_note = first_token == "/note"

        # 线程归属：显式 parent_id 校验（存在 + 同任务）；回复继承顶楼 root_id。
        parent_uuid: uuid.UUID | None = None
        root_uuid: uuid.UUID | None = None
        parent_row: TaskComment | None = None
        if parent_id:
            try:
                parent_uuid = uuid.UUID(str(parent_id))
            except (TypeError, ValueError):
                raise CollabError("parent_id 不是合法评论 id")
            parent_row = await TaskComment.get_or_none(
                id=parent_uuid, task_id=uuid.UUID(task["id"])
            )
            if parent_row is None:
                raise CollabError("被回复的评论不存在或不属于该任务")
            root_uuid = parent_row.root_id or parent_row.id

        # agent 回复的服务端接话兜底（对齐 multica TriggerCommentID 机制）：agent
        # 作者没带 parent_id 时，从触发上下文解析该挂哪条评论下——source 会话
        # 绑定的触发评论（system_dispatch/唤醒时盖在会话 config 上的）→ 否则
        # 该任务最近一条触发本会话的用户评论。尽力而为：找不到就不挂（保持
        # 平铺，不猜）。
        if author_type == "agent" and parent_uuid is None:
            trigger_comment_id = await _resolve_agent_trigger_comment(
                task_id=str(task["id"]),
                agent_id=str(author_id or ""),
                session_id=str(source_session_id or ""),
            )
            if trigger_comment_id:
                parent_row = await TaskComment.get_or_none(
                    id=trigger_comment_id, task_id=uuid.UUID(task["id"])
                )
                if parent_row is not None:
                    parent_uuid = parent_row.id
                    root_uuid = parent_row.root_id or parent_row.id

        parsed = parse_mentions(body)
        merged: list[dict[str, str]] = []
        seen: set[tuple[str, str]] = set()
        for m in list(mentions or []) + parsed:
            key = (str(m.get("type")), str(m.get("id")))
            if key in seen or not m.get("id"):
                continue
            seen.add(key)
            merged.append({"type": str(m.get("type")), "id": str(m.get("id"))})

        # 时间写入（2026-11-23 修正）：Tortoise use_tz=False 会把 aware datetime
        # 直接剥 tzinfo（不换算），asyncpg 再把它按**本地时区**编码 —— 传 aware
        # UTC 会落成 8 小时前。写库传本地墙钟，内存值覆盖回 aware UTC 供序列化。
        now_utc = datetime.now(timezone.utc)
        comment = await TaskComment.create(
            id=uuid.uuid4(),
            task_id=uuid.UUID(task["id"]),
            author_type=author_type,
            author_id=author_id or user_id,
            body=body.strip(),
            mentions=merged,
            parent_id=parent_uuid,
            root_id=root_uuid,
            source_session_id=(str(source_session_id)[:64] if source_session_id else None),
            created_by=uuid.UUID(user_id),
            created_at=to_db_datetime(now_utc),
        )
        comment.created_at = now_utc

        # 评论者自动订阅（讨论中的人持续跟进）
        await _auto_subscribe(task["id"], user_id, "commenter")
        await ensure_core_subscribers(task)

        # 订阅者收件箱（排除评论者本人）。/note 纯记录不进订阅者流（对齐
        # multica：/note 是给自己/留档的评论）。
        notified = 0 if is_note else await _notify_subscribers(
            task=task,
            event_type="collab.comment",
            title=f"{task['code']} 有新评论",
            message=body.strip()[:300],
            exclude_user_ids=[user_id],
        )

        # @mention 派发 / 兜底唤醒：/note 全部跳过。
        # （2026-11-15 评论闭环）：人在任务上回话不能没人处理——multica 的
        # user-input 直达会话语义在我们这边落成「assignee 自动被提及」。
        # agent → 直接唤；squad → 唤醒 leader 路由；member/未指派 → 只走收件箱。
        #
        # 2026-11-16 补充：小队成员 agent 的进度评论（author_type=agent）不 @
        # 任何人时，若任务 assignee 正是它所在的小队 → 兜底唤醒该小队 leader，
        # 否则任务树有汇报、队长却不知道。防自激励：leader 自己评论不唤自己；
        # 评论里已显式 @leader/@其它 agent 时（has_agent_mention）不追加；
        # 同一评论最多追加一个 leader。
        effective_mentions = list(merged)
        has_agent_mention = any(m.get("type") == "agent" for m in effective_mentions)
        author_is_agent = author_type == "agent"
        assignee_type = str(task.get("assignee_type") or "")
        assignee_id = str(task.get("assignee_id") or "")
        if is_note:
            # /note：跳过派发、兜底与规则评估，只留评论本体。整个兜底块由
            # is_note 短路（不是清 effective_mentions——下面 fallback 会再追加）。
            effective_mentions = []
        _has_comment_rule = False
        try:
            from .service_work_task_wakeup import has_active_rule as _has_active_rule

            _has_comment_rule = (not is_note) and await _has_active_rule(
                str(task["id"]), kind="comment_reply"
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("[collab] comment_reply rule probe failed task={}: {}", task["id"], exc)
        if is_note:
            pass  # /note：无兜底、无派发
        elif not has_agent_mention and not _has_comment_rule:
            if not author_is_agent:
                if assignee_type == "agent" and assignee_id:
                    effective_mentions.append({"type": "agent", "id": assignee_id})
                elif assignee_type == "squad" and assignee_id:
                    # 小队承接的任务由 leader 路由（与派发同一条 assign_to_squad 链路）。
                    try:
                        from . import service_squad as _squad_svc

                        squad = await _squad_svc.get(assignee_id)
                        leader_id = str(getattr(squad, "leader_agent_id", "") or "") if squad else ""
                        if leader_id:
                            effective_mentions.append({"type": "agent", "id": leader_id})
                    except Exception as exc:  # noqa: BLE001 — leader 反查失败不炸评论
                        logger.debug("[collab] assignee squad leader lookup failed: {}", exc)
            elif assignee_type == "squad" and assignee_id:
                # agent 作者的进度评论：仅当作者是该 squad 的成员且不是 leader 时
                # 唤醒 leader（成员关系复用 service_squad.to_dict 的归一 members）。
                try:
                    from . import service_squad as _squad_svc

                    squad = await _squad_svc.get(assignee_id)
                    leader_id = str(getattr(squad, "leader_agent_id", "") or "") if squad else ""
                    author_agent_id = str(comment.author_id or "")
                    members = _squad_svc.to_dict(squad)["members"] if squad else []
                    is_member = any(
                        str(m.get("type")) == "agent" and str(m.get("id")) == author_agent_id
                        for m in (members or [])
                    )
                    if not leader_id:
                        logger.debug(
                            "[collab] agent comment on squad task {}: no leader configured, skip wake",
                            assignee_id,
                        )
                    elif author_agent_id == leader_id:
                        logger.debug(
                            "[collab] agent comment on squad task {}: author is the leader "
                            "(agent#{}), skip self-wake",
                            assignee_id, author_agent_id,
                        )
                    elif not is_member:
                        logger.debug(
                            "[collab] agent comment on squad task {}: author agent#{} is not a "
                            "member of that squad, skip leader wake",
                            assignee_id, author_agent_id,
                        )
                    else:
                        effective_mentions.append({"type": "agent", "id": leader_id})
                except Exception as exc:  # noqa: BLE001 — leader 反查失败不炸评论
                    logger.debug("[collab] squad leader lookup for agent comment failed: {}", exc)

        mention_result = await _dispatch_mentions(
            task=task, comment=comment, mentions=effective_mentions, actor_user_id=user_id
        )

        # 唤醒规则层：comment_reply 规则（2026-11-19 接线，此前可建不触发）。
        # 有 active 规则即接管「无显式 @agent 时唤承接方」的兜底语义——上面那段
        # 硬编码 fallback 已覆盖存量任务，规则层给出可配置的 instruction/冷却/
        # 停用。规则层内部防自激（assignee agent 自己评论不唤自己）+ 终态/backlog
        # 守卫。best-effort，不炸评论主流程。
        comment_reply_fired = False
        if not is_note:
            try:
                if _has_comment_rule and not has_agent_mention:
                    from .service_work_task_wakeup import evaluate_and_fire
                    from .models_work_task import WorkTask as _WorkTask

                    task_row = await _WorkTask.get_or_none(id=uuid.UUID(str(task["id"])))
                    if task_row is not None:
                        comment_reply_fired = await evaluate_and_fire(
                            task_row,
                            {
                                "type": "comment_reply",
                                "comment_id": str(comment.id),
                                "author_type": author_type,
                                "author_id": author_id or user_id,
                            },
                            triggered_by=None,
                        )
            except Exception as exc:  # noqa: BLE001
                logger.debug("[collab] comment_reply wakeup failed task={}: {}", task["id"], exc)

        # 逐目标触发回执（2026-11-21，对齐 multica trigger_outcomes 的最小形态）：
        # mention 派发从聚合计数升级为 per-target 列表，前端可展示"谁被唤起/
        # 谁派发失败"。/note 恒空。
        per_target = await _per_target_receipts(
            task=task, mentions=effective_mentions, note=is_note
        )

        return {
            **_comment_dict(comment),
            "notified": notified,
            "mention_dispatch": mention_result,
            "comment_reply_fired": comment_reply_fired,
            "is_note": is_note,
            "parent_id": str(parent_uuid) if parent_uuid else None,
            "root_id": str(root_uuid) if root_uuid else None,
            "trigger_receipts": per_target,
        }

    async def list_comments(self, *, user_id: str, task_id: str) -> list[dict[str, Any]]:
        """任务评论流（时间正序）。任务归属校验同 A2 口径（user_id 一致）。"""
        task = await _load_task(task_id)
        if task["user_id"] != user_id:
            raise TaskNotFound("任务不存在或不属于当前用户")
        rows = await TaskComment.filter(task_id=uuid.UUID(task["id"])).order_by("created_at")
        return [_comment_dict(r) for r in rows]

    async def list_activities(self, *, user_id: str, task_id: str) -> list[dict[str, Any]]:
        """任务动态流（activity 事实行，时间正序 + 水合 actor 名字）。

        2026-11-23：与评论流分两个端点、前端按时间合并成一条动态时间线
        （multica ListTimeline 同口径）。归属校验同 ``list_comments``。

        ``actor_name`` / ``details.to_name`` 由服务端批量水合（agent→agents，
        member→users，squad→mc_squad），前端缺名字再退化截断 id。
        """
        task = await _load_task(task_id)
        if task["user_id"] != user_id:
            raise TaskNotFound("任务不存在或不属于当前用户")
        rows = await list_activities(task["id"])
        out = [activity_dict(r) for r in rows]

        # 批量水合名字（一处 IN 查询，不做 N+1）。
        try:
            await _hydrate_activity_names(out)
        except Exception as exc:  # noqa: BLE001 — 名字是展示增强，失败不影响行
            logger.debug("[collab] activity name hydration failed: {}", exc)
        return out

    # ── Deliverables（版本化）────────────────────────────────────────

    async def add_deliverable(
        self,
        *,
        user_id: str,
        task_id: str,
        name: str,
        uri: str,
        kind: str = "other",
        mime: str = "",
        size_bytes: int = 0,
        comment_id: str | None = None,
    ) -> dict[str, Any]:
        """登记产物：重传同名同类型 = 同一产物槽的新版本（v = 槽内 max+1）。"""
        if not name or not name.strip():
            raise CollabError("产物文件名不能为空")
        if not uri:
            raise CollabError("产物 uri 不能为空")
        if kind not in DELIVERABLE_KINDS:
            raise CollabError(f"kind 必须是 {DELIVERABLE_KINDS}")
        task = await _load_task(task_id)

        # 版本化：同名同类型取槽内最大版本 +1（并发下用 max+1 重试一次兜底）
        existing = await TaskDeliverable.filter(
            task_id=uuid.UUID(task["id"]), name=name.strip(), kind=kind
        ).order_by("-version")
        version = (existing[0].version + 1) if existing else 1

        now_utc = datetime.now(timezone.utc)
        row = await TaskDeliverable.create(
            id=uuid.uuid4(),
            task_id=uuid.UUID(task["id"]),
            name=name.strip(),
            kind=kind,
            version=version,
            uri=uri,
            mime=mime[:255],
            size_bytes=max(0, int(size_bytes or 0)),
            comment_id=uuid.UUID(comment_id) if comment_id else None,
            created_by=uuid.UUID(user_id),
            created_at=to_db_datetime(now_utc),
        )
        row.created_at = now_utc
        # 产物上传落动态（2026-11-23）：此前 deliverable 在动态流完全不可见。
        try:
            from .service_task_activity import record_activity as _record_activity

            await _record_activity(
                task_id=task["id"],
                action="deliverable_added",
                actor_type="member",
                actor_id=user_id,
                details={"name": name.strip(), "kind": kind, "version": version, "uri": uri},
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("[collab] record deliverable activity failed: {}", exc)
        if version > 1:
            # 新版本产物 → 订阅者收件箱
            await _notify_subscribers(
                task=task,
                event_type="collab.deliverable",
                title=f"{task['code']} 产物已更新 {name} v{version}",
                message=f"上传了 {kind} 产物 {name} 的新版本 v{version}",
                exclude_user_ids=[user_id],
            )
        return _deliverable_dict(row)

    async def list_deliverables(
        self, *, user_id: str, task_id: str, kind: str = ""
    ) -> list[dict[str, Any]]:
        """任务全部产物（每槽含历史版本列表，前端按版本切换）。"""
        task = await _load_task(task_id)
        if task["user_id"] != user_id:
            raise TaskNotFound("任务不存在或不属于当前用户")
        qs = TaskDeliverable.filter(task_id=uuid.UUID(task["id"]))
        if kind:
            if kind not in DELIVERABLE_KINDS:
                raise CollabError(f"kind 必须是 {DELIVERABLE_KINDS}")
            qs = qs.filter(kind=kind)
        rows = await qs.order_by("name", "kind", "version")

        # 按 (name, kind) 分槽：latest + versions[]
        slots: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for r in rows:
            slots.setdefault((r.name, r.kind), []).append(_deliverable_dict(r))
        out: list[dict[str, Any]] = []
        for (name, k), versions in slots.items():
            out.append(
                {
                    "name": name,
                    "kind": k,
                    "latest_version": versions[-1],
                    "version_count": len(versions),
                    "versions": versions,
                }
            )
        out.sort(key=lambda s: (s["name"], s["kind"]))
        return out

    async def delete_deliverable(self, *, user_id: str, task_id: str, deliverable_id: str) -> bool:
        """删除产物的**一个版本**（不掉整槽；Multica 语义：版本历史保留）。"""
        task = await _load_task(task_id)
        if task["user_id"] != user_id:
            raise TaskNotFound("任务不存在或不属于当前用户")
        try:
            did = uuid.UUID(deliverable_id)
        except (TypeError, ValueError):
            raise CollabError("deliverable_id 非法")
        row = await TaskDeliverable.get_or_none(id=did, task_id=uuid.UUID(task["id"]))
        if row is None:
            return False
        await row.delete()
        return True

    # ── Relations（blocked_by）───────────────────────────────────────

    async def add_relation(
        self, *, user_id: str, from_task_id: str, to_task_id: str, rel_type: str = RELATION_BLOCKED_BY
    ) -> dict[str, Any]:
        """加阻塞关系：from 被 to 阻塞。自引用/未知关系类型拒绝；重复幂等返回既有。"""
        if rel_type not in RELATION_TYPES:
            raise CollabError(f"rel_type 必须是 {RELATION_TYPES}")
        if str(from_task_id) == str(to_task_id):
            raise CollabError("任务不能阻塞自己")
        a = await _load_task(from_task_id)
        b = await _load_task(to_task_id)
        if a["user_id"] != user_id or b["user_id"] != user_id:
            raise TaskNotFound("任务不存在或不属于当前用户")
        existing = await TaskRelation.get_or_none(
            from_task_id=uuid.UUID(from_task_id),
            to_task_id=uuid.UUID(to_task_id),
            rel_type=rel_type,
        )
        if existing:
            return _relation_dict(existing)
        row = await TaskRelation.create(
            id=uuid.uuid4(),
            from_task_id=uuid.UUID(from_task_id),
            to_task_id=uuid.UUID(to_task_id),
            rel_type=rel_type,
            created_by=uuid.UUID(user_id),
        )
        return _relation_dict(row)

    async def list_relations(self, *, user_id: str, task_id: str) -> dict[str, list[dict[str, Any]]]:
        """任务的关系视图：``blocked_by``（它等谁）+ ``blocks``（它挡住谁）。"""
        task = await _load_task(task_id)
        if task["user_id"] != user_id:
            raise TaskNotFound("任务不存在或不属于当前用户")
        tid = uuid.UUID(task["id"])
        blocked_by = await TaskRelation.filter(from_task_id=tid, rel_type=RELATION_BLOCKED_BY)
        blocks = await TaskRelation.filter(to_task_id=tid, rel_type=RELATION_BLOCKED_BY)
        return {
            "blocked_by": [_relation_dict(r) for r in blocked_by],
            "blocks": [_relation_dict(r) for r in blocks],
        }

    async def remove_relation(
        self, *, user_id: str, from_task_id: str, to_task_id: str, rel_type: str = RELATION_BLOCKED_BY
    ) -> bool:
        task = await _load_task(from_task_id)
        if task["user_id"] != user_id:
            raise TaskNotFound("任务不存在或不属于当前用户")
        deleted = await TaskRelation.filter(
            from_task_id=uuid.UUID(from_task_id),
            to_task_id=uuid.UUID(to_task_id),
            rel_type=rel_type,
        ).delete()
        return bool(deleted)

    # ── Subscriptions（D12）──────────────────────────────────────────

    async def subscribe(
        self, *, user_id: str, task_id: str, reason: str = "manual"
    ) -> dict[str, Any]:
        """关注任务（幂等）。任务活动将进该成员的收件箱。"""
        task = await _load_task(task_id)
        if task["user_id"] != user_id:
            raise TaskNotFound("任务不存在或不属于当前用户")
        tid = uuid.UUID(task["id"])
        uid = uuid.UUID(user_id)
        sub = await TaskSubscription.get_or_none(task_id=tid, user_id=uid)
        if sub is None:
            sub = await TaskSubscription.create(
                id=uuid.uuid4(), task_id=tid, user_id=uid, reason=reason
            )
        return {"task_id": str(sub.task_id), "user_id": str(sub.user_id), "reason": sub.reason}

    async def unsubscribe(self, *, user_id: str, task_id: str) -> bool:
        task = await _load_task(task_id)
        if task["user_id"] != user_id:
            raise TaskNotFound("任务不存在或不属于当前用户")
        deleted = await TaskSubscription.filter(
            task_id=uuid.UUID(task["id"]), user_id=uuid.UUID(user_id)
        ).delete()
        return bool(deleted)

    async def list_subscriptions(self, *, user_id: str, task_id: str) -> list[dict[str, Any]]:
        """任务的订阅者列表（owner 视角）。"""
        task = await _load_task(task_id)
        if task["user_id"] != user_id:
            raise TaskNotFound("任务不存在或不属于当前用户")
        rows = await TaskSubscription.filter(task_id=uuid.UUID(task["id"])).order_by("created_at")
        return [
            {"user_id": str(r.user_id), "reason": r.reason, "created_at": _iso_utc(r.created_at)}
            for r in rows
        ]

    async def mark_read(self, *, user_id: str, notification_id: int) -> bool:
        """把收件箱里的一条（collab.* 族）通知标记为已读（本人所有，否则 404）。

        收件箱域内单独收口一条：与通知中心单条已读
        （``routes_user_notifications`` 的 ``PUT /{id}/read``，走
        ``PostgresClient.mark_notification_read_for_owner``）同一条物理路径，
        但额外限定 ``event_type LIKE 'collab.%'``——collab 收件箱的 id 不会误标
        非本域通知；返回 False（不存在/非本人/非本域）由路由转 404。
        """
        from db import PostgresClient

        if not PostgresClient.pool:
            raise CollabError("数据库未初始化")
        try:
            nid = int(notification_id)
        except (TypeError, ValueError):
            raise CollabError("notification_id 必须是整数")
        async with PostgresClient.pool.acquire() as conn:
            result = await conn.execute(
                "UPDATE notifications SET status='read', read_at=COALESCE(read_at, now()) "
                "WHERE id=$1 AND owner_type='user' AND user_id=$2 AND event_type LIKE 'collab.%'",
                nid, str(user_id),
            )
        return not result.endswith(" 0")

    async def my_inbox(
        self, *, user_id: str, only_unread: bool = False, limit: int = 50, offset: int = 0
    ) -> dict[str, Any]:
        """我的收件箱（D12 主入口）：``collab.*`` 族通知，按来源分组 + 未读数。

        数据源是 ``notifications`` 表（owner_type='user', event_type LIKE 'collab.%'）。
        分组：mention / comment / status / assigned / deliverable。
        """
        from db import PostgresClient

        if not PostgresClient.pool:
            raise CollabError("数据库未初始化")
        where = [
            "owner_type='user'",
            "user_id=$1",
            "event_type LIKE 'collab.%'",
        ]
        params: list[Any] = [str(user_id)]
        if only_unread:
            where.append("status='unread'")
        base_sql = "FROM notifications WHERE " + " AND ".join(where)
        async with PostgresClient.pool.acquire() as conn:
            total = await conn.fetchval(f"SELECT count(*) {base_sql}", *params)
            unread = await conn.fetchval(
                f"SELECT count(*) {base_sql} AND status='unread'", *params
            )
            rows = await conn.fetch(
                f"SELECT * {base_sql} ORDER BY created_at DESC LIMIT $2 OFFSET $3",
                *params,
                max(1, min(int(limit or 50), 200)),
                max(0, int(offset or 0)),
            )
        items = []
        for r in rows:
            d = dict(r)
            if "metadata" in d and isinstance(d.get("metadata"), str):
                try:
                    d["metadata"] = json.loads(d["metadata"])
                except Exception:  # noqa: BLE001
                    d["metadata"] = {}
            d["group"] = _inbox_group(d.get("event_type") or "")
            items.append(d)
        return {"items": items, "total": int(total or 0), "unread": int(unread or 0)}


def _inbox_group(event_type: str) -> str:
    """收件箱分组：mention / comment / status / assigned / deliverable / run → other。

    ``run`` 组（2026-11-21 新增，对齐 multica 前端 filters 的 run 分组）：失败类
    事件单独成组，不再挤进 status——人在收件箱一眼分清「状态变化」与「执行失败」。
    """
    if event_type == "collab.mention":
        return "mention"
    if event_type == "collab.comment":
        return "comment"
    if event_type == "collab.status_changed":
        return "status"
    if event_type == "collab.assigned":
        return "assigned"
    if event_type == "collab.deliverable":
        return "deliverable"
    if event_type == "collab.task_failed":
        return "run"
    return "other"


async def _hydrate_activity_names(items: list[dict[str, Any]]) -> None:
    """给 activity 行批量补 ``actor_name`` 与 ``details.to_name``（原地写回）。

    名字来源：agent→agents（display_name/name）、member→mc_users.name、
    squad→mc_squad.name。按类型分组各一次 IN 查询（不 N+1）。查不到就不填，
    前端退化显示截断 id。
    """
    from db import PostgresClient

    if not PostgresClient.pool or not items:
        return
    agent_ids: set[int] = set()
    member_ids: set[str] = set()
    for it in items:
        if it.get("actor_type") == "agent" and str(it.get("actor_id") or "").isdigit():
            agent_ids.add(int(it["actor_id"]))
        elif it.get("actor_type") == "member" and it.get("actor_id"):
            member_ids.add(str(it["actor_id"]))
    agent_names: dict[int, str] = {}
    member_names: dict[str, str] = {}
    if agent_ids:
        async with PostgresClient.pool.acquire() as conn:
            for r in await conn.fetch(
                "SELECT id, COALESCE(NULLIF(display_name,''), name) AS nm FROM agents "
                "WHERE id=ANY($1::int[])",
                list(agent_ids),
            ):
                agent_names[int(r["id"])] = r["nm"] or ""
    if member_ids:
        async with PostgresClient.pool.acquire() as conn:
            for r in await conn.fetch(
                "SELECT id::text AS id, name FROM mc_users WHERE id::text=ANY($1::text[])",
                list(member_ids),
            ):
                member_names[r["id"]] = r["name"] or ""
    for it in items:
        if it.get("actor_type") == "agent" and str(it.get("actor_id") or "").isdigit():
            it["actor_name"] = agent_names.get(int(it["actor_id"]))
        elif it.get("actor_type") == "member":
            it["actor_name"] = member_names.get(str(it.get("actor_id") or ""))
        else:
            it["actor_name"] = None


def _comment_dict(c: TaskComment) -> dict[str, Any]:
    return {
        "id": str(c.id),
        "task_id": str(c.task_id),
        "author_type": c.author_type,
        "author_id": c.author_id,
        "body": c.body,
        "mentions": list(c.mentions or []),
        # 线程（2026-11-21）：parent=被回复那条；root=线程顶楼（平铺返回，
        # 前端按 root 分组渲染楼中楼）；source_session=agent 评论血缘。
        "parent_id": str(c.parent_id) if c.parent_id else None,
        "root_id": str(c.root_id) if c.root_id else None,
        "source_session_id": str(c.source_session_id) if c.source_session_id else None,
        "created_at": _iso_utc(c.created_at),
    }


def _deliverable_dict(d: TaskDeliverable) -> dict[str, Any]:
    return {
        "id": str(d.id),
        "task_id": str(d.task_id),
        "name": d.name,
        "kind": d.kind,
        "version": d.version,
        "uri": d.uri,
        "mime": d.mime,
        "size_bytes": d.size_bytes,
        "comment_id": str(d.comment_id) if d.comment_id else None,
        "created_at": _iso_utc(d.created_at),
    }


def _relation_dict(r: TaskRelation) -> dict[str, Any]:
    return {
        "id": str(r.id),
        "from_task_id": str(r.from_task_id),
        "to_task_id": str(r.to_task_id),
        "rel_type": r.rel_type,
        "created_at": _iso_utc(r.created_at),
    }


collab_service = CollabService()
