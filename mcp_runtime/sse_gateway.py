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

from fastapi import APIRouter, HTTPException, Request, WebSocket, WebSocketDisconnect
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


class _ExtWsAdapter:
    """把 FastAPI WebSocket 适配成 driver 期望的 send_message(str) 客户端。

    driver 的命令下发在工作线程里同步调用 send_message，这里用
    run_coroutine_threadsafe 回投到事件循环执行 ws.send_text。
    """

    __slots__ = ("_ws", "_loop", "_token")

    def __init__(self, ws: WebSocket, loop: asyncio.AbstractEventLoop) -> None:
        self._ws = ws
        self._loop = loop
        self._token = "__default__"

    def send_message(self, payload: str) -> None:
        try:
            fut = asyncio.run_coroutine_threadsafe(self._ws.send_text(payload), self._loop)
            fut.result(timeout=10)
        except Exception:
            # 发送失败（连接已断等）静默：driver 的超时轮询会兜底。
            pass


def _is_chat_frame(raw: str) -> bool:
    """聊天帧与 cdp driver 帧复用同一条扩展 WebSocket，按 type 前缀分流。"""
    try:
        return str(json.loads(raw).get("type") or "").startswith("chat_")
    except (TypeError, ValueError, json.JSONDecodeError):
        return False


async def _send_chat_frame(websocket: WebSocket, payload: dict) -> None:
    await websocket.send_text(json.dumps(payload, ensure_ascii=False))


async def _resolve_chat_user(token: str) -> dict | None:
    """验证扩展 token 对应的 MCP 用户，且对话权限已开启。"""
    import mcp_plugin_store

    user = await mcp_plugin_store.get_mcp_user_by_token(token)
    if not user or not user.get("enabled") or not user.get("chat_enabled"):
        return None
    return user


async def _handle_chat_frame(raw: str, websocket: WebSocket) -> None:
    """处理网页侧 Agent 对话帧。

    WS 已由 cdp-bridge 的 token 关联到浏览器客户端；这里每帧仍重新验证 token，
    使 token 轮换、禁用用户或关闭 chat_enabled 能立即生效。
    """
    try:
        frame = json.loads(raw)
    except (TypeError, ValueError, json.JSONDecodeError):
        return
    req_id = str(frame.get("reqId") or "")
    token = str(frame.get("token") or "")
    tab_id = frame.get("tabId")
    if not req_id or not token:
        await _send_chat_frame(websocket, {"type": "chat_error", "reqId": req_id, "message": "missing request id or token"})
        return

    user = await _resolve_chat_user(token)
    if not user:
        await _send_chat_frame(websocket, {"type": "chat_error", "reqId": req_id, "message": "该客户端未开启对话权限或 token 无效"})
        return

    kind = frame.get("type")
    if kind == "chat_list_agents":
        import mcp_plugin_store

        agents = await mcp_plugin_store.list_agents_for_mcp_user(int(user["id"]))
        await _send_chat_frame(websocket, {"type": "chat_agents", "reqId": req_id, "agents": agents})
        return

    if kind == "chat_abort":
        await _proxy_chat_abort(frame, token, user, websocket)
        return

    if kind != "chat_send":
        await _send_chat_frame(websocket, {"type": "chat_error", "reqId": req_id, "message": "unsupported chat frame"})
        return

    agent_id = frame.get("agentId")
    content = str(frame.get("content") or "").strip()
    if not isinstance(agent_id, int) or not content:
        await _send_chat_frame(websocket, {"type": "chat_error", "reqId": req_id, "message": "agentId and content are required"})
        return

    import mcp_plugin_store

    allowed = await mcp_plugin_store.list_agents_for_mcp_user(int(user["id"]))
    if not any(agent.get("id") == agent_id for agent in allowed):
        await _send_chat_frame(websocket, {"type": "chat_error", "reqId": req_id, "message": "agent is not allowed for this client"})
        return

    task = asyncio.create_task(_proxy_chat_stream(frame, token, user, websocket))
    _CHAT_TASKS[req_id] = task
    task.add_done_callback(lambda _: _CHAT_TASKS.pop(req_id, None))


async def _proxy_chat_stream(frame: dict, token: str, user: dict, websocket: WebSocket) -> None:
    """调用 agent_server 的内部 SSE 端点，并逐事件回投到扩展 WebSocket。"""
    import os
    import aiohttp

    req_id = str(frame["reqId"])
    agent_base = os.environ.get("AGENT_INTERNAL_BASE_URL", "http://127.0.0.1:8002").rstrip("/")
    internal_token = os.environ.get("AGENT_INTERNAL_TOKEN", "")
    if not internal_token:
        await _send_chat_frame(websocket, {"type": "chat_error", "reqId": req_id, "message": "AGENT_INTERNAL_TOKEN is not configured"})
        return
    headers = {"X-Internal-Token": internal_token, "X-Cdp-User-Token": token}
    payload = {
        "agent_id": frame["agentId"],
        "content": frame["content"],
        "tab_id": frame.get("tabId"),
        "url": frame.get("url") or "",
        "title": frame.get("title") or "",
        "conversation_id": frame.get("conversationId") or "",
        "client_name": user.get("name") or "",
    }
    timeout = aiohttp.ClientTimeout(total=None, sock_connect=15, sock_read=None)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(f"{agent_base}/agent/client/messages", headers=headers, json=payload) as response:
                if response.status >= 400:
                    detail = await response.text()
                    await _send_chat_frame(websocket, {"type": "chat_error", "reqId": req_id, "message": detail or f"agent service HTTP {response.status}"})
                    return
                buffer = ""
                async for chunk in response.content.iter_any():
                    buffer += chunk.decode("utf-8", errors="replace")
                    lines = buffer.split("\n")
                    buffer = lines.pop()
                    for line in lines:
                        if not line.startswith("data: "):
                            continue
                        try:
                            event = json.loads(line[6:])
                        except json.JSONDecodeError:
                            continue
                        await _send_chat_frame(websocket, {"type": "chat_event", "reqId": req_id, "event": event})
                        if event.get("type") in {"done", "error"}:
                            return
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001
        await _send_chat_frame(websocket, {"type": "chat_error", "reqId": req_id, "message": str(exc)})


async def _proxy_chat_abort(frame: dict, token: str, _user: dict, websocket: WebSocket) -> None:
    """取消本 runtime 的流任务，并通知 agent_server 取消对应 conversation。"""
    import os
    import aiohttp

    req_id = str(frame.get("reqId") or "")
    task = _CHAT_TASKS.pop(req_id, None)
    if task and not task.done():
        task.cancel()
    conversation_id = str(frame.get("conversationId") or "")
    if conversation_id:
        base = os.environ.get("AGENT_INTERNAL_BASE_URL", "http://127.0.0.1:8002").rstrip("/")
        internal_token = os.environ.get("AGENT_INTERNAL_TOKEN", "")
        if internal_token:
            try:
                async with aiohttp.ClientSession() as session:
                    await session.post(
                        f"{base}/agent/client/conversations/{conversation_id}/abort",
                        headers={"X-Internal-Token": internal_token, "X-Cdp-User-Token": token},
                    )
            except Exception:
                pass
    await _send_chat_frame(websocket, {"type": "chat_aborted", "reqId": req_id})


_CHAT_TASKS: dict[str, asyncio.Task] = {}


@router.websocket("/{service_name}/session")
async def ext_session(websocket: WebSocket, service_name: str):
    """CDP 浏览器扩展的 WebSocket 接入点（内置于 runtime，取代独立 18765 端口）。

    仅 cdp-bridge 支持。扩展在消息体里带 token（ext_ready/tabs_update 的 data.token），
    driver 的 get_context 按 token 做会话池隔离与鉴权（未授权 token 抛错，忽略该消息）。
    """
    if service_name != "cdp-bridge":
        await websocket.close(code=4404)
        return
    try:
        from mcp_builtin.cdp_bridge.server import get_driver
        driver = get_driver()
    except Exception:
        driver = None
    if driver is None:
        await websocket.close(code=4503)
        return

    await websocket.accept()
    loop = asyncio.get_running_loop()
    adapter = _ExtWsAdapter(websocket, loop)
    try:
        while True:
            raw = await websocket.receive_text()
            # 聊天帧（网页侧对话面板）不走 driver 状态机，单独处理。
            if _is_chat_frame(raw):
                await _handle_chat_frame(raw, websocket)
                continue
            # ingest_message 内含阻塞逻辑，丢线程池避免堵事件循环。
            await asyncio.to_thread(driver.ingest_message, raw, adapter)
    except WebSocketDisconnect:
        pass
    except Exception:
        pass
    finally:
        try:
            driver.unregister_client(adapter)
        except Exception:
            pass
