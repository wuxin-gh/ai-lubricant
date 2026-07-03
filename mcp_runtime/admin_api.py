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


@router.post("/services/{service_id}/start")
async def start_service(service_id: int, request: Request):
    """启动一个 MCP 服务（builtin 走 adapter，custom 走 active version 热加载）。"""
    await _require_admin(request)
    service = await mcp_plugin_store.get_service(service_id)
    if not service:
        raise HTTPException(404, "service not found")
    name = service["name"]
    env = await _service_env(service)
    is_builtin = bool(service.get("builtin")) or (service.get("kind") or "stdio") == "builtin"

    try:
        if is_builtin:
            plugin = await registry.activate_builtin(name, env=env)
        else:
            version = await mcp_plugin_store.get_active_version(service_id)
            if not version:
                raise HTTPException(409, "服务没有可用的已发布版本，先创建并激活版本")
            if version.get("security_status") != "passed":
                raise HTTPException(409, f"安全检查未通过（当前: {version.get('security_status')}），不能启动")
            if not version.get("code", "").strip():
                raise HTTPException(400, "版本没有插件代码")
            plugin = await registry.activate_custom(name, version["code"], env=env)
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
    # builtin 没有 version_id，单独标记 runtime_status 即可
    version_id = service.get("active_version_id")
    await mcp_plugin_store.set_service_enabled(service_id, True)
    if version_id:
        await mcp_plugin_store.activate_version(int(version_id), tools_cache=tools_cache)
    else:
        await mcp_plugin_store.mark_runtime_status(service_id, "loaded", tools_cache=tools_cache)
    return {"ok": True, "status": "loaded", "tools": len(plugin.tools)}


@router.post("/services/{service_id}/stop")
async def stop_service(service_id: int, request: Request):
    """停止一个 MCP 服务（从 runtime 卸载，不改 enabled/版本）。"""
    await _require_admin(request)
    service = await mcp_plugin_store.get_service(service_id)
    if not service:
        raise HTTPException(404, "service not found")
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
    try:
        plugin = await registry.activate_custom(service_name, version["code"], env=env)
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
