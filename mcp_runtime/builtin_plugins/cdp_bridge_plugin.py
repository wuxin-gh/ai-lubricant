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

from typing import Any, Awaitable, Callable

from mcp_runtime.plugin_loader import PluginContext, PluginLoadError, PluginRegistrar


def _load_cdp_bridge_tools():
    """Import vendored cdp-bridge only when this built-in service is started.

    The registry must be able to import this adapter even if optional browser
    bridge dependencies are not installed yet, otherwise the UI shows the
    misleading "no built-in adapter registered" error.
    """
    try:
        from mcp_builtin.cdp_bridge.server import (
            browser_batch,
            browser_execute_js,
            browser_focus_tab,
            browser_get_tabs,
            browser_navigate,
            browser_scan,
            browser_screenshot,
            browser_switch_tab,
            browser_wait,
            configure_driver,
        )
    except ModuleNotFoundError as exc:
        missing = exc.name or str(exc)
        raise PluginLoadError(
            f"cdp-bridge 运行依赖缺失: {missing}. "
            "请安装 simple-websocket-server、bottle、beautifulsoup4 后再启动。"
        ) from exc
    return {
        "browser_get_tabs": browser_get_tabs,
        "browser_scan": browser_scan,
        "browser_execute_js": browser_execute_js,
        "browser_switch_tab": browser_switch_tab,
        "browser_focus_tab": browser_focus_tab,
        "browser_batch": browser_batch,
        "browser_wait": browser_wait,
        "browser_navigate": browser_navigate,
        "browser_screenshot": browser_screenshot,
        "configure_driver": configure_driver,
    }


def _wrap(fn: Callable[..., Awaitable[str]]) -> Callable[[dict, PluginContext], Awaitable[Any]]:
    """Adapt a cdp-bridge tool function to the runtime's (args, ctx) signature.

    cdp-bridge tool functions are ``async def fn(**kwargs) -> str`` returning a
    JSON string. The runtime calls handlers as ``fn(args: dict, ctx)``. We
    forward matching kwargs and parse the JSON string into a dict so the SSE
    gateway can shape it as MCP content.
    """
    import json

    async def handler(args: dict, _ctx: PluginContext) -> Any:
        result = await fn(**{k: v for k, v in (args or {}).items() if k in fn.__code__.co_varnames})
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
]


def register(reg: PluginRegistrar) -> None:
    """Register all cdp-bridge tools with the runtime registrar.

    Also ensures the WebSocket bridge to the Chrome extension is configured
    (idempotent — ``configure_driver`` only starts servers once).
    """
    import os

    tools = _load_cdp_bridge_tools()
    ws_port = int(os.environ.get("CDP_BRIDGE_WS_PORT", "18765"))
    tokens_env = os.environ.get("CDP_BRIDGE_TOKENS", "")
    allowed_tokens = [t.strip() for t in tokens_env.split(",") if t.strip()] or None
    # Single-user mode: the SSE gateway does not carry per-request tokens, so
    # we run the driver in its default (no multi-user) configuration.
    tools["configure_driver"](websocket_port=ws_port, multi_user=False, allowed_tokens=None)
    _ = allowed_tokens  # kept for future per-token routing

    for name, fn_key, description, params in _TOOLS:
        reg.tool(name=name, description=description, params=params)(_wrap(tools[fn_key]))


__all__ = ["register"]
