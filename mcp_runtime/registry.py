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
# normally (no exec). These are capabilities vendored into this repo and are
# part of the runtime itself — always-on, registered once at boot, no
# enable/start/stop gating (that lifecycle belongs to stdio/custom plugins).
# The adapter module's top level only depends on plugin_loader; heavy/optional
# deps are imported lazily inside register(), so importing it here is safe.
from mcp_runtime.builtin_plugins import cdp_bridge_plugin

_BUILTIN_ADAPTERS: dict[str, Any] = {"cdp-bridge": cdp_bridge_plugin}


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

        内置服务由 register_builtins() 在 boot 时注册一次；配置变更走
        update_builtin_config()（原地下发，不重建）。本方法仅作首次注册的实现体。
        """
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

    async def register_builtins(self, config_by_name: dict[str, dict] | None = None) -> dict[str, LoadedPlugin]:
        """在 runtime 启动时把所有内置服务注册进注册表（一体、常驻）。

        内置是 runtime 的组成部分，天生就在——不看 DB enabled，不走启停。这里对每个
        内置 adapter 调一次 activate_builtin 建立常驻 LoadedPlugin。config_by_name 可
        为每个服务传入首次配置（env / auth / grants）；缺省用空配置注册。

        单个内置注册失败只记日志、不阻断其它内置与整个 runtime 启动。
        """
        config_by_name = config_by_name or {}
        out: dict[str, LoadedPlugin] = {}
        for name in _BUILTIN_ADAPTERS:
            cfg = config_by_name.get(name) or {}
            try:
                out[name] = await self.activate_builtin(
                    name,
                    env=cfg.get("env"),
                    auth_enabled=bool(cfg.get("auth_enabled", False)),
                    allowed_tokens=cfg.get("allowed_tokens"),
                    session_grants=cfg.get("session_grants"),
                )
            except Exception as e:
                logger.error(f"[mcp-registry] register builtin '{name}' failed: {e}")
        return out

    async def update_builtin_config(
        self, name: str, *,
        env: dict | None = None,
        auth_enabled: bool = False,
        allowed_tokens: set[str] | None = None,
        session_grants: dict[str, set[str]] | None = None,
    ) -> LoadedPlugin:
        """给常驻的内置服务下发新配置（鉴权 / 授权 token / 会话分配）。

        原地更新 PluginContext（SSE gateway 每请求读它做鉴权），并让 adapter 把新配置
        推给活着的 driver（如 cdp-bridge 的 multi_user / allowed_tokens / grants 热更新）。
        不重建工具、不替换 LoadedPlugin —— 现有连接/会话池不受影响。

        若该内置尚未注册（异常路径），退化为首次注册。
        """
        plugin = self._plugins.get(name)
        if plugin is None:
            return await self.activate_builtin(
                name, env=env, auth_enabled=auth_enabled,
                allowed_tokens=allowed_tokens, session_grants=session_grants,
            )
        adapter = _BUILTIN_ADAPTERS.get(name)
        if adapter is None:
            raise PluginLoadError(f"no built-in adapter registered for service '{name}'")
        async with self._lock:
            # 原地更新鉴权快照
            if env is not None:
                plugin.ctx.env = dict(env)
            plugin.ctx.auth_enabled = auth_enabled
            plugin.ctx.allowed_tokens = set(allowed_tokens or set())
            plugin.ctx.session_grants = {k: set(v) for k, v in (session_grants or {}).items()}
            # 让 adapter 把新配置推给活着的 driver（configure_driver 走热更新分支）
            apply_cfg = getattr(adapter, "apply_config", None)
            if callable(apply_cfg):
                try:
                    apply_cfg(plugin.ctx)
                except Exception as e:
                    raise PluginLoadError(f"builtin '{name}' apply_config failed: {type(e).__name__}: {e}") from e
            logger.info(f"[mcp-registry] updated builtin config '{name}' auth={auth_enabled} tokens={len(plugin.ctx.allowed_tokens)}")
            return plugin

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
