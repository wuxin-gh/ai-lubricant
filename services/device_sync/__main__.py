"""设备/节点对账域独立进程入口：``python -m services.device_sync``。

只跑设备/环境/节点对账循环，不服务 HTTP。与主服务（main.py）的嵌入关系：

- ``DEVICE_SYNC_ENABLED=true``：主进程不内嵌这些循环，设备域全部由本进程承载
  ——不跑本进程则设备对账/自动认领/WDA 续签/bot 脚本对账/环境会话同步/节点归属
  对账/创空间保活/载体保活等停摆。
- 不开开关（默认）：主进程内嵌全部循环，本进程不必跑。

启动顺序 = ``init_shared_services(lightweight=True)`` → ``loops.startup_init()`` →
``loops.start_loops()`` → 常驻等待 SIGINT/SIGTERM → ``loops.shutdown()`` 优雅退出
（参考 tunnel_server / agent_service_v2.workflow_worker / llm.scheduler 先例）。

为何 ``lightweight=True``：本进程不服务请求面、不做主服务迁移/回填。``init_shared_services``
仍会建表（Tortoise.generate_schemas）+ 连 redis + init config_store，并调
``user_platform.init()`` 建好全部 ``mc_*`` 表与本域依赖的内部 worker——这是本域各循环
能直接读写 TaskEnvironment / BotScriptDeployment / NodeCarrier* 等表的前提。
"""
from __future__ import annotations

import asyncio
import os
import signal
import sys
from pathlib import Path

# 与 main.py 顶部同一约定：任何子进程入口都必须在最早处把仓库根与 server/ 注入
# sys.path——server/ 下是平铺 import 的业务模块（config/db/shared_init…），仓库根下
# 是 user_platform/mcp_builtin/specs 等包与资源。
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
    from services.device_sync import loops

    logger.info("[device-sync] 进程启动 pid={}", os.getpid())

    await init_shared_services(lightweight=True)
    # user_platform.init() 已由 init_shared_services 调过（建表 + 内部 worker），
    # 因此这里不再重复调用；见 loops.startup_init docstring。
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

    logger.info("[device-sync] 常驻运行中（{} 个循环已登记）", len(tasks))
    await stop_event.wait()

    logger.info("[device-sync] 收到停止信号，开始优雅关闭")
    await loops.shutdown(tasks)
    logger.info("[device-sync] 已退出")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(main()))
    except KeyboardInterrupt:
        # Windows 无信号处理路径时 Ctrl+C 从这里退出（后台循环随进程回收）。
        sys.exit(130)