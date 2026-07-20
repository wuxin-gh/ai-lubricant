"""mcphub domain service (upstream MCP servers / tools / user settings).

Storage + access control for the user-level upstream MCP surface. This is the
MonkeyCode "mcphub" concept (a user's own upstream MCP servers), entirely
separate from this repo's built-in ``mcp_runtime`` plugin system.

Multi-user isolation is enforced by ``scope``/``user_id``: a user sees their own
(scope=user) upstreams plus platform-scoped ones; privileged callers see all.
Header values on upstreams may carry credentials, so they are masked before
leaving this layer.

Storage only — never touches the model request pipeline. Live sync/health-check
and the runtime MCP gateway depend on outbound calls and are layered on later.
"""
from __future__ import annotations

import uuid
from typing import Any

from .models_mcp import MCPTool, MCPToolCall, MCPUpstream, MCPUserToolSetting

_PRIVILEGED_ROLES = {"admin", "enterprise"}
_SENSITIVE_HEADER_KEYS = {"authorization", "cookie", "x-api-key", "token", "secret"}


def _mask_headers(headers: Any) -> dict:
    """Mask credential-bearing header values; keep key names for display."""
    if not isinstance(headers, dict):
        return {}
    masked: dict[str, str] = {}
    for key, value in headers.items():
        if key.lower() in _SENSITIVE_HEADER_KEYS:
            masked[key] = "***"
        else:
            masked[key] = value
    return masked


def _upstream_dict(u: MCPUpstream) -> dict:
    return {
        "id": str(u.id),
        "name": u.name,
        "slug": u.slug,
        "scope": u.scope,
        "user_id": str(u.user_id) if u.user_id else None,
        "team_id": str(u.team_id) if u.team_id else None,
        "type": u.type,
        "url": u.url,
        "headers": _mask_headers(u.headers),
        "description": u.description,
        "enabled": u.enabled,
        "health_status": u.health_status,
        "sync_status": u.sync_status,
        "health_checked_at": u.health_checked_at.isoformat() if u.health_checked_at else None,
        "last_synced_at": u.last_synced_at.isoformat() if u.last_synced_at else None,
        "created_at": u.created_at.isoformat() if u.created_at else None,
        "updated_at": u.updated_at.isoformat() if u.updated_at else None,
    }


def _tool_dict(t: MCPTool) -> dict:
    return {
        "id": str(t.id),
        "upstream_id": str(t.upstream_id),
        "name": t.name,
        "namespaced_name": t.namespaced_name,
        "scope": t.scope,
        "description": t.description,
        "input_schema": t.input_schema,
        "price": t.price,
        "enabled": t.enabled,
        "synced_at": t.synced_at.isoformat() if t.synced_at else None,
    }


def _maybe_uuid(value: Any) -> uuid.UUID | None:
    if not value:
        return None
    try:
        return uuid.UUID(str(value))
    except (ValueError, TypeError):
        return None


class MCPHubService:
    """Upstream MCP servers + tools + per-user tool settings."""

    def _is_privileged(self, role: str | None) -> bool:
        return (role or "") in _PRIVILEGED_ROLES

    # ---- Upstreams --------------------------------------------------------
    async def list_upstreams(self, user_id: str, *, role: str | None = None) -> list[dict]:
        if self._is_privileged(role):
            rows = await MCPUpstream.all().order_by("-created_at")
        else:
            # Own (scope=user) upstreams + platform-scoped ones.
            rows = (
                await MCPUpstream.filter(user_id=uuid.UUID(user_id))
                .order_by("-created_at")
            )
            platform = await MCPUpstream.filter(scope="platform").order_by("-created_at")
            seen = {r.id for r in rows}
            rows = list(rows) + [r for r in platform if r.id not in seen]
        return [_upstream_dict(r) for r in rows]

    async def _owned_upstream(
        self, user_id: str, upstream_id: str, role: str | None
    ) -> MCPUpstream | None:
        uid = _maybe_uuid(upstream_id)
        if uid is None:
            return None
        upstream = await MCPUpstream.get_or_none(id=uid)
        if upstream is None:
            return None
        if self._is_privileged(role):
            return upstream
        if upstream.scope == "platform":
            return upstream  # readable but write guarded below
        if str(upstream.user_id) != str(user_id):
            return None
        return upstream

    async def create_upstream(self, user_id: str, req: dict) -> dict:
        name = (req.get("name") or "").strip()
        slug = (req.get("slug") or "").strip()
        url = (req.get("url") or "").strip()
        if not name:
            raise ValueError("name_required")
        if not slug:
            raise ValueError("slug_required")
        if not url:
            raise ValueError("url_required")
        upstream = await MCPUpstream.create(
            id=uuid.uuid4(),
            name=name,
            slug=slug,
            scope="user",
            user_id=uuid.UUID(user_id),
            type=req.get("type") or "server",
            url=url,
            headers=req.get("headers") or None,
            description=req.get("description") or None,
            enabled=req.get("enabled", True),
        )
        return _upstream_dict(upstream)

    async def update_upstream(
        self, user_id: str, upstream_id: str, req: dict, *, role: str | None = None
    ) -> bool:
        upstream = await self._owned_upstream(user_id, upstream_id, role)
        # Only the owner (or privileged) may write; platform-scoped needs privilege.
        if upstream is None:
            return False
        if upstream.scope == "platform" and not self._is_privileged(role):
            return False
        if upstream.scope == "user" and str(upstream.user_id) != str(user_id) and not self._is_privileged(role):
            return False
        changed: list[str] = []
        for field in ("name", "url", "type", "description"):
            if field in req:
                setattr(upstream, field, req[field])
                changed.append(field)
        if "headers" in req:
            upstream.headers = req["headers"]
            changed.append("headers")
        if "enabled" in req:
            upstream.enabled = bool(req["enabled"])
            changed.append("enabled")
        if not changed:
            return True
        changed.append("updated_at")
        await upstream.save(update_fields=changed)
        return True

    async def delete_upstream(self, user_id: str, upstream_id: str, *, role: str | None = None) -> bool:
        upstream = await self._owned_upstream(user_id, upstream_id, role)
        if upstream is None:
            return False
        if upstream.scope == "platform" and not self._is_privileged(role):
            return False
        if upstream.scope == "user" and str(upstream.user_id) != str(user_id) and not self._is_privileged(role):
            return False
        await MCPTool.filter(upstream_id=upstream.id).delete()
        await upstream.delete()
        return True

    async def mark_sync_pending(
        self, user_id: str, upstream_id: str, *, role: str | None = None
    ) -> bool:
        """Mark an upstream for (re)sync. The live tool sync itself is performed
        by the external MCP runtime; here we only flip ``sync_status`` so the
        surface reflects the pending state without touching the runtime."""
        upstream = await self._owned_upstream(user_id, upstream_id, role)
        if upstream is None:
            return False
        upstream.sync_status = "pending"
        await upstream.save(update_fields=["sync_status", "updated_at"])
        return True

    # ---- Tools ------------------------------------------------------------
    async def list_tools(
        self, user_id: str, upstream_id: str, *, role: str | None = None
    ) -> list[dict] | None:
        upstream = await self._owned_upstream(user_id, upstream_id, role)
        if upstream is None:
            return None
        rows = await MCPTool.filter(upstream_id=upstream.id).order_by("name")
        # Overlay per-user enable/disable settings.
        settings = {
            s.tool_id: s.enabled
            for s in await MCPUserToolSetting.filter(user_id=uuid.UUID(user_id))
        }
        result = []
        for tool in rows:
            data = _tool_dict(tool)
            if tool.id in settings:
                data["user_enabled"] = settings[tool.id]
            result.append(data)
        return result

    async def set_tool_enabled(
        self, user_id: str, tool_id: str, enabled: bool
    ) -> dict | None:
        tid = _maybe_uuid(tool_id)
        if tid is None:
            return None
        tool = await MCPTool.get_or_none(id=tid)
        if tool is None:
            return None
        setting, _created = await MCPUserToolSetting.get_or_create(
            user_id=uuid.UUID(user_id),
            tool_id=tid,
            defaults={"id": uuid.uuid4(), "enabled": enabled},
        )
        if setting.enabled != enabled:
            setting.enabled = enabled
            await setting.save(update_fields=["enabled", "updated_at"])
        return {"tool_id": str(tid), "enabled": enabled}


mcphub_service = MCPHubService()
