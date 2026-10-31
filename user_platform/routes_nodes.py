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
from pydantic import BaseModel, Field

from .node_client import NodeServerUnavailable, RPCError
from .deps import client_meta, get_current_team_id, get_current_user
from .models import TeamGroup, User
from .nodes_service import (
    SUPPORTED_EDITORS,
    NodesServiceError,
    latest_node_version,
    list_node_binaries,
    nodes_service,
    resolve_node_binary,
)
from .team_users_service import team_users_service
from . import shell_approval_service
from .node_client.tools import PRESET_APPROVAL_CATALOG
from .routes_shell_approval import _normalize_shell, _validate_command_key

from loguru import logger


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
admin_router = APIRouter(prefix="/api/v1/admin", tags=["user-platform-nodes-admin"])
# Team self-service node surface.
team_router = APIRouter(prefix="/api/v1/teams", tags=["user-platform-nodes-team"])


# ── request bodies ──────────────────────────────────────────────────────────


class OnboardNodeReq(BaseModel):
    role: str = "execution"  # execution | management
    startup_method: str = "standalone"  # standalone | systemd | docker | docker-compose
    node_name: str | None = None
    manager_node_id: str | None = None  # execution role only; empty = synthetic manager
    labels: dict[str, str] | None = None
    proxy_config_id: str = ""  # 该节点绑定的出口代理池条目；空=直连
    # 该节点要拨号的服务端地址（含端口）。空 = 用全局配置/请求 origin 兜底。
    #
    # 为什么要按节点单独指定：同一个服务端下不同节点网络位置不同——局域网里的
    # 节点该拨内网地址，跑在公网托管平台（创空间等）的节点该拨公网地址，一个全局
    # 值满足不了两边。前端预填当前服务地址+节点端口，用户可改。
    server_address: str = ""


class BindNodeReq(BaseModel):
    node_id: str


class CreateExecutionNodeReq(BaseModel):
    startup_method: str = "docker"
    node_name: str | None = None
    image: str | None = None
    # 该节点绑定的出口代理池条目 id（空 = 直连）。落进节点记录 + install bootstrap，
    # 节点从 GitHub 下载安装/升级二进制走它；与 admin onboard 同口径。
    proxy_config_id: str = ""


class PutNodeShellApprovalReq(BaseModel):
    shell_flavor: str = Field(..., description="posix / powershell / cmd / unknown")
    note: str | None = None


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
    "not_found": 404,
    "node_id_required": 400,
    "no_manage_rights": 403,
    # 数据侧 select/解析类错误，与控制面 RPC 同名代码对齐（412/400）。
    "failed_precondition": 412,
    "invalid_argument": 400,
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


async def _require_execution_node(node_id: str) -> dict:
    row = await _guard(nodes_service.get_node_if_exists(node_id))
    if row is None:
        raise HTTPException(status_code=404, detail="节点不存在")
    role = str(row.get("role") or "").strip()
    is_passive = bool(row.get("is_passive"))
    if role != "execution" or is_passive:
        raise HTTPException(status_code=422, detail="仅执行节点支持授权配置")
    return row


async def _require_user_node(user: User, node_id: str, *, execution_only: bool = False) -> dict:
    """用户侧节点守卫：``user_can_use_node`` 派生管理权（直接绑定或经所属已绑定
    管理节点派生），可选再卡执行节点角色。

    管理节点在用户侧恒只读（治理动作归管理端），删除/升级/装编辑器等运行时
    管理动作仅对执行节点开放——``execution_only`` 是那批路由的硬闸。
    """
    if await nodes_service.user_can_use_node(str(user.id), node_id) is None:
        raise HTTPException(status_code=403, detail="无权管理该节点")
    row = await _guard(nodes_service.get_node_if_exists(node_id))
    if row is None:
        raise HTTPException(status_code=404, detail="节点不存在")
    if execution_only:
        role = str(row.get("role") or "").strip()
        if role != "execution" or bool(row.get("is_passive")):
            raise HTTPException(status_code=422, detail="仅执行节点支持该操作")
    return row


async def _audit_node_shell_approval(
    request: Request,
    user: User,
    operation: str,
    node_id: str,
    request_payload: dict,
    response_payload: dict | None,
) -> None:
    """配置治理是 best-effort：审计失败不能让一次已完成的配置变更报错。"""
    try:
        from .deps import resolve_team_id

        ip, ua = client_meta(request)
        await team_users_service.record_audit(
            await resolve_team_id(str(user.id)),
            str(user.id),
            operation,
            request={"node_id": node_id, **request_payload},
            response=response_payload,
            source_ip=ip,
            user_agent=ua,
        )
    except Exception:  # noqa: BLE001
        return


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
    """列出全部节点（可按 status 过滤）；节点服务关闭时返回 503。"""
    return await _guard(nodes_service.list_nodes(status))


@admin_router.get("/machines")
async def admin_list_machines(_: User = Depends(_require_admin)) -> dict:
    """设置页「运维 → 机器」：全平台机器扁平列表（跨项目/跨用户，含归属列）。

    与 ``GET /nodes``（控制面台账原样，节点管理页拿去画管理节点树）不同，
    本接口是「一台机器一行」的扁平视图，另附 agent_count / creator_id /
    editor_occupancy 三个归属列。
    """
    return await _guard(nodes_service.list_all_machines())


def _node_server_url(request: Request, explicit: str = "") -> str:
    """Origin a node agent dials back to (``scheme://host[:port]``).

    D1 把节点控制面并进了主进程（``/ws/node`` + NodeService 都挂在 ``SERVER_PORT`` 上），
    所以「节点该拨哪个地址」就等于「操作者此刻用哪个地址访问控制台」——直接取请求
    origin 即可，不再需要一个单独的全局 ``node_server_public_url`` 配置（它只会从旧部署
    残留一个退役端口，把每个新节点烘成拨死端口）。

    仍保留 **per-node 显式地址** 优先：同一个服务端下不同节点网络位置不同——局域网节点
    拨内网地址、公网托管平台节点拨公网地址——控制台入驻弹框已按当前 origin 预填这一栏，
    反代后面的部署可手改成实际映射。空值时才回退到请求 origin。
    """
    # 节点自带的地址优先。只补协议、剥尾斜杠，不做别的猜测——用户可能填
    # ``192.168.1.5:8001`` 或 ``node.example.com:8001``。
    node_specific = (explicit or "").strip().rstrip("/")
    if node_specific:
        if not node_specific.lower().startswith(("http://", "https://")):
            node_specific = "http://" + node_specific
        return node_specific
    # D1 后控制面就在本进程，请求 origin 就是节点要拨的地址。
    return f"{request.url.scheme}://{request.url.netloc}"


@admin_router.post("/nodes/onboard")
async def admin_onboard_node(
    body: OnboardNodeReq, request: Request, _: User = Depends(_require_admin)
) -> dict:
    """入驻一个新节点（管理/执行），返回 node_id + secret 并写入短期 bootstrap。

    可安装节点（返回 secret）会把自包含 bootstrap 脚本所需信息（拨回地址、
    角色、代理）存入 Redis，新机器按 node_id 即可取用，无需管理员会话；
    Redis 写入失败只告警，不影响入驻结果本身。
    """
    result = await _guard(
        nodes_service.onboard_node(
            role=body.role,
            startup_method=body.startup_method,
            node_name=body.node_name,
            manager_node_id=body.manager_node_id,
            labels=body.labels,
            proxy_config_id=body.proxy_config_id,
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
                server_url=_node_server_url(request, body.server_address),
                role=(result.get("node") or {}).get("role") or body.role,
                startup_method=(result.get("node") or {}).get("startup_method") or body.startup_method,
                proxy_config_id=body.proxy_config_id,
            )
        except Exception:
            # Redis bootstrap is a convenience; the primary daemon onboarding
            # result remains valid even if this short-lived helper is unavailable.
            from loguru import logger

            logger.warning("[nodes] failed to save node bootstrap", exc_info=True)
    return result


@admin_router.post("/nodes/{node_id}/approve")
async def admin_approve_node(node_id: str, _: User = Depends(_require_admin)) -> dict:
    """审批通过一个节点（管理端控制面动作）。"""
    return await _guard(nodes_service.approve_node(node_id))


@admin_router.post("/nodes/{node_id}/revoke")
async def admin_revoke_node(node_id: str, _: User = Depends(_require_admin)) -> dict:
    """撤销一个节点：记录保留为 REVOKED 状态以便留痕（硬删除见 delete）。"""
    return await _guard(nodes_service.revoke_node(node_id))


@admin_router.get("/nodes/{node_id}/shell-approval/catalog")
async def admin_node_shell_approval_catalog(
    node_id: str, _: User = Depends(_require_admin)
) -> dict:
    """返回节点可用的 shell 审批预设命令目录（按 shell 类型分组）。

    附带推断出的节点实际 shell flavor，供管理端渲染预置项。
    """
    node = await _require_execution_node(node_id)
    grouped = {flavor: [] for flavor in ("posix", "powershell", "cmd", "unknown")}
    for item in PRESET_APPROVAL_CATALOG:
        grouped.setdefault(item["shell"], []).append(item)
    return {
        "node_id": node_id,
        "actual_shell_flavor": shell_approval_service.infer_node_shell_flavor(node),
        "catalog": grouped,
    }


@admin_router.get("/nodes/{node_id}/shell-approval")
async def admin_list_node_shell_approval(
    node_id: str, _: User = Depends(_require_admin)
) -> dict:
    """列出节点当前的 shell 命令审批策略。"""
    node = await _require_execution_node(node_id)
    return {
        "node_id": node_id,
        "actual_shell_flavor": shell_approval_service.infer_node_shell_flavor(node),
        "policies": await shell_approval_service.list_node_policy(node_id),
    }


@admin_router.put("/nodes/{node_id}/shell-approval/{command_key}")
async def admin_put_node_shell_approval(
    node_id: str,
    command_key: str,
    body: PutNodeShellApprovalReq,
    request: Request,
    user: User = Depends(_require_admin),
) -> dict:
    """新增/更新一条节点的 shell 命令审批策略，并记录审计。

    note 超过 255 字返回 422；command_key 按 shell 类型校验规范化。
    """
    await _require_execution_node(node_id)
    shell = _normalize_shell(body.shell_flavor)
    if len(body.note or "") > 255:
        raise HTTPException(status_code=422, detail="note 过长")
    note = (body.note or "").strip() or None
    key = _validate_command_key(command_key, shell)
    result = await shell_approval_service.upsert_node_policy(node_id, key, shell, note)
    await _audit_node_shell_approval(
        request, user, "node.shell_approval.upsert", node_id,
        {"command_key": key, "shell_flavor": shell, "note": note}, result,
    )
    return result


@admin_router.delete("/nodes/{node_id}/shell-approval/{command_key}")
async def admin_delete_node_shell_approval(
    node_id: str,
    command_key: str,
    shell_flavor: str,
    request: Request,
    user: User = Depends(_require_admin),
) -> dict:
    """删除一条节点的 shell 审批策略，并记录审计；command_key 为空返回 422。"""
    await _require_execution_node(node_id)
    shell = _normalize_shell(shell_flavor)
    key = (command_key or "").strip().lower()
    if not key:
        raise HTTPException(status_code=422, detail="command_key 不能为空")
    deleted = await shell_approval_service.delete_node_policy(node_id, key, shell)
    result = {"deleted": deleted}
    await _audit_node_shell_approval(
        request, user, "node.shell_approval.delete", node_id,
        {"command_key": key, "shell_flavor": shell}, result,
    )
    return result


@admin_router.delete("/nodes/{node_id}/shell-approval")
async def admin_clear_node_shell_approval(
    node_id: str,
    request: Request,
    shell_flavor: str | None = None,
    user: User = Depends(_require_admin),
) -> dict:
    """清空节点的 shell 审批策略（可选按 shell_flavor 限定），并记录审计。"""
    await _require_execution_node(node_id)
    shell = _normalize_shell(shell_flavor) if shell_flavor is not None else None
    deleted = await shell_approval_service.clear_node_policy(node_id, shell)
    result = {"deleted": deleted}
    await _audit_node_shell_approval(
        request, user, "node.shell_approval.clear", node_id,
        {"shell_flavor": shell}, result,
    )
    return result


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
    """撤销节点的入驻（未注册的删记录，已注册的按入驻回退处理）。"""
    return await _guard(nodes_service.revoke_onboard_node(node_id))


class PublicIPLookupConfigReq(BaseModel):
    ipv4_urls: list[str] = Field(default_factory=list)
    ipv6_urls: list[str] = Field(default_factory=list)


class NodeProxyConfigReq(BaseModel):
    proxy_config_id: str = ""


@admin_router.get("/nodes/{node_id}/proxy-config")
async def admin_get_node_proxy_config(node_id: str, _: User = Depends(_require_admin)) -> dict:
    """读取节点绑定的出口代理（proxy_config_id + 解析后的三字段）。"""
    return await _guard(nodes_service.get_node_proxy_config(node_id))


@admin_router.put("/nodes/{node_id}/proxy-config")
async def admin_update_node_proxy_config(
    node_id: str, body: NodeProxyConfigReq, _: User = Depends(_require_admin)
) -> dict:
    """更新节点绑定的出口代理并推送给该在线节点（空 id 即直连）。"""
    return await _guard(nodes_service.update_node_proxy_config(node_id, body.proxy_config_id))


@admin_router.get("/nodes/public-ip-lookup-config")
async def admin_get_public_ip_lookup_config(_: User = Depends(_require_admin)) -> dict:
    """读取所有真实节点共享的公网 IP 探测地址列表。"""
    return await _guard(nodes_service.get_public_ip_lookup_config())


@admin_router.put("/nodes/public-ip-lookup-config")
async def admin_update_public_ip_lookup_config(
    body: PublicIPLookupConfigReq, _: User = Depends(_require_admin)
) -> dict:
    """更新全局 IPv4/IPv6 探测地址并实时下发到在线节点。"""
    return await _guard(
        nodes_service.update_public_ip_lookup_config(body.ipv4_urls, body.ipv6_urls)
    )


@admin_router.get("/global-config/node-global")
async def admin_get_node_global_config(_: User = Depends(_require_admin)) -> dict:
    """读取节点全局公网 IP 探测配置。"""
    return await _guard(nodes_service.get_public_ip_lookup_config())


@admin_router.put("/global-config/node-global")
async def admin_update_node_global_config(
    body: PublicIPLookupConfigReq, _: User = Depends(_require_admin)
) -> dict:
    """更新节点全局公网 IP 探测配置并实时下发。"""
    return await _guard(
        nodes_service.update_public_ip_lookup_config(body.ipv4_urls, body.ipv6_urls)
    )


class NodeCapacityReq(BaseModel):
    max_sessions: int | None = None
    cpu_total: float | None = None
    memory_total: int | None = None


class MoveNodeReq(BaseModel):
    manager_node_id: str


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
    """把执行节点挪到 body.manager_node_id 指定的管理节点下。

    **spec ``movable=False`` 的类型拒绝移动**（后端是最终防线，不能只在前端藏按钮）：
    如创空间子节点依赖其管理节点的 ModelScope 令牌，挪走就失凭据。
    """
    await _guard_move_movable(node_id)
    return await _guard(nodes_service.move_node(node_id, body.manager_node_id))


async def _guard_move_movable(node_id: str) -> None:
    """按「当前所属管理节点」的 spec ``movable`` 决定能否移动。缺 spec/无绑定 → 放行。"""
    from fastapi import HTTPException

    try:
        from .models_carrier import NodeCarrierBinding
        from .carrier_service import load_spec_for_binding

        child = await NodeCarrierBinding.get_or_none(node_id=node_id)
        if child is None or not str(child.manager_node_id or "").strip():
            return  # 没有管理节点归属（老节点/独立执行节点）：不拦
        mgr = await NodeCarrierBinding.get_or_none(node_id=child.manager_node_id)
        if mgr is None:
            return
        spec = await load_spec_for_binding(mgr)
        manifest = dict(getattr(spec, "MANIFEST", {}) or {})
        if manifest.get("movable") is False:
            raise HTTPException(
                status_code=400,
                detail=f"该类型管理节点（{manifest.get('label') or mgr.carrier_name}）的子节点"
                       f"不支持移动到其它管理节点（spec movable=False）")
    except HTTPException:
        raise
    except Exception:  # noqa: BLE001 - 载体层不可用时不拦（普通节点移动照常）
        return


@admin_router.post("/nodes/{node_id}/editors/{editor}/install")
async def admin_install_node_editor(
    node_id: str, editor: str, _: User = Depends(_require_admin)
) -> dict:
    """在该节点上安装一个受支持的编辑器 CLI（claude/codex/gemini/opencode）。"""
    return await _guard(nodes_service.manage_editor(node_id, editor, "install"))


@admin_router.post("/nodes/{node_id}/host-tools/{tool}/install")
async def admin_install_node_host_tool(
    node_id: str, tool: str, request: Request, _: User = Depends(_require_admin)
) -> dict:
    """在该节点上安装宿主级运行依赖（当前仅 nodejs：Node.js + npm）。

    环境面板/审批弹窗的「安装」按钮走这里。下载在节点上经其出口代理执行，
    控制面守卫与编辑器安装同口径（在线即可，不要求已审批——审批门禁本身
    就卡在缺 Node.js 上）。
    """
    body: dict = {}
    try:
        parsed = await request.json()
        if isinstance(parsed, dict):
            body = parsed
    except Exception:
        body = {}
    return await _guard(
        nodes_service.install_host_tool(
            node_id,
            tool,
            proxy_config_id=str(body.get("proxy_config_id") or ""),
        )
    )


@admin_router.post("/nodes/{node_id}/refresh-labels")
async def admin_refresh_node_labels(
    node_id: str, _: User = Depends(_require_admin)
) -> dict:
    """让在线节点重新探测全部能力标签并即时更新（无需重启节点进程）。

    节点回传与注册时同构的能力快照（编辑器/host tool 版本、机器信息、
    运维者 --labels）；服务端合并进存量 capabilities。节点离线或为旧版
    （不认识 refresh_labels 帧）时分别报 503/超时。
    """
    return await _guard(nodes_service.refresh_node_labels(node_id))


# ── 异步 Xcode 安装任务（host-tools/xcode/jobs 三件套；与 sync install 并存） ──

@admin_router.post("/nodes/{node_id}/host-tools/xcode/jobs")
async def admin_start_node_xcode_install(
    node_id: str, request: Request, _: User = Depends(_require_admin)
) -> dict:
    """启动一次 Xcode 自动安装任务，立即返回 job_id（节点后台执行）。

    body 可选 target_version（"latest" 或显式版本号）与 proxy_config_id；
    缺省取配置默认。进度用 GET .../jobs/{job_id} 轮询，取消用 POST cancel。
    """
    body: dict = {}
    try:
        parsed = await request.json()
        if isinstance(parsed, dict):
            body = parsed
    except Exception:
        body = {}
    return await _guard(
        nodes_service.start_xcode_install_job(
            node_id,
            target_version=str(body.get("target_version") or ""),
            proxy_config_id=str(body.get("proxy_config_id") or ""),
        )
    )


@admin_router.get("/nodes/{node_id}/host-tools/xcode/jobs/{job_id}")
async def admin_get_node_xcode_install(
    node_id: str, job_id: str, _: User = Depends(_require_admin)
) -> dict:
    """轮询 Xcode 安装任务快照（stage/percent/字节/日志尾/终态）。"""
    return await _guard(nodes_service.get_xcode_install_job(node_id, job_id))


@admin_router.post("/nodes/{node_id}/host-tools/xcode/jobs/{job_id}/cancel")
async def admin_cancel_node_xcode_install(
    node_id: str, job_id: str, _: User = Depends(_require_admin)
) -> dict:
    """请求取消运行中的 Xcode 安装任务（节点在阶段边界协作取消）。"""
    return await _guard(nodes_service.cancel_xcode_install_job(node_id, job_id))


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


@admin_router.get("/nodes/latest-release")
async def admin_latest_node_release(_: User = Depends(_require_admin)) -> dict:
    """返回服务端缓存的 ``node-releases/version.json`` 摘要。

    节点详情据此判断"是否落后"以及"是否可升级"。``stale`` 表示远端拉取失败、
    返回的是上一次成功快照。``coverage`` 按 (role,platform,arch) 给出每个平台
    各自的最新版本与下载链接——version.json 已按平台各自取最新合并，因此不同
    平台可能对应不同版本号，前端按本节点 os/arch/role 取对应行判断。
    """
    import node_release_catalog

    latest = await node_release_catalog.get_latest_release()
    cov = node_release_catalog.coverage(latest)
    return {
        "version": str(latest.get("version") or ""),
        "version_notes": str(latest.get("version_notes") or ""),
        "release_tag": str(latest.get("release_tag") or ""),
        "updated_at": str(latest.get("updated_at") or ""),
        "stale": bool(latest.get("stale")),
        "coverage": cov,
        # 兼容旧前端字段名（assets 即 coverage）
        "assets": cov,
    }


@admin_router.get("/nodes/release-cache")
async def admin_node_release_cache(_: User = Depends(_require_admin)) -> dict:
    """服务器本地节点包缓存状态。

    节点安装已改为「从服务端本地缓存下载」（不再由节点直连 GitHub、也不再让
    操作者给节点配下载代理）。当 ``ok=false``（本地没有任何已缓存版本）时，
    说明服务器还没把节点包拉下来——应提示管理员到「资源管理 → 市场拉取代理」
    配置代理，让服务器自动下载，而不是让节点去直连。
    """
    from server import node_release_sync

    return node_release_sync.download_status()


@admin_router.post("/nodes/{node_id}/upgrade")
async def admin_upgrade_node(
    node_id: str, request: Request, _: User = Depends(_require_admin)
) -> dict:
    """统一升级节点：服务端按 version.json 选 runtime + 节点程序资产，经所选
    代理探测可达后，先发 RuntimeUpgrade 帧热切换，再发 SelfUpgrade 帧替换重启。"""
    body = {}
    try:
        parsed = await request.json()
        if isinstance(parsed, dict):
            body = parsed
    except Exception:
        body = {}
    return await _guard(
        nodes_service.upgrade_node(
            node_id,
            proxy_config_id=str(body.get("proxy_config_id") or ""),
        )
    )


@admin_router.post("/nodes/{node_id}/self-upgrade")
async def admin_self_upgrade_node(
    node_id: str, request: Request, _: User = Depends(_require_admin)
) -> dict:
    """下发自升级（保留供精细场景；默认走统一 ``/upgrade``）。

    ``{proxy_config_id}`` 选代理；下载地址来自服务端缓存的 version.json。
    """
    body = {}
    try:
        parsed = await request.json()
        if isinstance(parsed, dict):
            body = parsed
    except Exception:
        body = {}
    return await _guard(
        nodes_service.upgrade_node(
            node_id,
            proxy_config_id=str(body.get("proxy_config_id") or ""),
        )
    )


@admin_router.post("/nodes/{node_id}/runtime-upgrade")
async def admin_runtime_upgrade_node(
    node_id: str, request: Request, _: User = Depends(_require_admin)
) -> dict:
    """下发 runtime 升级（保留供精细场景；默认走统一 ``/upgrade``）。

    与 self-upgrade 一样改为读 version.json，不再走本机镜像。
    """
    body = {}
    try:
        parsed = await request.json()
        if isinstance(parsed, dict):
            body = parsed
    except Exception:
        body = {}
    return await _guard(
        nodes_service.upgrade_node(
            node_id,
            proxy_config_id=str(body.get("proxy_config_id") or ""),
        )
    )


@admin_router.get("/nodes/{node_id}/upgrade-defaults")
async def admin_node_upgrade_defaults(node_id: str, _: User = Depends(_require_admin)) -> dict:
    """返回该节点上次成功升级用的代理 id，供升级弹窗预选（空=直连）。"""
    node = await nodes_service.get_node_if_exists(node_id)
    last_proxy = str(node.get("last_proxy_config_id") or "") if node else ""
    return {"last_proxy_id": last_proxy}


@admin_router.get("/nodes/{node_id}/upgrade-status")
async def admin_node_upgrade_status(node_id: str, _: User = Depends(_require_admin)) -> dict:
    """升级进度快照（runtime / 节点程序两步：阶段 + 下载字节 + 终态）。

    控制面内存态、按 node_id 跨重连存活——节点程序替换必然断连，重启窗口
    正是轮询最需要的时候，所以这里不做在线检查。404=该节点没跑过升级
    （前端弹窗据此区分「暂无进度」与「进行中」）。
    """
    return await _guard(nodes_service.upgrade_status(node_id))


# ── admin: node agent binaries (served by ai-lubricant, not agent-compose) ────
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


@admin_router.get("/nodes/{node_id}")
async def admin_get_node_detail(node_id: str, _: User = Depends(_require_admin)) -> dict:
    """单节点详情 + runtime/节点程序各自的当前/最新版本与升级判定。

    必须声明在 ``/nodes/latest-*``、``/nodes/binaries`` 等静态子路径之后，避免 FastAPI
    把字面量误当 node_id。详情弹框只调本接口，不再依赖节点列表快照做版本判断。
    """
    return await _guard(nodes_service.get_node_detail(node_id))


# ── admin: node ↔ group bindings ──────────────────────────────────────────


@admin_router.get("/groups/{group_id}/nodes")
async def admin_list_group_nodes(group_id: str, _: User = Depends(_require_admin)) -> dict:
    """列出某分组当前绑定的全部节点。"""
    return await _guard(nodes_service.list_group_nodes(group_id))


@admin_router.post("/groups/{group_id}/nodes")
async def admin_bind_group_node(group_id: str, body: BindNodeReq, _: User = Depends(_require_admin)) -> dict:
    """把一个节点绑定到指定分组（管理端节点↔分组关系）。"""
    return await _guard(nodes_service.bind_node_to_group(group_id, body.node_id))


@admin_router.delete("/groups/{group_id}/nodes/{node_id}")
async def admin_unbind_group_node(
    group_id: str, node_id: str, request: Request, user: User = Depends(_require_admin)
) -> dict:
    """解绑分组下的节点并记录审计；绑定不存在返回 404。"""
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


@team_router.get("/proxies")
async def team_list_proxies(user: User = Depends(get_current_user)) -> list[dict]:
    """用户侧代理池精简视图：只返回 id+name+mode，不暴露 url/用户名/密码。

    让有管理节点权限的成员在添加执行节点时选择下载代理；具体地址/凭据由服务端
    解析后烘焙进 bootstrap，用户侧不需要也不该看到。
    """
    from config import CONFIG_STORE

    try:
        main_cfg = await CONFIG_STORE.read_main_async()
    except Exception:
        return []
    proxies = main_cfg.get("proxies") if isinstance(main_cfg, dict) else []
    if not isinstance(proxies, list):
        return []
    # 仅暴露 node 模式以外的（node 隧道对节点自身下载无意义，resolve_proxy 会拒绝）。
    out: list[dict] = []
    for p in proxies:
        if not isinstance(p, dict):
            continue
        mode = str(p.get("mode") or "network").strip().lower()
        # direct 模式允许选择：用户可能明确要求 Apple ID 登录走服务端直连。
        # node 模式也暴露给前端：Apple ID 登录可经节点隧道出网；节点二进制下载
        # 那侧仍由 resolve_proxy 拒绝 node 模式（两条用途正交）。
        out.append({"id": p.get("id") or "", "name": (p.get("name") or "").strip(), "mode": mode})
    return out


@team_router.get("/groups/{group_id}/nodes")
async def team_list_group_nodes(
    group_id: str, team_id: str = Depends(get_current_team_id)
) -> dict:
    """列出本团队分组绑定的节点（团队自助视图，校验分组归属）。"""
    return await _guard(nodes_service.list_team_group_nodes(team_id, group_id))


@team_router.get("/groups/{group_id}/node-picker")
async def team_group_node_picker(
    group_id: str, team_id: str = Depends(get_current_team_id)
) -> dict:
    """返回分组节点选择器用的候选节点列表（团队自助）。"""
    return await _guard(nodes_service.list_group_node_picker(team_id, group_id))


@team_router.post("/groups/{group_id}/nodes")
async def team_bind_group_node(
    group_id: str,
    body: BindNodeReq,
    request: Request,
    user: User = Depends(get_current_user),
    team_id: str = Depends(get_current_team_id),
) -> dict:
    """把节点绑定到本团队分组，并记录 group.bind_node 审计。"""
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
    """解绑本团队分组下的节点并记录审计；绑定不存在返回 404。"""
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


@team_router.post("/nodes/{node_id}/approve")
async def team_approve_node(node_id: str, user: User = Depends(get_current_user)) -> dict:
    """成员侧审批：对用户有权管理的节点放行审批。

    权限口径与编辑器/Node.js 安装一致（``user_can_use_node`` 派生管理权：直接绑定
    或经所属已绑定管理节点派生）。这让拥有管理节点权限的成员在用户侧完成执行
    节点的「添加 → 自动拉起 → 审批」闭环，不必回管理端。
    """
    if await nodes_service.user_can_use_node(str(user.id), node_id) is None:
        raise HTTPException(status_code=403, detail="无权管理该节点")
    return await _guard(nodes_service.approve_node(node_id))


@team_router.post("/nodes/{node_id}/editors/{editor}/install")
async def team_install_node_editor(
    node_id: str, editor: str, user: User = Depends(get_current_user)
) -> dict:
    """成员侧安装受支持的编辑器 CLI（claude/codex/gemini/opencode）。

    编辑器不在支持列表返回 400；``user_can_use_node`` 派生不到管理权返回 403。
    """
    if editor not in SUPPORTED_EDITORS:
        raise HTTPException(status_code=400, detail="不支持该编辑器")
    if await nodes_service.user_can_use_node(str(user.id), node_id) is None:
        raise HTTPException(status_code=403, detail="无权管理该节点")
    return await _guard(nodes_service.manage_editor(node_id, editor, "install"))


@team_router.post("/nodes/{node_id}/host-tools/{tool}/install")
async def team_install_node_host_tool(
    node_id: str, tool: str, user: User = Depends(get_current_user)
) -> dict:
    """成员侧同一安装能力：节点装 Node.js/npm（权限口径与编辑器安装一致）。"""
    if tool != "nodejs":
        raise HTTPException(status_code=400, detail="不支持该宿主工具")
    if await nodes_service.user_can_use_node(str(user.id), node_id) is None:
        raise HTTPException(status_code=403, detail="无权管理该节点")
    return await _guard(nodes_service.install_host_tool(node_id, tool))


@team_router.post("/nodes/{node_id}/tools/{tool}/install")
async def team_install_node_tool(
    node_id: str, tool: str, user: User = Depends(get_current_user)
) -> dict:
    """成员侧安装 ocr 工具，并在下发前预检节点是否具备 npm。

    权限口径与其他 team 节点路由一致（``user_can_use_node``）。节点能力快照里
    没有 npm_version 时不派发注定失败的命令，改为 422 + 结构化引导
    ``{code: missing_runtime, missing: npm, guide: docker|standalone}``。
    """
    if tool != "ocr":
        raise HTTPException(status_code=400, detail="不支持该工具")
    if await nodes_service.user_can_use_node(str(user.id), node_id) is None:
        raise HTTPException(status_code=403, detail="无权管理该节点")
    # npm availability is visible in the node labels; fail with a structured
    # guide before dispatching an npm command that cannot work.
    review_nodes = await nodes_service.list_my_nodes(str(user.id))
    node = next(
        (item for item in review_nodes.get("nodes", []) if item.get("node_id") == node_id),
        None,
    )
    caps = (node or {}).get("capabilities") or {}
    if not str(caps.get("npm_version") or "").strip():
        guide = "docker" if (node or {}).get("startup_method") in {"docker", "docker-compose"} else "standalone"
        raise HTTPException(
            status_code=422,
            detail={"code": "missing_runtime", "missing": "npm", "guide": guide},
        )
    return await _guard(nodes_service.manage_editor(node_id, "ocr", "install"))


class CreateTeamMachineReq(BaseModel):
    """用户侧「接入机器」：只说方式与名字，归属由服务端挂创建者。

    mode：management=管理节点（建新机器用）；cloud=平台自定义机器（优先由自己
    名下的管理节点自动拉起，或经 manager_id 指定父管理节点）；own=导入自己
    的机器（standalone 贴命令）。manager_id 仅 cloud 用：管理 tab 建子机器。
    """

    mode: str = "own"
    node_name: str | None = None
    proxy_config_id: str = ""
    manager_id: str = ""


@team_router.get("/nodes/release-cache")
async def team_node_release_cache(user: User = Depends(get_current_user)) -> dict:
    """服务器本地节点包缓存状态（用户侧自助接入前检查）。

    与 admin 同名端点同源：节点从服务端本地缓存下载，``ok=false`` 时向导应
    提示用户联系管理员到「资源管理 → 市场拉取代理」配置代理，让服务器自动
    下载节点包，而不是让节点直连 GitHub。
    """
    from server import node_release_sync

    return node_release_sync.download_status()


@team_router.post("/machines")
async def team_create_machine(
    body: CreateTeamMachineReq,
    request: Request,
    user: User = Depends(get_current_user),
    team_id: str = Depends(get_current_team_id),
) -> dict:
    """接入一台机器（用户侧自助）。**不再有分组**——机器直接归创建者。

    三种方式（见 ``nodes_service.create_machine``）：management=管理节点、
    cloud=平台自定义机器、own=导入自己的机器。管理节点也是节点，出现在
    机器列表里；它的详情页用「管理」tab 创建新机器。
    """
    mode = (body.mode or "own").strip()
    if mode not in ("management", "cloud", "own"):
        raise HTTPException(status_code=400, detail="mode 必须是 management / cloud / own")
    # cloud 指定 manager_id 时，校验该管理节点归调用者（防止建到别人机器名下）。
    if mode == "cloud" and body.manager_id:
        if await nodes_service.user_can_use_node(str(user.id), body.manager_id) is None:
            raise HTTPException(status_code=403, detail="无权在该管理节点下创建机器")
    return await _guard(
        nodes_service.create_machine(
            team_id=team_id,
            user_id=str(user.id),
            mode=mode,
            node_name=body.node_name,
            proxy_config_id=body.proxy_config_id or "",
            server_url=_node_server_url(request),
            manager_id=body.manager_id or "",
        )
    )


@team_router.post("/groups/{group_id}/management-nodes")
async def team_create_management_node(
    group_id: str,
    body: CreateExecutionNodeReq,
    request: Request,
    user: User = Depends(get_current_user),
    team_id: str = Depends(get_current_team_id),
) -> dict:
    """在分组下创建**管理节点**（用户侧自助）。

    用途：首页「接入自己的编辑器」的「创建隔离环境」路径——用户自己没有机器时，
    让平台起一个 docker 管理节点当运行位置（管理节点会再拉起执行节点）。

    归属隔离：新节点自动绑到该分组（GroupNode），而 ``list_my_nodes`` 只返回用户
    所属分组的节点，故「只能看到自己的」自然成立——别人的分组他不是成员。
    ``_owned_group`` 校验分组属于本 team，避免跨 team 建节点。
    """
    return await _guard(
        nodes_service.create_group_management_node(
            team_id, group_id,
            startup_method=body.startup_method or "docker",
            node_name=body.node_name,
            proxy_config_id=body.proxy_config_id,
            server_url=_node_server_url(request),
        )
    )


@team_router.post("/groups/{group_id}/execution-nodes")
async def team_create_execution_node(
    group_id: str,
    body: CreateExecutionNodeReq,
    request: Request,
    team_id: str = Depends(get_current_team_id),
) -> dict:
    """在分组下创建执行节点（用户侧自助），拨回地址由当前请求 origin 推导。"""
    return await _guard(
        nodes_service.create_group_execution_node(
            team_id, group_id,
            startup_method=body.startup_method,
            node_name=body.node_name,
            image=body.image,
            proxy_config_id=body.proxy_config_id,
            server_url=_node_server_url(request),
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
    """删除分组下的执行节点并记录 node.delete 审计（归属由 team+group 校验）。"""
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


# ── team self-service: execution-node runtime management ─────────────────────
#
# 删除/统一升级/编辑器升级/升级代理绑定原来只在管理端；这里按同样的服务层能力
# 开一条用户侧通道，权限口径与其他 team 节点路由一致（``user_can_use_node`` 派生
# 管理权），并统一加一道「仅执行节点」硬闸——管理节点在用户侧恒只读。


@team_router.get("/nodes/latest-release")
async def team_latest_node_release(user: User = Depends(get_current_user)) -> dict:
    """用户侧节点详情「运行时」tab 用：服务端缓存的节点发行版本摘要。

    全局只读信息（版本号/资产清单，不含任何凭据），登录即可读；节点级判定
    （该节点是否落后）由 ``GET /nodes/{node_id}`` 的 detail 接口给出。
    """
    import node_release_catalog

    latest = await node_release_catalog.get_latest_release()
    cov = node_release_catalog.coverage(latest)
    return {
        "version": str(latest.get("version") or ""),
        "version_notes": str(latest.get("version_notes") or ""),
        "release_tag": str(latest.get("release_tag") or ""),
        "updated_at": str(latest.get("updated_at") or ""),
        "stale": bool(latest.get("stale")),
        "coverage": cov,
        "assets": cov,
    }


@team_router.get("/nodes/{node_id}")
async def team_get_node_detail(node_id: str, user: User = Depends(get_current_user)) -> dict:
    """用户侧单节点详情 + 服务端算好的版本判定（与管理端 get_node_detail 同源）。

    详情弹框打开、升级/装编辑器后回调都调这里刷新；返回的 node 形状与管理端
    ``/admin/nodes/{id}`` 一致（role/is_passive/capabilities/connected/…）。
    """
    await _require_user_node(user, node_id)
    return await _guard(nodes_service.get_node_detail(node_id))


@team_router.get("/nodes/{node_id}/upgrade-defaults")
async def team_node_upgrade_defaults(
    node_id: str, user: User = Depends(get_current_user)
) -> dict:
    """该节点上次成功升级用的代理 id，供升级弹窗预选（空=直连）。"""
    row = await _require_user_node(user, node_id, execution_only=True)
    return {"last_proxy_id": str(row.get("last_proxy_config_id") or "")}


@team_router.get("/nodes/{node_id}/upgrade-status")
async def team_node_upgrade_status(
    node_id: str, user: User = Depends(get_current_user)
) -> dict:
    """用户侧升级进度轮询：与 POST /upgrade 同权（只读）。

    权限与下发动作一致（执行节点归属校验）——进度本身不敏感，但只有被授权
    操作该节点的用户才看得到它的运行状态。
    """
    await _require_user_node(user, node_id, execution_only=True)
    return await _guard(nodes_service.upgrade_status(node_id))


class TeamUpgradeNodeReq(BaseModel):
    proxy_config_id: str = ""


@team_router.post("/nodes/{node_id}/upgrade")
async def team_upgrade_node(
    node_id: str, body: TeamUpgradeNodeReq, user: User = Depends(get_current_user)
) -> dict:
    """用户侧统一升级执行节点：Runtime 热切换 + 节点程序替换，与管理端同口径。

    服务端按 version.json 选资产、经所选代理探测可达后下发；只提交
    ``proxy_config_id``，下载地址与校验和一律服务端解析。
    """
    await _require_user_node(user, node_id, execution_only=True)
    result = await _guard(
        nodes_service.upgrade_node(node_id, proxy_config_id=body.proxy_config_id or "")
    )
    await _audit_node_action(user, node_id, "node.upgrade", {"proxy_config_id": body.proxy_config_id or ""}, result)
    return result


@team_router.post("/nodes/{node_id}/editors/{editor}/upgrade")
async def team_upgrade_node_editor(
    node_id: str, editor: str, user: User = Depends(get_current_user)
) -> dict:
    """用户侧升级执行节点上一个已安装的编辑器 CLI 到最新版本。"""
    if editor not in SUPPORTED_EDITORS:
        raise HTTPException(status_code=400, detail="不支持该编辑器")
    await _require_user_node(user, node_id, execution_only=True)
    result = await _guard(nodes_service.manage_editor(node_id, editor, "upgrade"))
    await _audit_node_action(user, node_id, "node.editor_upgrade", {"editor": editor}, result)
    return result


@team_router.get("/nodes/{node_id}/proxy-config")
async def team_get_node_proxy_config(
    node_id: str, user: User = Depends(get_current_user)
) -> dict:
    """读取执行节点绑定的出口代理（proxy_config_id + 解析后的代理模式）。"""
    await _require_user_node(user, node_id, execution_only=True)
    return await _guard(nodes_service.get_node_proxy_config(node_id))


@team_router.put("/nodes/{node_id}/proxy-config")
async def team_update_node_proxy_config(
    node_id: str, body: NodeProxyConfigReq, user: User = Depends(get_current_user)
) -> dict:
    """更新执行节点绑定的出口代理并推送给该在线节点（空 id 即直连）。"""
    await _require_user_node(user, node_id, execution_only=True)
    result = await _guard(
        nodes_service.update_node_proxy_config(node_id, body.proxy_config_id or "")
    )
    await _audit_node_action(
        user, node_id, "node.proxy_config", {"proxy_config_id": body.proxy_config_id or ""}, result
    )
    return result


class RenameNodeReq(BaseModel):
    node_name: str


@team_router.put("/nodes/{node_id}")
async def team_rename_node(
    node_id: str, body: RenameNodeReq, user: User = Depends(get_current_user)
) -> dict:
    """改机器显示名（机器详情页顶部就地编辑用）。

    权限走 ``_require_user_node``（无 execution_only——改名是对「这台机器」的
    操作，不是运行时管理动作，任何该用户可见的节点都可改名）。
    """
    node_name = (body.node_name or "").strip()
    if not node_name:
        raise HTTPException(status_code=400, detail="机器名称不能为空")
    await _require_user_node(user, node_id)
    result = await _guard(nodes_service.rename_node(node_id, node_name))
    await _audit_node_action(user, node_id, "node.rename", {"node_name": node_name}, result)
    return result


@team_router.get("/nodes/{node_id}/children")
async def team_list_node_children(
    node_id: str, user: User = Depends(get_current_user)
) -> dict:
    """管理节点详情页「管理」tab：列出该管理节点名下的执行机器。

    仅管理节点可查；归属校验走 ``_require_user_node``（机器归创建者）。
    """
    await _require_user_node(user, node_id)
    return await _guard(nodes_service.manager_child_nodes(node_id))


@team_router.delete("/nodes/{node_id}")
async def team_delete_node(
    node_id: str, request: Request, user: User = Depends(get_current_user)
) -> dict:
    """删除机器（用户侧，**不区分节点类型**——执行节点和管理节点都能删）。

    pending（从未上线）→ 撤销入驻（未注册删记录）；其余状态 → 硬删除（记录从
    台账消失，并清理全部分组绑定/任务占用/shell 授权）。管理节点若名下还有执行
    节点，底层会拒（要先把子机器删掉/挪走），这是防误删的真实约束，不是权限限制。
    """
    row = await _require_user_node(user, node_id)
    # 管理节点名下还有机器时先给中文可操作提示（底层是 412 英文拒删）。
    role = str(row.get("role") or "").strip()
    if role in ("management", "passive_management"):
        children = await nodes_service.manager_child_nodes(node_id)
        if children:
            raise HTTPException(
                status_code=412,
                detail=f"该管理节点名下还有 {len(children)} 台机器，请先删除这些机器再删它",
            )
    if str(row.get("status") or "") == "pending":
        result = await _guard(nodes_service.revoke_onboard_node(node_id))
    else:
        result = await _guard(nodes_service.delete_node(node_id))
    ip, ua = client_meta(request)
    try:
        from .deps import resolve_team_id

        await team_users_service.record_audit(
            await resolve_team_id(str(user.id)),
            str(user.id),
            "node.delete",
            request={"node_id": node_id, "surface": "team"},
            response=result,
            source_ip=ip,
            user_agent=ua,
        )
    except Exception:  # noqa: BLE001 - 审计失败不能让已完成的删除报错
        pass
    return result


async def _audit_node_action(
    user: User, node_id: str, operation: str, request_payload: dict, response_payload: dict
) -> None:
    """节点运行时管理动作（升级/装编辑器/改代理）best-effort 审计。"""
    try:
        from .deps import resolve_team_id

        await team_users_service.record_audit(
            await resolve_team_id(str(user.id)),
            str(user.id),
            operation,
            request={"node_id": node_id, **request_payload},
            response=response_payload,
        )
    except Exception:  # noqa: BLE001
        return
