"""Runtime startup recovery.

MCP Runtime 重启后，从 DB 中恢复所有 enabled 的活动插件：
- builtin（vendored in-tree）：走 activate_builtin
- custom（用户源码）：要求 active_version_id，走 activate_custom
失败的插件只标记 runtime_status=error，不阻断 Runtime 启动。
"""
from __future__ import annotations

from loguru import logger

import mcp_plugin_store
from .registry import registry
from .plugin_loader import PluginLoadError


async def restore_active_plugins() -> None:
    services = await mcp_plugin_store.list_services()
    restored = 0
    for service in services:
        if not service.get("enabled"):
            continue
        name = service["name"]
        kind = service.get("kind") or "stdio"
        is_builtin = bool(service.get("builtin")) or kind == "builtin"
        env = await mcp_plugin_store.get_service_env(service["id"])
        if not env:
            env = dict(service.get("env_template") or {})
        auth = await mcp_plugin_store.get_service_auth(service["id"])

        if is_builtin:
            try:
                plugin = await registry.activate_builtin(
                    name, env=env,
                    auth_enabled=auth["auth_enabled"],
                    allowed_tokens=auth["allowed_tokens"],
                )
                tools_cache = [
                    {"name": t.name, "description": t.description, "input_schema": t.params, "service_name": name}
                    for t in plugin.tools
                ]
                await mcp_plugin_store.mark_runtime_status(service["id"], "loaded", tools_cache=tools_cache)
                restored += 1
            except PluginLoadError as e:
                await mcp_plugin_store.mark_runtime_error(service["id"], str(e))
                logger.error(f"[mcp-runtime] restore builtin plugin failed service={name}: {e}")
            except Exception as e:
                await mcp_plugin_store.mark_runtime_error(service["id"], str(e))
                logger.error(f"[mcp-runtime] restore builtin plugin unexpected error service={name}: {e}")
            continue

        if kind != "custom":
            continue
        version_id = service.get("active_version_id")
        if not version_id:
            continue
        version = await mcp_plugin_store.get_version(int(version_id))
        if not version:
            continue
        code = version.get("code") or ""
        try:
            plugin = await registry.activate_custom(
                name, code, env=env,
                auth_enabled=auth["auth_enabled"],
                allowed_tokens=auth["allowed_tokens"],
            )
            tools_cache = [
                {"name": t.name, "description": t.description, "input_schema": t.params, "service_name": name}
                for t in plugin.tools
            ]
            await mcp_plugin_store.activate_version(int(version_id), tools_cache=tools_cache)
            restored += 1
        except PluginLoadError as e:
            await mcp_plugin_store.mark_runtime_error(service["id"], str(e))
            logger.error(f"[mcp-runtime] restore plugin failed service={name}: {e}")
        except Exception as e:
            await mcp_plugin_store.mark_runtime_error(service["id"], str(e))
            logger.error(f"[mcp-runtime] restore plugin unexpected error service={name}: {e}")
    logger.info(f"[mcp-runtime] restored active plugins: {restored}")
