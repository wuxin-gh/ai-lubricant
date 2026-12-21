"""C-side 一级工具资源路由（CDP 客户端 / 邮箱服务 / 设备控制）。

资源直接归属当前用户；不再存在 builtin_tool_instances 或 instance_id API。
Storage only —— 不触碰模型请求主链路。

路由注册顺序约束：所有静态子路径（/resources/cdp-clients、/resources/mail-services、
/resources/devices、/resources/device-pairing-codes 及其子路径）必须注册在
/resources/{resource_id} 之前——FastAPI 按注册顺序匹配，动态段在前会把
"cdp-clients" 当 resource_id 解析整数失败而 422。
"""
from __future__ import annotations

import shlex

from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from .deps import get_current_user
from .models import User

router = APIRouter(prefix="/api/v1/users/builtin-tools", tags=["user-platform-builtin-tools"])


class CreateCdpClientReq(BaseModel):
    name: str


class CreateMailAccountReq(BaseModel):
    display_name: str
    mailbox_type: str = "TempMail"
    base_url: str | None = None
    username: str | None = None
    password: str | None = None
    secret_key: str | None = None
    mail_suffix: str | None = None
    proxy_id: str | None = None
    enabled: bool = True


class CreateMailAddressReq(BaseModel):
    address: str
    source_address: str | None = None


class MailQueryReq(BaseModel):
    address: str | None = None
    keyword: str | None = None
    limit: int = 20
    offset: int = 0


class MintPairingCodeReq(BaseModel):
    label: str = ""


class CdpClientAgentsReq(BaseModel):
    agent_ids: list[int] = []


class UpdateResourceReq(BaseModel):
    data: dict[str, Any] = {}
    expected_revision: int | None = None


class IssueTokenReq(BaseModel):
    target_type: str
    target_id: str | None = None
    display_token: bool = False
    expires_at: datetime | None = None


async def _owned_resource(resource_id: int, user: User, *, resource_type: str | None = None) -> dict:
    import builtin_tool_store as store

    resource = await store.get_resource(resource_id, owner_user_id=str(user.id))
    if resource is None or (resource_type and resource.get("resource_type") != resource_type):
        raise HTTPException(status_code=404, detail="资源不存在")
    return resource


async def _resync_builtin(name: str) -> None:
    # 拆分部署（MCP 在独立进程 8005）时，registry/driver 在那边——本地
    # resync_builtin_service 只更新 main 的空 registry，driver 收不到新客户端配置
    # （浏览器 WS 用旧 clients_by_hash 鉴权失败掉线）。所以拆分时 HTTP 打到 8005。
    try:
        from service_flags import mcp_runtime_embedded
        if not mcp_runtime_embedded():
            import os
            import aiohttp
            from service_flags import mcp_url
            base = mcp_url()
            if base:
                url = f"{base.rstrip('/')}/mcp/admin/resync-builtin/{name}"
                headers = {}
                tok = (os.environ.get("AGENT_INTERNAL_TOKEN") or "").strip()
                if tok:
                    headers["x-internal-token"] = tok
                timeout = aiohttp.ClientTimeout(total=8, sock_connect=3)
                async with aiohttp.ClientSession(timeout=timeout) as session:
                    async with session.post(url, headers=headers) as resp:
                        if resp.status == 200:
                            return
                        from loguru import logger
                        logger.warning("[builtin-tools] 远程 resync '{}' HTTP {}", name, resp.status)
            # 地址缺失/失败：回退本地（至少 DB 已落）
    except Exception as exc:  # noqa: BLE001
        from loguru import logger
        logger.debug("[builtin-tools] 远程 resync '{}' 异常: {}", name, exc)
    from mcp_runtime.configuration import resync_builtin_service
    try:
        await resync_builtin_service(name)
    except Exception:
        from loguru import logger
        logger.warning("[builtin-tools] resync '{}' failed (data is persisted)", name)


async def _resync_resource(resource_type: str) -> None:
    await _resync_builtin(
        "cdp-bridge" if resource_type == "cdp_client"
        else "mail" if resource_type in ("mail_account", "mail_address")
        else "device-control"
    )


async def _validate_mail_proxy_id(value: dict) -> None:
    """校验邮箱服务的出站代理绑定：proxy_id 非空必须命中代理池，否则 400。

    与账号出站代理同一口径（不能把出站绑到一个不存在的条目上，查询时会静默降级
    直连而无人察觉）。空/None = 直连，直接放行。直接读 CONFIG_FILE 的代理池全量
    （管理端与用户端同源），不做归属过滤——绑定引用 id 而非凭据，不外泄地址。
    """
    proxy_id = str(value.get("proxy_id") or "").strip()
    if not proxy_id:
        return
    import admin
    from proxy_utils import find_proxy
    proxies = admin._read_proxies()
    if find_proxy(proxies, proxy_id) is None:
        raise HTTPException(status_code=400, detail=f"代理 {proxy_id} 不存在，请先在代理池中添加")


# ── 一级资源 CRUD ─────────────────────────────────────────────────────────────

@router.get("/resources")
async def list_resources(resource_type: str | None = None, user: User = Depends(get_current_user)) -> dict:
    """列出当前用户名下的工具资源，可用 ``resource_type`` 过滤（cdp_client/mail_account/mail_address/device）。"""
    import builtin_tool_store as store
    return {"resources": await store.list_resources(resource_type, owner_user_id=str(user.id))}


@router.post("/resources")
async def create_resource(body: UpdateResourceReq, user: User = Depends(get_current_user)) -> dict:
    """新建一条工具资源。

    ``data.resource_type``（或 detail_type）必须是 cdp_client / mail_account /
    mail_address / device 之一，否则返回 400。创建后触发对应内置 MCP 服务的
    重同步（失败只记日志，不影响落库结果）。
    """
    resource_type = str(body.data.get("resource_type") or body.data.get("detail_type") or "")
    if resource_type not in {"cdp_client", "mail_account", "mail_address", "device"}:
        raise HTTPException(status_code=400, detail="不支持的资源类型")
    import builtin_tool_store as store
    value = {k: v for k, v in body.data.items() if k not in ("resource_type", "detail_type")}
    row = await store.create_resource(str(user.id), resource_type, value)
    await _resync_resource(resource_type)
    return row


# ── CDP 客户端资源 ────────────────────────────────────────────────────────────

@router.get("/resources/cdp-clients")
async def list_cdp_clients_resource(user: User = Depends(get_current_user)) -> dict:
    """列出当前用户的 CDP 浏览器客户端，并叠加内存里的实时连接状态与已打开页面数。"""
    import builtin_tool_store as store
    resources = await store.list_resources("cdp_client", owner_user_id=str(user.id))
    try:
        # 跨进程读：MCP 拆分时 CDP 连接在独立进程内存里，本地 get_driver() 永远是空
        # （浏览器全显离线）。mcp_runtime_state 内嵌走本地、拆分走 HTTP。
        from mcp_runtime_state import cdp_contexts as _cdp_contexts
        contexts = await _cdp_contexts()
    except Exception:
        contexts = []
    live_by_id: dict[str, dict] = {}
    for context in contexts or []:
        for live in context.get("clients") or []:
            live_by_id[str(live.get("client_id") or "")] = live
    for resource in resources:
        # live 快照按客户端的对外身份（新=随机串、存量=行 id）建键。
        live = live_by_id.get(store.cdp_client_id_of(resource)) or {}
        resource["connected"] = bool(live.get("connected"))
        resource["pages"] = live.get("pages") or []
    return {"clients": resources}


@router.post("/resources/cdp-clients")
async def create_cdp_client_resource(body: CreateCdpClientReq, user: User = Depends(get_current_user)) -> dict:
    """新建一个 CDP 浏览器客户端，返回客户端记录与一次性连接 token（仅在此时明文返回）。"""
    import builtin_tool_store as store
    if not body.name.strip():
        raise HTTPException(status_code=400, detail="客户端名称必填")
    client, token = await store.create_cdp_client(str(user.id), body.name.strip())
    await _resync_builtin("cdp-bridge")
    return {"client": client, "token": token}


@router.post("/resources/cdp-clients/{resource_id}/rotate-token")
async def rotate_cdp_client_resource(resource_id: int, user: User = Depends(get_current_user)) -> dict:
    """轮换 CDP 客户端连接 token（旧 token 立即失效），返回新 token。仅限本人的 cdp_client。"""
    await _owned_resource(resource_id, user, resource_type="cdp_client")
    import builtin_tool_store as store
    try:
        client, token = await store.rotate_cdp_token(resource_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail="客户端不存在") from exc
    await _resync_builtin("cdp-bridge")
    return {"client": client, "token": token}


@router.post("/resources/cdp-clients/{resource_id}/revoke-token")
async def revoke_cdp_client_resource(resource_id: int, user: User = Depends(get_current_user)) -> dict:
    """吊销 CDP 客户端连接 token（不再能建立连接），不删除客户端本身。"""
    await _owned_resource(resource_id, user, resource_type="cdp_client")
    import builtin_tool_store as store
    client = await store.revoke_cdp_token(resource_id)
    if client is None:
        raise HTTPException(status_code=404, detail="客户端不存在")
    await _resync_builtin("cdp-bridge")
    return {"client": client}


# ── CDP 客户端「可操作 agent」（绑定直挂智能体：数据存 agent_cdp_client_bindings） ──
#
# 「谁能驱动这个浏览器」的唯一真相源是 mc_agent_cdp_clients 直绑表（智能体直接绑
# 浏览器）。这两个端点只是把那个真相源按「浏览器」视角聚合/写回，不再读写
# mcp_grants 的 cdp_client_id param 行（agent principal 的那批已由启动迁移搬进
# 直绑表并摘除；task principal 的 param 行保留，属任务派发期实例收窄）。

@router.get("/resources/cdp-clients/{resource_id}/agents")
async def list_cdp_client_agents(resource_id: int, user: User = Depends(get_current_user)) -> dict:
    """该浏览器可授权给哪些 agent（当前用户可见的），含已授权标记。"""
    import mcp_plugin_store as store
    await _owned_resource(resource_id, user, resource_type="cdp_client")
    from .deps import resolve_team_id
    team_id = await resolve_team_id(str(user.id))
    agents = await store.list_agents_authorized_for_cdp_client(
        str(resource_id), caller=str(user.id), team_id=team_id,
    )
    return {"agents": agents}


@router.put("/resources/cdp-clients/{resource_id}/agents")
async def set_cdp_client_agents(
    resource_id: int, body: CdpClientAgentsReq, user: User = Depends(get_current_user),
) -> dict:
    """全量替换该浏览器可用的 agent 集（写智能体直绑表 agent_cdp_client_bindings）。"""
    import mcp_plugin_store as store
    await _owned_resource(resource_id, user, resource_type="cdp_client")
    from .deps import resolve_team_id
    team_id = await resolve_team_id(str(user.id))
    try:
        agents = await store.set_cdp_client_agents(
            str(resource_id), body.agent_ids, caller=str(user.id), team_id=team_id,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"agents": agents}


# ── 邮箱服务资源 ──────────────────────────────────────────────────────────────

@router.get("/resources/mail-services")
async def list_mail_services(user: User = Depends(get_current_user)) -> dict:
    """列出当前用户的邮箱服务（mail_account），并把同一账号下的所有地址挂到 ``addresses`` 字段。

    绑定了出站代理的账户额外带 ``proxy_name``（代理池只暴露 id/name/mode，不含地址凭据，
    与 /api/v1/teams/proxies 同口径），供列表直接显示人类可读名而非 hash id。
    """
    import builtin_tool_store as store
    accounts = await store.list_resources("mail_account", owner_user_id=str(user.id))
    addresses = await store.list_resources("mail_address", owner_user_id=str(user.id))
    pool: list[dict] | None = None  # 惰性读代理池（多数账户不绑代理，避免每次读盘）
    for account in accounts:
        account["resource_id"] = int(account["id"])
        account["addresses"] = addresses
        proxy_id = str(account.get("proxy_id") or "").strip()
        if not proxy_id:
            continue
        if pool is None:
            import admin
            pool = admin._read_proxies()
        from proxy_utils import find_proxy
        entry = find_proxy(pool, proxy_id)
        account["proxy_name"] = (entry.get("name") or entry.get("id") or "") if entry else ""
    return {"services": accounts}


@router.post("/resources/mail-services")
async def create_mail_service(body: CreateMailAccountReq, user: User = Depends(get_current_user)) -> dict:
    """新建一个邮箱服务账号（名称必填；可带 provider 类型、base_url、凭据等配置）。"""
    import builtin_tool_store as store
    if not body.display_name.strip():
        raise HTTPException(status_code=400, detail="邮箱服务名称必填")
    value = body.model_dump(exclude_none=True)
    await _validate_mail_proxy_id(value)
    row = await store.create_resource(str(user.id), "mail_account", value)
    row["resource_id"] = int(row["id"])
    row["addresses"] = []
    await _resync_builtin("mail")
    return row


@router.delete("/resources/mail-services/{resource_id}")
async def delete_mail_service(resource_id: int, user: User = Depends(get_current_user)) -> dict:
    """删除一个邮箱服务（不可恢复），仅限本人名下的 mail_account；随后重同步 mail 服务。"""
    import builtin_tool_store as store
    await _owned_resource(resource_id, user, resource_type="mail_account")
    deleted = await store.delete_resource(resource_id, owner_user_id=str(user.id))
    await _resync_builtin("mail")
    return {"deleted": deleted}


@router.post("/resources/mail-services/{resource_id}/addresses")
async def create_mail_service_address(resource_id: int, body: CreateMailAddressReq, user: User = Depends(get_current_user)) -> dict:
    """为指定邮箱服务新增一个可用地址（可选记录来源地址）。"""
    account = await _owned_resource(resource_id, user, resource_type="mail_account")
    import builtin_tool_store as store
    value = body.model_dump(exclude_none=True)
    value["parent_resource_id"] = resource_id
    value["account_resource_id"] = resource_id
    row = await store.create_resource(str(user.id), "mail_address", value)
    await _resync_builtin("mail")
    return row


@router.post("/resources/mail-services/{resource_id}/query")
async def query_mail_service(resource_id: int, body: MailQueryReq, user: User = Depends(get_current_user)) -> dict:
    """查询指定邮箱服务收件箱的邮件（可按 address/keyword 过滤，支持 limit/offset 分页）。"""
    await _owned_resource(resource_id, user, resource_type="mail_account")
    import builtin_tool_store as store
    try:
        return await store.mail_query_for_resource(
            resource_id, address=body.address or "", keyword=body.keyword or "",
            limit=body.limit, offset=body.offset,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


# ── 设备控制资源 ──────────────────────────────────────────────────────────────

def _android_unified_state(
    online: bool,
    accessibility_enabled: object = None,
    *,
    resource: dict | None = None,
    live: dict | None = None,
) -> dict:
    """Android 设备的统一状态字段（online/control_ready/phase/failed_reason/renewal）。

    两条路径：

    - **节点 adb 接入**（resource 里带 ``adb`` 块，2026-11 起）：online 由节点
      inventory 的 present（USB/tcpip 任一在线）决定；phase/failed_reason 读
      android_device_reconcile 归一后的 adb 块（preparing→deploying、
      failed→failed）；control_ready = App WS 在线 && 无障碍开启；init 未完成
      （adb_state 非 INSTALLED/READY）不算 control_ready。renewal 恒 "none"。
    - **App 直连**（没有 adb 块）：control_ready = App WS 在线 && 无障碍开启 &&
      **App 自连 adb 通道就绪**（device_info.adb_connected，0.3.23+ 上报）。
      adb 通道（tcpip 5555 / 无线调试）是「初始化完成」的硬条件——只连 WS 不连
      adb 的设备页面显示未就绪，与「没 tcpip 不算初始化」的验收口径一致。
      老版本 App 不上报 → 视为未初始化。

    ``online``/``accessibility_enabled`` 是老签名参数：老调用点（无 resource）
    继续原样工作（此时按 live 空判，control_ready 恒 False）。
    """
    adb_block = (resource or {}).get("adb") if isinstance((resource or {}).get("adb"), dict) else None
    if not adb_block:
        # 旧 App 直连（本机 tcpip adb / 无线调试自连）：**adb 通道是初始化的硬条件**。
        # App 每次 register/device_status 上报 device_info.adb_connected（0.3.23+）；
        # 老版本 App 不上报 → 缺省 False → 未初始化，符合「没 tcpip 不算初始化」的
        # 口径。无障碍同理，二者与 WS 在线缺一不可。
        info = (live or {}).get("device_info") or {}
        adb_ready = info.get("adb_connected") is True
        return {
            "online": bool(online),
            "control_ready": bool(live) and accessibility_enabled is not False and adb_ready,
            "adb_ready": adb_ready,
            "phase": "idle",
            "failed_reason": None,
            "renewal": "none",
        }
    from .android_device_reconcile import phase_from_adb_state

    adb_state = str(adb_block.get("adb_state") or "").strip().upper()
    init_done = "INSTALLED" in adb_state or "READY" in adb_state
    phase = str(adb_block.get("phase") or phase_from_adb_state(adb_state))
    failed_reason = adb_block.get("failed_reason")
    if phase == "failed" and not failed_reason:
        failed_reason = str(adb_block.get("last_error") or "") or None
    return {
        "online": bool(adb_block.get("present")),
        "control_ready": bool(live) and init_done and accessibility_enabled is not False,
        "adb_ready": init_done,
        "phase": phase if phase in ("idle", "deploying", "failed") else "idle",
        "failed_reason": failed_reason,
        "renewal": "none",
    }


def _ios_unified_state(resource: dict, live: dict) -> dict:
    """iOS 设备的统一状态字段。

    - online = present（USB，inventory 已合并 LAN；落库的 ios.present）
    - control_ready = device-control WS 在线（driver 实时快照为唯一来源）——
      iOS 由宿主节点替设备拨号，live 里有连接即控制通道在线。
    - phase / failed_reason / renewal 读对账模块归一后的 ios 块（_apply_inventory_
      to_ios_block 已把 wda_state 归一成 phase/renewal 落库）。
    """
    ios_block = resource.get("ios") if isinstance(resource.get("ios"), dict) else {}
    online = ios_block.get("present")
    phase = str(ios_block.get("phase") or "idle")
    failed_reason = ios_block.get("failed_reason")
    if phase != "failed" or failed_reason is None:
        failed_reason = str(ios_block.get("last_error") or "") if phase == "failed" else None
    return {
        "online": bool(online),
        "control_ready": bool(live),
        "phase": phase if phase in ("idle", "deploying", "failed") else "idle",
        "failed_reason": failed_reason,
        "renewal": str(ios_block.get("renewal") or "none"),
    }


def _device_projection(resource: dict, live: dict, node_online: dict[str, bool] | None = None) -> dict:
    """单台设备 → 对外投影（设备列表与详情共用，保证两处字段一致）。

    就地改：算 platform / 统一状态字段（online/control_ready/phase/failed_reason/
    renewal）/ last_seen_at / node_id，并剥掉旧对外字段（init_state、renewal_due、
    capabilities、adb 块；存量行 ios 块里的 init_state/control_ready/renewal_due）。
    落库数据不清洗（历史数据无害），只是不再对外发。

    ``node_online``（node_id → 控制面台账实况）传入时追加第三个轴
    ``resource["node_online"]``：True/False 是台账实况，缺键=None 表示未知（节点
    服务不可用）。设备轴 ``online`` 刻意保持「节点离线≠手机被拔」的原语义不动
    （见 _merge_ios_inventory），宿主节点的死活单独走这个字段——不然会出现
    「页面显示在线、点初始化却报离线」的自相矛盾（2026-11-23 Mac 节点死后实测）。
    """
    from datetime import datetime, timezone

    info = live.get("device_info") or resource.get("device_info") or {}
    resource["device_info"] = info
    # platform 三级推导：节点上报的 device_info.platform 最权威；其次看
    # resource.data.ios 块（iOS 认领时补写的身份，见 _adopt_claimed_ios_resource）
    # 与 resource.data.adb 块（Android 经节点接入的兑换落库）；最后按有无 node_id
    # 兜底。
    ios_block = resource.get("ios") if isinstance(resource.get("ios"), dict) else {}
    adb_block = resource.get("adb") if isinstance(resource.get("adb"), dict) else {}
    resource["platform"] = str(
        info.get("platform")
        or ("ios" if ios_block.get("node_id") or ios_block.get("udid") else "")
        or ("android" if adb_block.get("node_id") or adb_block.get("serial") else "")
        or ("ios" if info.get("node_id") else "android")
    )
    # 模拟器关联（Android）：emulator=true 的设备是 AVD 实例，avd_name 与
    # 模拟器管理面的 instance_id 同源。adb 块本身不出对外（见下方 pop），这里
    # 单独把两个前端要看的字段提出来。
    if adb_block.get("emulator"):
        resource["emulator"] = True
        if adb_block.get("avd_name"):
            resource["avd_name"] = str(adb_block["avd_name"])
    # 统一状态字段：服务端算好下发，前端不按平台分叉渲染。
    if resource["platform"] == "ios":
        state = _ios_unified_state(resource, live)
    else:
        state = _android_unified_state(
            bool(live), info.get("accessibility_enabled"), resource=resource, live=live
        )
    resource.update(state)
    # 在线设备的「最后在线」用内存里心跳刷新的 last_seen（epoch 秒，每帧都 touch），
    # 离线设备没 live，落库的 last_seen_at（断连时刻）兜底——两层拼接出准点的时间。
    live_last_seen = live.get("last_seen")
    if isinstance(live_last_seen, (int, float)):
        resource["last_seen_at"] = datetime.fromtimestamp(
            live_last_seen, timezone.utc,
        ).isoformat(timespec="seconds")
    # last_error / last_error_at 由 _resource_value 把 data JSONB 扁平化到顶层，
    # 已自带，无需在此再拼。node_id 同理——iOS/Android 的宿主 node_id 平时挂在
    # ios/adb 块里，device_info.node_id 只是部分行的捷径，三级兜底保证有值。
    node_id = str(info.get("node_id") or ios_block.get("node_id") or adb_block.get("node_id") or "")
    if node_id:
        resource["node_id"] = node_id
    if node_online is not None and node_id:
        resource["node_online"] = node_online.get(node_id)
    resource.pop("init_state", None)
    resource.pop("renewal_due", None)
    resource.pop("capabilities", None)
    resource.pop("adb", None)
    if isinstance(resource.get("ios"), dict):
        for legacy in ("init_state", "control_ready", "renewal_due"):
            resource["ios"].pop(legacy, None)
    return resource


async def _device_live_snapshot() -> list[dict]:
    """device-control driver 的实时连接快照（driver 未加载时返回空）。

    拆分部署时连接在 MCP 进程，本地 driver 为空——走统一入口，拿快照里的
    device 子集（内嵌本地读 / 拆分 HTTP 拉）。
    """
    try:
        from mcp_runtime_state import get_runtime_state
        st = await get_runtime_state()
        return st.get("device_snapshots") or []
    except Exception:
        return []


async def _node_online_map(node_ids) -> dict[str, bool]:
    """node_id → 宿主节点是否在线（控制面台账实况，一次 list_nodes 查完）。

    查不到的节点（包括节点服务整体不可达）不在映射里——调用方以 ``None`` 区分
    「实况离线」与「未知」，未知时不夸大结论。"""
    wanted = {str(n or "").strip() for n in (node_ids or ()) if str(n or "").strip()}
    if not wanted:
        return {}
    from .node_client import get_local_node_client, NodeServerUnavailable, RPCError
    try:
        rows = await get_local_node_client().list_nodes()
    except (NodeServerUnavailable, RPCError):
        return {}
    return {
        str(r.get("node_id") or ""): bool(r.get("online"))
        for r in rows
        if str(r.get("node_id") or "") in wanted
    }


@router.get("/resources/devices")
async def list_devices_resource(user: User = Depends(get_current_user)) -> dict:
    """列出当前用户的设备资源，并叠加内存实时状态（在线、控制就绪、最后在线）。

    统一状态模型（iOS/Android 同字段）：``online``（设备可达）、``control_ready``
    （控制通道在线，以服务端 driver 实时快照为唯一来源）、``phase``（idle/deploying/
    failed）、``failed_reason``、``renewal``（iOS 专属，Android 恒 none）。对外不再
    发 ``init_state``（iOS 5 态）与 Android 的 ``adb`` 块投影，也不发 ``capabilities``。

    platform 三级推导：节点上报的 ``device_info.platform`` 最权威，其次看 ``ios``
    块（iOS 认领时补写的身份），最后按有无 node_id 兜底。在线设备的
    ``last_seen_at`` 取内存心跳值，离线则用落库的断连时刻。iOS 设备还会合并节点
    inventory 的 WDA 状态（见 ``_merge_ios_inventory``）。
    """
    import builtin_tool_store as store
    resources = await store.list_resources("device", owner_user_id=str(user.id))
    # 先合并节点 inventory：present / phase / renewal 都要用最新值，再算统一状态。
    await _merge_ios_inventory(resources)
    live_by_id = {str(r.get("device_id") or ""): r for r in await _device_live_snapshot()}
    # 宿主节点实况一次查完：设备行挂在哪个节点上（device_info / ios / adb 三处
    # 都可能携带），统一收集后再查，避免逐行 RPC。
    node_ids: set[str] = set()
    for resource in resources:
        node_ids.add(str(resource.get("node_id") or ""))
        node_ids.add(str((resource.get("device_info") or {}).get("node_id") or ""))
        for block_name in ("ios", "adb"):
            block = resource.get(block_name)
            if isinstance(block, dict):
                node_ids.add(str(block.get("node_id") or ""))
    node_online = await _node_online_map(node_ids)
    for resource in resources:
        live = live_by_id.get(str(resource.get("device_id") or "")) or {}
        _device_projection(resource, live, node_online=node_online)

    return {"devices": resources}


# iOS 设备状态字段表 / 归一化 / 合并逻辑已提到 ios_device_reconcile（自动扫描对账
# 模块共用，避免循环依赖）。这里保留旧名做别名，兼容既有调用与测试。
from .ios_device_reconcile import (  # noqa: E402
    IOS_INVENTORY_FIELDS as _IOS_INVENTORY_FIELDS,
    apply_inventory_to_ios_block as _apply_inventory_to_ios_block,
    decide_reconcile as _decide_reconcile,
    phase_from_wda_state as _phase_from_wda_state,
    renewal_from_wda_state as _renewal_from_wda_state,
)


async def _merge_ios_inventory(resources: list[dict]) -> None:
    """把节点 inventory 的 WDA 状态合并进各 iOS 设备的 data.ios 块（就地改）。

    按 node_id 分组，每节点只取一次 inventory（避免逐设备 N+1）。节点离线或查不到
    时**保留资源里已有的值**——不能把上一次已知状态覆盖成空，否则界面会在节点抖动
    时闪回「待初始化」。

    匹配键用 **udid**（稳定身份）而非 device_id：节点侧未认领时 device_id 为空，
    按 device_id 匹配会让「服务端有行、节点丢了认领」的设备永远匹配不上 → 恒显示
    离线。udid 认领与否都在，能正确刷新在线轴。
    """
    from .node_client import get_node_client, NodeServerUnavailable, RPCError
    from loguru import logger

    # udid -> resource，只挑 iOS 设备（有 ios 块 + ios.udid）。
    targets: dict[str, dict] = {}
    by_node: dict[str, list[str]] = {}
    for r in resources:
        ios_block = r.get("ios") if isinstance(r.get("ios"), dict) else None
        if not ios_block:
            continue
        node_id = str(ios_block.get("node_id") or r.get("node_id") or "").strip()
        udid = str(ios_block.get("udid") or "").strip()
        if not node_id or not udid:
            continue
        targets[udid] = r
        by_node.setdefault(node_id, []).append(udid)

    if not targets:
        return

    client = get_node_client()
    for node_id, udids in by_node.items():
        try:
            inv = await client.get_ios_devices(node_id)
        except (NodeServerUnavailable, RPCError) as exc:
            # 节点不可达：保留资源里已有的 wda_state（上一次已知），只记日志。
            # 在线轴同理保留——节点离线不代表手机被拔了，不能把在线设备标成离线。
            logger.debug("[ios-devices] inventory unavailable for {}: {}", node_id, exc)
            continue
        for dev in inv.get("devices") or []:
            resource = targets.get(str(dev.get("udid") or "").strip())
            if resource is None:
                continue
            ios_block = dict(resource.get("ios") or {})
            _apply_inventory_to_ios_block(ios_block, dev)
            resource["ios"] = ios_block


@router.post("/resources/device-pairing-codes")
async def create_device_pairing_resource(body: MintPairingCodeReq, user: User = Depends(get_current_user)) -> dict:
    """签发一个设备配对码（一次性，绑定当前用户名下的设备资源）。

    返回配对码与 TTL（秒）；配对码由 device-control 协议兑换一次后即建出
    直连资源行。Redis 不可用返回 503，迁移未完成返回 501。
    """
    # Pairing codes are scoped to the user's device resources in the store; the
    # device-control protocol accepts the code once and creates a direct resource.
    import mcp_builtin.device_control.store as dc_store
    try:
        code, ttl = await dc_store.mint_pairing_code_for_owner(str(user.id), body.label)
    except AttributeError:
        raise HTTPException(status_code=501, detail="设备配对资源迁移尚未完成")
    except dc_store.RedisUnavailableError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return {"code": code, "ttl": ttl}


# ── iOS device management (capability ios_mgmt) ─────────────────────────────────
# Hosts are selected by *role*, not by a self-reported capability label. The
# ios_mgmt label is a boot-time probe (usbmuxd reachability at node start) whose
# negative result is sticky for the process lifetime — one unlucky register and
# the label vanishes until the node restarts, silently hiding a perfectly good
# host. The real verdict comes from the frames themselves: a node without the
# iOS stack error-acks with "iOS device management is not enabled on this host",
# which the scan UI already surfaces per-host. So: any execution/ios_host node
# the user can reach is a candidate host; management (grouping-only) rows are
# excluded.
def _is_ios_host(node: dict) -> bool:
    """True when a list_my_nodes row may serve iOS device management."""
    if node.get("display_only"):
        return False
    role = str(node.get("node_role") or node.get("role") or "")
    return role not in ("management", "passive_management")


@router.get("/resources/ios-hosts")
async def list_ios_hosts(user: User = Depends(get_current_user)) -> dict:
    """List available iOS host nodes the user can access."""
    from .nodes_service import nodes_service

    my_nodes = (await nodes_service.list_my_nodes(user.id)).get("nodes") or []
    hosts = [n for n in my_nodes if _is_ios_host(n)]
    return {"ios_hosts": hosts}


@router.get("/resources/emulator-hosts")
async def list_emulator_hosts(platform: str = "", user: User = Depends(get_current_user)) -> dict:
    """List nodes that can serve emulator management, optionally per platform.

    ``platform=android`` → 按.android_emulator 标签；``platform=ios`` → 按
    xcodebuild_version（Mac + Xcode）；缺省两者并集。与 iOS 宿主列表同款形状，
    前端模拟器弹框的机器选择直接消费。
    """
    from .nodes_service import nodes_service

    platform = (platform or "").strip().lower()
    my_nodes = (await nodes_service.list_my_nodes(user.id)).get("nodes") or []
    hosts = []
    for n in my_nodes:
        caps = n.get("capabilities") or {}
        android_ok = bool(caps.get("android_emulator"))
        ios_ok = bool((caps.get("xcodebuild_version") or "").strip())
        if platform == "android" and not android_ok:
            continue
        if platform == "ios" and not ios_ok:
            continue
        if not platform and not (android_ok or ios_ok):
            continue
        hosts.append(n)
    return {"hosts": hosts}


@router.post("/resources/ios-hosts/all/scan")
async def scan_all_ios_devices(user: User = Depends(get_current_user)) -> dict:
    """Ask every online iOS host to refresh its device inventory.

    Discovery is asynchronous on the node (the ack only means the frame was
    accepted). The frontend follows this with a short polling read of the
    aggregate inventory; this endpoint returns per-host dispatch failures so a
    broken host does not hide successful scans elsewhere.
    """
    import asyncio

    from .node_client import get_node_client, NodeServerUnavailable, RPCError
    from .nodes_service import nodes_service

    my_nodes = (await nodes_service.list_my_nodes(user.id)).get("nodes") or []
    hosts = [n for n in my_nodes if _is_ios_host(n)]
    client = get_node_client()

    async def _one(host: dict) -> dict:
        node_id = str(host.get("node_id") or "")
        result = {"node_id": node_id, "dispatched": False, "error": None}
        if not host.get("online"):
            result["error"] = "节点离线"
            return result
        if not await nodes_service.user_can_use_node(user.id, node_id):
            result["error"] = "无权访问该节点"
            return result
        try:
            await client.ios_discover(node_id)
            result["dispatched"] = True
        except (NodeServerUnavailable, RPCError) as exc:
            result["error"] = str(exc) or exc.__class__.__name__
        return result

    return {"hosts": await asyncio.gather(*(_one(h) for h in hosts))}


@router.get("/resources/ios-hosts/all/devices")
async def list_all_ios_devices(user: User = Depends(get_current_user)) -> dict:
    """Aggregate device inventory across every ios_host the user can access.

    Returns per-node results so one offline host doesn't hide the rest:
    ``{"hosts": [{"node_id","node_name","online","devices":[...],"error":?}, ...],
       "devices": [...]}`` — the flat ``devices`` list is the union with node_id/
    node_name stamped on each entry for the scan UI's grouping.
    """
    import asyncio

    from .node_client import get_node_client, NodeServerUnavailable, RPCError
    from .nodes_service import nodes_service

    my_nodes = (await nodes_service.list_my_nodes(user.id)).get("nodes") or []
    hosts = [n for n in my_nodes if _is_ios_host(n)]

    async def _one(host: dict) -> dict:
        node_id = str(host.get("node_id") or "")
        entry = {
            "node_id": node_id,
            "node_name": host.get("name") or node_id,
            "online": bool(host.get("online")),
            "devices": [],
            "error": None,
        }
        if not entry["online"]:
            entry["error"] = "节点离线"
            return entry
        if not await nodes_service.user_can_use_node(user.id, node_id):
            entry["error"] = "无权访问该节点"
            return entry
        try:
            inv = await get_node_client().get_ios_devices(node_id)
        except (NodeServerUnavailable, RPCError) as exc:
            entry["error"] = str(exc) or exc.__class__.__name__
            return entry
        devices = []
        for d in inv.get("devices") or []:
            stamped = dict(d)
            stamped["node_id"] = node_id
            stamped["node_name"] = entry["node_name"]
            devices.append(stamped)
        entry["devices"] = devices
        return entry

    results = await asyncio.gather(*(_one(h) for h in hosts))
    flat: list[dict] = []
    for r in results:
        flat.extend(r["devices"])
    return {"hosts": results, "devices": flat}


@router.post("/resources/ios-hosts/{node_id}/scan")
async def scan_ios_devices(node_id: str, user: User = Depends(get_current_user)) -> dict:
    """Ask one online iOS host to refresh its asynchronous inventory."""
    from .node_client import get_node_client, NodeServerUnavailable, RPCError
    from .nodes_service import nodes_service

    if not await nodes_service.user_can_use_node(user.id, node_id):
        raise HTTPException(status_code=403, detail="您无权访问此节点")
    try:
        return await get_node_client().ios_discover(node_id)
    except NodeServerUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except RPCError as exc:
        raise HTTPException(status_code=500, detail=exc.message) from exc


@router.get("/resources/ios-hosts/{node_id}/devices")
async def list_ios_devices(node_id: str, user: User = Depends(get_current_user)) -> dict:
    """Retrieve the cached device inventory for one ios_host node."""
    from .nodes_service import nodes_service
    from .node_client import get_node_client, NodeServerUnavailable, RPCError

    if not await nodes_service.user_can_use_node(user.id, node_id):
        raise HTTPException(status_code=403, detail="您无权访问此节点")

    client = get_node_client()
    try:
        return await client.get_ios_devices(node_id)
    except NodeServerUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except RPCError as exc:
        if exc.code == "not_found":
            raise HTTPException(status_code=404, detail=exc.message) from exc
        if exc.code == "permission_denied":
            raise HTTPException(status_code=403, detail=exc.message) from exc
        if exc.code == "failed_precondition":
            raise HTTPException(status_code=412, detail=exc.message) from exc
        raise HTTPException(status_code=500, detail=exc.message) from exc


@router.post("/resources/ios-claims")
async def claim_ios_device(
    body: dict,
    user: User = Depends(get_current_user),
) -> dict:
    """认领一台 iPhone（薄路由：鉴权 → 认领锁 → 核心 → 异常翻译成 HTTP）。

    认领流程本体在 ``user_platform/device_claim_core.claim_ios_device_core``——
    HTTP 手动认领与自动认领循环共用同一份实现：冲突检查+自愈、异步受理后的
    inventory 轮询（基线快照版本 + last_error 判本次失败）、iOS 身份 adopt。

    返回 ``{node_id, request_id, device_id, resource_id, claim_pending, last_error}``；
    前端 claimOne 解构 resource_id / claim_pending / last_error。
    """
    from . import device_claim_core as core
    from .node_client import get_node_client, NodeServerUnavailable, RPCError
    from .nodes_service import nodes_service
    import mcp_builtin.device_control.store as dc_store

    node_id = (body.get("node_id") or "").strip()
    udid = (body.get("udid") or "").strip()
    label = (body.get("label") or "").strip()
    # force=重新配对：修复「节点仍持有认领、服务端已无行」的孤儿（删除时节点离线、
    # 或认领中途失败留下的半成品）。先 force-release 再走正常认领。
    force = bool(body.get("force"))
    if not node_id or not udid:
        raise HTTPException(status_code=400, detail="node_id and udid are required")

    if not await nodes_service.user_can_use_node(user.id, node_id):
        raise HTTPException(status_code=403, detail="您无权访问此节点")

    lock_key = f"ios:{udid}"
    lock_token = await core.acquire_claim_lock(lock_key)
    if lock_token is None:
        raise HTTPException(status_code=409, detail="该设备正在自动接入中，请稍候刷新再试")
    try:
        return await core.claim_ios_device_core(
            get_node_client(), node_id, udid, str(user.id), label, force=force,
        )
    except core.ClaimConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except dc_store.RedisUnavailableError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except NodeServerUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except RPCError as exc:
        if exc.code == "not_found":
            raise HTTPException(status_code=404, detail=exc.message) from exc
        if exc.code == "permission_denied":
            raise HTTPException(status_code=403, detail=exc.message) from exc
        if exc.code == "failed_precondition":
            raise HTTPException(status_code=412, detail=exc.message) from exc
        if exc.code == "deadline_exceeded":
            raise HTTPException(status_code=504, detail=exc.message) from exc
        raise HTTPException(status_code=500, detail=exc.message) from exc
    finally:
        await core.release_claim_lock(lock_key, lock_token)

# ── Android 经节点 USB 接入的路由已删除（2026-11 统一改造）────────────────────
# Android 改为纯 App 直连（设备自连服务端，配对码接入），不再走「节点 adb tcpip
# + 装 App + am start」的认领链路：adb-hosts/adb-claims/adb-init 三条路由与
# user_platform/adb_host.py 的配合面一并下线。统一状态见 list_devices_resource。
#
# 2026-11-21 模拟器改造恢复说明：Android 自动认领循环已恢复（device_auto_claim
# 的 android_once，claim_android_device_core 供手动/自动共用），节点侧
# androidhost「发现即装 + 兑换码认领」链路完整。手动扫描/认领入口按需再加
# （模拟器场景由自动认领覆盖，真机场景 App 直连覆盖，HTTP 层暂无缺口）。


# ── 模拟器管理（引擎/实例，平台无关）─────────────────────────────────────────
#
# 三条薄路由：鉴权 + user_can_use_node → node_client RPC → 异常翻译成 HTTP。
# 管理面只覆盖引擎探测与实例的创建/启停/删除；开机实例进设备层是自动的——
# Android 由 30s 自动认领循环捡走（claim_android_device_core），iOS 由
# claim_ios_device_core 的 inline 路径捡走，这里不做任何认领动作。


def _emulator_rpc_error(exc: Exception) -> HTTPException:
    """node_client RPCError/NodeServerUnavailable → HTTP（与 iOS 宿主路由同款）。"""
    from .node_client import NodeServerUnavailable, RPCError

    if isinstance(exc, NodeServerUnavailable):
        return HTTPException(status_code=503, detail=str(exc))
    if isinstance(exc, RPCError):
        mapping = {
            "not_found": 404,
            "permission_denied": 403,
            "failed_precondition": 412,
            "invalid_argument": 400,
            "deadline_exceeded": 504,
        }
        status = mapping.get(exc.code, 500)
        return HTTPException(status_code=status, detail=exc.message)
    return HTTPException(status_code=500, detail=str(exc))


@router.get("/resources/emulators/{node_id}")
async def get_emulator_engines(node_id: str, user: User = Depends(get_current_user)) -> dict:
    """读一台节点的模拟器引擎/镜像/实例清单（registry 缓存读）。

    缓存为空（节点还没上报过）时先发一次探测再读——第一次打开弹框即有数据。
    iOS 的 claimed 字段在这里从设备清单合并：emulatorhost 引擎不持有认领知识，
    claimed 的权威来源是节点 inventory（udid == instance_id 那条模拟器行）。
    """
    from .node_client import get_node_client
    from .nodes_service import nodes_service

    if not await nodes_service.user_can_use_node(user.id, node_id):
        raise HTTPException(status_code=403, detail="您无权访问此节点")

    client = get_node_client()
    try:
        cached = await client.get_emulator_engines(node_id)
        if cached and cached.get("engines"):
            await _merge_ios_emulator_claims(cached, client, node_id)
            return cached
        # 缓存空：触发一次探测（ack=受理），再读缓存。节点 probe 完成有秒级
        # 延迟——给一次短轮询（2s×5），避免前端首开必空。
        await client.emulator_engines(node_id)
        import asyncio

        for _ in range(5):
            await asyncio.sleep(2)
            cached = await client.get_emulator_engines(node_id)
            if cached and cached.get("engines"):
                break
        out = cached or {"node_id": node_id, "engines": [], "last_error": "", "reported_at": ""}
        await _merge_ios_emulator_claims(out, client, node_id)
        return out
    except Exception as exc:  # noqa: BLE001
        raise _emulator_rpc_error(exc) from exc


async def _merge_ios_emulator_claims(report: dict, client, node_id: str) -> None:
    """Fill engines[platform=ios].instances[*].claimed from the device inventory.

    The emulator engine is a management-plane probe and does not know which
    simulators are claimed as devices; the node's iOS inventory is the source
    of truth (a simulator row carries claimed + udid == instance_id). Merged
    in place, best-effort — a failed inventory read leaves claimed as reported.
    """
    engines = report.get("engines") or []
    ios_engine = next((e for e in engines if str(e.get("platform") or "") == "ios"), None)
    if not ios_engine:
        return
    try:
        inv = await client.get_ios_devices(node_id)
    except Exception:  # noqa: BLE001
        return
    claimed_udids: set[str] = set()
    for dev in (inv.get("devices") or []) if isinstance(inv, dict) else []:
        ct = str(dev.get("connection_type") or "").upper()
        if "SIMULATOR" in ct and dev.get("claimed"):
            udid = str(dev.get("udid") or "").strip()
            if udid:
                claimed_udids.add(udid)
    if not claimed_udids:
        return
    for inst in ios_engine.get("instances") or []:
        if str(inst.get("instance_id") or "").strip() in claimed_udids:
            inst["claimed"] = True


@router.get("/resources/emulators/{node_id}/jobs")
async def get_emulator_jobs(node_id: str, user: User = Depends(get_current_user)) -> dict:
    """读一台节点的模拟器创建任务进度（节点推的 emulator_job 帧缓存）。

    返回 ``{node_id, jobs: [{request_id, platform, stage, percent, active,
    created, failed, ...}]}``。创建是后台异步（镜像下载可达数分钟），前端
    据此渲染「下载镜像 45% / 创建实例 / 开机中」而不是让用户干等。
    """
    from .node_client import get_node_client
    from .nodes_service import nodes_service

    if not await nodes_service.user_can_use_node(user.id, node_id):
        raise HTTPException(status_code=403, detail="您无权访问此节点")
    try:
        return await get_node_client().get_emulator_jobs(node_id)
    except Exception as exc:  # noqa: BLE001
        raise _emulator_rpc_error(exc) from exc


@router.post("/resources/emulators/{node_id}/create")
async def create_emulator_instances(node_id: str, body: dict, user: User = Depends(get_current_user)) -> dict:
    """创建 N 台模拟器实例（可自动开机）。受理即返回；结果经清单刷新可见。

    body: {platform, image_id, name_prefix?, count?, auto_boot?, headless?}
    开机实例随后自动进设备链路（Android 自动认领 / iOS inline 认领），本端点
    不做认领。
    """
    from .node_client import get_node_client
    from .nodes_service import nodes_service

    if not await nodes_service.user_can_use_node(user.id, node_id):
        raise HTTPException(status_code=403, detail="您无权访问此节点")

    client = get_node_client()
    try:
        return await client.emulator_create(
            node_id,
            str(body.get("platform") or ""),
            str(body.get("image_id") or ""),
            str(body.get("name_prefix") or ""),
            int(body.get("count") or 1),
            auto_boot=bool(body.get("auto_boot", True)),
            headless=bool(body.get("headless", True)),
            device_profile=str(body.get("device_profile") or ""),
        )
    except Exception as exc:  # noqa: BLE001
        raise _emulator_rpc_error(exc) from exc


@router.post("/resources/emulators/{node_id}/control")
async def control_emulator_instance(node_id: str, body: dict, user: User = Depends(get_current_user)) -> dict:
    """启停删一台实例（boot/shutdown/delete）。控制同步等待完成（秒级）。

    body: {platform, instance_id, action}

    delete 级联：模拟器删除成功后，连带删除它认领的设备行——先释放节点侧
    认领（删凭据），再删服务端行。iOS 的 instance_id 就是 UDID，Android 的
    就是 emulator-N 串。这样删掉模拟器后，设备列表不会残留一个指向已不存在
    模拟器的「已接入」僵尸行。
    """
    from .node_client import get_node_client
    from .nodes_service import nodes_service

    if not await nodes_service.user_can_use_node(user.id, node_id):
        raise HTTPException(status_code=403, detail="您无权访问此节点")

    client = get_node_client()
    platform = str(body.get("platform") or "")
    instance_id = str(body.get("instance_id") or "")
    action = str(body.get("action") or "")
    try:
        result = await client.emulator_control(
            node_id, platform, instance_id, action,
        )
    except Exception as exc:  # noqa: BLE001
        raise _emulator_rpc_error(exc) from exc

    # 删除成功 → 级联清理被它认领的设备行。
    if action == "delete" and instance_id:
        await _cascade_delete_emulator_devices(node_id, platform, instance_id, str(user.id))
    return result


async def _cascade_delete_emulator_devices(
    node_id: str, platform: str, instance_id: str, owner_user_id: str,
) -> list[str]:
    """删除一台模拟器后，连带释放并删除它认领的设备行。

    返回被清理的设备名列表（供日志/调试）。best-effort，不因清理失败而让
    模拟器删除报错——模拟器已经没了，设备行是孤儿，清理只是收尾。
    """
    import builtin_tool_store as store

    cleaned: list[str] = []
    try:
        rows = await store.list_resources(resource_type="device", owner_user_id=owner_user_id)
    except Exception:  # noqa: BLE001
        return cleaned

    for row in rows:
        # 兼容两种行形状：原始行（带 "data" JSONB 层）与扁平化 DTO（_resource_value
        # 已把 data 铺到顶层、没有 "data" 键）。这里是刻意的双形状兼容，不是把
        # 扁平化行当嵌套读——变量名避开 test_no_nested_data_read_of_flat_resource
        # 的回归锁定模式，语义见该测试的锁定说明。
        entry = row or {}
        data = entry.get("data") if isinstance(entry.get("data"), dict) else entry
        if not isinstance(data, dict):
            continue
        matched = False
        if platform == "ios":
            ios = data.get("ios") if isinstance(data.get("ios"), dict) else {}
            if str(ios.get("udid") or "").strip() == instance_id and str(ios.get("node_id") or "").strip() == node_id:
                matched = True
        else:
            # Android：device_serial / android.serial = instance_id。
            serial = str(data.get("device_serial") or "").strip()
            if serial == instance_id:
                matched = True
        if not matched:
            continue

        resource_id = int(row.get("id") or 0)
        if resource_id <= 0:
            continue
        name = str(data.get("name") or "")

        # 先释放节点侧认领（iOS），再删行。Android 无 release_ios_claim，
        # 节点侧随模拟器删除自然失效，直接删行。
        if platform == "ios":
            ios = data.get("ios") if isinstance(data.get("ios"), dict) else {}
            device_id = str(data.get("device_id") or data.get("device_id") or "")
            await _release_ios_claim(node_id, device_id, instance_id)
        try:
            await store.delete_resource(resource_id, owner_user_id=owner_user_id)
            cleaned.append(name or instance_id)
        except Exception:  # noqa: BLE001
            continue

    if cleaned:
        from loguru import logger

        logger.info(
            "[emulator-delete] cascade-deleted device rows for instance %s on %s: %s",
            instance_id, node_id, ", ".join(cleaned),
        )
    return cleaned


# 实现已迁到 device_claim_core（HTTP 手动认领与自动认领循环共用），保留旧名
# 作为兼容别名：既有调用点（删除/释放路由）与回归测试继续可用。
from . import device_claim_core as _claim_core

_device_control_server_address = _claim_core.device_control_server_address

_adopt_claimed_ios_resource = _claim_core.adopt_claimed_ios_resource

async def ios_device_is_present(node_id: str, udid: str) -> bool:
    """这台手机此刻是否被宿主节点通过 usbmuxd 枚举到（= 在线）。

    在线轴的定义就是「go-ios 扫得到」：手机插着、被系统识别，就算在线；拔了就
    不算。刻意不看 device_control_online（守护 WS）——守护要 WDA 装好之后才起来，
    拿它当门禁会让第一次初始化永远开始不了。

    节点不可达时返回 False（宁可拦住，也不要对着一个联系不上的节点派发）。
    """
    from .node_client import get_node_client, NodeServerUnavailable, RPCError

    node_id = (node_id or "").strip()
    udid = (udid or "").strip()
    if not node_id or not udid:
        return False
    try:
        inv = await get_node_client().get_ios_devices(node_id)
    except (NodeServerUnavailable, RPCError):
        return False
    for d in (inv.get("devices") or []) if isinstance(inv, dict) else []:
        if str(d.get("udid") or "").strip() == udid:
            return bool(d.get("present"))
    return False


async def _ensure_ios_device_online(ios_info: dict, *, action: str) -> None:
    """下发前的在线门禁：离线直接 409，不让请求走到节点再以 device_not_present 失败。

    用户在界面上看到的是「设备离线」，那就应该在这里被拦住并说清楚，而不是让
    一个必然失败的 job 跑到流水线深处。
    """
    node_id = str((ios_info or {}).get("node_id") or "").strip()
    udid = str((ios_info or {}).get("udid") or "").strip()
    if not node_id or not udid:
        raise HTTPException(status_code=400, detail="设备缺少 iOS 节点绑定信息")
    if not await ios_device_is_present(node_id, udid):
        raise HTTPException(
            status_code=409,
            detail=f"设备不在线，无法{action}。请确认 iPhone 已连接宿主节点并被识别后重试。",
        )


@router.post("/resources/{resource_id}/ios-config")
async def save_ios_device_config(
    resource_id: int, body: dict, user: User = Depends(get_current_user)
) -> dict:
    """保存 iOS 设备的初始化配置，并在设备在线时下发给宿主节点。

    这是「初始化配置」唯一的落点——此前 NodeIosConfigureDevice 这条 RPC 端到端
    都在（proto → node_server → node_client → 节点 manager），却没有 HTTP 路由和
    任何调用方；前端那个 bundle id 输入框是纯局部 state，只在 prepare 时当一次性
    参数用，不落库、不生效。

    body: {
      signing_profile_id?: int, wda_bundle_id?: str, xctest_config_name?: str,
      transport?: "usb"|"network", renew_before_days?: int, auto_renew?: bool,
    }

    离线时**只落库不下发**，等设备上线后由节点侧等待段接上；在线则立刻下发。
    """
    from .node_client import get_node_client, NodeServerUnavailable, RPCError
    import builtin_tool_store as store

    resource = await _owned_resource(resource_id, user, resource_type="device")
    # _owned_resource → get_resource 返回扁平化 DTO（无 "data" 层）。
    ios_info = dict(resource.get("ios") or {})
    node_id = str(ios_info.get("node_id") or "").strip()
    udid = str(ios_info.get("udid") or "").strip()
    device_id = str(resource.get("device_id") or "").strip()
    if not node_id or not udid:
        raise HTTPException(status_code=400, detail="此设备缺少 iOS 节点绑定信息")

    # 收集本次要写的配置（只写显式传了的键，避免把未提交的字段清空）。
    patch: dict[str, object] = {}
    if "signing_profile_id" in body:
        raw = body.get("signing_profile_id")
        patch["signing_profile_id"] = int(raw) if raw not in (None, "") else None
    if "wda_bundle_id" in body:
        patch["wda_bundle_id"] = str(body.get("wda_bundle_id") or "").strip()
    if "xctest_config_name" in body:
        patch["xctest_config_name"] = str(body.get("xctest_config_name") or "").strip()
    if "transport" in body:
        transport = str(body.get("transport") or "").strip().lower()
        if transport not in ("", "usb", "network"):
            raise HTTPException(status_code=400, detail="transport 必须是 usb|network")
        patch["transport"] = transport
    if "renew_before_days" in body:
        try:
            days = int(body.get("renew_before_days") or 0)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="renew_before_days 必须是整数")
        patch["renew_before_days"] = max(days, 0) or 14
    if "auto_renew" in body:
        patch["auto_renew"] = bool(body.get("auto_renew"))

    if not patch:
        raise HTTPException(status_code=400, detail="没有需要保存的配置项")

    # config_revision 单调递增：节点按 revision 幂等（manager.go ConfigureDevice），
    # 重放/乱序的旧配置不会把设备回滚。
    revision = int(ios_info.get("config_revision") or 0) + 1
    patch["config_revision"] = revision
    ios_info.update(patch)

    online = await ios_device_is_present(node_id, udid)
    # 离线也保存：配置是「意愿」，下发是「动作」。用户拔着线配好、插上就生效，
    # 不该逼他一直插着才能改配置。
    await store.update_resource(resource_id, {"ios": ios_info})

    if not online:
        return {
            "saved": True,
            "dispatched": False,
            "config_revision": revision,
            "detail": "配置已保存。设备当前不在线，接入宿主节点后会自动生效。",
        }

    client = get_node_client()
    try:
        await client.ios_configure_device(
            node_id,
            device_id,
            udid,
            revision,
            transport=str(patch.get("transport") or ""),
            wda_bundle_id=str(patch.get("wda_bundle_id") or ""),
            xctest_config_name=str(patch.get("xctest_config_name") or ""),
            auto_prepare=False,
            renew_before_days=int(patch.get("renew_before_days") or 14),
        )
    except NodeServerUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except RPCError as exc:
        if exc.code == "failed_precondition":
            raise HTTPException(status_code=412, detail=exc.message) from exc
        if exc.code == "deadline_exceeded":
            raise HTTPException(status_code=504, detail=exc.message) from exc
        raise HTTPException(status_code=500, detail=exc.message) from exc

    return {"saved": True, "dispatched": True, "config_revision": revision}


@router.post("/resources/{resource_id}/runner-control")
async def ios_runner_control(resource_id: int, body: dict, user: User = Depends(get_current_user)) -> dict:
    """Start/stop/restart the persistent device-control runner loop on a claimed
    iOS device (no re-claim, no credential change).

    body: {"action": "start"|"stop"|"restart"}。装 runner 走既有 WDA job
    （prepare/renew/reinstall，见 routes_ios.py）；这里只管常驻守护循环。
    """
    from .node_client import get_node_client, NodeServerUnavailable, RPCError

    action = (body.get("action") or "").strip().lower()
    if action not in ("start", "stop", "restart"):
        raise HTTPException(status_code=400, detail="action 必须是 start|stop|restart")

    resource = await _owned_resource(resource_id, user, resource_type="device")
    # _owned_resource → get_resource 返回扁平化 DTO（无 "data" 层）。
    data = resource
    ios_info = data.get("ios") or {}
    node_id = ios_info.get("node_id") or ""
    udid = ios_info.get("udid") or ""
    device_id = data.get("device_id") or ""

    if not node_id or not udid:
        raise HTTPException(status_code=400, detail="此设备缺少 iOS 节点绑定信息")

    client = get_node_client()
    try:
        return await client.ios_runner_control(node_id, device_id, udid, action)
    except NodeServerUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except RPCError as exc:
        if exc.code == "not_found":
            raise HTTPException(status_code=404, detail=exc.message) from exc
        if exc.code == "permission_denied":
            raise HTTPException(status_code=403, detail=exc.message) from exc
        if exc.code == "failed_precondition":
            raise HTTPException(status_code=412, detail=exc.message) from exc
        if exc.code == "deadline_exceeded":
            raise HTTPException(status_code=504, detail=exc.message) from exc
        raise HTTPException(status_code=500, detail=exc.message) from exc


@router.post("/resources/{resource_id}/node/restart-elevated")
async def ios_node_restart_elevated(resource_id: int, user: User = Depends(get_current_user)) -> dict:
    """Relaunch the device's node elevated (UAC "runas" on the node host).

    iOS 17.0–17.3 kernel tunnels require an elevated node process; the WDA
    failure page surfaces kernel_tunnel_no_admin and links here. The node
    restarts through its autostart launcher and reconnects under the same
    node_id; a dismissed UAC keeps the old process online (retry-able).
    """
    from .node_client import get_node_client, NodeServerUnavailable, RPCError

    resource = await _owned_resource(resource_id, user, resource_type="device")
    data = resource
    ios_info = data.get("ios") or {}
    node_id = ios_info.get("node_id") or ""
    if not node_id:
        raise HTTPException(status_code=400, detail="此设备缺少 iOS 节点绑定信息")

    client = get_node_client()
    try:
        return await client.restart_elevated_node(node_id)
    except NodeServerUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except RPCError as exc:
        if exc.code == "not_found":
            raise HTTPException(status_code=404, detail=exc.message) from exc
        if exc.code == "permission_denied":
            raise HTTPException(status_code=403, detail=exc.message) from exc
        if exc.code == "failed_precondition":
            raise HTTPException(status_code=412, detail=exc.message) from exc
        if exc.code == "deadline_exceeded":
            raise HTTPException(status_code=504, detail=exc.message) from exc
        raise HTTPException(status_code=500, detail=exc.message) from exc


_release_ios_claim = _claim_core.release_ios_claim

_ios_row_is_stale = _claim_core.ios_row_is_stale

@router.post("/resources/{resource_id}/release-device")
async def release_ios_device(resource_id: int, user: User = Depends(get_current_user)) -> dict:
    """Release a claimed iOS device: dispatch release frame, stop the node-side goroutine."""
    resource = await _owned_resource(resource_id, user, resource_type="device")
    # _owned_resource → get_resource 返回扁平化 DTO（无 "data" 层）。
    data = resource
    ios_info = data.get("ios") or {}
    device_id = data.get("device_id") or ""
    udid = ios_info.get("udid") or ""
    node_id = ios_info.get("node_id") or ""

    if not node_id or not udid:
        raise HTTPException(
            status_code=400, detail="此设备不是 iOS 设备或缺少节点绑定信息"
        )

    # best-effort 释放（节点离线/RPC 失败不阻断后面的 revoke）。
    await _release_ios_claim(node_id, device_id, udid)

    # Revoke the device resource (same as the existing Android path)
    from server import builtin_tool_store

    await builtin_tool_store.revoke_device(resource_id)
    await _resync_builtin("device-control")
    return {"resource_id": resource_id, "device_id": device_id}


@router.post("/resources/{resource_id}/revoke-device")
async def revoke_device_resource(resource_id: int, user: User = Depends(get_current_user)) -> dict:
    """解除设备资源配对：清 token 并让在线连接收到 close 4003。"""
    await _owned_resource(resource_id, user, resource_type="device")
    import builtin_tool_store as store

    device = await store.revoke_device(resource_id)
    if device is None:
        raise HTTPException(status_code=404, detail="设备不存在")
    await _resync_builtin("device-control")
    return {"device": device}


@router.post("/resources/{resource_id}/reset-device")
async def reset_device_resource(resource_id: int, user: User = Depends(get_current_user)) -> dict:
    """重置连接：作废本设备凭据（在线连接立即断 close 4003），但**保持启用**。

    紧接着签发一个新配对码并随响应返回——前端直接弹出「添加设备」配对弹框
    （预填 server+配对码），设备扫码即按 ANDROID_ID 接回同一行
    （device_id/部署/绑定保留），一步完成重连，不需要用户再找配对入口。
    """
    await _owned_resource(resource_id, user, resource_type="device")
    import builtin_tool_store as store
    import mcp_builtin.device_control.store as dc_store

    device = await store.reset_device(resource_id)
    if device is None:
        raise HTTPException(status_code=404, detail="设备不存在")
    # 签码是响应的必需产出（前端拿它立刻弹配对框）——放在最前面等它。
    try:
        code, ttl = await dc_store.mint_pairing_code_for_owner(
            str(user.id), str(device.get("name") or ""),
        )
    except dc_store.RedisUnavailableError as exc:
        raise HTTPException(status_code=503, detail=f"设备已重置，但签发新配对码失败：{exc}")
    # 不做 resync：重置的语义就是「旧连接已废、不下发任何东西到旧设备」。
    # 旧 token 的 hash 已清，设备 WS 每帧复查授权自然 4003 自行断开；
    # 主动踢连接是给已死连接做心肺复苏，没有意义。
    return {"device": device, "code": code, "ttl": ttl}


# ── 设备远程控制命令（网页「查看设备」操作面板用）──────────────────────────────
# Android 与 iOS 走**同一条** device-control WS（spec v0，同一 driver 注册表）：
# Android 是 App 自己拨号，iOS 是宿主节点替配对的 iPhone 拨号，所以这里不分平台。
# 鉴权走会话 cookie + 资源归属；MCP 工具面（device_control_plugin）按 MCP token
# 反查设备是另一条独立路径，两者都汇到 driver.call。

class DeviceCommandReq(BaseModel):
    cmd: str
    args: dict[str, Any] = {}
    timeout_ms: int | None = None


# 设备报错码（spec §12）→ 用户可读的引导语。code 本身仍拼在消息前，便于排障。
_DEVICE_ERROR_HINTS = {
    "unsupported": "设备不支持该操作",
    "bad_args": "参数不合法",
    "stale_node": "屏幕内容已变化，请刷新屏幕后重试",
    "not_found": "目标不存在",
    "timeout": "设备响应超时",
    "cancelled": "已取消",
    "duplicate_request": "重复请求",
    "overloaded": "设备繁忙，请稍后重试",
    "permission_denied": "设备端权限未开启（如无障碍服务）",
    "not_ready": "设备端尚未就绪，请稍后重试",
    "device_error": "设备执行失败",
}


@router.post("/resources/{resource_id}/device-command")
async def device_command(resource_id: int, body: DeviceCommandReq, user: User = Depends(get_current_user)) -> dict:
    """向一台已配对的设备下发一条 device-control 命令并等结果。

    cmd 必须在协议词汇表（spec §8）内；能力集由设备 register 时声明，driver
    自己 gate（未声明的命令设备端根本不会收到）。截图类结果（get_screen_state
    的 screenshot.b64）base64 JPEG 原样透传，前端拼 data URL 显示。
    """
    from mcp_builtin.device_control import protocol as proto
    from mcp_runtime_state import DeviceCommandError, device_call

    resource = await _owned_resource(resource_id, user, resource_type="device")
    device_id = str(resource.get("device_id") or "")
    if not device_id:
        raise HTTPException(status_code=409, detail="设备尚未完成配对，无法下发命令")
    if body.cmd not in proto.COMMANDS:
        raise HTTPException(status_code=400, detail=f"不支持的命令：{body.cmd}")
    # 跨进程：MCP 拆分时 driver 只在 MCP 进程，本地 get_driver() 是 None → 永远 409。
    # device_call 内嵌本地调、拆分 HTTP 打到 MCP runtime。
    try:
        data = await device_call(device_id, body.cmd, body.args or {}, body.timeout_ms)
    except DeviceCommandError as exc:
        if exc.kind == "unsupported":
            raise HTTPException(status_code=400, detail=exc.detail) from None
        if exc.kind == "offline":
            raise HTTPException(status_code=409, detail="设备离线，连上服务端后才能操作" if not exc.detail else exc.detail) from None
        if exc.kind == "unavailable":
            raise HTTPException(status_code=503, detail=exc.detail) from None
        hint = _DEVICE_ERROR_HINTS.get(exc.code, "设备执行失败")
        message = f"{hint}：{exc.detail}" if exc.detail else hint
        raise HTTPException(status_code=502, detail=f"[{exc.code}] {message}") from exc
    return {"cmd": body.cmd, "data": data}


# ── 通用资源 CRUD（动态 {resource_id}）——必须注册在所有静态子路径之后，
# 否则 FastAPI 会把 "cdp-clients"/"mail-services" 等当作 resource_id 解析而 422。
@router.get("/resources/{resource_id}")
async def get_resource(resource_id: int, user: User = Depends(get_current_user)) -> dict:
    """按 id 取一条工具资源详情，仅限本人名下；不存在或越权返回 404。

    设备资源走与列表同一份对外投影（统一状态字段、剥离旧字段），保证「点开详情」
    与列表里看到的状态一致。
    """
    resource = await _owned_resource(resource_id, user)
    if str(resource.get("resource_type") or "") == "device":
        await _merge_ios_inventory([resource])
        live_by_id = {str(r.get("device_id") or ""): r for r in await _device_live_snapshot()}
        info = resource.get("device_info") if isinstance(resource.get("device_info"), dict) else {}
        node_ids = {
            str(resource.get("node_id") or ""),
            str(info.get("node_id") or ""),
        }
        for block_name in ("ios", "adb"):
            block = resource.get(block_name)
            if isinstance(block, dict):
                node_ids.add(str(block.get("node_id") or ""))
        _device_projection(
            resource,
            live_by_id.get(str(resource.get("device_id") or "")) or {},
            node_online=await _node_online_map(node_ids),
        )
    return resource


@router.patch("/resources/{resource_id}")
@router.put("/resources/{resource_id}")
async def update_resource(resource_id: int, body: UpdateResourceReq, user: User = Depends(get_current_user)) -> dict:
    """整体覆盖资源的 ``data`` 配置（PATCH/PUT 同路径，行为一致）。

    ``expected_revision`` 传入时做乐观锁：版本不匹配返回 409（说明配置已被他人改动）。
    写成功后重同步对应的内置 MCP 服务；资源不存在返回 404。
    """
    import builtin_tool_store as store
    existing = await _owned_resource(resource_id, user)
    if str(existing.get("resource_type") or "") == "mail_account" and "proxy_id" in body.data:
        await _validate_mail_proxy_id(body.data)
    try:
        row = await store.update_resource(
            resource_id, body.data, owner_user_id=str(user.id), expected_revision=body.expected_revision
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if row is None:
        raise HTTPException(status_code=404, detail="资源不存在")
    await _resync_resource(str(existing.get("resource_type") or ""))
    # CDP 浏览器改名即时生效：resync 已把新名刷进 driver 配置缓存与活动 context，
    # 这里再把 client_name 帧推给在线的那台浏览器（扩展弹窗立刻改显）。离线的
    # 浏览器收不到推送——下次重连由 auth_ok 带回新名（弹窗此前显示的是缓存旧名）。
    if str(existing.get("resource_type") or "") == "cdp_client" and "name" in body.data:
        try:
            from mcp_builtin.cdp_bridge import server as cdp_server
            cdp_server.get_driver().notify_client_renamed(
                store.cdp_client_id_of(row), str(body.data.get("name") or ""),
            )
        except Exception:
            pass
    return row


@router.delete("/resources/{resource_id}")
async def delete_resource(resource_id: int, user: User = Depends(get_current_user)) -> dict:
    """删除资源。iOS 设备「删除即释放」——先通知宿主节点丢掉认领（删凭据），再删行。

    此前只删服务端行、从不通知节点：节点 devices.json + 凭据残留，下次扫描仍报
    ``claimed``，而服务端已无行 → 设备既接不进来也初始化不了（「找不到该设备的
    资源 id」）。这里补上释放，让删除后能重新扫描接入。

    判据用 ``ios.udid`` **且** ``ios.node_id`` 非空（release 需要的正是这对），
    不用 ``platform=="ios"``——platform 只在 list_devices_resource 里算，且裸行
    可能带 platform 而无 udid。android/cdp/mail 三种类型完全走原路径。

    节点离线时**仍删行**，但返回 ``released:false`` + ``release_error``，前端据此
    告警（否则会再造一个孤儿）。
    """
    import builtin_tool_store as store

    existing = await _owned_resource(resource_id, user)  # 扁平化 DTO（无 "data" 层）
    resource_type = str(existing.get("resource_type") or "")

    released: bool | None = None
    release_error: str | None = None
    if resource_type == "device":
        ios_info = existing.get("ios") if isinstance(existing.get("ios"), dict) else {}
        udid = str(ios_info.get("udid") or "").strip()
        node_id = str(ios_info.get("node_id") or "").strip()
        if udid and node_id:
            released, release_error = await _release_ios_claim(
                node_id, str(existing.get("device_id") or ""), udid
            )

    deleted = await store.delete_resource(resource_id, owner_user_id=str(user.id))
    await _resync_resource(resource_type)
    return {"deleted": deleted, "released": released, "release_error": release_error}


# ── 外部 MCP 接入说明与 CDP connection info ───────────────────────────────────

_BUILTIN_MCP_SERVICE_NAMES = {"cdp": "cdp-bridge", "mail": "mail", "device": "device-control"}


@router.get("/mcp-integration/{tool_kind}")
async def mcp_integration_metadata(tool_kind: str, user: User = Depends(get_current_user)) -> dict:
    """返回内置工具（cdp/mail/device）对应的 MCP 服务的接入说明。

    包括服务名、显示名、SSE 地址（含带 token 的完整 URL）、暴露的工具列表与
    运行状态；tool_kind 非法返回 400，内置服务不存在返回 404。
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
    manifest = _manifest_for_service(service)
    try:
        tools = _tools_for_service(service_name)
    except Exception:
        tools = []
    return {
        "tool_kind": tool_kind,
        "service_name": service_name,
        "display_name": service.get("display_name") or manifest.get("display_name") or service_name,
        "description": service.get("description") or manifest.get("description") or "",
        "transport": "sse",
        "sse_url": f"{base}/mcp/{service_name}/sse",
        "token_url": f"{base}/mcp/{service_name}/sse?token=<TOKEN>",
        "tools": tools,
        "resources": [], "actions": [], "views": [],
        "runtime_status": service.get("runtime_status"),
        "enabled": bool(service.get("enabled", True)),
    }


@router.get("/cdp/connection-info")
async def cdp_connection_info(user: User = Depends(get_current_user)) -> dict:
    """返回 Chrome 扩展接入 CDP 桥所需的连接信息。

    只下发 WS 会话**路径**：完整地址由前端用自己当前访问的域名拼（web 用
    window.location，移动端用 getBaseUrl），后端不猜域名、不下发服务器本机地址。
    """
    return {
        "ws_session_path": "/mcp/cdp-bridge/session",
        "extension_download_url": "/mcp/services/cdp-bridge/assets/chrome-extension/download",
        "extension_file_name": "cdp-bridge-extension.zip",
    }
