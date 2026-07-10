"""Minimal MCP-over-SSE gateway for loaded custom plugins.

This implements the common MCP SSE shape:
- GET  /mcp/{service}/sse       opens an event stream and publishes the message endpoint
- POST /mcp/{service}/messages  accepts JSON-RPC requests and sends responses to that stream

Supported methods for first cut:
- initialize
- tools/list
- tools/call
- ping

For custom plugins this is enough for external MCP clients to discover and call tools.

鉴权：当服务的 PluginContext.auth_enabled 为真时，SSE 握手与每个 RPC 都校验
token（Authorization: Bearer 或 ?token=）。token 必须在该服务的 allowed_tokens
集合内，否则 401/403。校验通过的 token 被存进 session，并经 current_request_token
ContextVar 透传给插件 handler（如 cdp-bridge 的会话池隔离）。
"""
from __future__ import annotations

import asyncio
import json
import uuid
from dataclasses import dataclass
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse

from .registry import registry
from .plugin_loader import current_request_token

router = APIRouter(prefix="/mcp", tags=["mcp-runtime-sse"])


@dataclass
class _Session:
    queue: asyncio.Queue[str]
    service_name: str
    token: str = ""


_sessions: dict[str, _Session] = {}


def _sse(event: str, data: Any) -> str:
    payload = data if isinstance(data, str) else json.dumps(data, ensure_ascii=False)
    return f"event: {event}\ndata: {payload}\n\n"


def _jsonrpc_result(req_id: Any, result: Any) -> dict:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _jsonrpc_error(req_id: Any, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def _extract_token(request: Request) -> str:
    """Authorization: Bearer 优先，回退 query ?token=（EventSource 无法设 header）。"""
    auth = request.headers.get("authorization", "")
    if auth.startswith("Bearer "):
        return auth[7:].strip()
    return request.query_params.get("token", "").strip()


def _check_service_auth(service_name: str, token: str) -> None:
    """服务开启鉴权时校验 token；不通过抛 HTTPException(401/403)。"""
    plugin = registry.get(service_name)
    if not plugin:
        raise HTTPException(404, f"MCP service not loaded: {service_name}")
    ctx = plugin.ctx
    if not ctx.auth_enabled:
        return  # 未开启鉴权，放行（保持向后兼容）
    if not token:
        raise HTTPException(401, "该 MCP 服务已开启访问控制，请提供 token")
    if token not in ctx.allowed_tokens:
        raise HTTPException(403, "token 未被授权访问该 MCP 服务")


def _tools_for_service(service_name: str) -> list[dict]:
    plugin = registry.get(service_name)
    if not plugin:
        raise KeyError(service_name)
    return [
        {
            "name": t.name,
            "description": t.description or f"MCP tool {t.name}",
            "inputSchema": t.params or {"type": "object", "properties": {}},
        }
        for t in plugin.tools
    ]


async def _handle_rpc(service_name: str, payload: dict, token: str) -> dict | None:
    req_id = payload.get("id")
    method = payload.get("method")
    params = payload.get("params") or {}

    # 所有方法都受 auth_enabled 约束（已开鉴权则必须带合法 token）。
    _check_service_auth(service_name, token)

    if method == "initialize":
        return _jsonrpc_result(req_id, {
            "protocolVersion": "2024-11-05",
            "capabilities": {"tools": {"listChanged": True}},
            "serverInfo": {"name": f"model-api-mcp-runtime/{service_name}", "version": "0.1.0"},
        })
    if method == "notifications/initialized":
        return None
    if method == "ping":
        return _jsonrpc_result(req_id, {})
    if method == "tools/list":
        try:
            return _jsonrpc_result(req_id, {"tools": _tools_for_service(service_name)})
        except KeyError:
            return _jsonrpc_error(req_id, -32004, f"service not loaded: {service_name}")
    if method == "tools/call":
        tool_name = params.get("name")
        args = params.get("arguments") or {}
        # 把本次请求 token 注入 ContextVar，插件可读取用于隔离（cdp-bridge 会桥接）。
        tok = current_request_token.set(token)
        try:
            result = await registry.call_tool(service_name, tool_name, args)
        except Exception as e:
            return _jsonrpc_error(req_id, -32000, str(e))
        finally:
            current_request_token.reset(tok)
        if isinstance(result, dict) and "content" in result:
            content = result["content"]
        else:
            content = [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}]
        return _jsonrpc_result(req_id, {"content": content})

    return _jsonrpc_error(req_id, -32601, f"method not found: {method}")


@router.get("/{service_name}/sse")
async def open_sse(service_name: str, request: Request):
    if not registry.get(service_name):
        raise HTTPException(404, f"MCP service not loaded: {service_name}")
    token = _extract_token(request)
    _check_service_auth(service_name, token)
    session_id = uuid.uuid4().hex
    queue: asyncio.Queue[str] = asyncio.Queue()
    _sessions[session_id] = _Session(queue=queue, service_name=service_name, token=token)
    sse_url = f"/mcp/{service_name}/sse"
    if token:
        sse_url = f"{sse_url}?token={token}"

    async def gen():
        try:
            endpoint = f"/mcp/{service_name}/messages?session_id={session_id}"
            yield _sse("endpoint", endpoint)
            while True:
                if await request.is_disconnected():
                    break
                try:
                    item = await asyncio.wait_for(queue.get(), timeout=20)
                    yield item
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            _sessions.pop(session_id, None)

    return StreamingResponse(gen(), media_type="text/event-stream")


@router.post("/{service_name}/messages")
async def post_message(service_name: str, request: Request, session_id: str):
    session = _sessions.get(session_id)
    if not session:
        raise HTTPException(404, "SSE session not found")
    payload = await request.json()
    response = await _handle_rpc(session.service_name, payload, session.token)
    if response is not None:
        await session.queue.put(_sse("message", response))
    return {"ok": True}
