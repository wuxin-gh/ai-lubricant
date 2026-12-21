# -*- coding: utf-8 -*-
"""exec hub：注册、派发、流式回传（假 WS，不联网）。"""
from __future__ import annotations

import asyncio
import json

import pytest

from user_platform.marvis_exec_hub import ExecHub, ExecOffline, ExecTaskError


class FakeWs:
    def __init__(self):
        self.sent = []

    async def send_text(self, text):
        self.sent.append(json.loads(text))

    def last_task(self):
        tasks = [m for m in self.sent if m.get("type") == "task"]
        return tasks[-1] if tasks else None


def _hub_with_ws():
    hub = ExecHub()
    ws = FakeWs()
    hub.register("e1", ws, platform="macos")
    hub.mark_hello_ok("e1")
    return hub, ws


def test_register_and_online():
    hub, _ = _hub_with_ws()
    assert hub.has_exec("e1") and hub.online_ids() == ["e1"]
    hub.unregister("e1")
    assert not hub.has_exec("e1")


def test_dispatch_task_resolves_via_result():
    hub, ws = _hub_with_ws()

    async def run():
        task = asyncio.ensure_future(hub.dispatch_task("e1", "status", {}, timeout=5))
        await asyncio.sleep(0.01)
        sent = ws.last_task()
        assert sent["action"] == "status"
        await hub.on_frame("e1", json.dumps({"type": "result", "task_id": sent["task_id"],
                                             "ok": True, "data": {"logged_in": True}}))
        return await task

    assert asyncio.run(run()) == {"logged_in": True}


def test_dispatch_task_error_frame():
    hub, ws = _hub_with_ws()

    async def run():
        task = asyncio.ensure_future(hub.dispatch_task("e1", "import", {}, timeout=5))
        await asyncio.sleep(0.01)
        sent = ws.last_task()
        await hub.on_frame("e1", json.dumps({"type": "result", "task_id": sent["task_id"],
                                             "ok": False, "code": "NO_CLIENT",
                                             "message": "没装客户端"}))
        with pytest.raises(ExecTaskError) as ei:
            await task
        return ei.value

    err = asyncio.run(run())
    assert err.code == "NO_CLIENT" and "客户端" in err.message


def test_dispatch_chat_streams_chunks():
    hub, ws = _hub_with_ws()

    async def run():
        chunks = []

        async def consume():
            async for chunk in hub.dispatch_chat("e1", {"model": "main-auto"},
                                                 {"openid": "o"}, timeout=5):
                chunks.append(chunk)

        task = asyncio.ensure_future(consume())
        await asyncio.sleep(0.01)
        sent = ws.last_task()
        assert sent["action"] == "chat" and sent["payload"]["body"]["model"] == "main-auto"
        await hub.on_frame("e1", json.dumps({"type": "chunk", "task_id": sent["task_id"],
                                             "data": "data: 1" + chr(10) + chr(10)}))
        await hub.on_frame("e1", json.dumps({"type": "chunk", "task_id": sent["task_id"],
                                             "data": "data: 2"}))
        await hub.on_frame("e1", json.dumps({"type": "done", "task_id": sent["task_id"]}))
        await task
        return chunks

    assert asyncio.run(run()) == ["data: 1" + chr(10) + chr(10), "data: 2"]


def test_dispatch_chat_upstream_error():
    hub, ws = _hub_with_ws()

    async def run():
        async def consume():
            async for _ in hub.dispatch_chat("e1", {}, {}, timeout=5):
                pass

        task = asyncio.ensure_future(consume())
        await asyncio.sleep(0.01)
        sent = ws.last_task()
        await hub.on_frame("e1", json.dumps({"type": "result", "task_id": sent["task_id"],
                                             "ok": False, "code": "UPSTREAM_403",
                                             "message": "risk"}))
        with pytest.raises(ExecTaskError) as ei:
            await task
        return ei.value

    err = asyncio.run(run())
    assert err.code == "UPSTREAM_403"


def test_dispatch_when_offline_raises():
    hub = ExecHub()
    with pytest.raises(ExecOffline):
        asyncio.run(hub.dispatch_task("missing", "status", {}, timeout=1))
