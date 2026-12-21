"""LLM 定时任务域独立进程入口：``python -m llm.scheduler``。

职责：**只跑定时循环**（模型刷新 / 账号体检 / 定时检测 / 授权扫描 / 签到 / 对账…）。

为什么本进程不挂 HTTP：
- 供应商/模型域管理接口（/admin/providers* 等）由**数据服务 main** 承载——main 持有
  全量内存快照，写路径落库后经 runtime_sync 广播 Redis，其它进程订阅 + 60s 对账保持
  一致，与其它 admin 接口同一套机制。
- 本进程的循环里有同步阻塞调用（time.sleep / 同步 HTTP / 同步浏览器驱动），它们
  **不让出 asyncio 事件循环**。若把管理 HTTP 也挂在本进程，任一循环阻塞就会把整个
  管理端冻住几十秒——/admin/providers/* 偶发超时即此因。故 HTTP 一律不在此进程。

与主服务的嵌入关系：

- ``LLM_SCHEDULER_ENABLED=true``：主进程不内嵌这些循环，定时面全部由本进程承载
  ——不跑本进程则模型刷新/账号体检/定时检测/签到/授权扫描等全部停摆。
- 不开开关（默认）：主进程内嵌全部循环，本进程不必跑（单体）。

启动顺序 = ``llm.scheduler.loops.startup()`` → ``start_loops()`` → 常驻等待
SIGINT/SIGTERM → ``shutdown()`` 优雅退出（参考 agent/workflow_worker.py 先例）。
"""
from __future__ import annotations

import asyncio
import os
import signal
import sys
from pathlib import Path

# 与 main.py 顶部同一约定：任何子进程入口都必须在最早处把仓库根与 server/ 注入
# sys.path——server/ 下是平铺 import 的业务模块（config/db/admin/rate_limiter…），
# 仓库根下是 limits/providers/user_platform/llm 等包。
_ROOT = Path(__file__).resolve().parents[2]
_SERVER = _ROOT / "server"
for _p in (str(_ROOT), str(_SERVER)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from dotenv_loader import load_project_env

load_project_env()

from loguru import logger


async def main() -> int:
    from llm.scheduler import loops

    logger.info("[llm-scheduler] 进程启动 pid={}", os.getpid())

    await loops.startup()
    tasks = await loops.start_loops()

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            # Windows：无 add_signal_handler——Ctrl+C 走 KeyboardInterrupt，
            # 由外层 except 处理；SIGTERM 在 Windows 无对应投递路径。
            pass

    logger.info("[llm-scheduler] 常驻运行中（{} 个循环/调度器已登记）", len(tasks))
    await stop_event.wait()

    logger.info("[llm-scheduler] 收到停止信号，开始优雅关闭")
    await loops.shutdown(tasks)
    logger.info("[llm-scheduler] 已退出")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(main()))
    except KeyboardInterrupt:
        # Windows 无信号处理路径时 Ctrl+C 从这里退出（后台循环随进程回收）。
        sys.exit(130)
