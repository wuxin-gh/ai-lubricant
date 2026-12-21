"""节点侧 MCP-over-SSE 客户端（润滑服务专用）。

主仓 ``agent_service_v2/mcp_client.MCPManager`` 是**进程内**实现：远程调用直调
``mcp_runtime.sse_gateway._handle_rpc``（与 MCP 网关同进程单例）。润滑服务跑在
节点上——没有 mcp_runtime/mcp_plugin_store，MCP 调用必须走 HTTP：wire spec 的
url 是服务端 SSE 网关端点（``/mcp/{svc}/sse?token=...``，节点自拼线时是相对
路径，由调用方用数据面 origin 拼绝对地址，见 lubricant_service._gateway_origin）。

MCP-over-SSE 协议（与 mcp_runtime/sse_gateway.py 的 open_sse/post_message 对齐）：
  GET  {url}                       → SSE 流，首个事件 event:endpoint 给出 messages 地址
  POST {messages} initialize       → 响应回写同一 SSE 流（event:message, JSON-RPC）
  POST {messages} notifications/initialized（纯通知，HTTP 层直接 200）
  POST {messages} tools/list | tools/call → 流上按 id 回读响应

每次 RPC 开一条短 SSE 连接（initialize → 请求 → 收到对应 id 响应即收口）：
任务会话一轮只有几次 MCP 调用，握手开销可忽略；换来零跨调用状态管理，SSE
断流/超时都收敛在单次调用里。仅依赖 aiohttp（节点 requirements 已含）——
绝不 import mcp_plugin_store / mcp_runtime（服务端进程的东西，节点上没有）。
"""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import aiohttp

logger = logging.getLogger(__name__)


class MCPConnectionError(RuntimeError):
    """单服务连接/协议失败——调用方按 ToolResult error 收口，不炸 run。"""


class MCPAuthError(MCPConnectionError):
    """网关鉴权 403（结构化 code 属 token 过期/被轮换类）——可重签一次重试。"""

    def __init__(self, message: str, code: str = "") -> None:
        super().__init__(message)
        self.code = code


def _join_url(base: str, path: str) -> str:
    """相对 messages 路径 → 绝对；已是绝对原样。"""
    if path.startswith(("http://", "https://")):
        return path
    split = urlsplit(base)
    return urlunsplit((split.scheme, split.netloc, path, "", ""))


# token 鉴权失败可重签重试的 code 集（与 mcp_runtime.sse_gateway 同契约）。
_TOKEN_RETRYABLE_CODES = frozenset(
    {"token_expired", "token_rotated", "token_disabled", "token_invalidated"}
)


def _auth_code_from_body(body: str, status: int = 0) -> str:
    """从网关 403 响应体里抠结构化鉴权 code（detail={'code':…} 的 JSON / 文本）。

    兼容三种形态：FastAPI 的 {"detail": {"code": "…", …}}、{"detail": "…token_expired…"}
    文本、以及纯文本里含 code 字面量。取不到返回空串。
    """
    if not body:
        return ""
    try:
        data = json.loads(body)
    except (TypeError, ValueError):
        data = None
    if isinstance(data, dict):
        detail = data.get("detail")
        if isinstance(detail, dict) and detail.get("code"):
            return str(detail.get("code"))
        if isinstance(detail, str) and detail:
            body = detail
    for code in (
        "token_expired", "token_rotated", "token_disabled", "token_invalidated",
        "target_disabled", "service_disabled", "not_granted",
    ):
        if code in body:
            return code
    return ""


class RemoteMCPManager:
    """MCPManager 的节点侧等价物：HTTP/SSE 远程客户端。

    与主仓 MCPManager 的接口对齐点（ToolRegistry 的消费面，tools.py）：
      - ``call_tool("svc__tool", args)`` → ToolResult dict
        （{"status": "ok"/"error", ...}，svc__tool 命名空间拆分同款）；
      - ``discover_all_tools()`` → ``{service_name: [tool_dict, ...]}``
        （工具形状 {name, description, inputSchema}——MCP tools/list 原样）；
      - ``configs``：[{name, transport, url, headers, ...}]（capability index 用）。

    stdio 形态不在本客户端范围（节点执行器未实装，与授权编辑器「stdio 标灰」
    同口径）——discover 时跳过并记 warning，绝不抛。
    """

    _RPC_TIMEOUT = 30.0
    _ENDPOINT_WAIT = 10.0

    def __init__(self, server_configs: list[dict] | None, gateway_origin: str = "",
                 token_refresher: Any = None):
        self.configs = [
            dict(c) for c in (server_configs or [])
            if isinstance(c, dict) and str(c.get("name") or "").strip()
        ]
        self._origin = str(gateway_origin or "").strip().rstrip("/")
        # 403 token 过期自愈钩子（见 _refresh_cfg）；None = 不重签，403 原样报错。
        self._token_refresher = token_refresher

    # ── 发现 ──────────────────────────────────────────────────────────────

    async def discover_all_tools(self) -> dict[str, list[dict]]:
        """逐服务 tools/list；单服务失败记 warning、返回空列表（不炸整轮 run）。"""
        out: dict[str, list[dict]] = {}
        for cfg in self.configs:
            name = str(cfg.get("name") or "")
            if str(cfg.get("transport") or "").strip().lower() not in ("", "sse", "http", "streamable-http"):
                logger.warning("[mcp-http] service %s transport=%s not supported on node, skipped",
                               name, cfg.get("transport"))
                out[name] = []
                continue
            try:
                result = await self._rpc(cfg, "tools/list", {})
                tools = result.get("tools") if isinstance(result, dict) else None
                out[name] = [
                    t for t in (tools or [])
                    if isinstance(t, dict) and str(t.get("name") or "").strip()
                ]
            except Exception as exc:  # noqa: BLE001 — 单服务失败不拖垮其余
                logger.warning("[mcp-http] discover failed service=%s: %s", name, exc)
                out[name] = []
        return out

    # ── 调用 ──────────────────────────────────────────────────────────────

    async def call_tool(self, namespaced_name: str, arguments: dict[str, Any] | None = None) -> dict:
        """``svc__tool`` → MCP tools/call。ToolResult 形状与主仓 MCPManager 一致。"""
        service_name, _, tool_name = str(namespaced_name or "").partition("__")
        service_name = service_name.strip()
        tool_name = tool_name.strip()
        if not service_name or not tool_name:
            return {"status": "error", "msg": f"MCP 工具名缺少 svc__tool 前缀: {namespaced_name}"}
        cfg = next((c for c in self.configs if str(c.get("name")) == service_name), None)
        if cfg is None:
            return {"status": "error", "msg": f"未挂载的 MCP 服务: {service_name}"}
        try:
            result = await self._rpc(cfg, "tools/call", {"name": tool_name, "arguments": dict(arguments or {})})
        except MCPConnectionError as exc:
            return {"status": "error", "msg": str(exc)}
        except Exception as exc:  # noqa: BLE001 — 调用侧兜底为 ToolResult error
            return {"status": "error", "msg": f"MCP 调用失败: {type(exc).__name__}: {exc}"}
        content = result.get("content") if isinstance(result, dict) else None
        if not isinstance(content, list):
            content = [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}]
        return {"status": "ok", "content": content, "service": service_name, "tool": tool_name}

    async def close(self) -> None:
        """短连接模型没有常驻资源；保留接口与主仓 MCPManager 对齐。"""

    # ── 协议实现 ──────────────────────────────────────────────────────────

    async def _rpc(self, cfg: dict, method: str, params: dict) -> dict:
        """一次 JSON-RPC 往返：GET SSE 流 → endpoint → initialize → 请求 → 按 id 回读。

        自愈：SSE 建流/POST 403 且 code 属 token 过期/被轮换类 → 调 ``token_refresher``
        重签一次并重试（refresher 由调用方注入——节点侧没有 builtin_tool_store，
        只能回到服务端取新票）。重试仍失败才抛 MCPConnectionError，文案带
        「token 已过期，已尝试自动重签」。
        """
        try:
            return await self._rpc_once(cfg, method, params)
        except MCPAuthError as exc:
            name = str(cfg.get("name") or "")
            refreshed = await self._refresh_cfg(cfg, exc.code)
            if refreshed is None:
                raise MCPConnectionError(
                    f"token 已过期，已尝试自动重签但重签失败（{exc.code or 'auth'}）service={name}: {exc}"
                ) from exc
            try:
                return await self._rpc_once(refreshed, method, params)
            except MCPAuthError as retry_exc:
                raise MCPConnectionError(
                    f"token 已过期，已尝试自动重签；重签后仍被拒绝 service={name}: {retry_exc}"
                ) from retry_exc

    async def _refresh_cfg(self, cfg: dict, code: str) -> dict | None:
        """调注入的 refresher 重签；返回新 cfg（并原地换掉 self.configs 里那一项）。

        refresher 契约：``async (cfg) -> dict | None``，返回带新 token 的 cfg 副本；
        None = 重签不可用。未注入 refresher / 失败都返回 None（调用方报错）。
        """
        refresher = self._token_refresher
        if refresher is None:
            return None
        name = str(cfg.get("name") or "")
        try:
            new_cfg = await refresher(cfg)
        except Exception as exc:  # noqa: BLE001 — 重签失败按「不可重签」收口
            logger.warning("[mcp-http] token refresh failed service=%s code=%s: %s", name, code, exc)
            return None
        if not isinstance(new_cfg, dict):
            return None
        for i, existing in enumerate(self.configs):
            if str(existing.get("name") or "") == name:
                self.configs[i] = dict(new_cfg)
                break
        return new_cfg

    async def _rpc_once(self, cfg: dict, method: str, params: dict) -> dict:
        name = str(cfg.get("name") or "")
        base = self._abs_url(cfg)
        headers = dict(cfg.get("headers") or {})
        timeout = aiohttp.ClientTimeout(total=self._RPC_TIMEOUT)
        async with aiohttp.ClientSession(timeout=timeout) as http:
            try:
                async with http.get(base, headers=headers) as resp:
                    if resp.status != 200:
                        body = (await resp.text())[:200]
                        if resp.status == 403:
                            code = _auth_code_from_body(body)
                            if code in _TOKEN_RETRYABLE_CODES:
                                raise MCPAuthError(
                                    f"token 已过期（{code}）service={name}", code=code)
                        raise MCPConnectionError(
                            f"MCP SSE 建流失败 service={name} status={resp.status}: {body}"
                        )
                    endpoint = await self._read_event(resp, "endpoint", name)
                    messages = _join_url(base, endpoint)
                    next_id = 0
                    # initialize → initialized：MCP 握手（服务端 _handle_rpc 对
                    # initialize 有 capabilities 响应；未 initialized 的 tools/*
                    # 行为未约定，按协议走全）。
                    next_id += 1
                    await self._post(
                        http, messages, headers,
                        {"jsonrpc": "2.0", "id": next_id, "method": "initialize",
                         "params": {"protocolVersion": "2024-11-05", "capabilities": {}}},
                    )
                    await self._read_response(resp, next_id, name)
                    await self._post(
                        http, messages, headers,
                        {"jsonrpc": "2.0", "method": "notifications/initialized"},
                    )
                    next_id += 1
                    await self._post(
                        http, messages, headers,
                        {"jsonrpc": "2.0", "id": next_id, "method": method, "params": params},
                    )
                    payload = await self._read_response(resp, next_id, name)
            except asyncio.TimeoutError as exc:
                raise MCPConnectionError(f"MCP RPC 超时 service={name} method={method}") from exc
            except aiohttp.ClientError as exc:
                raise MCPConnectionError(f"MCP 连接失败 service={name}: {exc}") from exc
        if not isinstance(payload, dict):
            raise MCPConnectionError(f"MCP 响应非对象 service={name} method={method}")
        err = payload.get("error")
        if err:
            raise MCPConnectionError(str(err.get("message") or err))
        result = payload.get("result")
        return result if isinstance(result, dict) else {}

    def _abs_url(self, cfg: dict) -> str:
        url = str(cfg.get("url") or "").strip()
        if not url:
            raise MCPConnectionError(f"service {cfg.get('name')} 没有 url（stdio 形态节点侧未实装）")
        if url.startswith(("http://", "https://")):
            return url
        if not self._origin:
            raise MCPConnectionError(
                f"service {cfg.get('name')} url 是相对路径但拿不到网关 origin"
                "（spec.llm.baseUrl 与 AGENT_COMPOSE_GATEWAY_ORIGIN 均为空）"
            )
        return f"{self._origin}/{url.lstrip('/')}"

    @staticmethod
    async def _post(http: aiohttp.ClientSession, url: str, headers: dict, payload: dict) -> None:
        async with http.post(url, json=payload, headers=headers) as resp:
            if resp.status >= 400:
                body = (await resp.text())[:200]
                if resp.status == 403:
                    code = _auth_code_from_body(body)
                    if code in _TOKEN_RETRYABLE_CODES:
                        raise MCPAuthError(f"token 已过期（{code}）", code=code)
                raise MCPConnectionError(f"MCP messages POST 失败 status={resp.status}: {body}")
            await resp.read()  # 排干响应体，连接可复用

    @staticmethod
    async def _read_event(resp: aiohttp.ClientResponse, want_event: str, name: str) -> str:
        """读 SSE 流直到想要的 event，返回其 data。"""
        event, data = "", ""
        async for raw in resp.content:
            line = raw.decode("utf-8", "replace").rstrip("\r\n")
            if not line:
                if event == want_event and data:
                    return data
                event, data = "", ""
                continue
            if line.startswith("event:"):
                event = line[len("event:"):].strip()
            elif line.startswith("data:"):
                data = line[len("data:"):].strip()
            # `: keepalive` 注释行没有 event/data，空行时自然被丢弃
        raise MCPConnectionError(f"MCP SSE 流提前结束 service={name}（等 event={want_event}）")

    async def _read_response(self, resp: aiohttp.ClientResponse, req_id: int, name: str) -> dict:
        """读 SSE 流直到收到该 id 的 JSON-RPC 响应。"""
        deadline = asyncio.get_running_loop().time() + self._RPC_TIMEOUT
        while True:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                raise MCPConnectionError(f"MCP RPC 超时 service={name}（等 id={req_id} 响应）")
            data = await asyncio.wait_for(
                self._next_message_data(resp, name), timeout=remaining,
            )
            try:
                payload = json.loads(data)
            except (TypeError, ValueError):
                continue
            if isinstance(payload, dict) and payload.get("id") == req_id and ("result" in payload or "error" in payload):
                return payload

    @staticmethod
    async def _next_message_data(resp: aiohttp.ClientResponse, name: str) -> str:
        event, data = "", ""
        async for raw in resp.content:
            line = raw.decode("utf-8", "replace").rstrip("\r\n")
            if not line:
                if event == "message" and data:
                    return data
                event, data = "", ""
                continue
            if line.startswith("event:"):
                event = line[len("event:"):].strip()
            elif line.startswith("data:"):
                data = line[len("data:"):].strip()
        raise MCPConnectionError(f"MCP SSE 流提前结束 service={name}（等 message 响应）")
