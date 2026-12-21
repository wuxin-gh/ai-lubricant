"""MCP Runtime 管理 API（管理员鉴权）。

热加载流程：
  custom 类：list_versions → security-check（人工触发）→ activate（要求 security_status=passed）
  builtin 类：start 直接 activate_builtin（vendored adapter，不走 exec / security-check）
"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel

import mcp_plugin_store
from .registry import registry
from .security_review import run_security_check
from .plugin_loader import PluginLoadError
from .configuration import build_builtin_snapshot, _manifest_for_service

router = APIRouter(prefix="/mcp/admin", tags=["mcp-runtime-admin"])


async def _require_admin(request: Request) -> None:
    from admin import _require_admin as _ra
    await _ra(request.headers.get("authorization"))


async def _service_env(service: dict) -> dict:
    """读取 custom 服务环境变量；builtin 统一走配置 snapshot builder。"""
    env = await mcp_plugin_store.get_service_env(service["id"])
    return env or dict(service.get("env_template") or {})


async def _service_auth(service: dict) -> dict:
    """读取 custom 服务鉴权快照；builtin 统一走配置 snapshot builder。"""
    return await mcp_plugin_store.get_service_auth(service["id"])


@router.post("/services/{service_id}/start")
async def start_service(service_id: int, request: Request):
    """启动一个 MCP 服务。

    - builtin：runtime 的一体部分，常驻运行；start 退化为幂等「确保已注册 + 配置已下发」，
      不调用生命周期启停。工具恒在、扩展连接不断。
    - custom：active version 热加载（要求 security_status=passed）。
    """
    await _require_admin(request)
    result = await start_service_core(service_id)
    if not result["ok"]:
        raise HTTPException(result.get("code", 400), result.get("error", "启动失败"))
    return result


async def start_service_core(service_id: int) -> dict:
    """启动内核：router 与安装编排器共用，无鉴权、用结构化结果而非 HTTPException。

    返回 {"ok", "status", "tools", "error", "code"}。失败时 ok=False，error 是人话、
    code 是建议 HTTP 状态（供 router 抛）。编排器据此决定走 error 还是下一步。
    """
    service = await mcp_plugin_store.get_service(service_id)
    if not service:
        return {"ok": False, "error": "service not found", "code": 404, "status": "error", "tools": 0}
    name = service["name"]
    kind = service.get("kind") or "stdio"
    is_builtin = bool(service.get("builtin")) or kind == "builtin"
    # stdio 类：不在本进程拉起子进程，转发给独立执行器（污染面隔离在执行器边界内）。
    # 本期只留转发点；执行器未部署时 activate_stdio 抛 PluginLoadError，如实标错。
    is_stdio = (not is_builtin) and (service.get("transport") == "stdio" or kind == "stdio")
    is_sse = (not is_builtin) and (kind == "sse")
    if is_builtin:
        snapshot = await build_builtin_snapshot(service)
        env = snapshot.env
        auth = {"auth_enabled": snapshot.auth_enabled, "allowed_tokens": snapshot.allowed_tokens}
    else:
        env = await _service_env(service)
        auth = await _service_auth(service)

    try:
        if is_builtin:
            existing = registry.get(name)
            if existing is not None:
                plugin = await registry.update_builtin_config(
                    name, env=env,
                    resources=snapshot.resources,
                    enabled=snapshot.enabled,
                    auth_enabled=auth["auth_enabled"],
                    allowed_tokens=auth["allowed_tokens"],
                )
            else:
                plugin = await registry.activate_builtin(
                    name, env=env,
                    resources=snapshot.resources,
                    enabled=snapshot.enabled,
                    auth_enabled=auth["auth_enabled"],
                    allowed_tokens=auth["allowed_tokens"],
                )
        elif is_stdio:
            from .stdio_executor import StdioSpec
            spec = StdioSpec.from_service(service, env=env)
            plugin = await registry.activate_stdio(
                name, spec,
                auth_enabled=auth["auth_enabled"],
                allowed_tokens=auth["allowed_tokens"],
            )
        elif is_sse:
            url = service.get("url")
            if not url:
                return {"ok": False, "error": "sse 服务缺少 url", "code": 400, "status": "error", "tools": 0}
            plugin = await registry.activate_sse(
                name, url,
                headers=service.get("headers") or {},
                auth_enabled=auth["auth_enabled"],
                allowed_tokens=auth["allowed_tokens"],
            )
        else:
            version = await mcp_plugin_store.get_active_version(service_id)
            if not version:
                return {"ok": False, "error": "服务没有可用的已发布版本，先创建并激活版本", "code": 409, "status": "error", "tools": 0}
            if version.get("security_status") != "passed":
                return {"ok": False, "error": f"安全检查未通过（当前: {version.get('security_status')}），不能启动", "code": 409, "status": "error", "tools": 0}
            if not version.get("code", "").strip():
                return {"ok": False, "error": "版本没有插件代码", "code": 400, "status": "error", "tools": 0}
            plugin = await registry.activate_custom(
                name, version["code"], env=env,
                auth_enabled=auth["auth_enabled"],
                allowed_tokens=auth["allowed_tokens"],
            )
    except PluginLoadError as e:
        await mcp_plugin_store.mark_runtime_error(service["id"], str(e))
        return {"ok": False, "error": f"插件加载失败: {e}", "code": 400, "status": "error", "tools": 0}
    except Exception as e:
        await mcp_plugin_store.mark_runtime_error(service["id"], str(e))
        return {"ok": False, "error": f"启动失败: {e}", "code": 500, "status": "error", "tools": 0}

    tools_cache = [
        {"name": t.name, "description": t.description, "input_schema": t.params, "service_name": name}
        for t in plugin.tools
    ]
    if not is_builtin:
        await mcp_plugin_store.set_service_enabled(service_id, True)
    version_id = service.get("active_version_id")
    if version_id:
        await mcp_plugin_store.activate_version(int(version_id), tools_cache=tools_cache)
    else:
        await mcp_plugin_store.mark_runtime_status(service_id, "loaded", tools_cache=tools_cache)
    return {"ok": True, "status": "loaded", "tools": len(plugin.tools), "tools_cache": tools_cache}



@router.post("/services/{service_id}/stop")
async def stop_service(service_id: int, request: Request):
    """停止一个 MCP 服务（从 runtime 卸载，不改 enabled/版本）。

    builtin 不可停止——它是 runtime 的常驻部分；custom 正常 deactivate。
    """
    await _require_admin(request)
    return await stop_service_core(service_id)


async def stop_service_core(service_id: int) -> dict:
    """stop 内核：router 与安装编排器共用，无鉴权、用结构化结果。

    失败时抛 HTTPException（与 router 抛错语义一致），调用方可按需捕获。
    """
    service = await mcp_plugin_store.get_service(service_id)
    if not service:
        raise HTTPException(404, "service not found")
    is_builtin = bool(service.get("builtin")) or (service.get("kind") or "stdio") == "builtin"
    if is_builtin:
        raise HTTPException(400, "内置服务常驻运行，不可停止")
    await registry.deactivate(service["name"])
    await mcp_plugin_store.set_service_enabled(service_id, False)
    await mcp_plugin_store.mark_runtime_status(service_id, "stopped")
    return {"ok": True, "status": "stopped"}


@router.get("/services")
async def list_services(request: Request):
    """列出所有 MCP 服务记录。仅管理端。"""
    await _require_admin(request)
    return await mcp_plugin_store.list_services()


@router.get("/services/{service_id}/versions")
async def list_versions(service_id: int, request: Request):
    """列出某 MCP 服务的全部插件版本。仅管理端。"""
    await _require_admin(request)
    return await mcp_plugin_store.list_versions(service_id)


@router.get("/versions/{version_id}")
async def get_version(version_id: int, request: Request):
    """读取单个插件版本详情（含代码与配置快照）。仅管理端。"""
    await _require_admin(request)
    v = await mcp_plugin_store.get_version(version_id)
    if not v:
        raise HTTPException(404, "version not found")
    return v


class CreateVersionPayload(BaseModel):
    code: str = ""
    config_json: dict = {}
    author: str = ""
    source: str = "manual"


@router.post("/services/{service_id}/versions")
async def create_version(service_id: int, payload: CreateVersionPayload, request: Request):
    """为 MCP 服务新建一个插件版本（代码 + 配置快照，落库待审查）。仅管理端。"""
    await _require_admin(request)
    return await create_version_core(service_id, payload)


async def create_version_core(service_id: int, payload: CreateVersionPayload) -> dict:
    service = await mcp_plugin_store.get_service(service_id)
    if not service:
        raise HTTPException(404, "service not found")
    return await mcp_plugin_store.create_version(
        service_id,
        code=payload.code,
        config_json=payload.config_json,
        author=payload.author,
        source=payload.source,
    )


@router.post("/versions/{version_id}/security-check")
async def security_check(version_id: int, request: Request):
    """对插件版本执行安全审查（静态扫描 verdict/risk_level），通过后才能发布。仅管理端。"""
    await _require_admin(request)
    return await run_security_check(version_id)


@router.post("/versions/{version_id}/activate")
async def activate(version_id: int, request: Request):
    """把指定版本设为 active 并热加载到 runtime（替换当前运行实例）。

    前置：security_status 必须是 passed 且版本带代码，否则 409/400。
    加载成功会回写 tools_cache。仅管理端。
    """
    await _require_admin(request)
    return await activate_core(version_id)


async def activate_core(version_id: int) -> dict:
    version = await mcp_plugin_store.get_version(version_id)
    if not version:
        raise HTTPException(404, "version not found")
    if version.get("security_status") != "passed":
        raise HTTPException(409, f"安全检查未通过（当前: {version.get('security_status')}），不能发布")
    if not version.get("code", "").strip():
        raise HTTPException(400, "版本没有插件代码")

    service = await mcp_plugin_store.get_service(version["service_id"])
    if not service:
        raise HTTPException(404, "service not found")
    service_name = service["name"]

    env = await _service_env(service)
    auth = await _service_auth(service)
    try:
        plugin = await registry.activate_custom(
            service_name, version["code"], env=env,
            auth_enabled=auth["auth_enabled"],
            allowed_tokens=auth["allowed_tokens"],
        )
    except PluginLoadError as e:
        await mcp_plugin_store.mark_runtime_error(service["id"], str(e))
        raise HTTPException(400, f"插件加载失败: {e}")
    tools_cache = [
        {"name": t.name, "description": t.description, "input_schema": t.params, "service_name": service_name}
        for t in plugin.tools
    ]
    return await mcp_plugin_store.activate_version(version_id, tools_cache=tools_cache)


@router.post("/services/{service_id}/reload")
async def reload_service(service_id: int, request: Request):
    """热重载 MCP 服务运行配置（env/auth/manifest），不停止服务。

    builtin 仅原地更新 env/auth/resources；custom 用 active version 重新激活；
    内置 cdp-bridge 重载后还会广播一次可操作 agent 列表变更。仅管理端。
    """
    await _require_admin(request)
    return await reload_service_core(service_id)


async def reload_service_core(service_id: int) -> dict:
    """更新 MCP 服务运行配置（router 与安装编排器共用，无鉴权）。

    - builtin：常驻内置能力，不重建工具、不重新注册；仅把 env/auth/resources
      原地下发给 live driver 与 PluginContext。
    - custom：用当前 active version 的代码重新 activate_custom，env/auth 即时生效。
    """
    service = await mcp_plugin_store.get_service(service_id)
    if not service:
        raise HTTPException(404, "service not found")
    name = service["name"]
    kind = service.get("kind") or "stdio"
    is_builtin = bool(service.get("builtin")) or kind == "builtin"
    # stdio 类：转发给独立执行器（污染面隔离在执行器边界内）；本期只留转发点。
    is_stdio = (not is_builtin) and (service.get("transport") == "stdio" or kind == "stdio")
    is_sse = (not is_builtin) and (kind == "sse")
    if is_builtin:
        snapshot = await build_builtin_snapshot(service)
        env = snapshot.env
        auth = {"auth_enabled": snapshot.auth_enabled, "allowed_tokens": snapshot.allowed_tokens}
    else:
        env = await _service_env(service)
        auth = await _service_auth(service)

    # 内置服务未注册（异常路径）→ 退化为 start（首次注册）。
    if is_builtin and registry.get(name) is None:
        return await start_service_core(service_id)

    try:
        if is_builtin:
            plugin = await registry.update_builtin_config(
                name, env=env,
                resources=snapshot.resources,
                auth_enabled=auth["auth_enabled"],
                allowed_tokens=auth["allowed_tokens"],
            )
        elif is_stdio:
            from .stdio_executor import StdioSpec
            spec = StdioSpec.from_service(service, env=env)
            plugin = await registry.activate_stdio(
                name, spec,
                auth_enabled=auth["auth_enabled"],
                allowed_tokens=auth["allowed_tokens"],
            )
        elif is_sse:
            url = service.get("url")
            if not url:
                raise HTTPException(400, "sse 服务缺少 url")
            plugin = await registry.activate_sse(
                name, url,
                headers=service.get("headers") or {},
                auth_enabled=auth["auth_enabled"],
                allowed_tokens=auth["allowed_tokens"],
            )
        else:
            version = await mcp_plugin_store.get_active_version(service_id)
            if not version:
                raise HTTPException(409, "服务没有可用的已发布版本")
            if not version.get("code", "").strip():
                raise HTTPException(400, "版本没有插件代码")
            plugin = await registry.activate_custom(
                name, version["code"], env=env,
                auth_enabled=auth["auth_enabled"],
                allowed_tokens=auth["allowed_tokens"],
            )
    except PluginLoadError as e:
        await mcp_plugin_store.mark_runtime_error(service["id"], str(e))
        raise HTTPException(400, f"插件加载失败: {e}")
    except HTTPException:
        raise
    except Exception as e:
        await mcp_plugin_store.mark_runtime_error(service["id"], str(e))
        raise HTTPException(500, f"重载失败: {e}")

    tools_cache = [
        {"name": t.name, "description": t.description, "input_schema": t.params, "service_name": name}
        for t in plugin.tools
    ]
    version_id = service.get("active_version_id")
    if version_id:
        await mcp_plugin_store.activate_version(int(version_id), tools_cache=tools_cache)
    else:
        await mcp_plugin_store.mark_runtime_status(service_id, "loaded", tools_cache=tools_cache)
    # 管理端资源 API（MCP 市场里改 cdp_client 的 agent_ids 等）走的是这条 reload 链，
    # 不经 resync_builtin_service——所以通知也要在这里发一次，否则已连接的浏览器
    # 面板不会知道可操作 agent 列表变了。
    if is_builtin and name == "cdp-bridge":
        from .configuration import notify_cdp_agents_changed

        notify_cdp_agents_changed()
    return {"ok": True, "status": "reloaded", "tools": len(plugin.tools)}




async def _dispatch_service_capability(service_id: int, kind: str, key: str, arguments: dict) -> dict:
    service = await mcp_plugin_store.get_service(service_id)
    if not service:
        raise HTTPException(404, "service not found")
    manifest = _manifest_for_service(service)
    declared = ((manifest.get("config") or {}).get(f"{kind}s") or {})
    definition = declared.get(key)
    if not isinstance(definition, dict):
        raise HTTPException(404, f"未知配置{'动作' if kind == 'action' else '视图'}: {key}")
    binding = str(definition.get("binding") or "")
    if not binding or binding.split(".")[-1] != key:
        raise HTTPException(500, f"配置{'动作' if kind == 'action' else '视图'} binding 无效: {binding}")
    try:
        if kind == "action":
            return await registry.call_action(service["name"], key, arguments)
        return await registry.query_view(service["name"], key, arguments)
    except KeyError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post("/services/{service_id}/actions/{action_key}")
async def execute_service_action(service_id: int, action_key: str, request: Request, response: Response):
    """执行 MCP 服务 runtime 插件声明的 action（实时直达，不经落库）。

    响应带 no-store 头防缓存；调用参数取 body 的 ``value`` 字段（无该字段时整个 body 作参数）。
    action 未在 manifest 声明返回 404，binding 无效返回 500。仅管理端。
    """
    await _require_admin(request)
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
    response.headers["Pragma"] = "no-cache"
    payload = await request.json()
    arguments = payload.get("value", payload) if isinstance(payload, dict) else {}
    data = await _dispatch_service_capability(service_id, "action", action_key, arguments)
    return {"data": data, "meta": {"realtime": True}}


@router.get("/services/{service_id}/views/{view_key}")
async def query_service_view(service_id: int, view_key: str, request: Request):
    """查询 MCP 服务 runtime 插件声明的 view（实时只读，query 参数作过滤条件）。仅管理端。"""
    await _require_admin(request)
    data = await _dispatch_service_capability(service_id, "view", view_key, dict(request.query_params))
    return {"data": data, "meta": {"realtime": True}}


# ── 运行时连接状态（跨进程读）──────────────────────────────────────────────
# 拆分部署后 CDP 浏览器/设备的真实连接只活在 MCP runtime 进程内存；main 上的
# 管理接口若直接 import driver 读自己内存，永远拿不到状态（浏览器全显离线）。
# 这里把运行态快照暴露成 HTTP，main 侧「MCP 拆出时走 HTTP、内嵌时本地读」。
@router.get("/runtime-state")
async def runtime_state(request: Request):
    """本进程的运行时连接快照：CDP 客户端 + 设备在线 + 浏览器代理 Profile。

    供数据服务（main）在 MCP 拆分部署时拉取（内嵌部署直接本地读，不走这）。
    鉴权走内部 token（AGENT_INTERNAL_TOKEN），不走管理员鉴权——这是进程间调用。
    """
    import os
    expected = (os.environ.get("AGENT_INTERNAL_TOKEN") or "").strip()
    got = (request.headers.get("x-internal-token") or "").strip()
    if expected and got != expected:
        raise HTTPException(status_code=401, detail="invalid internal token")

    cdp_contexts: list = []
    try:
        from mcp_builtin.cdp_bridge import server as cdp_server
        cdp_contexts = cdp_server.get_driver().snapshot_contexts() or []
    except Exception:  # noqa: BLE001 — 插件未加载/无连接：返回空即可
        cdp_contexts = []

    device_online_ids: list = []
    device_snapshots: list = []
    try:
        from mcp_builtin.device_control import driver as dc_driver
        drv = dc_driver.get_driver()
        if drv is not None:
            device_online_ids = [str(x) for x in drv.online_ids()]
            device_snapshots = drv.snapshot_devices()
    except Exception:  # noqa: BLE001
        device_online_ids = []

    return {
        "cdp_contexts": cdp_contexts,
        "device_online_ids": device_online_ids,
        "device_snapshots": device_snapshots,
        "pid": os.getpid(),
    }


# ── 内置服务配置重下发（跨进程）────────────────────────────────────────────
# 拆分部署后 registry/driver 在本进程（8005），而「新建/轮换 CDP 客户端」等操作在
# data 服务（main）里发生。main 侧的 resync_builtin_service 只更新 main 的 registry
# （空），本进程 driver 永远收不到新配置 → 浏览器 WS 用旧 clients_by_hash 鉴权失败、
# 掉线。data 服务在 MCP 拆分时 POST 本端点，让配置真正下发到跑 driver 的进程。
@router.post("/resync-builtin/{service_name}")
async def resync_builtin(service_name: str, request: Request):
    """重下发某内置服务（cdp-bridge / mail / device-control）的最新配置到本进程 driver。

    内部 token 鉴权（AGENT_INTERNAL_TOKEN），走进程间调用，不走管理员鉴权。
    """
    import os
    expected = (os.environ.get("AGENT_INTERNAL_TOKEN") or "").strip()
    got = (request.headers.get("x-internal-token") or "").strip()
    if expected and got != expected:
        raise HTTPException(status_code=401, detail="invalid internal token")
    from .configuration import resync_builtin_service
    ok = await resync_builtin_service(service_name)
    return {"ok": bool(ok), "service": service_name, "pid": os.getpid()}


class _DeviceCommandReq(BaseModel):
    device_id: str
    cmd: str
    args: dict | None = None
    timeout_ms: int | None = None


@router.post("/device-command")
async def device_command_rpc(body: _DeviceCommandReq, request: Request):
    """进程间下发设备命令（data 服务 / device_sync 子进程用）。

    拆分部署后 device-control driver 只在本进程（8005）加载，main 里的 driver 是 None，
    控制台的「设备命令」会永远 409。内部 token 鉴权，不走管理员鉴权。
    """
    import os
    expected = (os.environ.get("AGENT_INTERNAL_TOKEN") or "").strip()
    got = (request.headers.get("x-internal-token") or "").strip()
    if expected and got != expected:
        raise HTTPException(status_code=401, detail="invalid internal token")
    from mcp_builtin.device_control import driver as dc_driver
    from mcp_builtin.device_control import protocol as proto
    if body.cmd not in proto.COMMANDS:
        return JSONResponse({"error": "unsupported_command", "detail": f"不支持的命令：{body.cmd}"}, status_code=400)
    driver = dc_driver.get_driver()
    ctx = driver.get(body.device_id) if driver is not None else None
    if ctx is None or ctx.closed:
        return JSONResponse({"error": "offline", "detail": "设备离线，连上服务端后才能操作"}, status_code=409)
    try:
        data = await ctx.call(body.cmd, body.args or {}, body.timeout_ms)
    except dc_driver.DeviceOffline:
        return JSONResponse({"error": "offline", "detail": "设备连接已断开"}, status_code=409)
    except proto.DeviceError as exc:  # 设备说「不」，协议层正常答复
        return JSONResponse(
            {"error": "device_error", "code": int(getattr(exc, "code", 0) or 0),
             "detail": str(getattr(exc, "message", "") or "")},
            status_code=502,
        )
    return {"cmd": body.cmd, "data": data}


# ── 跨进程浏览器门 ─────────────────────────────────────────────────────────
# 渠道代码在 gateway/scheduler/main 里跑，但真实 CDP 连接只在本进程。别的进程调这里
# 执行门动作（在线判定 / tab 托管 / run_js），调用方只传 owner + 业务约束。
@router.post("/cdp/rpc")
async def cdp_rpc(request: Request):
    """浏览器门跨进程入口（内部 token 鉴权，与 /runtime-state 同口径）。"""
    from .cdp_door_host import dispatch, verify_internal_token

    try:
        verify_internal_token(request.headers)
    except PermissionError:
        raise HTTPException(status_code=401, detail="invalid internal token") from None
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001 - 解析失败按 400 回，别 500
        raise HTTPException(status_code=400, detail="invalid json body") from None
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="invalid json body")

    return await dispatch(
        str(body.get("owner_user_id") or ""),
        str(body.get("verb") or ""),
        body.get("args") if isinstance(body.get("args"), dict) else {},
    )
