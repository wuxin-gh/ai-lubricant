"""Internal WebSocket gateway for node terminals.

The control process owns PTY sessions and the live Registry. The data process
uses :func:`proxy_terminal` and never imports the terminal manager.
"""
from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
from urllib.parse import urlencode

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from loguru import logger

from .terminal_bridge import NodeTerminalManager
from .store import NODE_ROLE_PASSIVE_MANAGEMENT, NODE_STATUS_APPROVED

_CLOSE_UNAVAILABLE = 4503
_IDLE_TIMEOUT = 120.0


def _authorized(websocket: WebSocket, token: str) -> bool:
    header = websocket.headers.get("authorization", "")
    return bool(token) and header.startswith("Bearer ") and hmac.compare_digest(
        header[7:].strip(), token
    )


async def _send(websocket: WebSocket, kind: str, data: str = "") -> None:
    await websocket.send_text(json.dumps({"type": kind, "data": data}, ensure_ascii=False))


def build_control_terminal_router(service, token: str) -> APIRouter:
    router = APIRouter(tags=["internal-node-terminal"])

    @router.websocket("/internal/node-terminal/{node_id}")
    async def node_terminal(websocket: WebSocket, node_id: str) -> None:
        if not _authorized(websocket, token):
            await websocket.close(code=4403, reason="invalid or missing bearer token")
            return
        record = await service.store.get_node_if_exists(node_id)
        if record is None:
            await websocket.close(code=4404, reason="node not found")
            return
        if record.role == NODE_ROLE_PASSIVE_MANAGEMENT:
            await websocket.close(code=4403, reason="grouping container has no terminal")
            return
        if record.status != NODE_STATUS_APPROVED:
            await websocket.close(code=4403, reason="node not approved")
            return
        if (record.capabilities or {}).get("terminal") != "true":
            await websocket.close(code=_CLOSE_UNAVAILABLE, reason="terminal unsupported")
            return
        rows = int(websocket.query_params.get("rows") or 24)
        cols = int(websocket.query_params.get("cols") or 80)
        manager = NodeTerminalManager(service.registry)
        await websocket.accept()
        try:
            session = manager.open(node_id, rows=rows, cols=cols)
        except ConnectionError as exc:
            await _send(websocket, "error", str(exc))
            await websocket.close(code=_CLOSE_UNAVAILABLE, reason="node offline")
            return
        await _bridge(websocket, session, {"node_id": node_id, "terminal_id": session.terminal_id})

    @router.websocket("/internal/session-terminal/{session_id}")
    async def session_terminal(websocket: WebSocket, session_id: str) -> None:
        if not _authorized(websocket, token):
            await websocket.close(code=4403, reason="invalid or missing bearer token")
            return
        binding = await service.store.get_session_node(session_id)
        if binding is None:
            await websocket.close(code=4404, reason="session not found")
            return
        record = await service.store.get_node_if_exists(binding.node_id)
        if record is None or (record.capabilities or {}).get("terminal") != "true":
            await websocket.close(code=_CLOSE_UNAVAILABLE, reason="terminal unsupported")
            return
        rows = int(websocket.query_params.get("rows") or 24)
        cols = int(websocket.query_params.get("cols") or 80)
        manager = NodeTerminalManager(service.registry)
        await websocket.accept()
        try:
            session = manager.open(binding.node_id, session_id=session_id, rows=rows, cols=cols)
        except ConnectionError as exc:
            await _send(websocket, "error", str(exc))
            await websocket.close(code=_CLOSE_UNAVAILABLE, reason="node offline")
            return
        await _bridge(websocket, session, {"session_id": session_id, "terminal_id": session.terminal_id})

    return router


async def _bridge(websocket: WebSocket, session, identity: dict) -> None:
    await _send(websocket, "connected", json.dumps(identity, ensure_ascii=False))

    async def output() -> None:
        try:
            async for chunk in session.iter_output():
                await _send(websocket, "data", __import__("base64").b64encode(chunk).decode("ascii"))
        except Exception as exc:  # noqa: BLE001
            logger.debug("[nodeserver] terminal gateway output ended: {}", exc)
        with contextlib.suppress(Exception):
            await websocket.close()

    task = asyncio.create_task(output())
    try:
        while True:
            raw = await asyncio.wait_for(websocket.receive_text(), timeout=_IDLE_TIMEOUT)
            try:
                frame = json.loads(raw)
            except (TypeError, ValueError):
                continue
            kind = frame.get("type")
            if kind == "data":
                import base64
                session.send_input(base64.b64decode(frame.get("data") or ""))
            elif kind == "resize":
                try:
                    size = json.loads(frame.get("data") or "{}")
                    session.resize(int(size.get("row") or 0), int(size.get("col") or 0))
                except (TypeError, ValueError):
                    pass
    except (WebSocketDisconnect, asyncio.TimeoutError, RuntimeError, ConnectionError):
        pass
    finally:
        session.close()
        task.cancel()
        with contextlib.suppress(BaseException):
            await task
        with contextlib.suppress(Exception):
            await websocket.close()


async def proxy_terminal(websocket: WebSocket, control_url: str, token: str, path: str) -> None:
    """Proxy browser WebSocket frames to the control terminal gateway."""
    import aiohttp

    query = urlencode({k: v for k, v in websocket.query_params.multi_items()})
    url = f"{control_url.rstrip('/')}{path}"
    if query:
        url += "?" + query
    await websocket.accept()
    timeout = aiohttp.ClientTimeout(total=None)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as client:
            async with client.ws_connect(url, headers={"Authorization": f"Bearer {token}"}) as upstream:
                async def browser_to_control() -> None:
                    while True:
                        await upstream.send_str(await websocket.receive_text())

                async def control_to_browser() -> None:
                    async for message in upstream:
                        if message.type == aiohttp.WSMsgType.TEXT:
                            await websocket.send_text(message.data)
                        elif message.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                            return

                await asyncio.gather(browser_to_control(), control_to_browser())
    except (WebSocketDisconnect, asyncio.CancelledError, aiohttp.ClientError):
        pass
    finally:
        with contextlib.suppress(Exception):
            await websocket.close()
