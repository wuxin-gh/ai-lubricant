"""Tortoise models for the notify domain (``mc_*`` tables only).

Mirror the MonkeyCode ent schema for notification channels, subscriptions and
send logs. Storage only; multi-user isolation is enforced by ``owner_id`` in
the service layer. The channel ``secret`` is masked before leaving the service.

Enums (from MonkeyCode consts):
* NotifyChannelKind: dingtalk | feishu | wecom | webhook | wechat_mp
* NotifyOwnerType:   user | team | platform
* NotifyEventType:   task.created | task.ended | vm.expiring_soon |
                     quota.refreshed | quota.basic_exhausted |
                     quota.pro_exhausted | quota.ultra_exhausted
* NotifySendStatus:  (success | failed | ... — stored as free text)
"""
from __future__ import annotations

from tortoise import fields
from tortoise.models import Model


class NotifyChannel(Model):
    """A notification channel (webhook/IM/wechat_mp) owned by a user or team.

    ``secret`` is sensitive and must be masked before leaving the service.
    """

    id = fields.UUIDField(pk=True)
    owner_id = fields.UUIDField()
    owner_type = fields.CharField(max_length=16, default="user")  # NotifyOwnerType
    name = fields.CharField(max_length=64)
    kind = fields.CharField(max_length=32)  # NotifyChannelKind
    webhook_url = fields.TextField(default="")
    secret = fields.TextField(default="")
    headers = fields.JSONField(null=True)
    metadata = fields.JSONField(null=True)
    target_id = fields.CharField(max_length=255, default="")
    enabled = fields.BooleanField(default=True)
    created_at = fields.DatetimeField(auto_now_add=True)
    updated_at = fields.DatetimeField(auto_now=True)

    class Meta:
        table = "mc_notify_channels"
        indexes = (("owner_id", "owner_type"),)


class NotifySubscription(Model):
    """A subscription binding a channel to a set of event types."""

    id = fields.UUIDField(pk=True)
    channel_id = fields.UUIDField()
    scope = fields.CharField(max_length=32, default="self")
    event_types = fields.JSONField(default=list)
    enabled = fields.BooleanField(default=True)
    created_at = fields.DatetimeField(auto_now_add=True)
    updated_at = fields.DatetimeField(auto_now=True)

    class Meta:
        table = "mc_notify_subscriptions"
        indexes = (("channel_id",),)


class NotifySendLog(Model):
    """A record of a notification send attempt."""

    id = fields.UUIDField(pk=True)
    subscription_id = fields.UUIDField()
    channel_id = fields.UUIDField()
    event_type = fields.CharField(max_length=64)  # NotifyEventType
    event_ref_id = fields.CharField(max_length=255, default="")
    status = fields.CharField(max_length=32)  # NotifySendStatus
    error = fields.TextField(default="")
    created_at = fields.DatetimeField(auto_now_add=True)

    class Meta:
        table = "mc_notify_send_logs"
        indexes = (("subscription_id",), ("status", "created_at"))
