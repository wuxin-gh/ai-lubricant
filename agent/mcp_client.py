"""MCP client integration layer.

This module intentionally keeps the MCP integration thin and defensive:
- It stores/normalizes MCP server configuration.
- It can test whether a server command/URL is plausibly reachable.
- It exposes a stable MCPManager interface for later tool registration.

Full protocol-level calls are isolated here so agent/tools.py does not need
transport-specific logic.
"""
from __future__ import annotations

import asyncio
import json
import shutil
from dataclasses import dataclass, field
from typing import Any, Literal


MCPTransport = Literal["stdio", "streamable-http"]


@dataclass
class MCPServerConfig:
    name: str
    transport: MCPTransport = "stdio"
    command: str | None = None
    args: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    url: str | None = None
    builtin: bool = False

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "MCPServerConfig":
        raw_args = data.get("args") or []
        if isinstance(raw_args, str):
            try:
                raw_args = json.loads(raw_args)
            except Exception:
                raw_args = [raw_args]
        return cls(
            name=data["name"],
            transport=data.get("transport") or "stdio",
            command=data.get("command"),
            args=list(raw_args),
            env=dict(data.get("env") or {}),
            url=data.get("url"),
            builtin=bool(data.get("builtin", False)),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "transport": self.transport,
            "command": self.command,
            "args": self.args,
            "env": self.env,
            "url": self.url,
            "builtin": self.builtin,
        }


@dataclass
class MCPTool:
    name: str
    description: str = ""
    input_schema: dict[str, Any] = field(default_factory=dict)
    service_name: str = ""

    def to_openai_schema(self) -> dict[str, Any]:
        """Convert MCP tool schema to OpenAI function-calling schema."""
        function_name = f"{self.service_name}__{self.name}" if self.service_name else self.name
        return {
            "type": "function",
            "function": {
                "name": function_name,
                "description": self.description or f"MCP tool {self.name}",
                "parameters": self.input_schema or {"type": "object", "properties": {}},
            },
        }


class MCPConnectionError(RuntimeError):
    pass


class MCPManager:
    """Manage MCP server connections for one Agent instance.

    Current implementation provides lifecycle/test scaffolding and a stable API.
    Protocol-specific tool discovery/calls can be extended here without changing
    agent_loop or tools registry code.
    """

    def __init__(self, server_configs: list[dict[str, Any]] | None = None):
        self.configs = [MCPServerConfig.from_dict(c) for c in (server_configs or [])]
        self.tools: dict[str, MCPTool] = {}
        self._processes: dict[str, asyncio.subprocess.Process] = {}

    async def test_config(self, config: MCPServerConfig) -> dict[str, Any]:
        """Validate that the MCP service config is usable enough to attempt launch/connect."""
        if config.name == "cdp-bridge" or config.builtin:
            return {"ok": True, "message": "Built-in MCP service is loaded by mcp_runtime"}

        if config.transport == "stdio":
            if not config.command:
                return {"ok": False, "error": "stdio transport requires command"}
            executable = config.command.split()[0]
            if not shutil.which(executable):
                return {"ok": False, "error": f"Command not found: {executable}"}
            return {"ok": True, "message": "Command is available"}

        if config.transport == "streamable-http":
            if not config.url:
                return {"ok": False, "error": "streamable-http transport requires url"}
            # Avoid adding hard dependency on httpx/aiohttp; use stdlib in thread.
            import urllib.request
            try:
                def _probe():
                    req = urllib.request.Request(config.url, method="GET")
                    with urllib.request.urlopen(req, timeout=5) as resp:
                        return resp.status
                status = await asyncio.to_thread(_probe)
                return {"ok": True, "message": f"HTTP endpoint reachable: {status}"}
            except Exception as exc:
                return {"ok": False, "error": f"HTTP endpoint not reachable: {exc}"}

        return {"ok": False, "error": f"Unsupported transport: {config.transport}"}

    async def test_all(self) -> list[dict[str, Any]]:
        results = []
        for cfg in self.configs:
            result = await self.test_config(cfg)
            result["name"] = cfg.name
            results.append(result)
        return results

    async def discover_tools(self, config: MCPServerConfig) -> list[MCPTool]:
        """Discover tools from an MCP server.

        Placeholder-safe implementation: for built-in cdp-bridge, return its known
        tool list. For other servers, return empty until full protocol probing is
        implemented.
        """
        if config.name == "cdp-bridge" or config.builtin:
            return [
                MCPTool("browser_get_tabs", "List all connected browser tabs", {}, config.name),
                MCPTool("browser_scan", "Return optimized HTML/text of active browser tab", {"type": "object", "properties": {}}, config.name),
                MCPTool("browser_execute_js", "Execute JavaScript in browser", {"type": "object", "properties": {"script": {"type": "string"}}, "required": ["script"]}, config.name),
                MCPTool("browser_switch_tab", "Switch active MCP-side tab", {"type": "object", "properties": {"tab_id": {"type": "integer"}}}, config.name),
                MCPTool("browser_focus_tab", "Focus a browser tab", {"type": "object", "properties": {"tab_id": {"type": "integer"}}}, config.name),
                MCPTool("browser_batch", "Run multiple browser commands", {"type": "object", "properties": {"commands": {"type": "array"}}}, config.name),
                MCPTool("browser_wait", "Wait for a JS condition", {"type": "object", "properties": {"condition": {"type": "string"}}}, config.name),
                MCPTool("browser_navigate", "Navigate active tab to URL", {"type": "object", "properties": {"url": {"type": "string"}}, "required": ["url"]}, config.name),
                MCPTool("browser_screenshot", "Take a browser screenshot", {"type": "object", "properties": {}}, config.name),
            ]
        return []

    async def discover_all_tools(self) -> list[MCPTool]:
        all_tools: list[MCPTool] = []
        for cfg in self.configs:
            tools = await self.discover_tools(cfg)
            for tool in tools:
                self.tools[f"{cfg.name}__{tool.name}"] = tool
            all_tools.extend(tools)
        return all_tools

    async def call_tool(self, namespaced_name: str, arguments: dict[str, Any]) -> Any:
        """Call an MCP tool.

        Full protocol call path will be implemented here. For now this fails
        explicitly rather than pretending the call succeeded.
        """
        if namespaced_name not in self.tools:
            raise MCPConnectionError(f"Unknown MCP tool: {namespaced_name}")
        raise MCPConnectionError(
            "MCP protocol tool calls are not wired yet; service discovery/configuration is available."
        )

    async def close(self) -> None:
        """Stop any subprocesses launched by the manager."""
        for proc in list(self._processes.values()):
            if proc.returncode is None:
                proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=5)
                except asyncio.TimeoutError:
                    proc.kill()
        self._processes.clear()
