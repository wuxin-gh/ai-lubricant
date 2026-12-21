"""marvis-agent WS 客户端：连接平台 → 心跳 → 收任务 → 执行 → 回结果。

协议见 docs/marvis-agent-ws-contract.md。本模块只做连接与分发，
具体动作在 ``actions.py``。
"""
from __future__ import annotations

import asyncio
import json
import random
from typing import Any

from loguru import logger

try:
    import websockets
except ImportError:  # pragma: no cover
    websockets = None


class MarvisAgentClient:
    def __init__(self, server_url: str, token: str = "", register_code: str = "",
                 agent_id: str = "", name: str = ""):
        self.server_url = server_url.rstrip("/")
        self.token = token
        self.register_code = register_code
        self.agent_id = agent_id
        self.name = name
        self._ws = None
        self._running = False
        self._inflight: dict[str, asyncio.Task] = {}
        self._heartbeat_interval = 30
        self._max_concurrent = 4
        self._send_lock = asyncio.Lock()

    # ---------------------------------------------------------------- 主循环

    async def run_forever(self) -> None:
        if websockets is None:
            raise RuntimeError("缺少 websockets 依赖：pip install websockets")
        self._running = True
        backoff = 1.0
        while self._running:
            try:
                await self._connect_and_serve()
                backoff = 1.0
            except asyncio.CancelledError:
                break
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"[agent] 连接断开：{exc!r}，{backoff:.0f}s 后重连")
                await asyncio.sleep(backoff + random.random())
                backoff = min(backoff * 2, 30.0)

    def stop(self) -> None:
        self._running = False

    async def _connect_and_serve(self) -> None:
        url = self._build_url()
        logger.info(f"[agent] 连接 {url.split('?')[0]}")
        async with websockets.connect(url, ping_interval=None, max_size=32 << 20) as ws:
            self._ws = ws
            hb_task = asyncio.create_task(self._heartbeat_loop())
            try:
                await self._send_hello()
                await self._recv_loop()
            finally:
                hb_task.cancel()
                for t in list(self._inflight.values()):
                    t.cancel()
                self._inflight.clear()
                self._ws = None

    def _build_url(self) -> str:
        if self.register_code:
            return f"{self.server_url}/marvis-agents/ws?register_code={self.register_code}"
        return f"{self.server_url}/marvis-agents/ws?token={self.token}&agent_id={self.agent_id}"

    async def _send_hello(self) -> None:
        from . import platform_info
        machine = {
            "hostname": self.name or _hostname(),
            "os": platform_info.platform_name(),
            "client_installed": platform_info.agent_bundle_root().is_dir(),
            "client_running": platform_info.is_client_running(),
        }
        # 能力清单随 hello 上报：平台据此判断节点是不是新版（旧版没有 login_state、
        # macOS 也没有 node 出票通道），避免把请求派给跑不动的节点。
        caps = {
            "actions": ["status", "login_state", "launch_for_login", "extract",
                        "stop_client", "chat"],
            "manual_login": True,
            "node_runtime": bool(platform_info.node_bin()),
            "beacon_native": platform_info.beacon_native_node() is not None,
        }
        await self._send({
            "type": "hello",
            "agent_id": self.agent_id,
            "version": _agent_version(),
            "platform": platform_info.platform_name(),
            "machine": machine,
            "capabilities": caps,
        })

    async def _heartbeat_loop(self) -> None:
        while True:
            await asyncio.sleep(self._heartbeat_interval)
            try:
                await self._send({"type": "ping", "ts": int(__import__("time").time())})
            except Exception:  # noqa: BLE001
                return

    async def _recv_loop(self) -> None:
        async for raw in self._ws:
            try:
                msg = json.loads(raw)
            except (TypeError, ValueError):
                continue
            mtype = msg.get("type")
            if mtype == "hello_ok":
                if msg.get("token"):
                    self.token = msg["token"]
                    self.register_code = ""
                    if msg.get("agent_id"):
                        self.agent_id = msg["agent_id"]
                    self._persist_token()
                    logger.info(f"[agent] 注册成功，已保存长期 token（agent_id={self.agent_id}）")
                self._heartbeat_interval = int(msg.get("heartbeat_interval_s") or 30)
                self._max_concurrent = int(msg.get("max_concurrent_tasks") or 4)
                continue
            if mtype == "task":
                self._handle_task(msg)
                continue
            if mtype in ("ping", "pong"):
                continue
            if mtype == "error":
                if str(msg.get("code") or "") == "UPGRADE_REQUIRED":
                    # 平台版本闸：旧版连上也会因头部/动作对不上而发不出消息。
                    # 明确退出、不再重连，等人重新部署（重连只会刷日志）。
                    logger.error("[agent] 平台要求升级：{}（当前 {}）——已停止重连，请重新部署执行器",
                                 msg.get("message") or "", _agent_version())
                    self.stop()
                    return
                logger.warning(f"[agent] 服务端错误：{msg}")

    def _handle_task(self, msg: dict) -> None:
        task_id = msg.get("task_id")
        if not task_id:
            return
        if len(self._inflight) >= self._max_concurrent * 2:
            asyncio.create_task(self._send({
                "type": "result", "task_id": task_id, "ok": False,
                "code": "AGENT_BUSY", "message": "agent 忙",
            }))
            return
        task = asyncio.create_task(self._run_task(task_id, msg))
        self._inflight[task_id] = task
        task.add_done_callback(lambda _t, tid=task_id: self._inflight.pop(tid, None))

    async def _run_task(self, task_id: str, msg: dict) -> None:
        action = msg.get("action")
        payload = msg.get("payload") or {}
        timeout = float(msg.get("timeout_s") or 120)
        try:
            from . import actions
            if action == "chat":
                async for chunk in actions.chat(payload, timeout):
                    await self._send_chunk(task_id, chunk)
                await self._send({"type": "done", "task_id": task_id})
            else:
                data = await actions.run_rpc(action, payload, timeout)
                await self._send({"type": "result", "task_id": task_id, "ok": True, "data": data})
        except actions.ActionError as exc:
            await self._send({
                "type": "result", "task_id": task_id, "ok": False,
                "code": exc.code, "message": exc.message,
                **({"http_status": exc.http_status} if exc.http_status else {}),
            })
        except Exception as exc:  # noqa: BLE001
            await self._send({
                "type": "result", "task_id": task_id, "ok": False,
                "code": "INTERNAL", "message": repr(exc)[:300],
            })

    # ---------------------------------------------------------------- 发送

    async def _send(self, frame: dict) -> None:
        if self._ws is None:
            return
        async with self._send_lock:
            await self._ws.send(json.dumps(frame, ensure_ascii=False))

    async def _send_chunk(self, task_id: str, data: str) -> None:
        await self._send({"type": "chunk", "task_id": task_id, "data": data})

    def _persist_token(self) -> None:
        try:
            from . import state
            state.save_identity(self.agent_id, self.token)
        except Exception:  # noqa: BLE001
            pass


def _hostname() -> str:
    import socket
    try:
        return socket.gethostname()
    except Exception:  # noqa: BLE001
        return "marvis-agent"


def _agent_version() -> str:
    try:
        from . import __version__
        return __version__
    except Exception:  # noqa: BLE001
        return "1.0.0"