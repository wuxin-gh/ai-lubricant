"""市场同步域独立进程入口：``python -m services.market_sync``。

只跑市场域后台循环、不服务 HTTP。与主服务（main.py）的嵌入关系：

- ``MARKET_SYNC_ENABLED=true``：主进程不内嵌这些循环，市场域全部由本进程承载
  ——不跑本进程则渠道目录/各发行版本快照/内容源同步/市场发布等停摆。
- 不开开关（默认）：主进程内嵌全部循环，本进程不必跑。

启动顺序 = ``shared_init.init_shared_services(lightweight=True)`` →
``loops.startup_init()`` → ``loops.start_loops()`` → 常驻等待 SIGINT/SIGTERM →
``loops.shutdown(tasks)`` 优雅退出（先例：``tunnel_server`` / ``llm.scheduler`` /
``agent_service_v2.workflow_worker``）。
"""
from __future__ import annotations

import asyncio
import os
import signal
import sys
from pathlib import Path

# 与 main.py 顶部同一约定：任何子进程入口都必须在最早处把仓库根与 server/ 注入
# sys.path——server/ 下是平铺 import 的业务模块（config/db/shared_init…），仓库根
# 下是 user_platform/services 等包。loops.py 顶部也做同样注入（双保险：允许单独
# import services.market_sync.loops，例如语法/导入自检）。
_ROOT = Path(__file__).resolve().parents[2]
_SERVER = _ROOT / "server"
for _p in (str(_ROOT), str(_SERVER)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from dotenv_loader import load_project_env

load_project_env()

from loguru import logger


async def main() -> int:
    from shared_init import init_shared_services

    from services.market_sync import loops

    logger.info("[market-sync] 进程启动 pid={}", os.getpid())

    # 共享服务初始化（轻量档）：DB 连接池 + 建表 + redis + config_store + 兼容层。
    # lightweight=True 只建表、跳过主服务的一次性回填/规范化/迁移——市场域循环只读写
    # 常规配置与 marketplace 表，不需要主服务迁移（同 MCP Runtime / workflow_worker 口径）。
    await init_shared_services(lightweight=True)

    await loops.startup_init()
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

    logger.info("[market-sync] 常驻运行中（{} 个循环已登记）", len(tasks))
    await stop_event.wait()

    logger.info("[market-sync] 收到停止信号，开始优雅关闭")
    import runtime_sync
    await runtime_sync.stop()
    await loops.shutdown(tasks)
    logger.info("[market-sync] 已退出")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(main()))
    except KeyboardInterrupt:
        # Windows 无信号处理路径时 Ctrl+C 从这里退出（后台循环随进程回收）。
        sys.exit(130)