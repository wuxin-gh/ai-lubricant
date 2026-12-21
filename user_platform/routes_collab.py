"""Collaboration 路由（D12 收件箱 + D13 评论/产物/关系）。

前缀 ``/api/v1/users/collab``，与 work-task / squad 同批挂载（2026-10-27）。
返回形状对齐 routes_work_task（裸 dict）；业务错误经 ``_bad`` 映射 400/404。

任务归属校验在 ``service_collab``（只读 WorkTask 行 + user_id 比对），路由层
只做 Pydantic 入参校验与鉴权（get_current_user）。
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from .deps import get_current_user
from .models import User
from .models_collab import DELIVERABLE_KINDS, RELATION_TYPES, SUBSCRIPTION_REASONS
from . import service_collab

router = APIRouter(prefix="/api/v1/users/collab", tags=["user-platform-collab"])


# --------------------------------------------------------------------------
# 请求体
# --------------------------------------------------------------------------


class MentionRef(BaseModel):
    type: str          # agent | member
    id: str


class CommentCreateReq(BaseModel):
    body: str = Field(min_length=1)
    author_type: str = "member"
    mentions: list[MentionRef] | None = None
    # 线程（2026-11-21）：回复哪条评论；agent 评论可带来源会话（血缘）。
    parent_id: str | None = None
    source_session_id: str | None = None


class DeliverableCreateReq(BaseModel):
    name: str = Field(min_length=1)
    uri: str = Field(min_length=1)
    kind: str = "other"
    mime: str = ""
    size_bytes: int = 0
    comment_id: str | None = None


class RelationCreateReq(BaseModel):
    to_task_id: str = Field(min_length=1)
    rel_type: str = "blocked_by"


class RelationDeleteReq(BaseModel):
    to_task_id: str = Field(min_length=1)
    rel_type: str = "blocked_by"


class SubscribeReq(BaseModel):
    reason: str = "manual"


def _bad(e: Exception) -> HTTPException:
    if isinstance(e, service_collab.TaskNotFound):
        return HTTPException(status_code=404, detail=str(e))
    return HTTPException(status_code=400, detail=str(e))


# --------------------------------------------------------------------------
# Comments（D13）
# --------------------------------------------------------------------------


@router.get("/tasks/{task_id}/comments")
async def list_comments(task_id: str, user: User = Depends(get_current_user)) -> dict:
    try:
        items = await service_collab.collab_service.list_comments(
            user_id=str(user.id), task_id=task_id
        )
    except service_collab.CollabError as e:
        raise _bad(e)
    return {"items": items, "total": len(items)}


@router.get("/tasks/{task_id}/activities")
async def list_activities(task_id: str, user: User = Depends(get_current_user)) -> dict:
    """任务动态事实流（状态变更/创建/改派/产物…），前端与评论按时间合并渲染。"""
    try:
        items = await service_collab.collab_service.list_activities(
            user_id=str(user.id), task_id=task_id
        )
    except service_collab.CollabError as e:
        raise _bad(e)
    return {"items": items, "total": len(items)}


@router.post("/tasks/{task_id}/comments")
async def add_comment(task_id: str, req: CommentCreateReq, user: User = Depends(get_current_user)) -> dict:
    try:
        return await service_collab.collab_service.add_comment(
            user_id=str(user.id),
            task_id=task_id,
            body=req.body,
            author_type=req.author_type,
            mentions=[m.model_dump() for m in req.mentions] if req.mentions else None,
            parent_id=req.parent_id,
            source_session_id=req.source_session_id,
        )
    except service_collab.CollabError as e:
        raise _bad(e)


# --------------------------------------------------------------------------
# Deliverables（D13，版本化）
# --------------------------------------------------------------------------


@router.get("/tasks/{task_id}/deliverables")
async def list_deliverables(
    task_id: str,
    kind: str = Query(""),
    user: User = Depends(get_current_user),
) -> dict:
    try:
        slots = await service_collab.collab_service.list_deliverables(
            user_id=str(user.id), task_id=task_id, kind=kind
        )
    except service_collab.CollabError as e:
        raise _bad(e)
    return {"items": slots, "total": len(slots), "kinds": list(DELIVERABLE_KINDS)}


@router.post("/tasks/{task_id}/deliverables")
async def add_deliverable(task_id: str, req: DeliverableCreateReq, user: User = Depends(get_current_user)) -> dict:
    try:
        return await service_collab.collab_service.add_deliverable(
            user_id=str(user.id),
            task_id=task_id,
            name=req.name,
            uri=req.uri,
            kind=req.kind,
            mime=req.mime,
            size_bytes=req.size_bytes,
            comment_id=req.comment_id,
        )
    except service_collab.CollabError as e:
        raise _bad(e)


@router.delete("/tasks/{task_id}/deliverables/{deliverable_id}")
async def delete_deliverable(
    task_id: str, deliverable_id: str, user: User = Depends(get_current_user)
) -> dict:
    try:
        ok = await service_collab.collab_service.delete_deliverable(
            user_id=str(user.id), task_id=task_id, deliverable_id=deliverable_id
        )
    except service_collab.CollabError as e:
        raise _bad(e)
    if not ok:
        raise HTTPException(status_code=404, detail="产物版本不存在")
    return {"deleted": True}


# --------------------------------------------------------------------------
# Relations（D13，blocked_by）
# --------------------------------------------------------------------------


@router.get("/tasks/{task_id}/relations")
async def list_relations(task_id: str, user: User = Depends(get_current_user)) -> dict:
    try:
        return await service_collab.collab_service.list_relations(
            user_id=str(user.id), task_id=task_id
        )
    except service_collab.CollabError as e:
        raise _bad(e)


@router.post("/tasks/{task_id}/relations")
async def add_relation(task_id: str, req: RelationCreateReq, user: User = Depends(get_current_user)) -> dict:
    try:
        return await service_collab.collab_service.add_relation(
            user_id=str(user.id), from_task_id=task_id, to_task_id=req.to_task_id, rel_type=req.rel_type
        )
    except service_collab.CollabError as e:
        raise _bad(e)


@router.delete("/tasks/{task_id}/relations")
async def remove_relation(task_id: str, req: RelationDeleteReq, user: User = Depends(get_current_user)) -> dict:
    try:
        ok = await service_collab.collab_service.remove_relation(
            user_id=str(user.id), from_task_id=task_id, to_task_id=req.to_task_id, rel_type=req.rel_type
        )
    except service_collab.CollabError as e:
        raise _bad(e)
    if not ok:
        raise HTTPException(status_code=404, detail="关系不存在")
    return {"deleted": True}


# --------------------------------------------------------------------------
# Subscriptions（D12）
# --------------------------------------------------------------------------


@router.get("/tasks/{task_id}/subscription")
async def list_subscription(task_id: str, user: User = Depends(get_current_user)) -> dict:
    try:
        items = await service_collab.collab_service.list_subscriptions(
            user_id=str(user.id), task_id=task_id
        )
    except service_collab.CollabError as e:
        raise _bad(e)
    return {"items": items, "total": len(items), "reasons": list(SUBSCRIPTION_REASONS)}


@router.put("/tasks/{task_id}/subscription")
async def subscribe(task_id: str, req: SubscribeReq, user: User = Depends(get_current_user)) -> dict:
    try:
        return await service_collab.collab_service.subscribe(
            user_id=str(user.id), task_id=task_id, reason=req.reason
        )
    except service_collab.CollabError as e:
        raise _bad(e)


@router.delete("/tasks/{task_id}/subscription")
async def unsubscribe(task_id: str, user: User = Depends(get_current_user)) -> dict:
    try:
        ok = await service_collab.collab_service.unsubscribe(user_id=str(user.id), task_id=task_id)
    except service_collab.CollabError as e:
        raise _bad(e)
    return {"unsubscribed": ok}


# --------------------------------------------------------------------------
# Inbox（D12 主入口）
# --------------------------------------------------------------------------


@router.get("/inbox")
async def my_inbox(
    user: User = Depends(get_current_user),
    only_unread: bool = Query(False),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
) -> dict:
    """收件箱：collab.* 族通知，按来源分组（mention/comment/status/assigned/deliverable）。"""
    try:
        return await service_collab.collab_service.my_inbox(
            user_id=str(user.id), only_unread=only_unread, limit=limit, offset=offset
        )
    except service_collab.CollabError as e:
        raise _bad(e)


@router.put("/inbox/{notification_id}/read")
async def mark_inbox_notification_read(
    notification_id: int,
    user: User = Depends(get_current_user),
) -> dict:
    """收件箱单条已读：仅限本人的 collab.* 族通知；不存在/非本人返回 404。"""
    try:
        ok = await service_collab.collab_service.mark_read(
            user_id=str(user.id), notification_id=notification_id
        )
    except service_collab.CollabError as e:
        raise _bad(e)
    if not ok:
        raise HTTPException(status_code=404, detail="通知不存在")
    return {"ok": True}


@router.get("/meta")
async def get_meta(_: User = Depends(get_current_user)) -> dict:
    """前端渲染用取值域。"""
    return {
        "kinds": list(DELIVERABLE_KINDS),
        "relation_types": list(RELATION_TYPES),
        "subscription_reasons": list(SUBSCRIPTION_REASONS),
        "event_groups": ["mention", "comment", "status", "assigned", "deliverable"],
    }
