"""C-side notify domain routes (``/api/v1/users/notify``).

Mirrors the MonkeyCode notify handler contract: notification channels,
subscriptions and the static event-type catalogue. Access control (owner /
privileged) lives in ``notify_service``. The channel ``secret`` is masked in
responses. Storage + management only — actual outbound dispatch depends on
external integrations and is layered on later.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from .deps import audit_user_action, get_current_user
from .models import User
from .notify_service import notify_service

router = APIRouter(prefix="/api/v1/users/notify", tags=["monkeycode-notify"])


class CreateChannelReq(BaseModel):
    name: str
    kind: str
    webhook_url: str | None = None
    secret: str | None = None
    headers: dict | None = None
    metadata: dict | None = None
    target_id: str | None = None
    enabled: bool | None = True


class UpdateChannelReq(BaseModel):
    name: str | None = None
    webhook_url: str | None = None
    secret: str | None = None
    headers: dict | None = None
    metadata: dict | None = None
    target_id: str | None = None
    enabled: bool | None = None


class CreateSubscriptionReq(BaseModel):
    scope: str | None = "self"
    event_types: list[str] | None = None
    enabled: bool | None = True


# ---- Event types ----------------------------------------------------------
@router.get("/event-types")
async def list_event_types(user: User = Depends(get_current_user)) -> list[dict]:
    return await notify_service.list_event_types()


# ---- Channels -------------------------------------------------------------
@router.get("/channels")
async def list_channels(user: User = Depends(get_current_user)) -> list[dict]:
    return await notify_service.list_channels(str(user.id), role=user.role)


@router.post("/channels")
async def create_channel(
    body: CreateChannelReq, request: Request, user: User = Depends(get_current_user)
) -> dict:
    try:
        result = await notify_service.create_channel(
            str(user.id), body.model_dump(exclude_none=True)
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="创建通知渠道失败") from exc
    await audit_user_action(
        request, user, "notify_channel.create",
        request_body=body.model_dump(exclude_none=True), response=result,
    )
    return result


@router.put("/channels/{channel_id}")
async def update_channel(
    channel_id: str, body: UpdateChannelReq, request: Request, user: User = Depends(get_current_user)
) -> dict:
    ok = await notify_service.update_channel(
        str(user.id), channel_id, body.model_dump(exclude_none=True), role=user.role
    )
    if not ok:
        raise HTTPException(status_code=404, detail="渠道不存在或无权访问")
    await audit_user_action(
        request, user, "notify_channel.update",
        request_body={"channel_id": channel_id, **body.model_dump(exclude_none=True)},
        response={"ok": True},
    )
    return {"ok": True}


@router.delete("/channels/{channel_id}")
async def delete_channel(
    channel_id: str, request: Request, user: User = Depends(get_current_user)
) -> dict:
    ok = await notify_service.delete_channel(str(user.id), channel_id, role=user.role)
    if not ok:
        raise HTTPException(status_code=404, detail="渠道不存在或无权访问")
    await audit_user_action(
        request, user, "notify_channel.delete",
        request_body={"channel_id": channel_id}, response={"deleted": True},
    )
    return {"deleted": True}


# ---- Subscriptions --------------------------------------------------------
@router.get("/channels/{channel_id}/subscriptions")
async def list_subscriptions(channel_id: str, user: User = Depends(get_current_user)) -> list[dict]:
    rows = await notify_service.list_subscriptions(str(user.id), channel_id, role=user.role)
    if rows is None:
        raise HTTPException(status_code=404, detail="渠道不存在或无权访问")
    return rows


@router.post("/channels/{channel_id}/subscriptions")
async def create_subscription(
    channel_id: str, body: CreateSubscriptionReq, request: Request, user: User = Depends(get_current_user)
) -> dict:
    sub = await notify_service.create_subscription(
        str(user.id), channel_id, body.model_dump(exclude_none=True), role=user.role
    )
    if sub is None:
        raise HTTPException(status_code=404, detail="渠道不存在或无权访问")
    await audit_user_action(
        request, user, "notify_subscription.create",
        request_body={"channel_id": channel_id, **body.model_dump(exclude_none=True)},
        response=sub,
    )
    return sub


@router.delete("/channels/{channel_id}/subscriptions/{sub_id}")
async def delete_subscription(
    channel_id: str, sub_id: str, request: Request, user: User = Depends(get_current_user)
) -> dict:
    ok = await notify_service.delete_subscription(
        str(user.id), channel_id, sub_id, role=user.role
    )
    if not ok:
        raise HTTPException(status_code=404, detail="订阅不存在或无权访问")
    await audit_user_action(
        request, user, "notify_subscription.delete",
        request_body={"channel_id": channel_id, "sub_id": sub_id}, response={"deleted": True},
    )
    return {"deleted": True}


# ---- Send logs ------------------------------------------------------------
@router.get("/channels/{channel_id}/send-logs")
async def list_send_logs(channel_id: str, user: User = Depends(get_current_user)) -> list[dict]:
    rows = await notify_service.list_send_logs(str(user.id), channel_id, role=user.role)
    if rows is None:
        raise HTTPException(status_code=404, detail="渠道不存在或无权访问")
    return rows
