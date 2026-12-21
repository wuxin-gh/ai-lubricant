"""智能体自动化调度器 —— DB 轮询式（不挂 APScheduler job）。

为什么用「扫 next_run_at」而不是像工作流那样一触发器一 APS job：本域的点火还要
做**排队泵**（并发策略 queue 的 pending 运行补跑）和**收口对账**（落出任务/会话
到终态 → 运行记录 completed），这两件事天然是一个周期扫描，不是定时事件。一条
循环把三件事都办了，重启后无需重注册任何 job（事实源全在表里）。

节拍 ``AUTOPILOT_TICK_SECONDS``（默认 20s）。启停在 ``user_platform.init/close``。
"""
from __future__ import annotations

import asyncio
import os

from loguru import logger

_TICK_SECONDS = float(os.getenv("AUTOPILOT_TICK_SECONDS", "20"))


class AutopilotScheduler:
    """单例后台循环：到期点火 + 排队泵 + 运行收口。"""

    def __init__(self) -> None:
        self._task: asyncio.Task | None = None
        self._stop = asyncio.Event()

    async def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._stop.clear()
        self._task = asyncio.create_task(self._loop(), name="autopilot-scheduler")
        logger.info("[autopilot] scheduler started (tick={}s)", _TICK_SECONDS)

    async def stop(self) -> None:
        self._stop.set()
        task = self._task
        self._task = None
        if task is not None:
            try:
                await asyncio.wait_for(task, timeout=10.0)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                task.cancel()
            except Exception:  # noqa: BLE001 — 停机失败不影响主流程
                pass
        logger.info("[autopilot] scheduler stopped")

    async def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                await self.tick_once()
            except Exception:  # noqa: BLE001 — 一轮失败不能停掉整个调度
                logger.exception("[autopilot] tick failed")
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=_TICK_SECONDS)
            except asyncio.TimeoutError:
                continue

    async def tick_once(self) -> int:
        """一轮：先收口（腾出并发位）→ 再点火/补跑。返回处理件数。"""
        from .service_autopilot import autopilot_service

        closed = await autopilot_service.reconcile_runs()
        fired = await autopilot_service.pump_due()
        return closed + fired


autopilot_scheduler = AutopilotScheduler()
