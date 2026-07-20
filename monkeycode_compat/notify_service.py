"""Notify domain service (channels / subscriptions / send logs).

Storage + access control for the notification surface. Multi-user isolation is
enforced by ``owner_id``. The channel ``secret`` is masked before leaving this
layer; the full secret is only ever used server-side when actually dispatching.

This layer is storage only — it never touches the model request pipeline.
Actual dispatch (webhook/IM/wechat_mp delivery) depends on outbound integrations
and is layered on later without blocking channel/subscription management.
"""
from __future__ import annotations

import uuid
from typing import Any

from .masking import has_secret, mask_secret
from .models_notify import NotifyChannel, NotifySendLog, NotifySubscription

_PRIVILEGED_ROLES = {"admin", "enterprise"}

# Static notify event catalogue (mirrors MonkeyCode consts.AllNotifyEventTypes).
NOTIFY_EVENT_TYPES = (
    {"type": "task.created", "name": "任务创建"},
    {"type": "task.ended", "name": "任务结束"},
    {"type": "vm.expiring_soon", "name": "虚拟机即将到期"},
    {"type": "quota.refreshed", "name": "配额刷新"},
    {"type": "quota.basic_exhausted", "name": "基础配额耗尽"},
    {"type": "quota.pro_exhausted", "name": "Pro 配额耗尽"},
    {"type": "quota.ultra_exhausted", "name": "Ultra 配额耗尽"},
)


def _channel_dict(c: NotifyChannel) -> dict:
    return {
        "id": str(c.id),
        "owner_id": str(c.owner_id),
        "owner_type": c.owner_type,
        "name": c.name,
        "kind": c.kind,
        "webhook_url": c.webhook_url,
        "headers": c.headers,
        "metadata": c.metadata,
        "target_id": c.target_id,
        "enabled": c.enabled,
        # secret is sensitive: expose only presence + masked tail.
        "secret_masked": mask_secret(c.secret),
        "has_secret": has_secret(c.secret),
        "created_at": c.created_at.isoformat() if c.created_at else None,
        "updated_at": c.updated_at.isoformat() if c.updated_at else None,
    }


def _subscription_dict(s: NotifySubscription) -> dict:
    return {
        "id": str(s.id),
        "channel_id": str(s.channel_id),
        "scope": s.scope,
        "event_types": s.event_types or [],
        "enabled": s.enabled,
        "created_at": s.created_at.isoformat() if s.created_at else None,
        "updated_at": s.updated_at.isoformat() if s.updated_at else None,
    }


def _send_log_dict(log: NotifySendLog) -> dict:
    return {
        "id": str(log.id),
        "subscription_id": str(log.subscription_id),
        "channel_id": str(log.channel_id),
        "event_type": log.event_type,
        "event_ref_id": log.event_ref_id,
        "status": log.status,
        "error": log.error,
        "created_at": log.created_at.isoformat() if log.created_at else None,
    }


def _maybe_uuid(value: Any) -> uuid.UUID | None:
    if not value:
        return None
    try:
        return uuid.UUID(str(value))
    except (ValueError, TypeError):
        return None


class NotifyService:
    """Notification channels/subscriptions/logs with per-user isolation."""

    def _is_privileged(self, role: str | None) -> bool:
        return (role or "") in _PRIVILEGED_ROLES

    # ---- Channels ---------------------------------------------------------
    async def list_channels(self, user_id: str, *, role: str | None = None) -> list[dict]:
        query = (
            NotifyChannel.all()
            if self._is_privileged(role)
            else NotifyChannel.filter(owner_id=uuid.UUID(user_id))
        )
        rows = await query.order_by("-created_at")
        return [_channel_dict(r) for r in rows]

    async def _owned_channel(
        self, user_id: str, channel_id: str, role: str | None
    ) -> NotifyChannel | None:
        cid = _maybe_uuid(channel_id)
        if cid is None:
            return None
        channel = await NotifyChannel.get_or_none(id=cid)
        if channel is None:
            return None
        if not self._is_privileged(role) and str(channel.owner_id) != str(user_id):
            return None
        return channel

    async def create_channel(self, user_id: str, req: dict) -> dict:
        name = (req.get("name") or "").strip()
        kind = (req.get("kind") or "").strip()
        if not name:
            raise ValueError("name_required")
        if not kind:
            raise ValueError("kind_required")
        channel = await NotifyChannel.create(
            id=uuid.uuid4(),
            owner_id=uuid.UUID(user_id),
            owner_type=req.get("owner_type") or "user",
            name=name,
            kind=kind,
            webhook_url=req.get("webhook_url") or "",
            secret=req.get("secret") or "",
            headers=req.get("headers") or None,
            metadata=req.get("metadata") or None,
            target_id=req.get("target_id") or "",
            enabled=req.get("enabled", True),
        )
        return _channel_dict(channel)

    async def update_channel(
        self, user_id: str, channel_id: str, req: dict, *, role: str | None = None
    ) -> bool:
        channel = await self._owned_channel(user_id, channel_id, role)
        if channel is None:
            return False
        changed: list[str] = []
        for field in ("name", "webhook_url", "target_id"):
            if field in req:
                setattr(channel, field, req[field])
                changed.append(field)
        for field in ("headers", "metadata"):
            if field in req:
                setattr(channel, field, req[field])
                changed.append(field)
        if "enabled" in req:
            channel.enabled = bool(req["enabled"])
            changed.append("enabled")
        # secret only updated when a non-empty value is explicitly provided,
        # so a masked round-trip from the client never wipes the stored secret.
        if req.get("secret"):
            channel.secret = req["secret"]
            changed.append("secret")
        if not changed:
            return True
        changed.append("updated_at")
        await channel.save(update_fields=changed)
        return True

    async def delete_channel(self, user_id: str, channel_id: str, *, role: str | None = None) -> bool:
        channel = await self._owned_channel(user_id, channel_id, role)
        if channel is None:
            return False
        subs = await NotifySubscription.filter(channel_id=channel.id).values_list("id", flat=True)
        if subs:
            await NotifySendLog.filter(subscription_id__in=list(subs)).delete()
        await NotifySubscription.filter(channel_id=channel.id).delete()
        await channel.delete()
        return True

    # ---- Subscriptions ----------------------------------------------------
    async def list_subscriptions(
        self, user_id: str, channel_id: str, *, role: str | None = None
    ) -> list[dict] | None:
        channel = await self._owned_channel(user_id, channel_id, role)
        if channel is None:
            return None
        rows = await NotifySubscription.filter(channel_id=channel.id).order_by("created_at")
        return [_subscription_dict(r) for r in rows]

    async def create_subscription(
        self, user_id: str, channel_id: str, req: dict, *, role: str | None = None
    ) -> dict | None:
        channel = await self._owned_channel(user_id, channel_id, role)
        if channel is None:
            return None
        sub = await NotifySubscription.create(
            id=uuid.uuid4(),
            channel_id=channel.id,
            scope=req.get("scope") or "self",
            event_types=req.get("event_types") or [],
            enabled=req.get("enabled", True),
        )
        return _subscription_dict(sub)

    async def delete_subscription(
        self, user_id: str, channel_id: str, sub_id: str, *, role: str | None = None
    ) -> bool:
        channel = await self._owned_channel(user_id, channel_id, role)
        if channel is None:
            return False
        sid = _maybe_uuid(sub_id)
        if sid is None:
            return False
        deleted = await NotifySubscription.filter(id=sid, channel_id=channel.id).delete()
        return deleted > 0

    # ---- Send logs --------------------------------------------------------
    async def list_send_logs(
        self, user_id: str, channel_id: str, *, role: str | None = None, limit: int = 100
    ) -> list[dict] | None:
        channel = await self._owned_channel(user_id, channel_id, role)
        if channel is None:
            return None
        rows = (
            await NotifySendLog.filter(channel_id=channel.id)
            .order_by("-created_at")
            .limit(max(1, min(limit, 500)))
        )
        return [_send_log_dict(r) for r in rows]

    # ---- Event catalogue --------------------------------------------------
    def list_event_types(self) -> list[dict]:
        """Static list of supported notify event types (no DB access)."""
        return [dict(item) for item in NOTIFY_EVENT_TYPES]


notify_service = NotifyService()
