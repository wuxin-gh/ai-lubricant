"""Marvis agent WS hub: connection registry + task dispatcher.

One class (`MarvisAgentHub`) holds every live agent connection. The WS route
(`routes_marvis_agents.py`) registers a connection, then feeds every inbound
frame into `_on_frame`; business callers (`dispatch_task` / `dispatch_chat`)
submit tasks and await results. All cross-task coordination goes through
`asyncio.Queue` / `asyncio.Future`, so callers never touch the websocket.

Protocol reference: docs/marvis-agent-ws-contract.md.

Design invariants:
  * A frame's `task_id` is the only key — one WS carries many concurrent tasks.
  * A chat task yields `chunk` frames until exactly one `done`/`error`.
  * Losing the connection fails every in-flight task immediately (no resume —
    SSE can't be safely replayed; the client retries upstream).
  * We never store credentials here; only dispatch opaque payloads.
"""
from __future__ import annotations

import asyncio
import json
import uuid
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Optional

from loguru import logger

# 断线时给在途任务回的错误码
ERR_AGENT_DISCONNECTED = "AGENT_DISCONNECTED"
ERR_AGENT_BUSY = "AGENT_BUSY"
ERR_TASK_TIMEOUT = "TASK_TIMEOUT"


class AgentOffline(RuntimeError):
    """agent 不在线（未连接 / 已断开）。"""


class AgentTaskError(RuntimeError):
    """agent 对任务回了 ok=false。携带 code/http_status 供上层语义收口。"""

    def __init__(self, code: str, message: str, http_status: int | None = None):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        self.http_status = http_status


@dataclass
class _PendingTask:
    """一个在途任务：RPC 用 future，chat 用 queue 流式回。"""

    task_id: str
    streaming: bool
    future: Optional[asyncio.Future] = None
    queue: Optional[asyncio.Queue] = None
    # chat 帧序号校验
    next_seq: int = 0
    seq_broken: bool = False


@dataclass
class _Conn:
    agent_id: str
    websocket: Any
    platform: str = "windows"
    max_concurrent: int = 4
    hello_ok: bool = False
    tasks: dict[str, _PendingTask] = field(default_factory=dict)
    send_lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class MarvisAgentHub:
    """全局单例：agent 连接表 + 任务调度。"""

    def __init__(self) -> None:
        self._conns: dict[str, _Conn] = {}
        # agent_id -> 在途任务数（用于 max_concurrent 排队）
        self._load: dict[str, int] = {}

    # ---------------------------------------------------------------- 连接

    def register(self, agent_id: str, websocket: Any, platform: str = "windows") -> _Conn:
        """WS 路由握手成功后登记连接。同 id 重连时踢掉旧连接。"""
        old = self._conns.get(agent_id)
        if old is not None and old.websocket is not websocket:
            asyncio.create_task(self._safe_close(old.websocket))
        conn = _Conn(agent_id=agent_id, websocket=websocket, platform=platform)
        self._conns[agent_id] = conn
        return conn

    def mark_hello_ok(self, agent_id: str, max_concurrent: int = 4) -> None:
        conn = self._conns.get(agent_id)
        if conn is not None:
            conn.hello_ok = True
            conn.max_concurrent = max(1, int(max_concurrent or 4))

    def unregister(self, agent_id: str) -> None:
        """连接断开：清连接 + 让所有在途任务快速失败。"""
        conn = self._conns.pop(agent_id, None)
        self._load.pop(agent_id, None)
        if conn is None:
            return
        for task in list(conn.tasks.values()):
            self._fail_task(task, ERR_AGENT_DISCONNECTED, "agent 连接断开")

    def has_agent(self, agent_id: str) -> bool:
        conn = self._conns.get(agent_id)
        return conn is not None and conn.hello_ok

    def online_agent_ids(self) -> list[str]:
        return [aid for aid, c in self._conns.items() if c.hello_ok]

    def pending_count(self, agent_id: str) -> int:
        conn = self._conns.get(agent_id)
        return len(conn.tasks) if conn else 0

    # ---------------------------------------------------------------- 收帧

    async def on_frame(self, agent_id: str, raw: str | bytes) -> None:
        """WS 路由把每一帧原始数据丢进来；这里按 task_id 分发。"""
        conn = self._conns.get(agent_id)
        if conn is None:
            return
        try:
            msg = json.loads(raw)
        except (TypeError, ValueError):
            logger.warning(f"[marvis-hub] agent={agent_id} 非法帧，丢弃")
            return
        mtype = msg.get("type")
        task_id = msg.get("task_id") or ""

        if mtype == "ping":
            await self._send(conn, {"type": "pong", "ts": msg.get("ts")})
            return
        if mtype == "hello_ok":
            # agent 侧不需要回 hello_ok；若发来忽略
            return

        task = conn.tasks.get(task_id)
        if task is None:
            # 迟到帧（任务已超时/终止）：静默丢弃
            return

        if mtype == "result":
            if task.streaming:
                # 流式任务收到 result：ok=false 视为错误终止，ok=true 视为完成
                self._finish_chat(conn, task, msg, error=None if msg.get("ok") else msg)
            else:
                self._resolve_rpc(conn, task, msg)
        elif mtype == "chunk":
            self._feed_chunk(task, msg)
        elif mtype == "done":
            self._finish_chat(conn, task, msg, error=None)
        elif mtype == "error":
            self._finish_chat(conn, task, msg, error=msg)
        else:
            logger.warning(f"[marvis-hub] agent={agent_id} 未知帧类型 {mtype!r}")

    # ---------------------------------------------------------------- 派发

    async def dispatch_task(
        self, agent_id: str, action: str, payload: dict, timeout: float = 120.0,
    ) -> dict:
        """RPC 动作（status/qr/extract/launch_for_login/stop_client），返回 data。"""
        conn = self._require(agent_id)
        task = await self._submit(conn, action, payload, timeout, streaming=False)
        try:
            msg = await asyncio.wait_for(task.future, timeout=timeout + 30)
        except asyncio.TimeoutError:
            conn.tasks.pop(task.task_id, None)
            raise AgentTaskError(ERR_TASK_TIMEOUT, f"{action} 超时")
        finally:
            self._release_load(agent_id)
        if not msg.get("ok"):
            raise AgentTaskError(
                str(msg.get("code") or "UNKNOWN"),
                str(msg.get("message") or ""),
                msg.get("http_status"),
            )
        return msg.get("data") or {}

    async def dispatch_chat(
        self, agent_id: str, body: dict, upstream_url: str, timeout: float = 300.0,
        *, creds: dict | None = None,
    ) -> AsyncIterator[str]:
        """聊天：yield 上游 SSE 原文块；错误抛 AgentTaskError（带 http_status）。

        ``creds`` 是平台侧持续续期的账号凭据（access_token 每小时刷新）。给了就以平台
        下发为准，agent 不再用本机可能过期的缓存；不给则 agent 退用本机状态。
        """
        conn = self._require(agent_id)
        payload = {"body": body, "upstream_url": upstream_url}
        if creds is not None:
            payload["creds"] = creds
        task = await self._submit(conn, "chat", payload, timeout, streaming=True)
        try:
            while True:
                item = await asyncio.wait_for(task.queue.get(), timeout=timeout + 60)
                kind, data = item
                if kind == "chunk":
                    yield data
                elif kind == "done":
                    return
                elif kind == "error":
                    raise AgentTaskError(
                        str(data.get("code") or "UNKNOWN"),
                        str(data.get("message") or ""),
                        data.get("http_status"),
                    )
        except asyncio.TimeoutError:
            raise AgentTaskError(ERR_TASK_TIMEOUT, "chat 超时")
        finally:
            conn.tasks.pop(task.task_id, None)
            self._release_load(agent_id)

    # ---------------------------------------------------------------- 内部

    def _require(self, agent_id: str) -> _Conn:
        conn = self._conns.get(agent_id)
        if conn is None or not conn.hello_ok:
            raise AgentOffline(f"agent {agent_id} 不在线")
        return conn

    async def _submit(
        self, conn: _Conn, action: str, payload: dict, timeout: float, *, streaming: bool,
    ) -> _PendingTask:
        if len(conn.tasks) >= max(1, conn.max_concurrent) * 8:
            raise AgentTaskError(ERR_AGENT_BUSY, "agent 任务队列已满")
        task_id = "t-" + uuid.uuid4().hex[:16]
        task = _PendingTask(task_id=task_id, streaming=streaming)
        if streaming:
            task.queue = asyncio.Queue()
        else:
            task.future = asyncio.get_running_loop().create_future()
        conn.tasks[task_id] = task
        self._load[conn.agent_id] = self._load.get(conn.agent_id, 0) + 1
        frame = {
            "type": "task", "task_id": task_id, "action": action,
            "payload": payload, "timeout_s": int(timeout),
        }
        try:
            await self._send(conn, frame)
        except Exception as exc:
            conn.tasks.pop(task_id, None)
            self._release_load(conn.agent_id)
            raise AgentOffline(f"下发任务失败: {exc}") from exc
        return task

    def _resolve_rpc(self, conn: _Conn, task: _PendingTask, msg: dict) -> None:
        conn.tasks.pop(task.task_id, None)
        if task.future is not None and not task.future.done():
            task.future.set_result(msg)

    def _feed_chunk(self, task: _PendingTask, msg: dict) -> None:
        seq = msg.get("seq")
        if isinstance(seq, int) and seq != task.next_seq:
            task.seq_broken = True
            logger.warning(f"[marvis-hub] task={task.task_id} 帧序号断裂 seq={seq} 期望={task.next_seq}")
        task.next_seq += 1
        if task.queue is not None:
            task.queue.put_nowait(("chunk", str(msg.get("data") or "")))

    def _finish_chat(
        self, conn: _Conn, task: _PendingTask, msg: dict, error: dict | None,
    ) -> None:
        conn.tasks.pop(task.task_id, None)
        if task.queue is None:
            return
        if error is not None:
            task.queue.put_nowait(("error", msg))
        else:
            task.queue.put_nowait(("done", msg))

    def _fail_task(self, task: _PendingTask, code: str, message: str) -> None:
        if task.future is not None and not task.future.done():
            task.future.set_result({"ok": False, "code": code, "message": message})
        if task.queue is not None:
            task.queue.put_nowait(("error", {"code": code, "message": message}))

    def _release_load(self, agent_id: str) -> None:
        n = self._load.get(agent_id, 0) - 1
        if n <= 0:
            self._load.pop(agent_id, None)
        else:
            self._load[agent_id] = n

    async def _send(self, conn: _Conn, frame: dict) -> None:
        async with conn.send_lock:
            await conn.websocket.send_text(json.dumps(frame, ensure_ascii=False))

    async def _safe_close(self, websocket: Any) -> None:
        try:
            await websocket.close()
        except Exception:  # noqa: BLE001
            pass


# ---------------------------------------------------------------- 单例

_hub: MarvisAgentHub | None = None


def get_hub() -> MarvisAgentHub:
    global _hub
    if _hub is None:
        _hub = MarvisAgentHub()
    return _hub
