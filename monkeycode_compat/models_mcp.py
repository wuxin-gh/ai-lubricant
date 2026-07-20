"""Tortoise models for the mcphub domain (``mc_*`` tables only).

Mirror the MonkeyCode ent schema for user/team/platform-scoped upstream MCP
servers, their tools, tool-call records and per-user tool settings.

IMPORTANT: this is the MonkeyCode "mcphub" surface (user-level upstream MCP
configuration). It is entirely separate from this repo's existing ``mcp/`` and
``mcp_runtime/`` (the built-in plugin runtime). The ``mc_`` table prefix keeps
them isolated — these models never shadow the main service's MCP tables.

Storage only; multi-user isolation is enforced by ``user_id``/``scope`` in the
service layer.

Enums (from MonkeyCode consts):
* scope:  user | platform | team
* MCPToolCall.status: pending | success | failed | unknown | refunded
"""
from __future__ import annotations

from tortoise import fields
from tortoise.models import Model


class MCPUpstream(Model):
    """An upstream MCP server, scoped to a user/team/platform."""

    id = fields.UUIDField(pk=True)
    name = fields.CharField(max_length=128)
    slug = fields.CharField(max_length=64)
    scope = fields.CharField(max_length=16, default="user")  # user | platform | team
    user_id = fields.UUIDField(null=True)
    team_id = fields.UUIDField(null=True)
    type = fields.CharField(max_length=16, default="server")
    url = fields.TextField()
    headers = fields.JSONField(null=True)
    description = fields.TextField(null=True)
    enabled = fields.BooleanField(default=True)
    health_status = fields.CharField(max_length=16, default="unknown")
    sync_status = fields.CharField(max_length=16, default="pending")
    health_checked_at = fields.DatetimeField(null=True)
    last_synced_at = fields.DatetimeField(null=True)
    created_at = fields.DatetimeField(auto_now_add=True)
    updated_at = fields.DatetimeField(auto_now=True)

    class Meta:
        table = "mc_mcp_upstreams"
        indexes = (("scope", "user_id"), ("team_id",))


class MCPTool(Model):
    """A tool exposed by an upstream MCP server."""

    id = fields.UUIDField(pk=True)
    upstream_id = fields.UUIDField()
    name = fields.CharField(max_length=256)
    namespaced_name = fields.CharField(max_length=320)
    scope = fields.CharField(max_length=16, default="user")
    user_id = fields.UUIDField(null=True)
    team_id = fields.UUIDField(null=True)
    description = fields.TextField(null=True)
    input_schema = fields.JSONField(null=True)
    price = fields.BigIntField(default=0)
    enabled = fields.BooleanField(default=True)
    version_hash = fields.CharField(max_length=64, null=True)
    synced_at = fields.DatetimeField(null=True)
    created_at = fields.DatetimeField(auto_now_add=True)
    updated_at = fields.DatetimeField(auto_now=True)

    class Meta:
        table = "mc_mcp_tools"
        indexes = (("upstream_id",), ("scope", "user_id"), ("team_id",))


class MCPToolCall(Model):
    """A record of a single MCP tool invocation (audit + billing snapshot)."""

    id = fields.UUIDField(pk=True)
    request_id = fields.CharField(max_length=128, unique=True)
    task_id = fields.UUIDField()
    user_id = fields.UUIDField()
    upstream_id = fields.UUIDField()
    tool_id = fields.UUIDField()
    tool_name_snapshot = fields.CharField(max_length=320)
    tool_scope_snapshot = fields.CharField(max_length=16, default="platform")
    price_snapshot = fields.BigIntField(default=0)
    status = fields.CharField(max_length=16, default="pending")
    args_json = fields.JSONField(null=True)
    result_json = fields.JSONField(null=True)
    error_message = fields.TextField(default="")
    upstream_request_id = fields.CharField(max_length=128, null=True)
    started_at = fields.DatetimeField(null=True)
    finished_at = fields.DatetimeField(null=True)
    created_at = fields.DatetimeField(auto_now_add=True)
    updated_at = fields.DatetimeField(auto_now=True)

    class Meta:
        table = "mc_mcp_tool_calls"
        indexes = (("task_id",), ("user_id",), ("upstream_id",), ("tool_id",), ("status",))


class MCPUserToolSetting(Model):
    """Per-user enable/disable override for a tool."""

    id = fields.UUIDField(pk=True)
    user_id = fields.UUIDField()
    tool_id = fields.UUIDField()
    enabled = fields.BooleanField(default=True)
    created_at = fields.DatetimeField(auto_now_add=True)
    updated_at = fields.DatetimeField(auto_now=True)

    class Meta:
        table = "mc_mcp_user_tool_settings"
        unique_together = (("user_id", "tool_id"),)
        indexes = (("user_id",),)
