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


# token 鉴权失败可重签重试的 code 集（与 mcp_runtime.sse_gateway.MCP_TOKEN_RETRYABLE_CODES 对齐；
# 网关侧是契约源，这里只做副本的兜底——能 import 时以网关的为准）。
MCP_TOKEN_RETRYABLE_CODES = frozenset({
    "token_expired", "token_rotated", "token_disabled", "token_invalidated",
})


class MCPAuthError(MCPConnectionError):
    """网关鉴权失败（403 结构化）——带 ``code`` 让调用方决定是否重签重试。"""

    def __init__(self, message: str, code: str = "") -> None:
        super().__init__(message)
        self.code = code


# token 剩余 TTL 低于该值即提前重签（避免长回合走到一半过期）。
MCP_TOKEN_REFRESH_AHEAD_S = 30 * 60


def _is_builtin(service: dict) -> bool:
    return bool(service.get("builtin")) or service.get("kind") == "builtin"


# 就绪门的黑名单：这些状态说明服务正在装或装失败了，不该给 agent。
# 'created' 不在其中——存量服务的 DB 默认值是 created，挡它会让现有可用服务消失。
_INSTALL_NOT_READY_STATES = frozenset({"configuring", "starting", "testing", "error"})


async def resolve_effective_services(principal_id: int | None) -> list[dict]:
    """解析 agent 的有效 MCP 服务集——完全由绑定 principal 的 service 授权推导。

    agent 不再自带 MCP 服务清单（原 agents.mcp_servers 已删）：它只关联一个 MCP
    principal（agents.mcp_user_id），挂哪些服务由该 principal 的 mcp_grants service
    行决定。与网关判权（sse_gateway._check_service_auth）同源——网关也只看 service
    grant，内置工具的实例范围（哪个浏览器/邮箱/设备）由插件 driver 读 param grant
    收窄，不再在列表过滤这一层做「有没有 param」的前置拦截。

    规则：
      - principal_id 为 None（未绑定）→ 无 MCP 工具。
      - principal 在 mcp_grants 里被授权该服务（service 行）→ 挂。
      - 服务必须 enabled，且已加载进 registry（非 session 形态：registry.get(name)
        is not None——未加载的服务调了也是 plugin not loaded；session 形态不经
        服务端 registry，跳过此门）。stdio 在执行器实装前不在 registry → 自然不出现，
        将来落地自动获得，无需 kind 分支。
      - node_hosted 宿主已死也排除（host_status=dead）。

    返回项直接复用 mcp_plugin_store 的 service dict；kind 由 DB 行自带，MCPManager
    不再分派，全部过 _gateway_rpc。
    """
    import mcp_plugin_store
    # registry 在 agent 同进程内，惰性导入避免模块加载期循环依赖。用模块属性引用
    # （而非 from import 绑定），便于测试 monkeypatch mcp_runtime.registry.registry 生效。
    try:
        import mcp_runtime.registry as _regmod
    except Exception:  # noqa: BLE001 — 测试环境无 runtime 时退化为不滤 registry
        _regmod = None

    _REGISTRY_UNAVAILABLE = object()  # 哨兵：registry 不可用（测试环境/启动期）→ 不滤

    def _registry_get(name: str):
        """返回 plugin / None(未加载) / _REGISTRY_UNAVAILABLE(不可用→放过)。

        registry 不可用（测试环境无 runtime / 启动早期未初始化）→ 不滤。判断
        「未初始化」用 _plugins 为空：startup 加载过任何插件就非空；测试环境
        导入 mcp_runtime.registry 成功但单例空 → 视作不可用放过，避免误杀全部服务。
        """
        if _regmod is None:
            return _REGISTRY_UNAVAILABLE
        try:
            reg = _regmod.registry
            if not getattr(reg, "_plugins", None):
                return _REGISTRY_UNAVAILABLE  # 未初始化，放过
            return reg.get(name)
        except Exception:  # noqa: BLE001 — registry 异常时退化为不滤，避免误杀可用服务
            return _REGISTRY_UNAVAILABLE

    if principal_id is None:
        return []

    try:
        # 三段并发：service 目录 / principal 的 param grants / principal 的 service grants。
        # params 不再参与判权（实例范围归插件），但仍取回用于 diagnostics。
        services_result, _params_result, granted_result = await asyncio.gather(
            mcp_plugin_store.list_services(),
            mcp_plugin_store.list_principal_params(int(principal_id)),
            mcp_plugin_store.list_services_for_mcp_user(int(principal_id)),
            return_exceptions=True,
        )
    except Exception as exc:  # noqa: BLE001 — gather 内异常已 return_exceptions，这里只兜未覆盖的
        logger.warning("[mcp] effective services prefetch failed principal=%s: %s", principal_id, exc)
        return []

    if isinstance(services_result, Exception):
        logger.warning("[mcp] list_services failed, no MCP tools attached: %s", services_result)
        return []
    all_services = services_result
    if isinstance(granted_result, Exception):
        logger.warning("[mcp] list_services_for_mcp_user failed principal=%s: %s", principal_id, granted_result)
        granted_ids: set[int] = set()
    else:
        granted_ids = set(granted_result)

    effective: list[dict] = []
    for svc in all_services:
        if not svc.get("enabled"):
            continue
        sid = svc.get("id")
        if sid is None or sid not in granted_ids:
            continue
        name = svc.get("name") or ""
        scope = svc.get("deploy_scope") or "server"
        # session 形态不经服务端 registry（编辑器 CLI 自己在节点拉起），不受 registry 门约束。
        if scope != "session":
            loaded = _registry_get(name)
            if loaded is _REGISTRY_UNAVAILABLE:
                # registry 不可用（测试/启动期）→ 不滤，放过。
                pass
            elif loaded is None:
                # 未加载进 registry（stdio 未实装执行器、加载失败、node_hosted 掉线等）。
                # 不挂给 agent——挂了也是 plugin not loaded。
                logger.info(
                    "[mcp] service %s not loaded in registry, not ready for agent", name,
                )
                continue
        # node_hosted（形态 C）多一道门：进程在节点上，节点掉线后可能仍 registry-loaded，
        # 但隧道已经不通。host_status 是那个真相源。
        if scope == "node_hosted" and svc.get("host_status") == "dead":
            logger.info(
                "[mcp] node-hosted service %s host is dead, not ready for agent", name,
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
        cdp_session_id: str = "",
        cdp_client_ids: tuple[str, ...] = (),
        identity_target: tuple[str, str] | None = None,
        service_identity_targets: dict[str, tuple[str, str]] | None = None,
        token_ttl_s: int = 6 * 3600,
        token_issued_at: float | None = None,
    ):
        self.configs = [MCPServerConfig.from_dict(c) for c in (server_configs or [])]
        self.tools: dict[str, MCPTool] = {}
        self._processes: dict[str, asyncio.subprocess.Process] = {}
        # service_name -> token（服务开启鉴权时，SSE/RPC 用它带 ?token= / Bearer）。
        self._service_tokens: dict[str, str] = dict(service_tokens or {})
        # 重签身份：默认所有服务用同一个身份票；可按服务覆写（如 marketplace-status
        # 用会话发起者 user 票）。None = 不可重签（旧调用路径，403 原样抛出）。
        self._identity_target = identity_target
        self._service_identity_targets = dict(service_identity_targets or {})
        self._token_ttl_s = int(token_ttl_s)
        # 当前身份票的签发时刻（epoch）。None = 不知道，不做过期前重签，只靠 403 兜底。
        self._token_issued_at = float(token_issued_at) if token_issued_at else None
        # 本 Agent 运行时的 CDP 默认标签页：同一次运行里的多次 MCP 调用都落在
        # 这个 session 上（scan → execute → wait 操作同一个 tab）。
        self.cdp_session_id = str(cdp_session_id or "")
        # 本次运行被授权操作的 CDP 客户端集合（服务端边界）：cdp-bridge 插件据此
        # 只允许模型在域内选择浏览器，跨域拒绝。空 = 未限定（由插件按身份推导）。
        self.cdp_client_ids = tuple(str(c) for c in (cdp_client_ids or ()) if str(c))

    # ── token 生命周期 ────────────────────────────────────────────────────

    def _token_target(self, service_name: str) -> tuple[str, str] | None:
        return self._service_identity_targets.get(service_name) or self._identity_target

    def _token_remaining_s(self) -> float | None:
        if self._token_issued_at is None:
            return None
        import time

        return self._token_ttl_s - (time.time() - self._token_issued_at)

    async def _issue_identity(self, service_name: str) -> str:
        """按身份目标重签一张 token；签发前废止同目标的旧 active 票。

        返回空串 = 不可重签（无身份目标 / 签发失败）。
        """
        target = self._token_target(service_name)
        if not target or not target[1]:
            return ""
        from datetime import datetime, timedelta, timezone

        try:
            import builtin_tool_store

            # 废止旧票：一个身份只留一张 active 票（否则 6h 内多张并存，网关
            # 归因会落到旧票上）。best-effort，失败不阻断签发。
            try:
                old_id = await builtin_tool_store.get_token_by_target(target[0], target[1])
                if old_id is not None:
                    await builtin_tool_store.set_token_status(old_id, "disabled")
            except Exception as exc:  # noqa: BLE001
                logger.warning("[mcp] disable old identity token failed target=%s: %s", target, exc)
            _row, token = await builtin_tool_store.issue_token(
                target[0], target[1], display_token=False,
                expires_at=datetime.now(timezone.utc) + timedelta(seconds=self._token_ttl_s),
            )
            import time

            self._token_issued_at = time.time()
            return token
        except Exception as exc:  # noqa: BLE001 — 重签失败由调用方决定报错口径
            logger.warning("[mcp] reissue identity token failed service=%s target=%s: %s",
                           service_name, target, exc)
            return ""

    async def _ensure_token_fresh(self, service_name: str) -> None:
        """调用前检查身份票剩余 TTL：<30min 提前重签（一次性 6h 票跑到一半过期）。"""
        remaining = self._token_remaining_s()
        if remaining is None or remaining >= MCP_TOKEN_REFRESH_AHEAD_S:
            return
        if self._token_target(service_name) is None:
            return
        token = await self._issue_identity(service_name)
        if token:
            # 身份票对所有服务共用一份；按服务覆写（marketplace）只改那一项。
            for name in {service_name, *self._service_tokens.keys()}:
                if self._token_target(name) == self._token_target(service_name):
                    self._service_tokens[name] = token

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
        # 并发探测每个 MCP server：test_config 是独立的网络 IO，串行会把耗时
        # 叠加成 sum；gather 让总耗时≈最慢一个。单条失败不拖垮其余。
        results = await asyncio.gather(
            *[self.test_config(cfg) for cfg in self.configs]
        )
        for cfg, result in zip(self.configs, results):
            result["name"] = cfg.name
        return list(results)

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
        # 并发发现：每个 server 的 tools/list 是独立网络 IO，串行会把启动
        # 延迟叠成 sum。失败已在 discover_tools 内兜底成空数组，gather 安全。
        per_service = await asyncio.gather(
            *[self.discover_tools(cfg) for cfg in self.configs]
        )
        all_tools: list[MCPTool] = []
        for cfg, tools in zip(self.configs, per_service):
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
    def _auth_error_code(exc: BaseException) -> str:
        """从网关异常里抠结构化鉴权 code（尽力而为，与 sse_gateway 同源）。"""
        try:
            from mcp_runtime.sse_gateway import auth_code_from_error

            return auth_code_from_error(exc)
        except Exception:  # noqa: BLE001 — runtime 不在进程内（测试环境）时退化
            text = str(getattr(exc, "detail", None) or exc)
            return next(
                (c for c in MCP_TOKEN_RETRYABLE_CODES if c in text), ""
            )

    async def _gateway_rpc(self, service_name: str, method: str, params: dict, token: str) -> dict:
        """调 MCP 网关的 JSON-RPC 处理器。

        两种形态（由 env ``MCP_RUNTIME_URL`` 决定）：
        - 空 = MCP runtime 内嵌本进程：直接调 ``_handle_rpc``（同 registry 单例，
          鉴权/ContextVar 注入/content 整形原样发生）。
        - 非空 = MCP runtime 独立进程：POST ``{MCP_RUNTIME_URL}/mcp/{service}/rpc``，
          同一 ``_handle_rpc`` 路径的另一侧；CDP 会话身份从 ContextVar 改走请求头
          透传（网关侧还原回 ContextVar），语义与进程内一致。

        自愈：网关 403 且 code 属 token 过期/被轮换类 → 按身份重签一张票并**重试一次**
        （重签前废止旧票，与 task_service PUT mcp_config 的轮换通道同一口径——那张
        「每次派发 rotate 同一行」的通道服务端无法从 agent 侧触达，等价补偿是本地
        disable 旧行 + issue 新行）。重试仍失败才抛 MCPAuthError，文案带「token 已过期，
        已尝试自动重签」。
        """
        from service_flags import mcp_url
        _remote = mcp_url()
        if _remote:
            return await self._gateway_rpc_http(_remote, service_name, method, params, token)

        from mcp_runtime.sse_gateway import _handle_rpc

        payload = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
        resigned = False
        while True:
            try:
                result = await _handle_rpc(service_name, payload, token)
            except Exception as exc:  # noqa: BLE001 — 网关鉴权/未加载等抛的异常一律归为连接错误
                code = self._auth_error_code(exc)
                if code not in MCP_TOKEN_RETRYABLE_CODES:
                    raise MCPConnectionError(
                        f"MCP 网关调用失败 service={service_name} method={method}: {exc}"
                    ) from exc
                if not resigned and await self._resign(service_name):
                    resigned = True
                    token = self._service_tokens.get(service_name, "")
                    continue
                raise MCPAuthError(
                    "token 已过期，已尝试自动重签"
                    + ("；重签后仍被拒绝" if resigned else "但重签失败（无可用身份）")
                    + f" service={service_name} method={method}: {exc}",
                    code=code,
                ) from exc
            # 网关用 JSON-RPC error 表达的工具级失败（含鉴权 error）。
            if isinstance(result, dict) and "error" in result:
                err = result["error"] or {}
                msg = err.get("message") or f"MCP error: {err}"
                code = self._auth_error_code(msg)
                if code in MCP_TOKEN_RETRYABLE_CODES:
                    if not resigned and await self._resign(service_name):
                        resigned = True
                        token = self._service_tokens.get(service_name, "")
                        continue
                    raise MCPAuthError(
                        "token 已过期，已尝试自动重签"
                        + ("；重签后仍被拒绝" if resigned else "但重签失败（无可用身份）")
                        + f" service={service_name} method={method}: {msg}",
                        code=code,
                    )
                raise MCPConnectionError(msg)
            if not isinstance(result, dict):
                raise MCPConnectionError(f"MCP 网关 {method} 无响应 service={service_name}")
            return result.get("result") or {}

    async def _resign(self, service_name: str) -> bool:
        """重签一张身份票并换进 service_tokens。返回 False = 重签不可用/失败。"""
        token = await self._issue_identity(service_name)
        if not token:
            return False
        self._service_tokens[service_name] = token
        return True

    async def _gateway_rpc_http(
        self, base_url: str, service_name: str, method: str, params: dict, token: str
    ) -> dict:
        """HTTP 直调独立 MCP runtime 的 /mcp/{service}/rpc（请求-响应式）。

        CDP 会话身份（进程内靠 ContextVar）改走头：X-MCP-CDP-Session / X-MCP-CDP-Clients。
        返回 ``_handle_rpc`` 同形状的 dict（含 result 或 error）。
        """
        import aiohttp

        url = f"{base_url.rstrip('/')}/mcp/{service_name}/rpc"
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        if self.cdp_session_id:
            headers["X-MCP-CDP-Session"] = self.cdp_session_id
        if self.cdp_client_ids:
            headers["X-MCP-CDP-Clients"] = ",".join(self.cdp_client_ids)
        body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
        timeout = aiohttp.ClientTimeout(total=300, sock_connect=15)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(url, json=body, headers=headers) as resp:
                text = await resp.text()
                if resp.status >= 400:
                    # 把 HTTP 层的 401/403 包装成带 auth code 的异常，供 _gateway_rpc
                    # 的重签逻辑识别（与进程内 HTTPException 同口径）。
                    code = self._auth_error_code_by_text(text)
                    if code:
                        from fastapi import HTTPException as _HTTPExc
                        raise _HTTPExc(status_code=resp.status, detail=text)
                    raise MCPConnectionError(
                        f"MCP HTTP 网关失败 {resp.status} service={service_name} method={method}: {text[:300]}"
                    )
                try:
                    return json.loads(text)
                except Exception as exc:  # noqa: BLE001
                    raise MCPConnectionError(f"MCP HTTP 网关响应非 JSON: {text[:200]}") from exc

    @staticmethod
    def _auth_error_code_by_text(text: str) -> str:
        return next((c for c in MCP_TOKEN_RETRYABLE_CODES if c in (text or "")), "")

    async def _sse_call(self, service_name: str, tool_name: str, arguments: dict[str, Any]) -> list[dict]:
        """经进程内网关执行 tools/call，返回 result.content 列表。"""
        await self._ensure_token_fresh(service_name)
        token = self._service_tokens.get(service_name, "")
        from mcp_runtime.plugin_loader import (
            current_cdp_client_ids,
            current_cdp_session_id,
        )
        session_token = current_cdp_session_id.set(self.cdp_session_id)
        client_token = current_cdp_client_ids.set(self.cdp_client_ids)
        try:
            payload = await self._gateway_rpc(
                service_name, "tools/call", {"name": tool_name, "arguments": arguments}, token
            )
        finally:
            current_cdp_session_id.reset(session_token)
            current_cdp_client_ids.reset(client_token)
        content = payload.get("content")
        if isinstance(content, list):
            return content
        return [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}]

    async def _sse_list_tools(self, service_name: str) -> list[dict]:
        """经进程内网关 tools/list，返回 tool 描述列表。tools_cache 回退时用。"""
        await self._ensure_token_fresh(service_name)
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
