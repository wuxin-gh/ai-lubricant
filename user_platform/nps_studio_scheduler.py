"""NPS 创空间节点的收敛循环（tunnel runtime service 拥有）。

为什么放在 tunnel_server
------------------------
创空间节点的本质是「一个长期在线的 npc 客户端」，和 frpc/cloudflared/npc 的运行时
同属一类：只有进程在，链路才在。所以收敛循环由 tunnel 运行时进程拥有（wiring.py），
主 API 进程不 import 本模块——与 tunnel_runtime_manager / tunnel_panel_scheduler
同一口径。

每轮做什么
----------
1. 探每条启用隧道的主/备创空间：心跳新鲜度（主，容器内 watchdog 上报）+
   runtime.status + 面板 IsConnect（辅）；
2. 活跃创空间心跳超时 / npc 断线 / 进入关闭态 → 切到备用并启动它（切换那一刻
   跳过冷却，链路已断不能等）；
3. 备用创空间「先备不启」：建空间 + 推码 + 写变量，不 deploy（不烧构建配额）；
4. 不可用的活跃创空间按 600s 冷却重启；切到备用且 prefer_primary 时顺手唤醒主。
"""
from __future__ import annotations

import asyncio
import contextlib
import os

from loguru import logger

_TICK_SECONDS = float(os.getenv("NPS_STUDIO_TICK_SECONDS", "60"))
_ENABLED = os.getenv("NPS_STUDIO_KEEPALIVE_ENABLED", "1").strip().lower() not in ("0", "false", "no", "off")


class NpsStudioScheduler:
    def __init__(self) -> None:
        self.running = False
        self._task: asyncio.Task | None = None

    async def start(self) -> None:
        if self.running or not _ENABLED:
            return
        self.running = True
        self._task = asyncio.create_task(self._run(), name="nps-studio-scheduler")
        logger.info("[nps] studio scheduler started (tick={}s)", _TICK_SECONDS)

    async def stop(self) -> None:
        self.running = False
        task = self._task
        self._task = None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def _run(self) -> None:
        while self.running:
            try:
                await self.tick()
            except Exception:  # noqa: BLE001 - 一轮失败不能杀死循环
                logger.warning("[nps] studio scheduler tick failed", exc_info=True)
            await asyncio.sleep(_TICK_SECONDS)

    async def tick(self) -> int:
        from .nps_studio_service import reconcile_all

        return await reconcile_all()


nps_studio_scheduler = NpsStudioScheduler()
