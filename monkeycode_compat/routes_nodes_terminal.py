"""Admin host-terminal websocket: browser xterm ↔ a node's host shell.

One route, ``/api/v1/admin/nodes/{node_id}/terminal``, bridges a browser
terminal to an interactive shell running on the node's own host machine. The
node spawns the shell in a PTY (see ``nodes/common/agent/terminal.go``); the
frames travel over that node's existing NodeConnect stream, multiplexed by
``terminal_id``. The data service proxies the WebSocket through
:mod:`.node_client.terminal`; the standalone control process multiplexes it
onto the node's live NodeConnect stream.

Wire protocol (client ↔ this route) is deliberately the SAME JSON envelope the
existing xterm component already speaks, so the frontend reuses it unchanged:

* client → server: ``{"type":"data","data":<base64>}`` (stdin),
  ``{"type":"resize","data":"{\\"row\\":R,\\"col\\":C}"}``, ``{"type":"ping"}``
* server → client: ``{"type":"connected","data":<json>}`` once the shell is
  requested, ``{"type":"data","data":<base64>}`` (PTY output),
  ``{"type":"error","data":<text>}`` on failure/exit.

SECURITY: a terminal here is equivalent to shell access on the node host, so
the route is gated to platform administrators only (the same authorization
``routes_nodes`` uses) and every open is audited. Nodes without a client
process (``passive_management`` grouping containers) and offline nodes are
refused.
"""
from __future__ import annotations

from fastapi import APIRouter, WebSocket
from loguru import logger

from .models import User
from .session import USER_SESSION_COOKIE, session_store

router = APIRouter(tags=["monkeycode-nodes-admin"])

# WebSocket close codes (4xxx = application-defined).
_CLOSE_UNAUTHORIZED = 4401
_CLOSE_UNAVAILABLE = 4503


async def _resolve_admin(websocket: WebSocket) -> User | None:
    """Resolve the caller as a platform admin, or None.

    Mirrors ``deps.get_current_user_id``'s primary channel: the C-side session
    cookie. A websocket handshake carries cookies, so no token needs to be put
    in the URL (where it would land in logs/history). The emergency admin Bearer
    channel is intentionally NOT accepted here — a browser cannot attach an
    Authorization header to a WebSocket, so supporting it would mean a
    query-string token, which we refuse for a shell-grade capability.
    """
    cookie = websocket.cookies.get(USER_SESSION_COOKIE)
    if not cookie:
        return None
    try:
        data = await session_store.get(USER_SESSION_COOKIE, cookie)
    except Exception as exc:  # noqa: BLE001 - redis down must not 500 the ws
        logger.warning("[nodes] terminal ws session lookup failed: {}", exc)
        return None
    if data is None:
        return None
    user = await User.get_or_none(id=data.uid)
    if user is None or user.is_deleted or user.is_blocked or user.status != "active":
        return None
    if user.role != "admin":
        return None
    return user


@router.websocket("/api/v1/admin/nodes/{node_id}/terminal")
async def admin_node_terminal(websocket: WebSocket, node_id: str) -> None:
    """Interactive shell on ``node_id``'s host machine (admin only)."""
    user = await _resolve_admin(websocket)
    if user is None:
        await websocket.close(code=_CLOSE_UNAUTHORIZED, reason="需要管理员权限")
        return

    from . import config
    from .node_client.terminal import proxy_terminal

    base = (config.settings.agent_compose_base_url or "").rstrip("/")
    token = (config.settings.node_control_token or "").strip()
    if not base or not token:
        await websocket.close(code=_CLOSE_UNAVAILABLE, reason="控制面未配置")
        return
    # Admin authentication + audit stay here; node approval/capability/offline
    # checks and the live PTY are owned by the control service.
    #
    # The audit is recorded on *intent*, before the control service mints the
    # terminal id: shell access on a node host is the highest-privilege node
    # action, so the attempt must be recorded even when the control service then
    # refuses (unapproved / offline / no terminal support).
    await _audit_open(websocket, user, node_id, terminal_id="")
    await proxy_terminal(websocket, base, token, f"/internal/node-terminal/{node_id}")


async def _audit_open(websocket: WebSocket, user: User, node_id: str, terminal_id: str) -> None:
    """Record the shell open in the shared audit stream (best-effort).

    Shell access on a node host is the highest-privilege node action, so it is
    always audited. Like the rest of the audit surface, a failure here never
    blocks the action.
    """
    try:
        from .deps import resolve_team_id
        from .team_users_service import team_users_service

        client = websocket.client
        forwarded = (websocket.headers.get("x-forwarded-for") or "").split(",")[0].strip()
        await team_users_service.record_audit(
            await resolve_team_id(str(user.id)),
            str(user.id),
            "node.terminal_open",
            request={"node_id": node_id, "terminal_id": terminal_id},
            response={"opened": True},
            source_ip=forwarded or (client.host if client else None),
            user_agent=websocket.headers.get("user-agent"),
        )
    except Exception:  # noqa: BLE001 - audit must never break the terminal
        pass
