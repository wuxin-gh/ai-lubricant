"""Runtime startup recovery.

MCP Runtime 重启后恢复活动插件：
- builtin（vendored in-tree，runtime 的一体部分）：register_builtins() 无条件常驻注册，
  不看 DB enabled，不走启停生命周期。
- custom（用户源码）：要求 enabled 且有 active_version_id，走 activate_custom（exec）。
失败的插件只标记 runtime_status=error，不阻断 Runtime 启动。
"""
from __future__ import annotations

from loguru import logger

import mcp_plugin_store
from .registry import registry
from .plugin_loader import PluginLoadError
from .configuration import build_builtin_snapshot


async def restore_active_plugins() -> None:
    # ── 1) 内置服务：runtime 的一体部分，启动即在 ──
    # 内置不看 DB enabled、不可启停。这里收集每个内置服务的配置（env/auth/grants），
    # 一次性 register_builtins()，再写 tools_cache + 标记 loaded。
    builtin_config: dict[str, dict] = {}
    builtin_service_ids: dict[str, int] = {}
    for service in await mcp_plugin_store.list_services():
        if not (bool(service.get("builtin")) or (service.get("kind") or "stdio") == "builtin"):
            continue
        sid = service["id"]
        name = service["name"]
        try:
            snapshot = await build_builtin_snapshot(service)
        except Exception as exc:
            await mcp_plugin_store.mark_runtime_error(sid, str(exc))
            logger.error(f"[mcp-runtime] build builtin snapshot failed service={name}: {exc}")
            continue
        builtin_config[name] = {
            "env": snapshot.env,
            "resources": snapshot.resources,
            "enabled": snapshot.enabled,
            "auth_enabled": snapshot.auth_enabled,
            "allowed_tokens": snapshot.allowed_tokens,
        }
        builtin_service_ids[name] = sid

    registered = await registry.register_builtins(builtin_config, configured_only=True)
    for name, plugin in registered.items():
        sid = builtin_service_ids.get(name)
        if sid is None:
            continue
        tools_cache = [
            {"name": t.name, "description": t.description, "input_schema": t.params, "service_name": name}
            for t in plugin.tools
        ]
        await mcp_plugin_store.mark_runtime_status(sid, "loaded", tools_cache=tools_cache)
    # 内置未注册成功（依赖缺失等）也要如实标记 error，方便管理端排障。
    for name, sid in builtin_service_ids.items():
        if name not in registered:
            await mcp_plugin_store.mark_runtime_error(sid, "builtin register failed (见 runtime 日志)")

    # ── 2) custom 插件：DB enabled 门禁 + active version ──
    restored = 0
    for service in await mcp_plugin_store.list_services():
        if not service.get("enabled"):
            continue
        if (service.get("kind") or "stdio") != "custom":
            continue
        name = service["name"]
        version_id = service.get("active_version_id")
        if not version_id:
            continue
        version = await mcp_plugin_store.get_version(int(version_id))
        if not version:
            continue
        code = version.get("code") or ""
        env = await mcp_plugin_store.get_service_env(service["id"])
        if not env:
            env = dict(service.get("env_template") or {})
        auth = await mcp_plugin_store.get_service_auth(service["id"])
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
    logger.info(f"[mcp-runtime] restored: builtins={len(registered)} custom={restored}")
