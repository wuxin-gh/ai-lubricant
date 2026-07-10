"""Registry — Runtime 内存里的活动能力注册表，热注册核心。

register/unregister 全走内存操作，Runtime 不重启即生效。Runtime 启动时从 DB
恢复所有 enabled 且有 active_version 的 service。
"""
from __future__ import annotations

import asyncio
from typing import Any

from loguru import logger

from .plugin_loader import PluginContext, ToolDef, load_plugin_source, PluginLoadError, PluginRegistrar


# Built-in plugin adapters keyed by service name. Each adapter exposes a
# ``register(reg)`` function compatible with PluginRegistrar and is imported
# normally (no exec) — these are capabilities vendored into this repo.
def _load_builtin_adapters() -> dict[str, Any]:
    adapters: dict[str, Any] = {}
    try:
        from mcp_runtime.builtin_plugins import cdp_bridge_plugin

        adapters["cdp-bridge"] = cdp_bridge_plugin
    except Exception as e:  # pragma: no cover - import errors surface at activate time
        logger.warning(f"[mcp-registry] failed to import builtin cdp-bridge adapter: {e}")
    return adapters


_BUILTIN_ADAPTERS: dict[str, Any] = {}


class LoadedPlugin:
    """一个已加载的 custom 插件：工具表 + 命名空间（持有函数引用防 GC）。"""
    __slots__ = ("name", "tools", "namespace", "ctx")

    def __init__(self, name: str, tools: list[ToolDef], namespace: dict, ctx: PluginContext):
        self.name = name
        self.tools = tools
        self.namespace = namespace
        self.ctx = ctx

    def tool_names(self) -> list[str]:
        return [t.name for t in self.tools]

    def find(self, tool_name: str) -> ToolDef | None:
        for t in self.tools:
            if t.name == tool_name:
                return t
        return None


class MCPRegistry:
    """单例注册表。所有 activate/unregister 都经过这里。"""

    def __init__(self) -> None:
        self._plugins: dict[str, LoadedPlugin] = {}
        self._lock = asyncio.Lock()
        # SSE Gateway 订阅工具列表变化（用于推送 tools/list_changed 事件）
        self._subscribers: list = []

    def get(self, name: str) -> LoadedPlugin | None:
        return self._plugins.get(name)

    def list_plugins(self) -> list[LoadedPlugin]:
        return list(self._plugins.values())

    def subscribe(self, cb) -> None:
        if cb not in self._subscribers:
            self._subscribers.append(cb)

    def _notify(self, plugin_name: str, action: str) -> None:
        for cb in list(self._subscribers):
            try:
                cb(plugin_name, action)
            except Exception as e:  # 订阅者异常不能影响注册流程
                logger.warning(f"[mcp-registry] subscriber error: {e}")

    async def activate_custom(self, name: str, code: str, env: dict | None = None, *, auth_enabled: bool = False, allowed_tokens: set[str] | None = None, session_grants: dict[str, set[str]] | None = None) -> LoadedPlugin:
        """加载 custom 插件源码并原子替换旧版本。失败抛 PluginLoadError，旧版本保留。"""
        async with self._lock:
            registrar = load_plugin_source(code, name, env=env)  # 失败在此抛出, 旧版未动
            ctx = PluginContext(
                plugin_name=name,
                env=env or {},
                auth_enabled=auth_enabled,
                allowed_tokens=set(allowed_tokens or set()),
                session_grants={k: set(v) for k, v in (session_grants or {}).items()},
            )
            # 用 registrar 收集到的 ToolDef 构造 LoadedPlugin；namespace 保留以防 GC
            new_plugin = LoadedPlugin(
                name=name,
                tools=list(registrar.tools),
                namespace={},
                ctx=ctx,
            )
            self._plugins[name] = new_plugin
            self._notify(name, "activated")
            logger.info(f"[mcp-registry] activated custom plugin '{name}' tools={new_plugin.tool_names()}")
            return new_plugin

    async def activate_builtin(self, name: str, env: dict | None = None, *, auth_enabled: bool = False, allowed_tokens: set[str] | None = None, session_grants: dict[str, set[str]] | None = None) -> LoadedPlugin:
        """加载内置插件（vendored in-tree）。失败抛 PluginLoadError，旧版本保留。

        与 activate_custom 不同：不走 exec，直接 import adapter 的 register(reg)。
        env / 鉴权快照通过 PluginRegistrar 透传给 adapter.register，adapter 据此
        配置 driver（如 cdp-bridge 的 multi_user / allowed_tokens）。
        """
        global _BUILTIN_ADAPTERS
        if not _BUILTIN_ADAPTERS:
            _BUILTIN_ADAPTERS = _load_builtin_adapters()
        adapter = _BUILTIN_ADAPTERS.get(name)
        if adapter is None:
            raise PluginLoadError(f"no built-in adapter registered for service '{name}'")
        async with self._lock:
            registrar = PluginRegistrar(
                name,
                env=env or {},
                auth_enabled=auth_enabled,
                allowed_tokens=set(allowed_tokens or set()),
                session_grants={k: set(v) for k, v in (session_grants or {}).items()},
            )
            try:
                adapter.register(registrar)
            except Exception as e:
                raise PluginLoadError(f"builtin '{name}' register() failed: {type(e).__name__}: {e}") from e
            if not registrar.tools:
                raise PluginLoadError(f"builtin '{name}' did not register any tool")
            ctx = PluginContext(
                plugin_name=name,
                env=env or {},
                auth_enabled=auth_enabled,
                allowed_tokens=set(allowed_tokens or set()),
                session_grants={k: set(v) for k, v in (session_grants or {}).items()},
            )
            new_plugin = LoadedPlugin(
                name=name,
                tools=list(registrar.tools),
                namespace={"__adapter__": adapter},
                ctx=ctx,
            )
            self._plugins[name] = new_plugin
            self._notify(name, "activated")
            logger.info(f"[mcp-registry] activated builtin plugin '{name}' tools={new_plugin.tool_names()}")
            return new_plugin

    async def deactivate(self, name: str) -> bool:
        async with self._lock:
            removed = self._plugins.pop(name, None)
            if removed:
                self._notify(name, "deactivated")
                logger.info(f"[mcp-registry] deactivated plugin '{name}'")
            return removed is not None

    async def call_tool(self, plugin_name: str, tool_name: str, arguments: dict) -> Any:
        plugin = self._plugins.get(plugin_name)
        if not plugin:
            raise KeyError(f"plugin not loaded: {plugin_name}")
        tool = plugin.find(tool_name)
        if not tool:
            raise KeyError(f"unknown tool: {plugin_name}/{tool_name}")
        return await tool.handler(arguments or {}, plugin.ctx)

    def all_tool_schemas(self) -> list[dict]:
        """聚合所有已加载插件的工具 schema（MCP tools/list 返回）。"""
        schemas: list[dict] = []
        for plugin in self._plugins.values():
            for t in plugin.tools:
                schemas.append({
                    "name": t.name,
                    "description": t.description or f"MCP tool {t.name}",
                    "inputSchema": t.params or {"type": "object", "properties": {}},
                })
        return schemas


# 进程内单例
registry = MCPRegistry()


__all__ = ["MCPRegistry", "LoadedPlugin", "registry", "PluginLoadError"]
