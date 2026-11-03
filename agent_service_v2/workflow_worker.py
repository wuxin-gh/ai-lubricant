"""独立工作进程：从 PG 队列声明并执行工作流 run（方案 B 的第二条腿）。

启动：``python -m agent.workflow_worker``

职责边界（与主服务的关系）：
- 主服务（main.py lifespan）**只入队**——cron 触发、REST 手动运行、任务内核
  派发，全部落 ``workflow_runs(status='queued')``，不起执行 task。
- 本进程 ``claim_next_run``（``FOR UPDATE SKIP LOCKED``）拿活、跑图、刷心跳、
  收取消信号。多个工作进程并存天然分摊（SKIP LOCKED 保证不重）。
- 崩溃恢复：心跳停摆的行由主服务的周期 reaper 回收（见
  ``workflow_service.reap_stale_runs_once``），本进程自己重启时也会先收割一轮。

与内嵌模式的关系：``WORKFLOW_WORKER_EMBEDDED=true``（默认）时主进程 lifespan
直接在本进程跑同一段 ``run_worker_loop``——单容器部署不需要额外进程；设为
false 则主进程只入队不执行，必须至少拉起一个本工作进程，否则 run 永远排队。

进程引导复用 ``shared_init.init_shared_services``：连接池 + config_store +
user_platform（Tortoise）——工作流的 run_mcp / 任务节点依赖兼容层模型。随后
补一次 ``mcp_runtime.startup.restore_active_plugins``（run_mcp / web 浏览器节点
要的进程内 registry 单例；失败只记日志，非 MCP 节点照跑）。

**定向 run 的路由（runtime_target）**：def 含 run_session / run_mcp / web 浏览器
分支时入队打 ``runtime_target='main'``——``run_session`` 的根因是
GenericAgent→GatewayLLMBridge→``ModelClientPool`` 那张内存路由表只在主进程
lifespan 填充，独立 worker 里是空池（404 模型不存在），**补 ClickHouse 或任何
运行时都绕不开，只能路由**。因此本进程默认只声明无目标行
（``WORKFLOW_WORKER_TARGET`` 可显式改判），收割（reap）同口径过滤，绝不把定向
run 抢回能力不足的进程续跑。ClickHouse 对话存储这里**不**初始化：工作流图执行
路径不经过 conversation_store。
"""
from __future__ import annotations

import asyncio
import os
import signal
import socket
import sys
import time

from loguru import logger


def _worker_id() -> str:
    """本进程的唯一声明把手：主机名 + pid + 启动时刻（跨机/滚动重启不撞）。"""
    return f"{socket.gethostname()}:{os.getpid()}:{int(time.time())}"


async def _bootstrap() -> None:
    """共享服务初始化 + 队列列幂等补齐 + 启动收割。"""
    from shared_init import init_shared_services

    await init_shared_services()

    # 恢复 MCP 插件（使 run_mcp 节点可用），失败只记录日志不阻断启动
    try:
        from mcp_runtime.startup import restore_active_plugins
        await restore_active_plugins()
    except Exception as e:
        logger.exception("[workflow-worker] restore_active_plugins failed; MCP nodes may not work: %s", e)

    from agent_service_v2 import workflow_service, workflow_store

    # 队列列（dispatch/worker_id/心跳/取消信号）：主服务可能还没跑过（独立部署
    # 先起 worker），这里自己补一次，全部 IF NOT EXISTS 幂等。
    await workflow_store.ensure_queue_columns()

    # 本进程上次崩溃留下的僵尸行：先把心跳停摆的收一轮再起循环，避免新进程
    # 和「以为还在跑」的旧状态并存。best-effort——reaper 周期也会兜底。
    # 独立 worker 不带 ModelClientPool/浏览器扩展连接：只收割无目标行（
    # runtime_target IS NULL），绝不把 runtime_target='main' 的 run_session /
    # run_mcp / web 浏览器 run 抢回本进程续跑（会 404/失败）。主进程内嵌 reaper
    # 默认 'main' 全收。
    reap_target = (os.environ.get("WORKFLOW_WORKER_TARGET") or "").strip() or None
    try:
        handled = await workflow_service.reap_stale_runs_once(target_runtime=reap_target)
        if handled:
            logger.info("[workflow-worker] startup reap handled %d stale run(s)", handled)
    except Exception:  # noqa: BLE001
        logger.exception("[workflow-worker] startup reap failed (continuing)")


async def main() -> int:
    worker_id = _worker_id()
    await _bootstrap()

    from agent_service_v2 import workflow_service

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            # Windows：无 add_signal_handler——Ctrl+C 走 KeyboardInterrupt，
            # 由外层 except 处理；SIGTERM 在 Windows 无对应投递路径。
            pass

    logger.info("[workflow-worker] %s up (pid=%s, concurrency=%d)",
                worker_id, os.getpid(), workflow_service.WORKER_CONCURRENCY)

    # 本进程能吃哪些定向 run：默认 None（只吃无目标行——独立 worker 没有主进程的
    # ModelClientPool / 浏览器扩展连接，声明 runtime_target='main' 的 run_session /
    # run_mcp / web 浏览器 run 只会 404/失败）。全能力机器（比如主进程被
    # WORKFLOW_WORKER_EMBEDDED=false 关掉内嵌循环、改由独立 worker 全权执行）可设
    # WORKFLOW_WORKER_TARGET=main 把定向行也吃下来。声明与收割（claim + reap）同用
    # 此 target，绝不在能力不足的进程里抢下定向 run。
    target = (os.environ.get("WORKFLOW_WORKER_TARGET") or "").strip() or None

    # 周期 reaper + 唤醒扫描：心跳停摆的行（别的 worker 崩了）收回来重新排队/续跑；
    # waiting 的 run 评估唤醒条件（达成即重新入队续跑）。waker 节拍细（默认 5s），
    # reaper 按 STALE_SECONDS 降频（计数器控制）。
    async def _reaper_loop() -> None:
        waker_interval = max(1.0, workflow_service.WAKER_POLL_INTERVAL)
        stale = max(30.0, workflow_service.WORKER_STALE_SECONDS)
        reap_every = max(1, int(stale / waker_interval))
        tick = 0
        while not stop_event.is_set():
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=waker_interval)
                return  # stop_event 置位，退出
            except asyncio.TimeoutError:
                pass
            tick += 1
            try:
                await workflow_service.wake_scan_once()
            except Exception:  # noqa: BLE001
                logger.exception("[workflow-worker] wake scan failed")
            if tick % reap_every == 0:
                try:
                    await workflow_service.reap_stale_runs_once(target_runtime=target)
                except Exception:  # noqa: BLE001
                    logger.exception("[workflow-worker] periodic reap failed")

    reaper = asyncio.create_task(_reaper_loop(), name="workflow-worker-reaper")
    try:
        await workflow_service.run_worker_loop(worker_id, stop_event=stop_event, target_runtime=target)
    finally:
        reaper.cancel()
        try:
            await reaper
        except asyncio.CancelledError:
            pass
        try:
            from db import PostgresClient
            await PostgresClient.close()
        except Exception:  # noqa: BLE001
            logger.warning("[workflow-worker] postgres close failed", exc_info=True)
    logger.info("[workflow-worker] %s stopped", worker_id)
    return 0


if __name__ == "__main__":
    from pathlib import Path as _Path

    # 与 main.py 同一约定：server/ 下是平铺业务模块（db/config/shared_init…），
    # 必须在最早处注入 sys.path。本文件在 agent/（仓库根），故 parent.parent = 根。
    sys.path.insert(0, str(_Path(__file__).resolve().parent.parent / "server"))
    try:
        sys.exit(asyncio.run(main()))
    except KeyboardInterrupt:
        # Windows 无 SIGTERM 处理路径时 Ctrl+C 从这里退出（在跑 run 已随
        # run_worker_loop 的 finally drain 收尾）。
        sys.exit(130)
