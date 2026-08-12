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
import shutil
from dataclasses import dataclass, field
from typing import Any, Literal


logger = logging.getLogger(__name__)

MCPTransport = Literal["stdio", "streamable-http"]


@dataclass
class MCPServerConfig:
    name: str
    transport: MCPTransport = "stdio"
    command: str | None = None
    args: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    url: str | None = None
    headers: dict[str, str] = field(default_factory=dict)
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
        raw_headers = data.get("headers") or {}
        if isinstance(raw_headers, str):
            try:
                raw_headers = json.loads(raw_headers)
            except Exception:
                raw_headers = {}
        if not isinstance(raw_headers, dict):
            raw_headers = {}
        return cls(
            name=data["name"],
            transport=data.get("transport") or "stdio",
            command=data.get("command"),
            args=list(raw_args),
            env=dict(raw_env),
            url=data.get("url"),
            headers={str(k): str(v) for k, v in raw_headers.items() if v is not None},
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
            "headers": self.headers,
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


def _is_builtin(service: dict) -> bool:
    return bool(service.get("builtin")) or service.get("kind") == "builtin"


# 就绪门的黑名单：这些状态说明服务正在装或装失败了，不该给 agent。
# 'created' 不在其中——存量服务的 DB 默认值是 created，挡它会让现有可用服务消失。
_INSTALL_NOT_READY_STATES = frozenset({"configuring", "starting", "testing", "error"})


async def resolve_effective_services(agent_mcp_servers: list[dict] | None) -> list[dict]:
    """解析 agent 的有效 MCP 服务集。

    规则（对齐 plan，数据层合并后简化）：
      - 所有 enabled 的内置服务默认入选，除非 agent 在 mcp_servers 里对该内置项
        显式写了 enabled=False（用户在编辑器取消勾选内置）。
      - 并上 agent 显式勾选的非内置服务（service_id 命中且服务本身 enabled）。
        老数据只存 name 的条目按 name 兼容匹配一次。
    存量 agent（mcp_servers 里没有内置条目）→ 内置默认挂上，满足「自动生效」。

    返回项直接复用 mcp_plugin_store 的 service dict（含 tools_cache/id/auth/headers 等）；
    kind 由 DB 行自带（builtin/custom/sse/stdio），MCPManager 不再分派，全部过 _gateway_rpc。
    """
    import mcp_plugin_store

    try:
        all_services = await mcp_plugin_store.list_services()
    except Exception as exc:  # noqa: BLE001 — DB 不可用时不阻断 agent，退化为无 MCP
        logger.warning("[mcp] list_services failed, no MCP tools attached: %s", exc)
        return []

    enabled_services = [s for s in all_services if s.get("enabled")]
    agent_items = agent_mcp_servers or []

    # agent 侧每条勾选记录可能带 service_id（新格式）或只有 name（老格式）。
    # 同时建 id→enabled 与 name→enabled 两张表；匹配服务时优先按 id，id 未命中再按 name。
    id_enabled: dict[int, bool] = {}
    name_enabled: dict[str, bool] = {}
    for item in agent_items:
        if not isinstance(item, dict):
            continue
        is_on = item.get("enabled", True)
        sid = item.get("service_id") or item.get("id")
        if isinstance(sid, int):
            id_enabled[sid] = is_on
        name = item.get("name")
        if name:
            name_enabled[str(name)] = is_on

    def _agent_preference(svc: dict) -> bool | None:
        """返回 agent 对该服务的显式偏好：True=勾选 False=停用 None=未表态。"""
        sid = svc.get("id")
        if sid is not None and sid in id_enabled:
            return id_enabled[sid]
        name = svc.get("name")
        if name and name in name_enabled:
            return name_enabled[name]
        return None

    effective: list[dict] = []
    for svc in enabled_services:
        pref = _agent_preference(svc)
        if _is_builtin(svc):
            # 市场管理包含 GitHub 写能力，绝不随内置服务默认注入；只有 Agent
            # 配置中显式启用才可见。其他历史内置保持默认挂载兼容性。
            if svc.get("name") == "marketplace-status":
                if pref is True:
                    effective.append(svc)
                continue
            if pref is False:
                continue  # 用户对该 agent 显式停用了内置服务
            effective.append(svc)
        else:
            if pref is True:
                # 就绪门：挡住「明确处于安装中或安装失败」的全局服务，避免 agent 拿到装了
                # 一半的 MCP 在 registry.call_tool 抛 KeyError("plugin not loaded")。
                #
                # 注意是黑名单而非白名单：存量服务（本功能上线前建的）没有 install_state，
                # DB 默认 'created'，若要求必须等于 ready 会让现有可用服务突然对 agent 消失。
                # session 形态不经服务端 registry（编辑器 CLI 自己在节点拉起），不受此门约束。
                scope = svc.get("deploy_scope") or "server"
                state = svc.get("install_state")
                if scope != "session" and state in _INSTALL_NOT_READY_STATES:
                    logger.info(
                        "[mcp] service %s install_state=%s, not ready for agent",
                        svc.get("name"), state,
                    )
                    continue
                # node_hosted（形态 C）多一道门：进程在节点上，节点掉线后 install_state
                # 可能还停在 ready，但隧道已经不通。host_status 是那个真相源。
                if scope == "node_hosted" and svc.get("host_status") == "dead":
                    logger.info(
                        "[mcp] node-hosted service %s host is dead, not ready for agent",
                        svc.get("name"),
                    )
                    continue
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

    @staticmethod
    async def _gateway_rpc(service_name: str, method: str, params: dict, token: str) -> dict:
        """进程内直调 MCP 网关的 JSON-RPC 处理器。

        MCP Runtime 已合并进主程序：网关（sse_gateway._handle_rpc）与本 agent 同进程、
        同 registry 单例。原先绕 127.0.0.1:8003 的 SSE 握手/回环纯属自打回环——runtime
        退役后那个端口根本没人监听。这里直接调 _handle_rpc，鉴权（_check_service_auth）、
        请求 token 注入 ContextVar（cdp-bridge 按 client_id 隔离要用）、content 整形都在
        网关侧原样发生，与外部 MCP 客户端走 SSE 完全同一条路径。
        """
        from mcp_runtime.sse_gateway import _handle_rpc

        payload = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
        try:
            result = await _handle_rpc(service_name, payload, token)
        except Exception as exc:  # noqa: BLE001 — 网关鉴权/未加载等抛的异常一律归为连接错误
            raise MCPConnectionError(f"MCP 网关调用失败 service={service_name} method={method}: {exc}") from exc
        if not isinstance(result, dict):
            raise MCPConnectionError(f"MCP 网关 {method} 无响应 service={service_name}")
        if "error" in result:
            err = result["error"] or {}
            raise MCPConnectionError(err.get("message") or f"MCP error: {err}")
        return result.get("result") or {}

    async def _sse_call(self, service_name: str, tool_name: str, arguments: dict[str, Any]) -> list[dict]:
        """经进程内网关执行 tools/call，返回 result.content 列表。"""
        token = self._service_tokens.get(service_name, "")
        payload = await self._gateway_rpc(
            service_name, "tools/call", {"name": tool_name, "arguments": arguments}, token
        )
        content = payload.get("content")
        if isinstance(content, list):
            return content
        return [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}]

    async def _sse_list_tools(self, service_name: str) -> list[dict]:
        """经进程内网关 tools/list，返回 tool 描述列表。tools_cache 回退时用。"""
        token = self._service_tokens.get(service_name, "")
        payload = await self._gateway_rpc(service_name, "tools/list", {}, token)
        tools = payload.get("tools")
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
