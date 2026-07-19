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
import logging
import os
import shutil
from dataclasses import dataclass, field
from typing import Any, Literal


logger = logging.getLogger(__name__)

MCPTransport = Literal["stdio", "streamable-http"]


def _runtime_base() -> str:
    """Base URL of the MCP runtime subprocess (SSE gateway lives here).

    Agent clients always connect through loopback. The port comes from MCP
    settings (falling back to MCP_RUNTIME_PORT / 8003), so changing the port in
    the admin UI affects both the supervisor and in-process Agent clients.
    """
    port = int(os.environ.get("MCP_RUNTIME_PORT", "8003"))
    try:
        import config
        main_config = config.CONFIG_STORE.read_main()
        port = int((main_config.get("mcp_runtime") or {}).get("port") or port)
    except Exception:
        pass
    return f"http://127.0.0.1:{port}"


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
        # env 可能是 asyncpg 返回的 JSONB 字符串，先解码再转 dict（否则 dict("...") 抛 ValueError）。
        raw_env = data.get("env") or {}
        if isinstance(raw_env, str):
            try:
                raw_env = json.loads(raw_env)
            except Exception:
                raw_env = {}
        if not isinstance(raw_env, dict):
            raw_env = {}
        return cls(
            name=data["name"],
            transport=data.get("transport") or "stdio",
            command=data.get("command"),
            args=list(raw_args),
            env=dict(raw_env),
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


class _SSEStream:
    """在打开的 aiohttp SSE 响应上按帧解析 event/data，按 JSON-RPC id 回读。

    网关帧形如：
        event: endpoint\ndata: /mcp/{svc}/messages?session_id=...\n\n
        event: message\ndata: {json-rpc}\n\n
        : keepalive\n\n
    """

    def __init__(self, resp) -> None:
        self._resp = resp
        self._buf = ""

    async def _next_event(self) -> tuple[str, str] | None:
        """读到下一条完整 SSE 帧（event, data）；流结束返回 None。"""
        while True:
            sep = "\n\n" if "\n\n" in self._buf else ("\r\n\r\n" if "\r\n\r\n" in self._buf else None)
            if sep:
                raw, self._buf = self._buf.split(sep, 1)
                event = "message"
                data_lines: list[str] = []
                for line in raw.splitlines():
                    if line.startswith(":"):
                        continue  # keepalive 注释行
                    if line.startswith("event:"):
                        event = line[6:].strip()
                    elif line.startswith("data:"):
                        data_lines.append(line[5:].lstrip())
                if data_lines:
                    return event, "\n".join(data_lines)
                continue  # 纯 keepalive 帧，继续读
            chunk = await self._resp.content.read(4096)
            if not chunk:
                return None
            self._buf += chunk.decode("utf-8", errors="replace")

    async def read_endpoint(self) -> str:
        """读首个 event: endpoint 帧，返回 messages 相对/绝对路径。"""
        while True:
            frame = await self._next_event()
            if frame is None:
                raise MCPConnectionError("SSE 流在拿到 endpoint 前关闭")
            event, data = frame
            if event == "endpoint":
                return data.strip()

    async def read_message(self, expect_id: Any) -> dict:
        """读到 id 匹配的 event: message JSON-RPC 帧。"""
        while True:
            frame = await self._next_event()
            if frame is None:
                raise MCPConnectionError(f"SSE 流在收到 id={expect_id} 响应前关闭")
            event, data = frame
            if event != "message":
                continue
            try:
                payload = json.loads(data)
            except Exception:
                continue
            if payload.get("id") == expect_id:
                return payload


def _is_builtin(service: dict) -> bool:
    return bool(service.get("builtin")) or service.get("kind") == "builtin"


async def resolve_effective_services(agent_mcp_servers: list[dict] | None) -> list[dict]:
    """解析 agent 的有效 MCP 服务集。

    规则（对齐 plan）：
      - 所有 enabled 的内置服务默认入选，除非 agent 在 mcp_servers 里对该内置项
        显式写了 enabled=False（用户在编辑器取消勾选内置）。
      - 并上 agent 显式勾选的非内置服务（名字命中且服务本身 enabled）。
    存量 agent（mcp_servers 里没有内置条目）→ 内置默认挂上，满足「自动生效」。

    返回项直接复用 mcp_plugin_store 的 service dict（含 tools_cache/id/auth 等）。
    """
    import mcp_plugin_store

    try:
        all_services = await mcp_plugin_store.list_services()
    except Exception as exc:  # noqa: BLE001 — DB 不可用时不阻断 agent，退化为无 MCP
        logger.warning("[mcp] list_services failed, no MCP tools attached: %s", exc)
        return []

    enabled_services = [s for s in all_services if s.get("enabled")]
    agent_items = agent_mcp_servers or []
    # agent 侧按服务名索引：区分「显式关闭」与「显式勾选」。
    disabled_names: set[str] = set()
    selected_names: set[str] = set()
    for item in agent_items:
        if not isinstance(item, dict):
            continue
        name = item.get("name")
        if not name:
            continue
        # enabled 缺省视为 True（老数据只存了勾选项，没有 enabled 字段）。
        if item.get("enabled") is False:
            disabled_names.add(name)
        else:
            selected_names.add(name)

    effective: list[dict] = []
    for svc in enabled_services:
        name = svc.get("name")
        if _is_builtin(svc):
            if name in disabled_names:
                continue  # 用户对该 agent 显式停用了内置服务
            effective.append(svc)
        else:
            if name in selected_names:
                effective.append(svc)
    return effective


class MCPManager:
    """Manage MCP server connections for one Agent instance.

    Current implementation provides lifecycle/test scaffolding and a stable API.
    Protocol-specific tool discovery/calls can be extended here without changing
    agent_loop or tools registry code.
    """

    def __init__(
        self,
        server_configs: list[dict[str, Any]] | None = None,
        service_tokens: dict[str, str] | None = None,
    ):
        self.configs = [MCPServerConfig.from_dict(c) for c in (server_configs or [])]
        self.tools: dict[str, MCPTool] = {}
        self._processes: dict[str, asyncio.subprocess.Process] = {}
        # service_name -> token（服务开启鉴权时，SSE/RPC 用它带 ?token= / Bearer）。
        self._service_tokens: dict[str, str] = dict(service_tokens or {})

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
        """Discover tools via MCP-over-SSE tools/list.

        This is used as a fallback when DB tools_cache is missing/stale. Runtime
        failures are reported as an empty list so agent startup can continue.
        """
        try:
            tools_payload = await self._sse_list_tools(config.name)
        except Exception as exc:  # noqa: BLE001
            logger.warning("[mcp] tools/list failed service=%s: %s", config.name, exc)
            return []
        tools: list[MCPTool] = []
        for item in tools_payload:
            if not isinstance(item, dict):
                continue
            name = item.get("name") or ""
            if not name:
                continue
            tools.append(
                MCPTool(
                    name=name,
                    description=item.get("description") or "",
                    input_schema=item.get("inputSchema") or item.get("input_schema") or {"type": "object", "properties": {}},
                    service_name=config.name,
                )
            )
        return tools

    async def discover_all_tools(self) -> list[MCPTool]:
        all_tools: list[MCPTool] = []
        for cfg in self.configs:
            tools = await self.discover_tools(cfg)
            for tool in tools:
                self.tools[f"{cfg.name}__{tool.name}"] = tool
            all_tools.extend(tools)
        return all_tools

    def _split_namespaced(self, namespaced_name: str) -> tuple[str, str]:
        """拆 service__tool；无分隔符时 service 归空、整名作工具名。"""
        if "__" in namespaced_name:
            service, tool = namespaced_name.split("__", 1)
            return service, tool
        return "", namespaced_name

    async def call_tool(self, namespaced_name: str, arguments: dict[str, Any]) -> Any:
        """通过 MCP-over-SSE 网关调用 runtime 里已加载的工具。

        协议对齐 mcp_runtime/sse_gateway.py：
          GET /mcp/{service}/sse            → 读首个 event: endpoint 拿 messages URL
          POST {messages}                   → initialize（响应从 SSE 流按 id 回读）
          POST {messages}                   → tools/call（同上）
        返回 loop 期望的 ToolResult dict（{"status": "ok"/"error", ...}）。
        """
        service_name, tool_name = self._split_namespaced(namespaced_name)
        if not service_name:
            return {"status": "error", "msg": f"MCP 工具名缺少服务前缀: {namespaced_name}"}
        try:
            content = await self._sse_call(service_name, tool_name, arguments or {})
        except MCPConnectionError as exc:
            return {"status": "error", "msg": str(exc)}
        except Exception as exc:  # noqa: BLE001 — 工具调用失败必须变成 ToolResult，不能冒泡打断 loop
            logger.warning("[mcp] call_tool %s failed: %s", namespaced_name, exc)
            return {"status": "error", "msg": f"MCP 调用失败: {exc}"}
        return {"status": "ok", "content": content, "service": service_name, "tool": tool_name}

    async def _sse_call(self, service_name: str, tool_name: str, arguments: dict[str, Any]) -> list[dict]:
        """执行一次 SSE 握手 + initialize + tools/call，返回 result.content 列表。"""
        import aiohttp

        base = _runtime_base()
        token = self._service_tokens.get(service_name, "")
        sse_url = f"{base}/mcp/{service_name}/sse"
        params = {"token": token} if token else None
        headers = {"Authorization": f"Bearer {token}"} if token else {}

        timeout = aiohttp.ClientTimeout(total=120, sock_connect=10)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(sse_url, params=params, headers=headers) as sse_resp:
                if sse_resp.status != 200:
                    body = await sse_resp.text()
                    raise MCPConnectionError(
                        f"SSE 握手失败 service={service_name} status={sse_resp.status}: {body[:200]}"
                    )
                stream = _SSEStream(sse_resp)
                endpoint = await stream.read_endpoint()
                messages_url = endpoint if endpoint.startswith("http") else f"{base}{endpoint}"

                # 1) initialize（网关 POST 只回 {"ok":true}，真正响应从流回读）。
                await self._post_rpc(session, messages_url, headers, {
                    "jsonrpc": "2.0", "id": 1, "method": "initialize",
                    "params": {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {},
                        "clientInfo": {"name": "model-api-agent", "version": "0.1.0"},
                    },
                })
                await stream.read_message(1)

                # 2) tools/call
                await self._post_rpc(session, messages_url, headers, {
                    "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                    "params": {"name": tool_name, "arguments": arguments},
                })
                result = await stream.read_message(2)

        if "error" in result:
            err = result["error"] or {}
            raise MCPConnectionError(err.get("message") or f"MCP error: {err}")
        payload = result.get("result") or {}
        content = payload.get("content")
        if isinstance(content, list):
            return content
        return [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}]

    async def _post_rpc(self, session, messages_url: str, headers: dict, body: dict) -> None:
        """POST 一条 JSON-RPC；网关只回 ack，真正响应经 SSE 流回读。"""
        async with session.post(messages_url, json=body, headers=headers) as resp:
            if resp.status >= 400:
                text = await resp.text()
                raise MCPConnectionError(
                    f"POST {body.get('method')} 失败 status={resp.status}: {text[:200]}"
                )

    async def _sse_list_tools(self, service_name: str) -> list[dict]:
        """经 SSE 网关 tools/list，返回 tool 描述列表。tools_cache 回退时用。"""
        import aiohttp

        base = _runtime_base()
        token = self._service_tokens.get(service_name, "")
        sse_url = f"{base}/mcp/{service_name}/sse"
        params = {"token": token} if token else None
        headers = {"Authorization": f"Bearer {token}"} if token else {}

        timeout = aiohttp.ClientTimeout(total=30, sock_connect=10)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(sse_url, params=params, headers=headers) as sse_resp:
                if sse_resp.status != 200:
                    body = await sse_resp.text()
                    raise MCPConnectionError(
                        f"SSE 握手失败 service={service_name} status={sse_resp.status}: {body[:200]}"
                    )
                stream = _SSEStream(sse_resp)
                endpoint = await stream.read_endpoint()
                messages_url = endpoint if endpoint.startswith("http") else f"{base}{endpoint}"
                await self._post_rpc(session, messages_url, headers, {
                    "jsonrpc": "2.0", "id": 1, "method": "initialize",
                    "params": {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {},
                        "clientInfo": {"name": "model-api-agent", "version": "0.1.0"},
                    },
                })
                await stream.read_message(1)
                await self._post_rpc(session, messages_url, headers, {
                    "jsonrpc": "2.0", "id": 2, "method": "tools/list",
                })
                result = await stream.read_message(2)
        if "error" in result:
            err = result["error"] or {}
            raise MCPConnectionError(err.get("message") or f"MCP error: {err}")
        tools = (result.get("result") or {}).get("tools")
        return tools if isinstance(tools, list) else []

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
