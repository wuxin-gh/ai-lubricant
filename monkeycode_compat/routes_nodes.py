"""Node orchestration routes — agent-compose nodes ↔ team groups.

Two surfaces, one service (:mod:`nodes_service`):

* **Admin (global)** ``/api/v1/admin/nodes*`` — drives the in-process NodeService
  control plane (list/onboard/approve/revoke) and owns node↔group bindings.
  Gated to platform admins (or the emergency admin token). These admin routes are
  the *sole* control entrypoint: the node server no longer exposes an
  unauthenticated HTTP control surface.
* **Team self-service** ``/api/v1/teams/{...}/groups/{gid}/nodes*`` — a group's
  members act on the nodes bound to their group. The permission is derived from
  the bound node's role (management ⇒ may launch execution nodes).

If the node server is switched off (the emergency escape hatch), control-plane
calls raise ``NodeServerUnavailable`` which is surfaced as HTTP 503.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel

from .node_client import NodeServerUnavailable, RPCError
from .deps import client_meta, get_current_team_id, get_current_user
from .models import TeamGroup, User
from .nodes_service import (
    NodesServiceError,
    latest_node_version,
    list_node_binaries,
    nodes_service,
    resolve_node_binary,
)
from .team_users_service import team_users_service


async def _group_team_id(group_id: str) -> str | None:
    """Resolve a group's owning team id for audit scoping (None on any failure).

    ``mc_audits`` is team-scoped; the node delete surfaces only carry a group
    id, so we look up the group's team. A miss must never block the unbind, so
    every failure degrades to ``None`` and the caller simply skips the audit.
    """
    try:
        import uuid as _uuid

        group = await TeamGroup.get_or_none(id=_uuid.UUID(str(group_id)))
        return str(group.team_id) if group is not None else None
    except Exception:
        return None

# Admin-global node control plane.
admin_router = APIRouter(prefix="/api/v1/admin", tags=["monkeycode-nodes-admin"])
# Team self-service node surface.
team_router = APIRouter(prefix="/api/v1/teams", tags=["monkeycode-nodes-team"])


# ── request bodies ──────────────────────────────────────────────────────────


class OnboardNodeReq(BaseModel):
    role: str = "execution"  # execution | management
    startup_method: str = "standalone"  # standalone | systemd | docker | docker-compose
    node_name: str | None = None
    manager_node_id: str | None = None  # execution role only; empty = synthetic manager
    labels: dict[str, str] | None = None


class BindNodeReq(BaseModel):
    node_id: str


class CreateExecutionNodeReq(BaseModel):
    startup_method: str = "docker"
    node_name: str | None = None


# ── auth ──────────────────────────────────────────────────────────────────


async def _require_admin(user: User = Depends(get_current_user)) -> User:
    """Gate admin-global node endpoints to platform administrators.

    The emergency admin token resolves to a role=admin user (see deps), so this
    also authorizes the emergency channel — matching the rest of the console.
    """
    if user.role != "admin":
        raise HTTPException(status_code=403, detail="需要管理员权限")
    return user


# ── error mapping ───────────────────────────────────────────────────────────

_REASON_STATUS = {
    "group_not_found": 404,
    "node_not_found": 404,
    "node_not_bound": 404,
    "node_id_required": 400,
    "no_manage_rights": 403,
}

# In-process NodeService RPCError code → HTTP status (Connect's canonical map).
_RPC_CODE_STATUS = {
    "canceled": 499,
    "unknown": 500,
    "invalid_argument": 400,
    "deadline_exceeded": 504,
    "not_found": 404,
    "permission_denied": 403,
    "failed_precondition": 412,
    "unavailable": 503,
    "internal": 500,
}


def _raise_domain(exc: NodesServiceError) -> None:
    status = _REASON_STATUS.get(exc.reason, 400)
    raise HTTPException(status_code=status, detail=str(exc))


async def _guard(coro):
    """Run a service coroutine, mapping domain/orchestration errors to HTTP."""
    try:
        return await coro
    except NodeServerUnavailable as exc:
        raise HTTPException(status_code=503, detail=f"节点服务未启用：{exc}")
    except RPCError as exc:
        # In-process NodeService domain error (invalid_argument/not_found/…).
        raise HTTPException(status_code=_RPC_CODE_STATUS.get(exc.code, 400), detail=exc.message)
    except NodesServiceError as exc:
        _raise_domain(exc)


# ── admin: daemon control plane ───────────────────────────────────────────


@admin_router.get("/nodes")
async def admin_list_nodes(status: str | None = None, _: User = Depends(_require_admin)) -> dict:
    return await _guard(nodes_service.list_nodes(status))


def _node_server_url(request: Request) -> str:
    """Public origin a remote node agent dials back to.

    Prefers the configured ``node_server_public_url`` (set behind a reverse
    proxy / for a stable console URL); otherwise derives it from the current
    request origin so a single-host deployment needs no extra config. The old
    external ``agent_compose_base_url`` is gone — the node server is this
    process.
    """
    from . import config

    configured = (config.settings.node_server_public_url or "").strip().rstrip("/")
    if configured:
        return configured
    # Derive from the request: scheme://host (host already includes any port).
    return f"{request.url.scheme}://{request.url.netloc}"


@admin_router.post("/nodes/onboard")
async def admin_onboard_node(
    body: OnboardNodeReq, request: Request, _: User = Depends(_require_admin)
) -> dict:
    result = await _guard(
        nodes_service.onboard_node(
            role=body.role,
            startup_method=body.startup_method,
            node_name=body.node_name,
            manager_node_id=body.manager_node_id,
            labels=body.labels,
        )
    )
    # A secret only exists for an installable node. Persist it briefly so a new
    # node machine can fetch a self-contained bootstrap script by node_id without
    # ever receiving an administrator session or putting the secret in its URL.
    if result.get("node_id") and result.get("secret"):
        try:
            from .nodes_service import save_node_bootstrap

            await save_node_bootstrap(
                result["node_id"],
                secret=result["secret"],
                server_url=_node_server_url(request),
                role=(result.get("node") or {}).get("role") or body.role,
                startup_method=(result.get("node") or {}).get("startup_method") or body.startup_method,
            )
        except Exception:
            # Redis bootstrap is a convenience; the primary daemon onboarding
            # result remains valid even if this short-lived helper is unavailable.
            from loguru import logger

            logger.warning("[nodes] failed to save node bootstrap", exc_info=True)
    return result


@admin_router.post("/nodes/{node_id}/approve")
async def admin_approve_node(node_id: str, _: User = Depends(_require_admin)) -> dict:
    return await _guard(nodes_service.approve_node(node_id))


@admin_router.post("/nodes/{node_id}/revoke")
async def admin_revoke_node(node_id: str, _: User = Depends(_require_admin)) -> dict:
    return await _guard(nodes_service.revoke_node(node_id))


@admin_router.delete("/nodes/{node_id}")
async def admin_delete_node(node_id: str, _: User = Depends(_require_admin)) -> dict:
    """Hard-delete a node record (any status) so it disappears from listings.

    Unlike ``revoke`` (which keeps the record in a REVOKED state for audit),
    this removes the row entirely. Uses ``force`` so an online node can still
    be removed; the management-node-still-owning-execution guard still applies
    (delete or reassign its execution nodes first).
    """
    return await _guard(nodes_service.delete_node(node_id))


@admin_router.delete("/nodes/{node_id}/onboard")
async def admin_revoke_onboard_node(node_id: str, _: User = Depends(_require_admin)) -> dict:
    return await _guard(nodes_service.revoke_onboard_node(node_id))


class MoveNodeReq(BaseModel):
    manager_node_id: str


class NodeCapacityReq(BaseModel):
    max_sessions: int | None = None
    cpu_total: float | None = None
    memory_total: int | None = None


@admin_router.patch("/nodes/{node_id}/capacity")
async def admin_set_node_capacity(
    node_id: str, body: NodeCapacityReq, _: User = Depends(_require_admin)
) -> dict:
    """配置节点最大并发 session 数、可分配 CPU 核数与内存字节数。"""
    capacity = {
        key: value
        for key, value in body.model_dump(exclude_none=True).items()
        if float(value) > 0
    }
    return await _guard(nodes_service.set_node_capacity(node_id, capacity))


@admin_router.post("/nodes/{node_id}/move")
async def admin_move_node(
    node_id: str, body: MoveNodeReq, _: User = Depends(_require_admin)
) -> dict:
    """把执行节点挪到 body.manager_node_id 指定的管理节点下。"""
    return await _guard(nodes_service.move_node(node_id, body.manager_node_id))


@admin_router.post("/nodes/{node_id}/editors/{editor}/install")
async def admin_install_node_editor(
    node_id: str, editor: str, _: User = Depends(_require_admin)
) -> dict:
    """在该节点上安装一个受支持的编辑器 CLI（claude/codex/gemini/opencode）。"""
    return await _guard(nodes_service.manage_editor(node_id, editor, "install"))


@admin_router.post("/nodes/{node_id}/editors/{editor}/upgrade")
async def admin_upgrade_node_editor(
    node_id: str, editor: str, _: User = Depends(_require_admin)
) -> dict:
    """升级该节点上一个已安装的编辑器 CLI 到最新版本。"""
    return await _guard(nodes_service.manage_editor(node_id, editor, "upgrade"))


@admin_router.get("/nodes/latest-version")
async def admin_latest_node_version(_: User = Depends(_require_admin)) -> dict:
    """返回当前服务端托管的节点二进制版本（dist/VERSION）。空串表示未知/未配置。

    详情页据此与节点自报的 client_version 比对，落后时展示「更新」按钮。
    """
    return {"version": latest_node_version()}


@admin_router.post("/nodes/{node_id}/self-upgrade")
async def admin_self_upgrade_node(
    node_id: str, request: Request, _: User = Depends(_require_admin)
) -> dict:
    """下发自升级：节点下载对应平台最新二进制、校验、原子替换并重启。

    仅对在线的 standalone/systemd 节点有效；docker 部署会由节点侧回报明确错误。

    下载地址由控制服务自身的 ``node_server_public_url`` 决定（节点要能直连控制
    服务），数据服务不再改写控制面的 server_url —— 那是另一个进程的内存状态。
    """
    return await _guard(nodes_service.self_upgrade_node(node_id))


# ── admin: node agent binaries (served by model-api, not agent-compose) ────
# Per the install guide, the daemon no longer hosts the binary; the management
# console does. These endpoints list + stream the platform builds placed under
# the configured node-bin directory so operators can download them when
# installing a node.


@admin_router.get("/nodes/binaries")
async def admin_list_node_binaries(_: User = Depends(_require_admin)) -> dict:
    """List downloadable node builds (node-execution / agent-compose-node-management) for node operators."""
    return {"binaries": list_node_binaries()}


@admin_router.get("/nodes/binaries/{name}")
async def admin_download_node_binary(name: str, _: User = Depends(_require_admin)):
    """Stream one binary (or the checksums file) by basename."""
    path = resolve_node_binary(name)
    if path is None:
        raise HTTPException(status_code=404, detail="节点运行程序不存在或未配置")
    # Force download rather than inline render (checksums is text; binaries are
    # opaque). media_type is generic — the browser uses the filename.
    return FileResponse(
        path,
        filename=path.name,
        media_type="application/octet-stream",
        content_disposition_type="attachment",
    )


# ── admin: node ↔ group bindings ──────────────────────────────────────────


@admin_router.get("/groups/{group_id}/nodes")
async def admin_list_group_nodes(group_id: str, _: User = Depends(_require_admin)) -> dict:
    return await _guard(nodes_service.list_group_nodes(group_id))


@admin_router.post("/groups/{group_id}/nodes")
async def admin_bind_group_node(group_id: str, body: BindNodeReq, _: User = Depends(_require_admin)) -> dict:
    return await _guard(nodes_service.bind_node_to_group(group_id, body.node_id))


@admin_router.delete("/groups/{group_id}/nodes/{node_id}")
async def admin_unbind_group_node(
    group_id: str, node_id: str, request: Request, user: User = Depends(_require_admin)
) -> dict:
    ok = await _guard(nodes_service.unbind_node_from_group(group_id, node_id))
    if not ok:
        raise HTTPException(status_code=404, detail="绑定不存在")
    ip, ua = client_meta(request)
    await team_users_service.record_audit(
        await _group_team_id(group_id), str(user.id), "node.unbind",
        request={"group_id": group_id, "node_id": node_id}, response={"deleted": True},
        source_ip=ip, user_agent=ua,
    )
    return {}


# ── team self-service (permission derived from bound node role) ─────────────


@team_router.get("/my-nodes")
async def team_list_my_nodes(user: User = Depends(get_current_user)) -> dict:
    """The nodes bound to every group the caller belongs to (read-only use view).

    This is the C-side console's "my nodes" surface: a user picks one of these
    to run a task on. Aggregated + deduplicated across the user's groups, with
    live daemon state joined on.
    """
    return await _guard(nodes_service.list_my_nodes(str(user.id)))


@team_router.get("/groups/{group_id}/nodes")
async def team_list_group_nodes(
    group_id: str, team_id: str = Depends(get_current_team_id)
) -> dict:
    return await _guard(nodes_service.list_team_group_nodes(team_id, group_id))


@team_router.get("/groups/{group_id}/node-picker")
async def team_group_node_picker(
    group_id: str, team_id: str = Depends(get_current_team_id)
) -> dict:
    return await _guard(nodes_service.list_group_node_picker(team_id, group_id))


@team_router.post("/groups/{group_id}/nodes")
async def team_bind_group_node(
    group_id: str,
    body: BindNodeReq,
    request: Request,
    user: User = Depends(get_current_user),
    team_id: str = Depends(get_current_team_id),
) -> dict:
    result = await _guard(nodes_service.bind_team_group_node(team_id, group_id, body.node_id))
    ip, ua = client_meta(request)
    await team_users_service.record_audit(
        team_id, str(user.id), "group.bind_node",
        request={"group_id": group_id, "node_id": body.node_id}, response=result,
        source_ip=ip, user_agent=ua,
    )
    return result


@team_router.delete("/groups/{group_id}/nodes/{node_id}")
async def team_unbind_group_node(
    group_id: str,
    node_id: str,
    request: Request,
    user: User = Depends(get_current_user),
    team_id: str = Depends(get_current_team_id),
) -> dict:
    deleted = await _guard(nodes_service.unbind_team_group_node(team_id, group_id, node_id))
    if not deleted:
        raise HTTPException(status_code=404, detail="绑定不存在")
    ip, ua = client_meta(request)
    await team_users_service.record_audit(
        team_id, str(user.id), "group.unbind_node",
        request={"group_id": group_id, "node_id": node_id}, response={"deleted": True},
        source_ip=ip, user_agent=ua,
    )
    return {"deleted": True}


@team_router.post("/groups/{group_id}/execution-nodes")
async def team_create_execution_node(
    group_id: str,
    body: CreateExecutionNodeReq,
    team_id: str = Depends(get_current_team_id),
) -> dict:
    return await _guard(
        nodes_service.create_group_execution_node(
            team_id, group_id, startup_method=body.startup_method, node_name=body.node_name
        )
    )


@team_router.delete("/groups/{group_id}/execution-nodes/{node_id}")
async def team_delete_execution_node(
    group_id: str,
    node_id: str,
    request: Request,
    user: User = Depends(get_current_user),
    team_id: str = Depends(get_current_team_id),
) -> dict:
    result = await _guard(
        nodes_service.delete_group_execution_node(team_id, group_id, node_id)
    )
    ip, ua = client_meta(request)
    await team_users_service.record_audit(
        team_id, str(user.id), "node.delete",
        request={"group_id": group_id, "node_id": node_id}, response=result,
        source_ip=ip, user_agent=ua,
    )
    return result
