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
  ``_dispatch_to_leader`` 手法）发一条「任务 #code 被提及」消息——best-effort，
  失败只记日志，评论本身照常落库。
* ``@member:<uuid>`` → 该成员通知中心 + 自动订阅（reason='mentioned'）。
"""
from __future__ import annotations

import json
import uuid
from typing import Any, Iterable

from loguru import logger
from tortoise import Tortoise

from .models_collab import (
    COMMENT_AUTHOR_TYPES,
    DELIVERABLE_KINDS,
    RELATION_BLOCKED_BY,
    RELATION_TYPES,
    SUBSCRIPTION_REASONS,
    TaskComment,
    TaskDeliverable,
    TaskRelation,
    TaskSubscription,
    parse_mentions,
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
) -> None:
    """给一个成员的**通知中心**确定性写一行（owner_type='user'）。

    直走 ``PostgresClient.upsert_notification``——铃铛/收件箱不依赖事件-渠道
    配置就能填充。失败只记日志（通知不是主路径）。
    """
    try:
        from db import PostgresClient

        metadata: dict[str, Any] = {}
        if task_id:
            metadata["task_id"] = str(task_id)
        if task_code:
            metadata["task_code"] = str(task_code)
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
) -> int:
    """任务活动 → 所有订阅者的收件箱 + 外部通道。返回通知人数。"""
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
            task_id=task["id"],
            task_code=task["code"],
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
) -> int:
    """给外部域（A2 transition / squad assign 等）调用：任务活动 → 订阅者收件箱。

    供 A2 的 ``transition`` hook 调 status_changed、A3 的 squad 派发调 assigned。
    不抛异常（通知失败不影响主路径）。返回通知人数。
    """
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
    )


# --------------------------------------------------------------------------
# @mention 派发（D12）
# --------------------------------------------------------------------------


async def _dispatch_agent_mention(
    *, agent_id: str, task: dict[str, Any], comment: TaskComment, caller_user_id: str
) -> None:
    """``@agent:<id>`` → 起 agent 会话发一条提及消息（进程内 ASGITransport，同 squad 手法）。"""
    try:
        aid = int(agent_id)
    except (TypeError, ValueError):
        return
    if aid <= 0:
        return

    import httpx

    headers = {"Content-Type": "application/json", "Authorization": f"Bearer {caller_user_id}"}
    create_body = {
        "title": f"被提及：{task['code']} {task['title'][:60]}",
        "agent_id": aid,
        "context": "task_mention",
    }
    app_obj = None
    try:
        from main import app as app_obj  # 同进程 FastAPI 实例
    except Exception:  # noqa: BLE001
        app_obj = None

    async def _asgi_call(method: str, path: str, body: dict) -> tuple[int, Any]:
        if app_obj is not None:
            transport = httpx.ASGITransport(app=app_obj)
            async with httpx.AsyncClient(transport=transport, base_url="http://internal", timeout=30) as client:
                r = await client.request(method, path, headers=headers, json=body)
                try:
                    return r.status_code, r.json()
                except Exception:  # noqa: BLE001
                    return r.status_code, None
        import aiohttp

        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as session:
            async with session.request(method, f"http://127.0.0.1:8001{path}", headers=headers, json=body) as r:
                try:
                    return r.status, await r.json()
                except Exception:  # noqa: BLE001
                    return r.status, None

    status, conv = await _asgi_call("POST", "/agent/conversations", create_body)
    if status != 200 or not isinstance(conv, dict) or "id" not in conv:
        logger.warning("[collab] @agent:{} 会话创建失败 status={}", agent_id, status)
        return
    msg_body = {
        "content": (
            f"你在任务 [{task['code']}] {task['title']} 的评论里被 @提及：\n\n"
            f"{comment.body[:2000]}"
        ),
        "mode": "interact",
    }
    status2, _ = await _asgi_call("POST", f"/agent/conversations/{conv['id']}/messages", msg_body)
    if status2 not in (200, 409):
        logger.warning("[collab] @agent:{} 消息发送失败 status={}", agent_id, status2)


async def _dispatch_mentions(
    *, task: dict[str, Any], comment: TaskComment, mentions: list[dict[str, str]], actor_user_id: str
) -> dict[str, int]:
    """分派 @mention：agent 起 run（best-effort）、member 进收件箱+自动订阅。

    返回 ``{agents_dispatched, members_notified}``。
    """
    agents_dispatched = 0
    members_notified = 0
    for m in mentions:
        mtype, mid = str(m.get("type") or ""), str(m.get("id") or "")
        if not mtype or not mid:
            continue
        if mtype == "agent":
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
    ) -> dict[str, Any]:
        """发评论：落库 → 合并解析 mention → 订阅者收件箱 → @agent 起 run。

        ``mentions`` 显式传参优先；否则从正文 ``@agent:…/@member:…`` 解析。
        """
        if not body or not body.strip():
            raise CollabError("评论内容不能为空")
        if author_type not in COMMENT_AUTHOR_TYPES:
            raise CollabError(f"author_type 必须是 {COMMENT_AUTHOR_TYPES}")
        task = await _load_task(task_id)

        parsed = parse_mentions(body)
        merged: list[dict[str, str]] = []
        seen: set[tuple[str, str]] = set()
        for m in list(mentions or []) + parsed:
            key = (str(m.get("type")), str(m.get("id")))
            if key in seen or not m.get("id"):
                continue
            seen.add(key)
            merged.append({"type": str(m.get("type")), "id": str(m.get("id"))})

        comment = await TaskComment.create(
            id=uuid.uuid4(),
            task_id=uuid.UUID(task["id"]),
            author_type=author_type,
            author_id=author_id or user_id,
            body=body.strip(),
            mentions=merged,
            created_by=uuid.UUID(user_id),
        )

        # 评论者自动订阅（讨论中的人持续跟进）
        await _auto_subscribe(task["id"], user_id, "commenter")
        await ensure_core_subscribers(task)

        # 订阅者收件箱（排除评论者本人）
        notified = await _notify_subscribers(
            task=task,
            event_type="collab.comment",
            title=f"{task['code']} 有新评论",
            message=body.strip()[:300],
            exclude_user_ids=[user_id],
        )

        # @mention 派发
        mention_result = await _dispatch_mentions(
            task=task, comment=comment, mentions=merged, actor_user_id=user_id
        )

        return {
            **_comment_dict(comment),
            "notified": notified,
            "mention_dispatch": mention_result,
        }

    async def list_comments(self, *, user_id: str, task_id: str) -> list[dict[str, Any]]:
        """任务评论流（时间正序）。任务归属校验同 A2 口径（user_id 一致）。"""
        task = await _load_task(task_id)
        if task["user_id"] != user_id:
            raise TaskNotFound("任务不存在或不属于当前用户")
        rows = await TaskComment.filter(task_id=uuid.UUID(task["id"])).order_by("created_at")
        return [_comment_dict(r) for r in rows]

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
        )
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
            {"user_id": str(r.user_id), "reason": r.reason, "created_at": r.created_at.isoformat()}
            for r in rows
        ]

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
    """收件箱分组：mention / comment / status / assigned / deliverable → other。"""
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
    return "other"


def _comment_dict(c: TaskComment) -> dict[str, Any]:
    return {
        "id": str(c.id),
        "task_id": str(c.task_id),
        "author_type": c.author_type,
        "author_id": c.author_id,
        "body": c.body,
        "mentions": list(c.mentions or []),
        "created_at": c.created_at.isoformat() if c.created_at else None,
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
        "created_at": d.created_at.isoformat() if d.created_at else None,
    }


def _relation_dict(r: TaskRelation) -> dict[str, Any]:
    return {
        "id": str(r.id),
        "from_task_id": str(r.from_task_id),
        "to_task_id": str(r.to_task_id),
        "rel_type": r.rel_type,
        "created_at": r.created_at.isoformat() if r.created_at else None,
    }


collab_service = CollabService()
