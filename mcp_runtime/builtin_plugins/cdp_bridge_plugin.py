"""CDP Bridge built-in adapter.

Bridges the vendored ``mcp_builtin.cdp_bridge`` capability into the MCP
runtime registry. The upstream package is a FastMCP server that talks to a
real Chrome session through a companion extension over WebSocket. Instead of
spawning it as a stdio subprocess, we import its tool functions directly and
re-register them with the runtime's ``PluginRegistrar`` so they are callable
through the SSE gateway like any other loaded plugin.

The WebSocket/HTTP bridge to the Chrome extension is started lazily by
``configure_driver()`` on first use (daemon threads), so activating this
plugin is cheap and does not require a connected browser.
"""
from __future__ import annotations

import json
import os
from typing import Any, Awaitable, Callable

from mcp_runtime.plugin_loader import PluginContext, PluginLoadError, PluginRegistrar

# 缓存一次 vendored cdp-bridge 的函数表；可选依赖缺失时置错误原因，register/apply 时抛出。
_CDP_TOOLS: dict[str, Callable] | None = None
_CDP_IMPORT_ERROR: str | None = None


def _load_cdp_bridge_tools() -> dict[str, Callable]:
    """Import vendored cdp-bridge once and cache it.

    The registry imports this adapter at module load even if optional browser
    bridge dependencies are missing (heavy deps only surface here). On missing
    deps we raise PluginLoadError so the UI shows a clear reason.
    """
    global _CDP_TOOLS, _CDP_IMPORT_ERROR
    if _CDP_TOOLS is not None:
        return _CDP_TOOLS
    if _CDP_IMPORT_ERROR is not None:
        raise PluginLoadError(_CDP_IMPORT_ERROR)
    try:
        from mcp_builtin.cdp_bridge.server import (
            apply_config,
            browser_batch,
            browser_execute_js,
            browser_focus_tab,
            browser_get_tabs,
            browser_navigate,
            browser_network_get,
            browser_network_start,
            browser_network_stop,
            browser_scan,
            browser_screenshot,
            browser_switch_tab,
            browser_wait,
            init_driver,
        )
    except ModuleNotFoundError as exc:
        missing = exc.name or str(exc)
        _CDP_IMPORT_ERROR = (
            f"cdp-bridge 运行依赖缺失: {missing}. "
            "请安装 simple-websocket-server、bottle、beautifulsoup4 后再启动。"
        )
        raise PluginLoadError(_CDP_IMPORT_ERROR) from exc
    _CDP_TOOLS = {
        "browser_get_tabs": browser_get_tabs,
        "browser_scan": browser_scan,
        "browser_execute_js": browser_execute_js,
        "browser_switch_tab": browser_switch_tab,
        "browser_focus_tab": browser_focus_tab,
        "browser_batch": browser_batch,
        "browser_wait": browser_wait,
        "browser_navigate": browser_navigate,
        "browser_screenshot": browser_screenshot,
        "browser_network_start": browser_network_start,
        "browser_network_get": browser_network_get,
        "browser_network_stop": browser_network_stop,
        "init_driver": init_driver,
        "apply_config": apply_config,
    }
    return _CDP_TOOLS


def _driver_config(env: dict | None, auth_enabled: bool, allowed_tokens, session_grants) -> dict:
    """把 PluginContext / registrar 的鉴权快照换算成 driver 配置 kwargs。"""
    env = env or {}
    tokens_env = env.get("CDP_BRIDGE_TOKENS") or os.environ.get("CDP_BRIDGE_TOKENS", "")
    env_tokens = {t.strip() for t in tokens_env.split(",") if t.strip()}
    tokens = set(allowed_tokens or set()) | env_tokens
    multi_user = bool(auth_enabled)
    grants = {k: set(v) for k, v in (session_grants or {}).items()}
    return {
        "multi_user": multi_user,
        "allowed_tokens": list(tokens) if multi_user else None,
        "session_grants": grants,
    }


def _wrap(fn: Callable[..., Awaitable[str]]) -> Callable[[dict, PluginContext], Awaitable[Any]]:
    """Adapt a cdp-bridge tool function to the runtime's (args, ctx) signature.

    cdp-bridge tool functions are ``async def fn(**kwargs) -> str`` returning a
    JSON string. The runtime calls handlers as ``fn(args: dict, ctx)``. We
    forward matching kwargs and parse the JSON string into a dict so the SSE
    gateway can shape it as MCP content.

    此外把 runtime 通用 current_request_token 桥接到 cdp 的 current_token，
    使每个 MCP 用户的 token 成为浏览器会话池的隔离键。
    """
    from mcp_builtin.cdp_bridge.server import current_token as cdp_current_token
    from mcp_runtime.plugin_loader import current_request_token

    async def handler(args: dict, _ctx: PluginContext) -> Any:
        token = current_request_token.get("")
        tok = cdp_current_token.set(token)
        try:
            result = await fn(**{k: v for k, v in (args or {}).items() if k in fn.__code__.co_varnames})
        finally:
            cdp_current_token.reset(tok)
        if isinstance(result, str):
            try:
                return json.loads(result)
            except Exception:
                return {"text": result}
        return result

    return handler


# Tool name -> (function key, description, JSON Schema params). Function objects are
# resolved lazily in register() so importing this adapter does not require the
# optional browser bridge dependencies.
_TOOLS: list[tuple[str, str, str, dict]] = [
    (
        "browser_get_tabs",
        "browser_get_tabs",
        "List all connected browser tabs with their IDs, URLs, and titles.",
        {"type": "object", "properties": {}},
    ),
    (
        "browser_scan",
        "browser_scan",
        "Return optimized HTML/text of the active browser tab plus the tab list.",
        {
            "type": "object",
            "properties": {
                "tabs_only": {"type": "boolean", "default": False},
                "switch_tab_id": {"type": "string", "default": ""},
                "text_only": {"type": "boolean", "default": False},
            },
        },
    ),
    (
        "browser_execute_js",
        "browser_execute_js",
        "Execute JavaScript in the browser and capture results plus DOM changes.",
        {
            "type": "object",
            "properties": {
                "script": {"type": "string"},
                "switch_tab_id": {"type": "string", "default": ""},
                "no_monitor": {"type": "boolean", "default": False},
            },
            "required": ["script"],
        },
    ),
    (
        "browser_switch_tab",
        "browser_switch_tab",
        "Switch the active MCP browser tab without changing the visible Chrome tab.",
        {"type": "object", "properties": {"tab_id": {"type": "string"}}, "required": ["tab_id"]},
    ),
    (
        "browser_focus_tab",
        "browser_focus_tab",
        "Bring a Chrome tab to the foreground: activate the tab and focus its window.",
        {"type": "object", "properties": {"tab_id": {"type": "string"}}, "required": ["tab_id"]},
    ),
    (
        "browser_batch",
        "browser_batch",
        "Run multiple extension/CDP commands in one request.",
        {
            "type": "object",
            "properties": {
                "commands": {"type": "array", "items": {"type": "object"}},
                "tab_id": {"type": "string", "default": ""},
                "timeout": {"type": "number", "default": 20},
            },
            "required": ["commands"],
        },
    ),
    (
        "browser_wait",
        "browser_wait",
        "Wait until a JavaScript condition returns a truthy value.",
        {
            "type": "object",
            "properties": {
                "condition_js": {"type": "string"},
                "timeout": {"type": "number", "default": 10},
                "interval": {"type": "number", "default": 0.5},
                "switch_tab_id": {"type": "string", "default": ""},
            },
            "required": ["condition_js"],
        },
    ),
    (
        "browser_navigate",
        "browser_navigate",
        "Navigate the active tab to a URL.",
        {"type": "object", "properties": {"url": {"type": "string"}}, "required": ["url"]},
    ),
    (
        "browser_screenshot",
        "browser_screenshot",
        "Take a screenshot of the active tab (returns base64 PNG).",
        {"type": "object", "properties": {"tab_id": {"type": "string", "default": ""}}},
    ),
    (
        "browser_network_start",
        "browser_network_start",
        "Start capturing network requests on a tab. Attaches the debugger and keeps "
        "it attached, buffering every request (URL, method, headers, status, timing, "
        "response body). A 'capturing' banner is shown at the top of the page until "
        "stopped. Use browser_network_get to read captured requests and "
        "browser_network_stop to finish.",
        {
            "type": "object",
            "properties": {
                "tab_id": {"type": "string", "default": ""},
                "url_pattern": {"type": "string", "default": ""},
            },
        },
    ),
    (
        "browser_network_get",
        "browser_network_get",
        "Return the network requests captured so far on a tab without stopping the "
        "capture. Each request includes URL, method, request/response headers, status, "
        "MIME type, timing, and response body (truncated to 1MB).",
        {"type": "object", "properties": {"tab_id": {"type": "string", "default": ""}}},
    ),
    (
        "browser_network_stop",
        "browser_network_stop",
        "Stop capturing network requests on a tab, detach the debugger, hide the "
        "banner, and return all captured requests.",
        {"type": "object", "properties": {"tab_id": {"type": "string", "default": ""}}},
    ),
]


def register(reg: PluginRegistrar) -> None:
    """Register all cdp-bridge tools with the runtime registrar.

    Builtin cdp-bridge is part of the runtime: register() creates the process
    driver once and registers static tool definitions. Later auth/grant changes
    use apply_config(ctx) and do not rebuild tools or restart connections.
    """
    tools = _load_cdp_bridge_tools()
    # ws_port 仅遗留兼容；WS 现在由 runtime FastAPI 在 8003 上持有（external_ws=True）。
    ws_port = int((reg.env or {}).get("CDP_BRIDGE_WS_PORT") or os.environ.get("CDP_BRIDGE_WS_PORT", "18765"))
    cfg = _driver_config(reg.env, reg.auth_enabled, reg.allowed_tokens, getattr(reg, "session_grants", None))
    tools["init_driver"](
        websocket_port=ws_port,
        multi_user=cfg["multi_user"],
        allowed_tokens=cfg["allowed_tokens"],
        session_grants=cfg["session_grants"],
        external_ws=True,
    )

    for name, fn_key, description, params in _TOOLS:
        reg.tool(name=name, description=description, params=params)(_wrap(tools[fn_key]))


def apply_config(ctx: PluginContext) -> None:
    """Push updated auth/session config into the live cdp-bridge driver."""
    tools = _load_cdp_bridge_tools()
    cfg = _driver_config(ctx.env, ctx.auth_enabled, ctx.allowed_tokens, ctx.session_grants)
    tools["apply_config"](
        multi_user=cfg["multi_user"],
        allowed_tokens=cfg["allowed_tokens"],
        session_grants=cfg["session_grants"],
    )


__all__ = ["register", "apply_config"]
