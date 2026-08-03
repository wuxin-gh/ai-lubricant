"""Data-side terminal websocket proxy copied from the control gateway.

It carries browser JSON frames to the internal control websocket. Browser
identity/ownership authorization remains in the data route; the control token
never reaches the browser.
"""
from __future__ import annotations

import asyncio
import contextlib
from urllib.parse import urlencode

from fastapi import WebSocket, WebSocketDisconnect


async def proxy_terminal(websocket: WebSocket, control_url: str, token: str, path: str) -> None:
    import aiohttp

    query = urlencode({k: v for k, v in websocket.query_params.multi_items()})
    url = f"{control_url.rstrip('/')}{path}"
    if query:
        url += "?" + query
    await websocket.accept()
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=None)) as client:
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
