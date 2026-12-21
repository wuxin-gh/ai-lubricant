"""MCP runtime 拆分模式下的服务端转发。

MCP 的真实路由（/mcp/*，含 SSE 与 WebSocket）只在内嵌 main 时挂载
（main.py 的 `if _mcp_runtime_embedded()`）。拆分后（MCP_RUNTIME_ENABLED
子进程或 MCP_RUNTIME_URL 远端）main 上必须仍有 /mcp/* 承接——否则管理前端
经 vite /mcp 代理打到 main 的请求会落进 GET-only SPA 兜底，POST 一律 405
{"detail":"Method Not Allowed"}（与 gateway /v1 拆分时同一类问题）。

这里在 main 上挂：
- HTTP /mcp/{path}（全方法）：SSE/流式响应逐块透传；
- WebSocket /mcp/{path} 与 /ws/device：双向泵转发（存量 app 拨根路径别名）。
"""
from __future__ import annotations

import aiohttp
from fastapi import APIRouter, Request, WebSocket
from fastapi.responses import JSONResponse, Response, StreamingResponse
from starlette.background import BackgroundTask

# content-encoding 必须剥：aiohttp auto_decompress 解压正文后响应头仍留着它，
# 客户端会二次解压报错（指远端 nginx/CDN 时必现）。请求侧去 accept-encoding，
# 让上游别压缩（本地子进程本来不压缩，远端场景才生效）。
_SKIP_REQ_HEADERS = {"host", "content-length", "connection", "accept-encoding"}
_SKIP_RESP_HEADERS = {"content-length", "transfer-encoding", "connection", "content-encoding"}


def _add_forwarded_headers(headers: dict, request) -> None:
    """补 X-Forwarded-*：拆分后数据面在 main、网关/控制面在子进程，不补则上游看到的
    客户端 IP 恒为 127.0.0.1（请求日志/安全拦截/节点接入地址全失真）。"""
    client = request.client
    ip = getattr(client, "host", "") if client else ""
    if ip:
        prev = request.headers.get("x-forwarded-for", "")
        headers["X-Forwarded-For"] = f"{prev}, {ip}" if prev else ip
        headers.setdefault("X-Real-IP", ip)
    headers["X-Forwarded-Proto"] = request.url.scheme
    headers.setdefault("X-Forwarded-Host", request.headers.get("host", ""))


def register_forward_on(app, base_url: str) -> None:
    """拆分模式：main 上挂 /mcp/* 的 HTTP + WS 转发路由（不挂真实路由）。"""
    fwd = APIRouter()
    base = base_url.rstrip("/")

    async def _forward_http(request: Request, subpath: str):
        url = f"{base}/mcp/{subpath}"
        if request.url.query:
            url += f"?{request.url.query}"
        headers = {
            k: v for k, v in request.headers.items()
            if k.lower() not in _SKIP_REQ_HEADERS
        }
        _add_forwarded_headers(headers, request)
        body = await request.body()
        session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=None, sock_connect=15)
        )
        try:
            resp = await session.request(request.method, url, headers=headers, data=body)
        except aiohttp.ClientConnectorError:
            await session.close()
            # 子进程还没监听 / 挂了：给可读 503，别把 aiohttp 栈抛给前端。
            from loguru import logger as _log
            _log.warning("[mcp-forward] 无法连接 MCP runtime {}（未就绪或已退出）", base)
            return JSONResponse(
                {"error": "MCP runtime unavailable",
                 "detail": "MCP 子进程尚未就绪或已退出，请稍后重试"},
                status_code=503,
            )
        except Exception:
            await session.close()
            raise
        # raw headers（列表）保留重复键：多个 Set-Cookie 不能被 dict 折叠掉。
        resp_headers = [
            (k, v) for k, v in resp.headers.items()
            if k.lower() not in _SKIP_RESP_HEADERS
        ]

        async def _release() -> None:
            resp.release()
            await session.close()

        content_type = resp.headers.get("content-type") or ""
        if "stream" in content_type or content_type.startswith("text/event-stream"):
            return StreamingResponse(
                resp.content,
                status_code=resp.status,
                headers=resp_headers,
                background=BackgroundTask(_release),
            )
        data = await resp.read()
        await _release()
        return Response(data, status_code=resp.status, headers=resp_headers)

    @fwd.api_route(
        "/mcp/{path:path}",
        methods=["GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"],
        include_in_schema=False,
    )
    async def _mcp_forward(request: Request, path: str):  # noqa: ARG001
        return await _forward_http(request, path)

    @fwd.websocket("/mcp/{path:path}")
    async def _mcp_ws_forward(websocket: WebSocket, path: str):
        await _forward_ws(websocket, f"{base}/mcp/{path}", _query(websocket))

    app.include_router(fwd)

    @app.websocket("/ws/device", name="device_ws_forward")
    async def _device_ws_alias_forward(websocket: WebSocket):
        """存量 app 拨 ws://host/ws/device（无 /mcp 前缀），转发到同一后端路径。"""
        await _forward_ws(websocket, f"{base}/mcp/device-control/ws/device", _query(websocket))


def _query(websocket) -> str:
    q = websocket.url.query
    return f"?{q}" if q else ""


async def _forward_ws(client_ws: WebSocket, url: str, query: str) -> None:
    """双向泵：client(浏览器/设备) ⇄ upstream(MCP runtime)。

    任一方向断开/出错即关闭两端；转发文本与二进制帧，控制帧由两端自行处理。
    """
    await client_ws.accept()
    # max_msg_size=0：与 uvicorn 默认 16MiB 对齐。aiohttp 默认 4MiB，CDP 扩展/设备
    # 单帧 4~16MiB（截图、大页面 DOM）会被截断——内嵌时本来就通，拆分后反而断。
    # 透传握手头（去掉 WS 自身的 hop-by-hop）。
    _skip = {"host", "connection", "upgrade", "sec-websocket-key",
             "sec-websocket-version", "sec-websocket-extensions", "sec-websocket-protocol"}
    ws_headers = {k: v for k, v in client_ws.headers.items() if k.lower() not in _skip}
    session = aiohttp.ClientSession()
    close_code, close_reason = 1000, ""
    try:
        async with session.ws_connect(url + query, max_msg_size=0, headers=ws_headers) as upstream:
            async def client_to_upstream() -> None:
                while True:
                    msg = await client_ws.receive()
                    if msg["type"] == "websocket.disconnect":
                        break
                    if msg.get("text") is not None:
                        await upstream.send_str(msg["text"])
                    elif msg.get("bytes") is not None:
                        await upstream.send_bytes(msg["bytes"])

            async def upstream_to_client() -> None:
                nonlocal close_code, close_reason
                async for msg in upstream:
                    if msg.type == aiohttp.WSMsgType.TEXT:
                        await client_ws.send_text(msg.data)
                    elif msg.type == aiohttp.WSMsgType.BINARY:
                        await client_ws.send_bytes(msg.data)
                    else:
                        # 保留上游 close code/reason（CDP 4001/4003/4401/4403、
                        # device 4002-4010 都靠它区分「凭据吊销/顶号/协议错」）。
                        if msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSING):
                            close_code = int(upstream.close_code or 1000)
                            close_reason = str(upstream.close_message or "")
                        break

            import asyncio
            done, pending = await asyncio.wait(
                [asyncio.create_task(client_to_upstream()),
                 asyncio.create_task(upstream_to_client())],
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
    except Exception as exc:  # noqa: BLE001
        # 上游不可达：记一行（之前 except: pass 完全静默，排障无从下手），断开客户端。
        from loguru import logger
        logger.warning("[mcp-forward] WS 转发失败 {}: {}", url, exc)
        close_code, close_reason = 1011, "upstream unavailable"
    finally:
        await session.close()
        try:
            await client_ws.close(code=close_code, reason=close_reason)
        except Exception:
            pass
