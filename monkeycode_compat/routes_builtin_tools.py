"""C-side 内置工具路由（``/api/v1/users/builtin-tools``）。

内置工具（CDP 浏览器 / 邮箱账户 / 未来同类）是「用户拥有实例 + 面向使用方的
token」的能力，与外部 MCP 市场分开管理。本路由让 C 端用户管理自己拥有的实例、
签发/分享/禁用 token、维护实例明细（CDP 客户端 / 邮箱账户等）。

鉴权：全部走 ``get_current_user``（C 端 session），并严格按 ``owner_user_id ==
当前用户`` 隔离——用户只能看/改自己的实例，绝不跨用户。token 明文只在签发/轮换时
一次性返回（存储只留哈希）。

Storage only —— 不触碰模型请求主链路。数据层复用 ``builtin_tool_store``。
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from .deps import get_current_user
from .models import User

router = APIRouter(prefix="/api/v1/users/builtin-tools", tags=["monkeycode-builtin-tools"])


# ── 请求体 ─────────────────────────────────────────────────────────────────────


class CreateInstanceReq(BaseModel):
    tool_kind: str            # 'cdp' | 'mail'
    name: str
    enabled: bool = True


class UpdateInstanceReq(BaseModel):
    name: str | None = None
    enabled: bool | None = None


class IssueTokenReq(BaseModel):
    target_type: str          # 'agent' | 'node' | 'user' | 'external'
    target_id: str | None = None
    display_token: bool = False
    expires_at: datetime | None = None


class CreateCdpClientReq(BaseModel):
    name: str


class CreateMailAccountReq(BaseModel):
    display_name: str
    mailbox_type: str = "TempMail"
    base_url: str | None = None
    username: str | None = None
    password: str | None = None
    secret_key: str | None = None
    enabled: bool = True


class CreateMailAddressReq(BaseModel):
    address: str
    source_address: str | None = None


class MailQueryReq(BaseModel):
    address: str | None = None
    keyword: str | None = None
    limit: int = 20
    offset: int = 0


class SetTokenStatusReq(BaseModel):
    status: str               # 'active' | 'disabled'


class CreateDetailReq(BaseModel):
    detail_type: str          # 'cdp_client' | 'mail_account' | 'mail_address' | 'device'
    data: dict[str, Any] = {}


class UpdateDetailReq(BaseModel):
    data: dict[str, Any] = {}
    expected_revision: int | None = None


# ── owner 校验：实例必须属于当前用户 ─────────────────────────────────────────────


async def _owned_instance(instance_id: int, user: User) -> dict:
    """取实例并校验归属；不存在或不属于当前用户都当 404（不泄露他人实例的存在）。"""
    import builtin_tool_store as store

    inst = await store.get_instance(instance_id)
    if inst is None or str(inst.get("owner_user_id")) != str(user.id):
        raise HTTPException(status_code=404, detail="实例不存在")
    return inst


# ── 运行时重下发：用户改了 CDP/邮箱数据后，把新快照推给活着的插件 ─────────────────
#
# 用户侧 create/rotate/revoke/账户配置只写 DB 明细行，运行中的 cdp-bridge driver /
# mail 插件不会自动感知（它们的配置只在 admin reload 时刷新）。因此这里在写操作后
# 同进程调 resync_builtin_service，把最新 builtin_tool_* 数据投影成连接层输入并原地
# 下发（driver.apply_clients / 插件 ctx.resources）。失败不阻断写操作，只记日志——
# 数据已落库，最坏是下次 admin reload 或重启后生效。


async def _resync_builtin(name: str) -> None:
    from mcp_runtime.configuration import resync_builtin_service

    try:
        await resync_builtin_service(name)
    except Exception:
        from loguru import logger

        logger.warning(f"[builtin-tools] resync '{name}' 运行时下发失败（数据已落库，稍后可 reload 生效）")


async def _resync_cdp() -> None:
    await _resync_builtin("cdp-bridge")


async def _resync_mail() -> None:
    await _resync_builtin("mail")


async def _resync_for_detail_type(detail_type: str) -> None:
    """按明细类型把对应内置服务的最新配置重下发给运行时。"""
    if detail_type == "cdp_client":
        await _resync_cdp()
    elif detail_type in ("mail_account", "mail_address"):
        await _resync_mail()
    elif detail_type == "device":
        await _resync_builtin("device-control")


# ── 实例 CRUD ────────────────────────────────────────────────────────────────


@router.get("/instances")
async def list_instances(
    tool_kind: str | None = None, user: User = Depends(get_current_user)
) -> dict:
    import builtin_tool_store as store

    rows = await store.list_instances(tool_kind=tool_kind, owner_user_id=str(user.id))
    return {"instances": rows}


@router.post("/instances")
async def create_instance(body: CreateInstanceReq, user: User = Depends(get_current_user)) -> dict:
    import builtin_tool_store as store

    if body.tool_kind not in ("cdp", "mail", "device"):
        raise HTTPException(status_code=400, detail="不支持的工具类型")
    return await store.create_instance(
        tool_kind=body.tool_kind, owner_user_id=str(user.id),
        name=body.name, enabled=body.enabled,
    )


@router.get("/instances/{instance_id}")
async def get_instance(instance_id: int, user: User = Depends(get_current_user)) -> dict:
    return await _owned_instance(instance_id, user)


@router.put("/instances/{instance_id}")
async def update_instance(
    instance_id: int, body: UpdateInstanceReq, user: User = Depends(get_current_user)
) -> dict:
    import builtin_tool_store as store

    await _owned_instance(instance_id, user)
    patch = body.model_dump(exclude_none=True)
    row = await store.update_instance(instance_id, patch)
    if row is None:
        raise HTTPException(status_code=404, detail="实例不存在")
    return row


@router.delete("/instances/{instance_id}")
async def delete_instance(instance_id: int, user: User = Depends(get_current_user)) -> dict:
    import builtin_tool_store as store

    await _owned_instance(instance_id, user)
    deleted = await store.delete_instance(instance_id)
    return {"deleted": deleted}


# ── token 签发 / 列表 / 禁用启用 / 删除 ──────────────────────────────────────────


@router.get("/instances/{instance_id}/tokens")
async def list_tokens(instance_id: int, user: User = Depends(get_current_user)) -> dict:
    import builtin_tool_store as store

    await _owned_instance(instance_id, user)
    rows = await store.list_tokens(instance_id=instance_id)
    return {"tokens": rows}


@router.post("/instances/{instance_id}/tokens")
async def issue_token(
    instance_id: int, body: IssueTokenReq, user: User = Depends(get_current_user)
) -> dict:
    """签发一个绑定到本实例的 token。明文只此一次返回。

    分享外部（target_type=external）用 display_token=True，owner 可复制明文；
    自用（agent/node/user）建议 display_token=False。
    """
    import builtin_tool_store as store

    inst = await _owned_instance(instance_id, user)
    if body.target_type not in ("agent", "node", "user", "external"):
        raise HTTPException(status_code=400, detail="不支持的 token 目标类型")
    target_id = body.target_id
    # 外部 MCP token 要真正可用，必须能定位到本实例下的可操作对象：
    # - CDP：一个实例可有多个浏览器客户端，外部 token 必须指定驱动哪个客户端
    #   （target_id = cdp_client 明细 id，且属于本实例、已启用、有连接 token）。
    # - 邮箱：外部 token 只绑实例即可（一个实例一个账户），但实例得先配好账户，
    #   否则签发出来的 token 连不上任何邮箱。
    if body.target_type == "external":
        tool_kind = str(inst.get("tool_kind") or "")
        if tool_kind == "cdp":
            client = await _validated_cdp_client(instance_id, target_id)
            target_id = str(client["id"])
        elif tool_kind == "mail":
            details = await store.list_details(instance_id, "mail_account")
            if not any(d.get("enabled", True) for d in details):
                raise HTTPException(status_code=400, detail="请先为该邮箱实例配置账户，再对外开放")
            target_id = None  # 邮箱外部 token 只绑实例，不接受伪造的客户端目标
    expires_at = body.expires_at
    if expires_at is not None and expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    row, token = await store.issue_token(
        body.target_type, target_id,
        instance_id=instance_id,
        display_token=body.display_token,
        expires_at=expires_at,
    )
    # 明文只此一次返回；后续列表只给 hint。
    return {"token": row, "plaintext": token}


@router.post("/tokens/{token_id}/rotate")
async def rotate_token(token_id: int, user: User = Depends(get_current_user)) -> dict:
    """轮换 token：旧明文立即失效，返回新明文。仅限本人实例的 token。"""
    import builtin_tool_store as store

    await _owned_token(token_id, user)
    row, token = await store.rotate_token(token_id)
    return {"token": row, "plaintext": token}


@router.put("/tokens/{token_id}/status")
async def set_token_status(
    token_id: int, body: SetTokenStatusReq, user: User = Depends(get_current_user)
) -> dict:
    import builtin_tool_store as store

    await _owned_token(token_id, user)
    if body.status not in ("active", "disabled"):
        raise HTTPException(status_code=400, detail="不支持的 token 状态")
    row = await store.set_token_status(token_id, body.status)
    if row is None:
        raise HTTPException(status_code=404, detail="token 不存在")
    return row


@router.delete("/tokens/{token_id}")
async def delete_token(token_id: int, user: User = Depends(get_current_user)) -> dict:
    import builtin_tool_store as store

    await _owned_token(token_id, user)
    deleted = await store.delete_token(token_id)
    return {"deleted": deleted}


async def _owned_token(token_id: int, user: User) -> dict:
    """校验 token 属于当前用户拥有的实例。绑外部服务/身份 token（无实例）不归用户管。"""
    import builtin_tool_store as store
    from db import PostgresClient

    if not PostgresClient.pool:
        raise HTTPException(status_code=503, detail="Database not available")
    async with PostgresClient.pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT * FROM builtin_tool_tokens WHERE id=$1", int(token_id)
        )
    if row is None or row["instance_id"] is None:
        raise HTTPException(status_code=404, detail="token 不存在")
    await _owned_instance(int(row["instance_id"]), user)
    return dict(row)


# ── 实例明细（CDP 客户端 / 邮箱账户 / 邮箱地址） ──────────────────────────────────


@router.get("/instances/{instance_id}/details")
async def list_details(
    instance_id: int, detail_type: str | None = None, user: User = Depends(get_current_user)
) -> dict:
    import builtin_tool_store as store

    await _owned_instance(instance_id, user)
    rows = await store.list_details(instance_id, detail_type)
    return {"details": rows}


@router.post("/instances/{instance_id}/details")
async def create_detail(
    instance_id: int, body: CreateDetailReq, user: User = Depends(get_current_user)
) -> dict:
    import builtin_tool_store as store

    await _owned_instance(instance_id, user)
    if body.detail_type not in ("cdp_client", "mail_account", "mail_address", "device"):
        raise HTTPException(status_code=400, detail="不支持的明细类型")
    row = await store.create_detail(instance_id, body.detail_type, body.data)
    await _resync_for_detail_type(body.detail_type)
    return row


@router.put("/details/{detail_id}")
async def update_detail(
    detail_id: int, body: UpdateDetailReq, user: User = Depends(get_current_user)
) -> dict:
    import builtin_tool_store as store

    existing = await _owned_detail(detail_id, user)
    try:
        row = await store.update_detail(
            detail_id, body.data, expected_revision=body.expected_revision
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if row is None:
        raise HTTPException(status_code=404, detail="明细不存在")
    await _resync_for_detail_type(str(existing.get("detail_type") or ""))
    return row


@router.delete("/details/{detail_id}")
async def delete_detail(detail_id: int, user: User = Depends(get_current_user)) -> dict:
    import builtin_tool_store as store

    existing = await _owned_detail(detail_id, user)
    deleted = await store.delete_detail(detail_id)
    await _resync_for_detail_type(str(existing.get("detail_type") or ""))
    return {"deleted": deleted}


# ── CDP 客户端连接 token（存 cdp_client 明细行，给浏览器扩展连 WS 用） ──────────────


@router.post("/instances/{instance_id}/cdp-clients")
async def create_cdp_client(
    instance_id: int, body: CreateCdpClientReq, user: User = Depends(get_current_user)
) -> dict:
    """在浏览器实例下建一个客户端（=一个浏览器）并签发连接 token。明文只此一次返回。

    连接 token 给 Chrome 扩展 WS 首帧 auth protocol 2 用；DB 只存 token_hash。
    client_id = cdp_client 明细行 id。
    """
    import builtin_tool_store as store

    await _owned_instance(instance_id, user)
    detail, token = await store.create_cdp_client(instance_id, body.name)
    await _resync_cdp()
    return {"client": detail, "token": token}


@router.post("/details/{detail_id}/rotate-cdp-token")
async def rotate_cdp_token(detail_id: int, user: User = Depends(get_current_user)) -> dict:
    """轮换某 CDP 客户端的连接 token；旧明文立即失效。"""
    import builtin_tool_store as store

    await _owned_detail(detail_id, user)
    try:
        detail, token = await store.rotate_cdp_token(detail_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail="明细不存在") from exc
    await _resync_cdp()
    return {"client": detail, "token": token}


@router.post("/details/{detail_id}/revoke-cdp-token")
async def revoke_cdp_token(detail_id: int, user: User = Depends(get_current_user)) -> dict:
    """撤销某 CDP 客户端：清连接 token 并停用。"""
    import builtin_tool_store as store

    await _owned_detail(detail_id, user)
    detail = await store.revoke_cdp_token(detail_id)
    if detail is None:
        raise HTTPException(status_code=404, detail="明细不存在")
    await _resync_cdp()
    return {"client": detail}


# ── 外部 MCP 接入说明（SSE 地址 + tools/schema + 配置模板） ──────────────────────


_BUILTIN_MCP_SERVICE_NAMES = {"cdp": "cdp-bridge", "mail": "mail", "device": "device-control"}


@router.get("/mcp-integration/{tool_kind}")
async def mcp_integration_metadata(
    tool_kind: str, user: User = Depends(get_current_user)
) -> dict:
    """返回用户侧外部 MCP 接入说明（不返回明文 token 或管理员 MCP 用户）。

    ``cdp`` 与 ``mail`` 是内置工具实例对应的两个 MCP service。这里返回的地址是
    MCP SSE endpoint；CDP 扩展使用的 ``/session`` WebSocket 仍由 connection-info
    单独返回，避免把两种协议混成一个"接入地址"。实例/客户端/邮箱列表继续由已有
    owner-scoped endpoints 提供。
    """
    import mcp_plugin_store
    from mcp_runtime.configuration import _manifest_for_service
    from mcp_runtime.sse_gateway import _tools_for_service

    service_name = _BUILTIN_MCP_SERVICE_NAMES.get(str(tool_kind).lower())
    if service_name is None:
        raise HTTPException(status_code=400, detail="不支持的内置工具类型")
    service = await mcp_plugin_store.get_service_by_name(service_name)
    if service is None:
        raise HTTPException(status_code=404, detail="内置 MCP 服务不存在")

    from mcp.api import _runtime_public_base

    base = _runtime_public_base()
    sse_url = f"{base}/mcp/{service_name}/sse"
    token_url = f"{sse_url}?token=<TOKEN>"
    try:
        tools = _tools_for_service(service_name)
    except Exception:
        # runtime 尚未加载时仍返回地址/manifest，前端可显示"服务未加载"；不因查看说明报错。
        tools = []
    manifest = _manifest_for_service(service)
    config = manifest.get("config") or {}
    resources = config.get("resources") or {}
    actions = config.get("actions") or {}
    views = config.get("views") or {}
    return {
        "tool_kind": tool_kind,
        "service_name": service_name,
        "display_name": service.get("display_name") or manifest.get("display_name") or service_name,
        "description": service.get("description") or manifest.get("description") or "",
        "transport": "sse",
        "sse_url": sse_url,
        "token_url": token_url,
        "config_template": {
            "mcpServers": {
                service_name: {"url": token_url, "transport": "sse"},
            },
        },
        "tools": tools,
        "resources": [
            {
                "name": name,
                "title": definition.get("title") or name,
                "cardinality": definition.get("cardinality"),
                "capabilities": definition.get("capabilities") or [],
                "ui": definition.get("ui") or {},
            }
            for name, definition in resources.items()
        ],
        "actions": [
            {
                "name": name,
                "title": definition.get("title") or name,
                "inputSchema": definition.get("inputSchema") or {},
                "ui": definition.get("ui") or {},
            }
            for name, definition in actions.items()
        ],
        "views": [
            {
                "name": name,
                "title": definition.get("title") or name,
                "ui": definition.get("ui") or {},
            }
            for name, definition in views.items()
        ],
        "runtime_status": service.get("runtime_status"),
        "enabled": bool(service.get("enabled", True)),
    }


@router.get("/cdp/connection-info")
async def cdp_connection_info(user: User = Depends(get_current_user)) -> dict:
    """返回 CDP 浏览器扩展要用的连接信息：桥接 WS 地址 + 扩展下载地址。

    这是 admin 端 ``/mcp/runtime/services/{id}/client-config`` 的用户侧只读切片——
    只暴露连不上浏览器就没法用的那几项（WS 地址、扩展 zip 下载），不含任何 admin
    能力（不返回 SSE token 模板/用户列表等）。host/port 来自 MCP Runtime 配置。
    """
    from mcp.api import _runtime_public_base

    base = _runtime_public_base()  # http://{display_host}:{port}
    ws_base = base.replace("http://", "ws://", 1).replace("https://", "wss://", 1)
    ws_session_url = f"{ws_base}/mcp/cdp-bridge/session"
    # 扩展 zip 下载端点无需鉴权，前端可直接用（见 mcp/api.py 的 assets 路由）。
    extension_download_url = "/mcp/services/cdp-bridge/assets/chrome-extension/download"
    return {
        "ws_session_url": ws_session_url,
        "extension_download_url": extension_download_url,
        "extension_file_name": "cdp-bridge-extension.zip",
    }


@router.get("/instances/{instance_id}/cdp-sessions")
async def cdp_instance_sessions(
    instance_id: int, user: User = Depends(get_current_user)
) -> dict:
    """返回该 CDP 实例下各客户端的实时浏览器会话（只读，按 owner 隔离）。

    直接读 cdp-bridge driver 的内存快照（``snapshot_contexts``，context_id =
    client_id = cdp_client 明细 id），只保留属于本实例客户端的 context。driver 未
    初始化 / cdp-bridge 未加载时返回空列表（不报错，前端显示「暂无连接」）。
    """
    import builtin_tool_store as store

    await _owned_instance(instance_id, user)
    # 本实例名下的 cdp_client 明细 id 集合（client_id = 明细 id）。
    details = await store.list_details(instance_id, "cdp_client")
    owned_ids = {str(d["id"]) for d in details}

    try:
        from mcp_builtin.cdp_bridge import server as cdp_server

        driver = cdp_server.driver
    except Exception:
        driver = None
    if driver is None:
        return {"contexts": []}

    try:
        contexts = driver.snapshot_contexts()
    except Exception:
        contexts = []
    # 只保留本实例客户端的 context（context_id / clients[].client_id = 明细 id）。
    filtered: list[dict] = []
    for ctx in contexts or []:
        clients = [c for c in (ctx.get("clients") or []) if str(c.get("client_id")) in owned_ids]
        if str(ctx.get("context_id")) in owned_ids or clients:
            filtered.append({**ctx, "clients": clients})
    return {"contexts": filtered}


# ── 邮箱：账户 + 转发别名（mail_account / mail_address 明细便捷端点） ──────────────


@router.post("/instances/{instance_id}/mail-accounts")
async def create_mail_account(
    instance_id: int, body: CreateMailAccountReq, user: User = Depends(get_current_user)
) -> dict:
    """在邮箱实例下建一个邮箱账户（含 secret password/secret_key）。"""
    import builtin_tool_store as store

    await _owned_instance(instance_id, user)
    value = body.model_dump(exclude_none=True)
    row = await store.create_detail(instance_id, "mail_account", value)
    await _resync_mail()
    return row


@router.post("/instances/{instance_id}/mail-addresses")
async def create_mail_address(
    instance_id: int, body: CreateMailAddressReq, user: User = Depends(get_current_user)
) -> dict:
    """给某邮箱实例加一条转发别名地址。"""
    import builtin_tool_store as store

    await _owned_instance(instance_id, user)
    row = await store.create_detail(instance_id, "mail_address", body.model_dump(exclude_none=True))
    await _resync_mail()
    return row


@router.post("/instances/{instance_id}/mail-query")
async def mail_query(
    instance_id: int, body: MailQueryReq, user: User = Depends(get_current_user)
) -> dict:
    """实时查询本邮箱实例的当前邮件（owner 隔离）。

    这是旧市场 admin 端 ``query_messages`` action 的用户侧对应：只查当前用户自己
    拥有的邮箱实例，账户 secret 从 ``builtin_tool_details`` 取真值，逻辑复用
    ``builtin_tool_store.mail_query_for_instance``（照抄邮件插件的地址解析）。
    """
    import builtin_tool_store as store

    await _owned_instance(instance_id, user)
    try:
        return await store.mail_query_for_instance(
            instance_id,
            address=body.address or "",
            keyword=body.keyword or "",
            limit=body.limit,
            offset=body.offset,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


async def _owned_detail(detail_id: int, user: User) -> dict:
    """校验 detail 属于当前用户拥有的实例。"""
    import builtin_tool_store as store

    detail = await store.get_detail(detail_id)
    if detail is None:
        raise HTTPException(status_code=404, detail="明细不存在")
    await _owned_instance(int(detail["instance_id"]), user)
    return detail


async def _validated_cdp_client(instance_id: int, target_id: str | None) -> dict:
    """校验外部 CDP token 指定的 cdp_client：属于本实例、已启用、有连接 token。

    一个 CDP 实例可有多个浏览器客户端，外部 MCP token 必须明确驱动哪个，否则运行时
    无从选择。这里要求 target_id = 本实例下某个 enabled 且已连过（有 token_hash）的
    cdp_client 明细 id；不满足按 400 拒绝签发。
    """
    import builtin_tool_store as store

    if not target_id or not str(target_id).isdigit():
        raise HTTPException(status_code=400, detail="请选择要对外开放的浏览器客户端")
    detail = await store.get_detail(int(target_id))
    if (
        detail is None
        or detail.get("detail_type") != "cdp_client"
        or int(detail.get("instance_id") or -1) != int(instance_id)
    ):
        raise HTTPException(status_code=400, detail="所选浏览器客户端不属于该实例")
    if not detail.get("enabled", True) or not detail.get("token_hash"):
        raise HTTPException(status_code=400, detail="所选浏览器客户端未启用或尚未创建连接 token")
    return detail


# ── device-control：配对码 + 在线态 + 解除配对 ──────────────────────────────


class MintPairingCodeReq(BaseModel):
    label: str = ""


@router.post("/instances/{instance_id}/pairing-codes")
async def mint_pairing_code(
    instance_id: int, body: MintPairingCodeReq, user: User = Depends(get_current_user)
) -> dict:
    """为该设备实例生成一个一次性配对码（10 分钟 TTL）。明文只此一次返回。

    配对码写 Redis（多 worker 共享，单次使用由 GETDEL 保证）；明文不落库、不落 Redis，
    只在本次响应返回。用户在 App 里输入后完成配对，拿到长期设备 token。
    """
    from mcp_builtin.device_control import store as dc_store

    inst = await _owned_instance(instance_id, user)
    if str(inst.get("tool_kind") or "") != "device":
        raise HTTPException(status_code=400, detail="该实例不是设备控制实例")
    try:
        code, ttl = await dc_store.mint_pairing_code(instance_id, body.label)
    except dc_store.RedisUnavailableError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return {"code": code, "ttl": ttl}


@router.get("/instances/{instance_id}/devices")
async def list_instance_devices(
    instance_id: int, user: User = Depends(get_current_user)
) -> dict:
    """列出本设备实例下的设备（含在线态），按 owner 隔离。

    设备明细（device_id、token_hint、device_info）来自 builtin_tool_details；
    在线态来自 device-control driver 的内存快照（未加载时 offline=False 兜底）。

    两种设备形态并存：普通设备（安卓 App / 无节点的独立 host）只有设备信息；
    节点托管设备（node-ios）在 register 帧的 device_info 里带 node_id，这里据此
    join 出宿主节点的版本/在线/可升级，前端按 ``node`` 字段是否存在分别渲染。
    node_id 只在**活连接**的内存快照里（持久化的 device_info 只在配对时写一次），
    所以离线的节点托管设备暂时看不到节点信息。
    """
    import builtin_tool_store as store

    await _owned_instance(instance_id, user)
    details = await store.list_details(instance_id, "device")

    try:
        from mcp_builtin.device_control import driver as dc_driver
        driver = dc_driver.get_driver()
    except Exception:
        driver = None
    live_by_device_id: dict[str, dict] = {}
    if driver is not None:
        try:
            for row in driver.snapshot_devices():
                live_by_device_id[str(row.get("device_id") or "")] = row
        except Exception:
            live_by_device_id = {}

    node_by_id = await _hosting_nodes(live_by_device_id.values())

    devices = []
    for d in details:
        device_id = str(d.get("device_id") or "")
        live = live_by_device_id.get(device_id) or {}
        row = {
            "detail_id": d.get("id"),
            "device_id": device_id,
            "name": d.get("name") or "",
            "enabled": bool(d.get("enabled", True)),
            "token_hint": d.get("token_hint") or "",
            "device_info": d.get("device_info") or {},
            "online": bool(live),
            "capabilities": live.get("capabilities") or [],
            "last_seen": live.get("last_seen"),
            "in_flight": live.get("in_flight"),
        }
        node_id = str((live.get("device_info") or {}).get("node_id") or "")
        if node_id:
            row["node_id"] = node_id
            if node_id in node_by_id:
                row["node"] = node_by_id[node_id]
        devices.append(row)
    return {"devices": devices}


async def _hosting_nodes(live_rows) -> dict[str, dict]:
    """把活连接里出现的 node_id 批量解析成宿主节点摘要。

    一次 ``list_nodes()`` 建索引再逐个查表，不用 ``get_node_detail``/
    ``get_node_if_exists`` 逐设备调用——那两个各自会打一次全量 list_nodes RPC，
    N 台设备就是 N 次。版本判定复用 ``node_release_catalog.node_upgrade_status``，
    与节点详情弹框同一口径。

    任何一步失败都退化成"没有节点信息"（返回空 dict），设备列表本身不受影响。
    """
    wanted = {
        str((row.get("device_info") or {}).get("node_id") or "")
        for row in live_rows
    }
    wanted.discard("")
    if not wanted:
        return {}

    try:
        from .nodes_service import nodes_service
        import node_release_catalog as nrc

        listed = await nodes_service.list_nodes()
        latest = await nrc.get_latest_release()
    except Exception:
        return {}

    out: dict[str, dict] = {}
    for node in listed.get("nodes") or []:
        node_id = str(node.get("node_id") or "")
        if node_id not in wanted:
            continue
        caps = node.get("capabilities") or {}
        os_name = str(caps.get("os") or "").strip()
        arch = str(caps.get("arch") or "").strip()
        upgrade: dict = {}
        if os_name and arch:
            try:
                upgrade = nrc.node_upgrade_status(
                    latest,
                    node_role=str(node.get("role") or ""),
                    os_name=os_name,
                    arch=arch,
                    current_node_version=str(caps.get("client_version") or ""),
                    current_runtime_version=str(caps.get("runtime_version") or ""),
                )
            except Exception:
                upgrade = {}
        out[node_id] = {
            "node_id": node_id,
            "name": node.get("name") or node_id,
            "role": node.get("role") or "",
            "online": bool(node.get("online")),
            "client_version": str(caps.get("client_version") or ""),
            "needs_upgrade": bool((upgrade.get("node_program") or {}).get("needs_upgrade")),
            "can_upgrade": bool(upgrade.get("can_upgrade")),
        }
    return out


@router.post("/details/{detail_id}/revoke-device")
async def revoke_device(detail_id: int, user: User = Depends(get_current_user)) -> dict:
    """解除某设备的配对：清 token_hash 并停用，在线设备收到 close 4003。

    与「旋转 token」不同：这是把设备从授权集里拿掉，driver.apply_config 后
    authorized_hashes 里没有它，活连接逐帧被断（spec 的吊销语义）。
    """
    import builtin_tool_store as store

    existing = await _owned_detail(detail_id, user)
    if str(existing.get("detail_type") or "") != "device":
        raise HTTPException(status_code=400, detail="该明细不是设备")
    detail = await store.revoke_device(detail_id)
    if detail is None:
        raise HTTPException(status_code=404, detail="明细不存在")
    await _resync_builtin("device-control")
    return {"device": detail}


async def _validated_device(instance_id: int, target_id: str | None) -> dict:
    """校验外部 device token 指定的设备明细：属于本实例、已启用、有 token。

    与 ``_validated_cdp_client`` 同构：一个 device 实例可有多台手机，外部 MCP token
    必须明确驱动哪台（target_id = device 明细 id），否则运行时无从路由 device_id。
    """
    import builtin_tool_store as store

    if not target_id or not str(target_id).isdigit():
        raise HTTPException(status_code=400, detail="请选择要对外开放的设备")
    detail = await store.get_detail(int(target_id))
    if (
        detail is None
        or detail.get("detail_type") != "device"
        or int(detail.get("instance_id") or -1) != int(instance_id)
    ):
        raise HTTPException(status_code=400, detail="所选设备不属于该实例")
    if not detail.get("enabled", True) or not detail.get("token_hash"):
        raise HTTPException(status_code=400, detail="所选设备未启用或未配对")
    return detail
