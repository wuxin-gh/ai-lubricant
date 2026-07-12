"""MCP Runtime 管理 API（管理员鉴权）。

热加载流程：
  custom 类：list_versions → security-check（人工触发）→ activate（要求 security_status=passed）
  builtin 类：start 直接 activate_builtin（vendored adapter，不走 exec / security-check）
"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

import mcp_plugin_store
from .registry import registry
from .security_review import run_security_check
from .plugin_loader import PluginLoadError

router = APIRouter(prefix="/mcp/admin", tags=["mcp-runtime-admin"])


async def _require_admin(request: Request) -> None:
    from admin import _require_admin as _ra
    await _ra(request.headers.get("authorization"))


async def _service_env(service: dict) -> dict:
    """读取服务环境变量：优先新表，回退旧 env_template。"""
    env = await mcp_plugin_store.get_service_env(service["id"])
    if not env:
        env = dict(service.get("env_template") or {})
    return env


async def _service_auth(service: dict) -> dict:
    """读取服务鉴权快照：{auth_enabled, allowed_tokens}。"""
    return await mcp_plugin_store.get_service_auth(service["id"])


async def _service_session_grants(service: dict) -> dict[str, set[str]]:
    """读取会话分配快照：{requester_token: {session_id, ...}}，仅 cdp-bridge 使用。"""
    if service.get("name") != "cdp-bridge":
        return {}
    return await mcp_plugin_store.get_session_grants_by_token(service["id"])


@router.post("/services/{service_id}/start")
async def start_service(service_id: int, request: Request):
    """启动一个 MCP 服务。

    - builtin：runtime 的一体部分，常驻运行；start 退化为幂等「确保已注册 + 配置已下发」，
      不调用生命周期启停。工具恒在、扩展连接不断。
    - custom：active version 热加载（要求 security_status=passed）。
    """
    await _require_admin(request)
    service = await mcp_plugin_store.get_service(service_id)
    if not service:
        raise HTTPException(404, "service not found")
    name = service["name"]
    env = await _service_env(service)
    auth = await _service_auth(service)
    session_grants = await _service_session_grants(service)
    is_builtin = bool(service.get("builtin")) or (service.get("kind") or "stdio") == "builtin"

    try:
        if is_builtin:
            existing = registry.get(name)
            if existing is not None:
                plugin = await registry.update_builtin_config(
                    name, env=env,
                    auth_enabled=auth["auth_enabled"],
                    allowed_tokens=auth["allowed_tokens"],
                    session_grants=session_grants,
                )
            else:
                plugin = await registry.activate_builtin(
                    name, env=env,
                    auth_enabled=auth["auth_enabled"],
                    allowed_tokens=auth["allowed_tokens"],
                    session_grants=session_grants,
                )
        else:
            version = await mcp_plugin_store.get_active_version(service_id)
            if not version:
                raise HTTPException(409, "服务没有可用的已发布版本，先创建并激活版本")
            if version.get("security_status") != "passed":
                raise HTTPException(409, f"安全检查未通过（当前: {version.get('security_status')}），不能启动")
            if not version.get("code", "").strip():
                raise HTTPException(400, "版本没有插件代码")
            plugin = await registry.activate_custom(
                name, version["code"], env=env,
                auth_enabled=auth["auth_enabled"],
                allowed_tokens=auth["allowed_tokens"],
                session_grants=session_grants,
            )
    except PluginLoadError as e:
        await mcp_plugin_store.mark_runtime_error(service["id"], str(e))
        raise HTTPException(400, f"插件加载失败: {e}")
    except HTTPException:
        raise
    except Exception as e:
        await mcp_plugin_store.mark_runtime_error(service["id"], str(e))
        raise HTTPException(500, f"启动失败: {e}")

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
    return {"ok": True, "status": "loaded", "tools": len(plugin.tools)}


@router.post("/services/{service_id}/stop")
async def stop_service(service_id: int, request: Request):
    """停止一个 MCP 服务（从 runtime 卸载，不改 enabled/版本）。

    builtin 不可停止——它是 runtime 的常驻部分；custom 正常 deactivate。
    """
    await _require_admin(request)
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
    await _require_admin(request)
    return await mcp_plugin_store.list_services()


@router.get("/services/{service_id}/versions")
async def list_versions(service_id: int, request: Request):
    await _require_admin(request)
    return await mcp_plugin_store.list_versions(service_id)


@router.get("/versions/{version_id}")
async def get_version(version_id: int, request: Request):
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
    await _require_admin(request)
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
    await _require_admin(request)
    return await run_security_check(version_id)


@router.post("/versions/{version_id}/activate")
async def activate(version_id: int, request: Request):
    await _require_admin(request)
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


@router.post("/services/{service_id}/deactivate")
async def deactivate(service_id: int, request: Request):
    # Backward-compatible alias for the old runtime API.
    return await stop_service(service_id, request)


@router.post("/services/{service_id}/reload")
async def reload_service(service_id: int, request: Request):
    """更新 MCP 服务运行配置。

    - builtin：常驻内置能力，不重建工具、不重新注册；仅把 env/auth/session_grants
      原地下发给 live driver 与 PluginContext。
    - custom：用当前 active version 的代码重新 activate_custom，env/auth 即时生效。
    """
    await _require_admin(request)
    service = await mcp_plugin_store.get_service(service_id)
    if not service:
        raise HTTPException(404, "service not found")
    name = service["name"]
    env = await _service_env(service)
    auth = await _service_auth(service)
    session_grants = await _service_session_grants(service)
    is_builtin = bool(service.get("builtin")) or (service.get("kind") or "stdio") == "builtin"

    # 内置服务未注册（异常路径）→ 退化为 start（首次注册）。
    if is_builtin and registry.get(name) is None:
        return await start_service(service_id, request)

    try:
        if is_builtin:
            plugin = await registry.update_builtin_config(
                name, env=env,
                auth_enabled=auth["auth_enabled"],
                allowed_tokens=auth["allowed_tokens"],
                session_grants=session_grants,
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
                session_grants=session_grants,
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
    return {"ok": True, "status": "reloaded", "tools": len(plugin.tools)}


@router.get("/services/{service_name}/clients")
async def list_service_clients(service_name: str, request: Request):
    """返回某服务当前活跃客户端/会话快照（只读）。

    目前仅 cdp-bridge 实现：从 TMWebDriver.snapshot_contexts() 读取，并按
    mcp_users 的 token -> name 映射补 user_name。其它服务返回空列表。
    """
    await _require_admin(request)
    plugin = registry.get(service_name)
    if plugin is None:
        raise HTTPException(404, f"service not loaded: {service_name}")

    # 仅 cdp-bridge 有 driver 快照；其它服务暂无可展示的活跃客户端概念。
    if service_name != "cdp-bridge":
        return {"service_name": service_name, "contexts": [], "note": "该服务暂不支持客户端快照"}

    try:
        from mcp_builtin.cdp_bridge import server as cdp_server
        driver = getattr(cdp_server, "driver", None)
    except Exception:
        driver = None
    if driver is None:
        return {"service_name": service_name, "contexts": [], "note": "driver 未初始化"}

    # token -> user_name 映射；raw token 只在 resolver 闭包内使用，不离开本函数。
    users = await mcp_plugin_store.list_mcp_users(mask_token=False)
    token_to_name = {u["token"]: u["name"] for u in users if u.get("token")}

    def _resolver(raw_token: str):
        return token_to_name.get(raw_token)

    contexts = driver.snapshot_contexts(token_resolver=_resolver)
    return {"service_name": service_name, "contexts": contexts}
