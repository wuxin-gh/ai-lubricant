"""Node orchestration routes — agent-compose nodes ↔ platform users.

Two surfaces, one service (:mod:`nodes_service`):

* **Admin (global)** ``/api/v1/admin/nodes*`` — drives the in-process NodeService
  control plane (list/onboard/approve/revoke) and owns node↔group bindings.
  Gated to platform admins (or the emergency admin token). These admin routes are
  the *sole* control entrypoint: the node server no longer exposes an
  unauthenticated HTTP control surface.
* **Team self-service** ``/api/v1/teams/*`` — a user acts on the machines they
  own (``NodeOwner``). 2026-11 分组退役后，节点可见性与权限都只认归属表。

If the node server is switched off (the emergency escape hatch), control-plane
calls raise ``NodeServerUnavailable`` which is surfaced as HTTP 503.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from .node_client import NodeServerUnavailable, RPCError
from .deps import client_meta, get_current_team_id, get_current_user
from .models import User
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
        logger.warning("[nodes] request failed: 节点服务未启用: {}", exc)
        raise HTTPException(status_code=503, detail=f"节点服务未启用：{exc}")
    except RPCError as exc:
        # In-process NodeService domain error (invalid_argument/not_found/…).
        # 4xx 是用户可自行纠正的操作错误（选错代理、节点不在线等），原样留痕：
        # 日志里只有「POST /xxx 400」时，排查只能靠复现反推（2026-11-08 实测）。
        # not_found 例外：升级进度接口被前端每 3s 轮询，「暂无进度」是常态而不是
        # 故障，记下来会刷爆日志。
        if exc.code == "not_found":
            pass
        elif _RPC_CODE_STATUS.get(exc.code, 400) < 500:
            logger.info("[nodes] request rejected ({}): {}", exc.code, exc.message)
        else:
            logger.warning("[nodes] request failed ({}): {}", exc.code, exc.message)
        raise HTTPException(status_code=_RPC_CODE_STATUS.get(exc.code, 400), detail=exc.message)
    except NodesServiceError as exc:
        # NodesServiceError 的形状是 reason + str(exc)（见 _raise_domain），不是
        # RPCError 的 code/message——别混用，否则这里自己抛 AttributeError。
        # not_found 同上：轮询常态，不记。
        if exc.reason != "not_found":
            logger.info("[nodes] request rejected ({}): {}", exc.reason, exc)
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
    """在该节点上安装一个受支持的编辑器 CLI（claude/codex/gemini/opencode）。

    异步受理：真实安装在后台任务跑（npm 安装/内置部署动辄数分钟，同步长请求
    会被网关 600s 掐断报假 503——2026-11 实测），进度经
    ``GET /nodes/{id}/editors/{editor}/install-status`` 轮询。
    """
    return await _guard(nodes_service.start_editor_install(node_id, editor))


@admin_router.get("/nodes/{node_id}/editors/{editor}/install-status")
async def admin_editor_install_status(
    node_id: str, editor: str, _: User = Depends(_require_admin)
) -> dict:
    """轮询一次编辑器/内置运行时的安装进度快照。"""
    return await _guard(nodes_service.editor_install_status(node_id, editor))


@admin_router.post("/nodes/{node_id}/editors/{editor}/uninstall")
async def admin_uninstall_node_editor(
    node_id: str, editor: str, request: Request, user: User = Depends(_require_admin)
) -> dict:
    """卸载该节点上的一个编辑器 CLI 或内置运行时（editor=lubricant）。

    占用守卫：该节点上还有绑定同 provider 的编辑器实例时返回 409（CLI 没了
    会话全起不来）。手动安装类编辑器（cursor/码道/QoderCN）节点侧拒绝并携带
    官方安装器提示。
    """
    result = await _guard(nodes_service.uninstall_editor(node_id, editor))
    await _audit_node_action(user, node_id, "node.editor_uninstall", {"editor": editor}, result)
    return result


@admin_router.post("/nodes/{node_id}/host-tools/{tool}/install")
async def admin_install_node_host_tool(
    node_id: str, tool: str, request: Request, _: User = Depends(_require_admin)
) -> dict:
    """在该节点上安装宿主级运行依赖。

    nodejs / python：异步受理（归档 ~60MB，同步请求会挂十几分钟再 500），进度经
    ``GET .../host-tools/{tool}/install-status`` 轮询；xcode 是检测/异步 job 型，
    仍走原同步入口（内部起 HostToolJob）。下载在节点上经其出口代理执行。
    """
    body: dict = {}
    try:
        parsed = await request.json()
        if isinstance(parsed, dict):
            body = parsed
    except Exception:
        body = {}
    if (tool or "").strip().lower() == "xcode":
        return await _guard(
            nodes_service.install_host_tool(
                node_id,
                tool,
                proxy_config_id=str(body.get("proxy_config_id") or ""),
            )
        )
    return await _guard(
        nodes_service.start_host_tool_install(
            node_id,
            tool,
            proxy_config_id=str(body.get("proxy_config_id") or ""),
        )
    )


@admin_router.get("/nodes/{node_id}/host-tools/{tool}/install-status")
async def admin_host_tool_install_status(
    node_id: str, tool: str, _: User = Depends(_require_admin)
) -> dict:
    """轮询宿主工具安装进度快照。"""
    return await _guard(nodes_service.host_tool_install_status(node_id, tool))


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

    status = await node_release_sync.download_status()
    status["manual"] = node_release_sync.manual_cache_state()
    return status


@admin_router.post("/nodes/release-cache/download")
async def admin_trigger_node_release_cache(_: User = Depends(_require_admin)) -> dict:
    """管理员点「立即缓存」：把市场最新版本下载到服务器本地。

    幂等：已有任务在跑则直接返回其状态。下载结果通过 GET /nodes/release-cache
    的 ``manual`` 字段轮询。
    """
    from server import node_release_sync

    return await node_release_sync.trigger_manual_cache()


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
            request_base_url=str(request.base_url).rstrip("/"),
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
            request_base_url=str(request.base_url).rstrip("/"),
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
            request_base_url=str(request.base_url).rstrip("/"),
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
    editor == "lubricant" 是内置运行时：走幂等部署编排（装托管 Python → 推
    服务文件 → venv → 后台拉起 → /healthz 确认），不是装 CLI。
    两者都是异步受理：真实安装在后台任务跑（动辄数分钟，同步长请求会被网关
    掐断），进度经 ``GET .../install-status`` 轮询。
    """
    if editor != "lubricant" and editor not in SUPPORTED_EDITORS:
        raise HTTPException(status_code=400, detail="不支持该编辑器")
    if await nodes_service.user_can_use_node(str(user.id), node_id) is None:
        raise HTTPException(status_code=403, detail="无权管理该节点")
    return await _guard(nodes_service.start_editor_install(node_id, editor))


@team_router.get("/nodes/{node_id}/editors/{editor}/install-status")
async def team_editor_install_status(
    node_id: str, editor: str, user: User = Depends(get_current_user)
) -> dict:
    """轮询一次编辑器/内置运行时的安装进度快照。"""
    if await nodes_service.user_can_use_node(str(user.id), node_id) is None:
        raise HTTPException(status_code=403, detail="无权管理该节点")
    return await _guard(nodes_service.editor_install_status(node_id, editor))


@team_router.post("/nodes/{node_id}/editors/{editor}/uninstall")
async def team_uninstall_node_editor(
    node_id: str, editor: str, request: Request, user: User = Depends(get_current_user)
) -> dict:
    """用户侧卸载执行节点上的一个编辑器 CLI 或内置运行时（editor=lubricant）。

    与升级同权限口径（``_require_user_node(execution_only=True)``）；占用守卫：
    该节点上还有绑定同 provider 的编辑器实例时返回 409。手动安装类编辑器
    （cursor/码道/QoderCN）节点侧拒绝并携带官方安装器提示。
    """
    if editor != "lubricant" and editor not in SUPPORTED_EDITORS:
        raise HTTPException(status_code=400, detail="不支持该编辑器")
    await _require_user_node(user, node_id, execution_only=True)
    result = await _guard(nodes_service.uninstall_editor(node_id, editor))
    await _audit_node_action(user, node_id, "node.editor_uninstall", {"editor": editor}, result)
    return result


@team_router.post("/nodes/{node_id}/host-tools/{tool}/install")
async def team_install_node_host_tool(
    node_id: str, tool: str, request: Request, user: User = Depends(get_current_user)
) -> dict:
    """成员侧同一安装能力：nodejs（Node.js/npm，编辑器与 runtime 的宿主）、
    python（托管解释器，内置运行时 venv 的前置）、adb（Android platform-tools，
    设备自动发现/接入的前提）与 xcode（macOS 构建环境，项目页「构建」打 WDA
    ipa 的工具链）——权限口径与编辑器安装一致。
    nodejs/python/adb 异步受理：归档 ~60MB，节点源站慢时同步请求会挂十几分钟
    再 500；进度经 ``GET .../host-tools/{tool}/install-status`` 轮询。
    xcode 与 admin 同款走异步 job 三件套（.xip 下载数十分钟，内部起
    HostToolJob，经 ``POST .../host-tools/xcode/jobs`` 返回 job_id 轮询）。"""
    if tool not in ("nodejs", "python", "adb", "xcode"):
        raise HTTPException(status_code=400, detail="不支持该宿主工具")
    if await nodes_service.user_can_use_node(str(user.id), node_id) is None:
        raise HTTPException(status_code=403, detail="无权管理该节点")
    if tool == "xcode":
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
    return await _guard(nodes_service.start_host_tool_install(node_id, tool))


@team_router.get("/nodes/{node_id}/host-tools/{tool}/install-status")
async def team_host_tool_install_status(
    node_id: str, tool: str, user: User = Depends(get_current_user)
) -> dict:
    """轮询宿主工具安装进度快照。"""
    if await nodes_service.user_can_use_node(str(user.id), node_id) is None:
        raise HTTPException(status_code=403, detail="无权管理该节点")
    return await _guard(nodes_service.host_tool_install_status(node_id, tool))


# ── 成员侧 Xcode 安装 job 三件套（与 admin 同一实现，权限口径 user_can_use_node） ──

@team_router.post("/nodes/{node_id}/host-tools/xcode/jobs")
async def team_start_node_xcode_install(
    node_id: str, request: Request, user: User = Depends(get_current_user)
) -> dict:
    """成员侧启动一次 Xcode 自动安装任务，立即返回 job_id（节点后台执行）。

    body 可选 target_version（"latest" 或显式版本号）与 proxy_config_id；
    进度用 GET .../jobs/{job_id} 轮询，取消用 POST cancel。"""
    if await nodes_service.user_can_use_node(str(user.id), node_id) is None:
        raise HTTPException(status_code=403, detail="无权管理该节点")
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


@team_router.get("/nodes/{node_id}/host-tools/xcode/jobs/{job_id}")
async def team_get_node_xcode_install(
    node_id: str, job_id: str, user: User = Depends(get_current_user)
) -> dict:
    """成员侧轮询 Xcode 安装任务快照（stage/percent/字节/日志尾/终态）。"""
    if await nodes_service.user_can_use_node(str(user.id), node_id) is None:
        raise HTTPException(status_code=403, detail="无权管理该节点")
    return await _guard(nodes_service.get_xcode_install_job(node_id, job_id))


@team_router.post("/nodes/{node_id}/host-tools/xcode/jobs/{job_id}/cancel")
async def team_cancel_node_xcode_install(
    node_id: str, job_id: str, user: User = Depends(get_current_user)
) -> dict:
    """成员侧请求取消运行中的 Xcode 安装任务（节点在阶段边界协作取消）。"""
    if await nodes_service.user_can_use_node(str(user.id), node_id) is None:
        raise HTTPException(status_code=403, detail="无权管理该节点")
    return await _guard(nodes_service.cancel_xcode_install_job(node_id, job_id))


@team_router.post("/nodes/{node_id}/refresh-labels")
async def team_refresh_node_labels(
    node_id: str, user: User = Depends(get_current_user)
) -> dict:
    """成员侧刷新节点能力标签（与 admin 同一实现、同一守卫链）。

    iOS usbmuxd / adb 等设备环境组件在节点详情「检测」时用它：节点立即重探
    并回报最新标签，无需重启节点进程、不用等 10 分钟周期能力上报。
    """
    if await nodes_service.user_can_use_node(str(user.id), node_id) is None:
        raise HTTPException(status_code=403, detail="无权管理该节点")
    return await _guard(nodes_service.refresh_node_labels(node_id))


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

    status = await node_release_sync.download_status()
    status["manual"] = node_release_sync.manual_cache_state()
    return status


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


# ── Android 设备（机器详情「Android 设备」Tab）──────────────────────────────
#
# 节点 androidhost 每 30s 用 `adb devices -l` 枚举 USB/网络设备并上报 inventory
# （serial/model/present/tcpip/初始化阶段与进度/最近错误/认领态）。这里把它连同
# 节点级诊断（是否装了 adb、枚举错误）一起给前端——用户排查「USB 插没插到节点」的
# 唯一入口就是这张表。


async def _latest_android_apk() -> dict:
    """市场最新 Android 控制 App 的三要素（url/sha256/size/version），供节点重装。

    与 ``/mcp/device-control/apk/latest``（节点「发现即装」的目录端点）同源，只读
    内存快照；没有 Android 资产时 409（节点侧同样会报 apk_unresolved）。
    """
    import device_control_release_catalog as dcrc

    snapshot = await dcrc.get_latest_release()
    asset = dcrc.select_android_asset(snapshot) or {}
    url = str(asset.get("download_url") or "").strip()
    if not url:
        raise HTTPException(status_code=409, detail="市场还没有发布 Android 控制 App 版本，无法重连")
    digest = str(asset.get("digest") or asset.get("sha256") or "")
    if digest.lower().startswith("sha256:"):
        digest = digest[len("sha256:"):]
    return {
        "url": url,
        "sha256": digest,
        "size": int(asset.get("size_bytes") or 0),
        "version": str(snapshot.get("version") or asset.get("version") or ""),
    }


@team_router.get("/nodes/{node_id}/android-devices")
async def team_node_android_devices(
    node_id: str, user: User = Depends(get_current_user)
) -> dict:
    """机器详情「Android 设备」Tab：节点 adb devices 的真实情况。

    返回节点诊断（adb_available/adb_version/enumerate_error/reported_at）与设备
    清单。节点没装 adb、控制面不可用、节点离线都不报 500——Tab 要能把「为什么
    看不到设备」讲清楚（这也是本 Tab 存在的理由）。
    """
    row = await _require_user_node(user, node_id)
    caps = row.get("capabilities") or {}
    adb_available = str(caps.get("android_mgmt") or "").strip().lower() == "true"
    base: dict = {
        "node_id": node_id,
        "adb_available": adb_available,
        "adb_version": str(caps.get("adb_version") or ""),
        "devices": [],
        "enumerate_error": "",
        "reported_at": "",
        "snapshot_revision": 0,
        "error": "",
    }
    if not adb_available:
        # 常见原因：节点启动时就没有 adb，host-tools 装完后刷新标签即可自举
        # （节点侧 androidhost.LazyFrameHandler 会在下一帧重试构造）。
        base["error"] = "节点未安装 adb：先在「机器信息」安装 adb 宿主工具并刷新标签"
        return base
    from .node_client import get_node_client

    try:
        inv = await get_node_client().get_android_devices(node_id)
    except NodeServerUnavailable as exc:
        base["error"] = f"节点控制面不可用：{exc}"
        return base
    except RPCError as exc:
        base["error"] = str(exc)
        return base
    if isinstance(inv, dict):
        base.update(
            {
                "devices": inv.get("devices") or [],
                "enumerate_error": str(inv.get("enumerate_error") or ""),
                "reported_at": str(inv.get("reported_at") or ""),
                "snapshot_revision": int(inv.get("snapshot_revision") or 0),
            }
        )
    return base


@team_router.post("/nodes/{node_id}/android-devices/{serial}/reconnect")
async def team_node_android_reconnect(
    node_id: str, serial: str, user: User = Depends(get_current_user)
) -> dict:
    """对一台 Android 设备重跑节点初始化流水线（PREPARE，幂等）。

    节点侧 PREPARE = 探测 → 按需装/更新控制 App → 启动 → `adb tcpip 5555` →
    连接；这就是界面上「重连」按钮的语义（同时覆盖 USB 掉线、tcpip 丢失、APK
    版本落后三种常见故障）。APK 三要素由服务端从市场快照解析，调用方不传。
    """
    await _require_user_node(user, node_id, execution_only=True)
    serial = (serial or "").strip()
    if not serial:
        raise HTTPException(status_code=400, detail="serial 不能为空")
    apk = await _latest_android_apk()
    from .node_client import get_node_client

    try:
        res = await get_node_client().android_start_job(
            node_id,
            serial,
            "prepare",
            apk_url=apk["url"],
            apk_sha256=apk["sha256"],
            apk_size_bytes=apk["size"],
            apk_version=apk["version"],
        )
    except (NodeServerUnavailable, RPCError) as exc:
        raise HTTPException(status_code=409, detail=f"重连下发失败：{exc}") from exc
    return {
        "accepted": True,
        "serial": serial,
        "job_id": str((res or {}).get("job_id") or ""),
    }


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


@team_router.post("/nodes/{node_id}/credential/reset")
async def team_reset_node_credential(
    node_id: str, request: Request, user: User = Depends(get_current_user)
) -> dict:
    """用户侧重置执行节点密钥（同一 node_id，不重新入驻）。

    生成新 TOTP secret、用当前主密钥封存覆盖旧值，并**立即踢掉在线连接**
    （旧连接=持有作废凭证）。操作者须在机器上执行 `config set-credentials`
    并重启节点。响应里的新 secret 只此一次可见——审计只记 node_id/断线，
    **绝不落 secret**。

    权限：与删除/升级/编辑器同一闸（``user_can_use_node`` + 仅执行节点）。
    主密钥轮换后老凭证解不开时（``wrong master key``），这正是免重入驻的修复入口。
    """
    await _require_user_node(user, node_id, execution_only=True)
    result = await _guard(
        nodes_service.reset_node_credential(
            node_id, server_url=_node_server_url(request)
        )
    )
    await _audit_node_action(
        user,
        node_id,
        "node.credential.reset",
        {},
        # 审计只记脱敏信息：secret 绝不进审计表。
        {"node_id": node_id, "disconnected": bool(result.get("disconnected"))},
    )
    return result


@team_router.post("/nodes/{node_id}/upgrade")
async def team_upgrade_node(
    node_id: str, body: TeamUpgradeNodeReq, request: Request, user: User = Depends(get_current_user)
) -> dict:
    """用户侧统一升级执行节点：Runtime 热切换 + 节点程序替换，与管理端同口径。

    服务端按 version.json 选资产、经所选代理探测可达后下发；只提交
    ``proxy_config_id``，下载地址与校验和一律服务端解析。
    """
    await _require_user_node(user, node_id, execution_only=True)
    result = await _guard(
        nodes_service.upgrade_node(
            node_id,
            proxy_config_id=body.proxy_config_id or "",
            request_base_url=str(request.base_url).rstrip("/"),
        )
    )
    await _audit_node_action(user, node_id, "node.upgrade", {"proxy_config_id": body.proxy_config_id or ""}, result)
    return result


@team_router.post("/nodes/{node_id}/editors/{editor}/upgrade")
async def team_upgrade_node_editor(
    node_id: str, editor: str, user: User = Depends(get_current_user)
) -> dict:
    """用户侧升级执行节点上一个已安装的编辑器 CLI 到最新版本。

    ``lubricant``（内置运行时）同样放行：它的 upgrade 是幂等强制重部署
    （停旧进程 → 重推服务文件 → 重启），是服务端代码更新后让节点侧运行时
    收敛的唯一入口——与 install 排他会把自己的更新通道堵死。
    """
    if editor != "lubricant" and editor not in SUPPORTED_EDITORS:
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
