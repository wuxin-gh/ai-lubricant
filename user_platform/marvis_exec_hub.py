"""marvis-exec 连接池：注册、心跳、任务派发、流式回传。

与 marvis_agent_hub 是**两套代码**（隔离要求）：这里只认 /marvis-exec/ws 的帧，
不 import 旧 hub，也不共用表。
"""
from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field

from loguru import logger


class ExecOffline(RuntimeError):
    pass


class ExecTaskError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__("%s: %s" % (code, message))
        self.code = code
        self.message = message


@dataclass
class ExecTask:
    task_id: str
    action: str
    streaming: bool
    future: asyncio.Future = field(init=False)
    queue: asyncio.Queue = field(init=False)

    def __post_init__(self):
        self.future = asyncio.get_event_loop().create_future()
        self.queue = asyncio.Queue()


@dataclass
class ExecConn:
    exec_id: str
    ws: object
    platform: str = ""
    version: str = ""
    hello_ok: bool = False
    tasks: dict = field(default_factory=dict)
    send_lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class ExecHub:
    def __init__(self) -> None:
        self._conns: dict[str, ExecConn] = {}

    # ---- 生命周期 ----
    def register(self, exec_id: str, ws, platform: str = "") -> ExecConn:
        conn = ExecConn(exec_id=exec_id, ws=ws, platform=platform)
        self._conns[exec_id] = conn
        return conn

    def unregister(self, exec_id: str) -> None:
        conn = self._conns.pop(exec_id, None)
        if conn is None:
            return
        for task in list(conn.tasks.values()):
            if not task.future.done():
                if task.streaming:
                    task.queue.put_nowait(None)  # 让消费方结束
                else:
                    task.future.set_exception(ExecOffline("执行器已断开"))

    def has_exec(self, exec_id: str) -> bool:
        conn = self._conns.get(exec_id)
        return bool(conn and conn.hello_ok)

    def online_ids(self) -> list[str]:
        return [k for k, c in self._conns.items() if c.hello_ok]

    def mark_hello_ok(self, exec_id: str) -> None:
        conn = self._conns.get(exec_id)
        if conn is not None:
            conn.hello_ok = True

    # ---- 收帧 ----
    async def on_frame(self, exec_id: str, raw: str) -> None:
        conn = self._conns.get(exec_id)
        if conn is None:
            return
        try:
            msg = json.loads(raw)
        except (TypeError, ValueError):
            return
        if not isinstance(msg, dict):
            return
        mtype = msg.get("type")
        if mtype == "ping":
            await self._send(conn, {"type": "pong", "ts": msg.get("ts")})
            return
        task = conn.tasks.get(str(msg.get("task_id") or ""))
        if task is None:
            return
        if mtype == "result":
            if task.streaming:
                if task.future.done():
                    return
                if msg.get("ok"):
                    task.queue.put_nowait(None)
                else:
                    task.queue.put_nowait(msg)
            elif not task.future.done():
                if msg.get("ok"):
                    task.future.set_result(msg.get("data") or {})
                else:
                    task.future.set_exception(ExecTaskError(
                        str(msg.get("code") or "EXEC_ERROR"), str(msg.get("message") or "")))
        elif mtype == "chunk" and task.streaming:
            task.queue.put_nowait({"chunk": msg.get("data") or ""})
        elif mtype == "done" and task.streaming:
            task.queue.put_nowait(None)

    # ---- 派发 ----
    async def dispatch_task(self, exec_id: str, action: str, payload: dict,
                            timeout: float = 120.0) -> dict:
        conn = self._require(exec_id)
        task = ExecTask(task_id="x-" + _uid(), action=action, streaming=False)
        conn.tasks[task.task_id] = task
        try:
            await self._send(conn, {"type": "task", "task_id": task.task_id,
                                    "action": action, "payload": payload,
                                    "timeout_s": timeout})
            try:
                return await asyncio.wait_for(task.future, timeout=timeout + 15)
            except asyncio.TimeoutError:
                raise ExecTaskError("TASK_TIMEOUT", "%s 超时" % action)
        finally:
            conn.tasks.pop(task.task_id, None)

    async def dispatch_chat(self, exec_id: str, body: dict, creds: dict, *,
                            upstream: str = "", timeout: float = 300.0):
        """流式：yield 上游 SSE 原文块；非 200 抛 ExecTaskError。"""
        conn = self._require(exec_id)
        task = ExecTask(task_id="x-" + _uid(), action="chat", streaming=True)
        conn.tasks[task.task_id] = task
        try:
            await self._send(conn, {"type": "task", "task_id": task.task_id, "action": "chat",
                                    "payload": {"body": body, "creds": creds,
                                                "upstream": upstream, "timeout": timeout},
                                    "timeout_s": timeout})
            while True:
                item = await asyncio.wait_for(task.queue.get(), timeout=timeout + 30)
                if item is None:
                    return
                if "chunk" in item:
                    yield item["chunk"]
                    continue
                raise ExecTaskError(str(item.get("code") or "EXEC_ERROR"),
                                    str(item.get("message") or ""))
        except asyncio.TimeoutError:
            raise ExecTaskError("TASK_TIMEOUT", "chat 超时")
        finally:
            conn.tasks.pop(task.task_id, None)

    # ---- 内部 ----
    def _require(self, exec_id: str) -> ExecConn:
        conn = self._conns.get(exec_id)
        if conn is None or not conn.hello_ok:
            raise ExecOffline("执行器不在线：%s" % exec_id)
        return conn

    async def _send(self, conn: ExecConn, frame: dict) -> None:
        async with conn.send_lock:
            await conn.ws.send_text(json.dumps(frame, ensure_ascii=False))


def _uid() -> str:
    import uuid
    return uuid.uuid4().hex


_hub: ExecHub | None = None


def get_hub() -> ExecHub:
    global _hub
    if _hub is None:
        _hub = ExecHub()
    return _hub
