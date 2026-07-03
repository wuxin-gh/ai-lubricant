"""MCP Runtime supervisor — 由主服务持有。

职责：
1. 主服务启动时 spawn MCP Runtime 子进程（独立进程组，主服务退出信号不传导）。
2. watchdog 协程定期健康检查 Runtime；挂了按 crash-loop 保护策略重启。
3. 主服务退出时不连带杀掉 Runtime（用户要求：主服务挂了 MCP 不挂）。

主服务挂了 MCP 不挂 = 用独立进程组（start_new_session）spawn，且主服务 shutdown
时不 terminate 子进程。Runtime 自身的拉起由本 watchdog 在主服务存活期间负责；
主服务彻底退出后，Runtime 仍继续运行（由 systemd/supervisord 兜底重启，见部署文档）。
"""
from __future__ import annotations

import asyncio
import os
import sys
import time
from typing import Optional

from loguru import logger

_proc: Optional["asyncio.subprocess.Process"] = None
_task: Optional[asyncio.Task] = None
_stop = False

# crash-loop 保护：窗口内重启超过阈值则停止重启并告警
_RESTART_WINDOW = 60.0
_MAX_RESTARTS_IN_WINDOW = 3
_recent_restarts: list[float] = []
# 健康检查间隔
_HEALTH_INTERVAL = 10.0
_STARTUP_GRACE = 30.0
_HEALTH_URL_TMPL = "http://127.0.0.1:{port}/mcp/health"
_last_spawn_at = 0.0


def _runtime_port() -> int:
    return int(os.environ.get("MCP_RUNTIME_PORT", "8003"))


async def _spawn_runtime() -> "asyncio.subprocess.Process":
    global _last_spawn_at
    port = _runtime_port()
    env = os.environ.copy()
    env["MCP_RUNTIME_PORT"] = str(port)
    # 用当前 Python 解释器以模块方式启动；start_new_session 让它脱离主服务的进程组，
    # 主服务收到 SIGINT/SIGTERM 不会传导给它。
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "mcp_runtime.main",
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        start_new_session=True,
    )
    logger.info(f"[mcp-supervisor] spawned mcp_runtime pid={proc.pid} port={port}")
    _last_spawn_at = time.time()
    # 后台读子进程 stdout 转发到日志，避免管道满阻塞
    asyncio.create_task(_pump_stdout(proc))
    return proc


async def _pump_stdout(proc: "asyncio.subprocess.Process") -> None:
    if proc.stdout is None:
        return
    try:
        while True:
            line = await proc.stdout.readline()
            if not line:
                break
            logger.info(f"[mcp-runtime] {line.decode('utf-8', 'replace').rstrip()}")
    except Exception as e:
        logger.debug(f"[mcp-supervisor] stdout pump ended: {e}")


async def _health_check() -> bool:
    import aiohttp
    port = _runtime_port()
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(_HEALTH_URL_TMPL.format(port=port), timeout=aiohttp.ClientTimeout(total=3)) as resp:
                return resp.status == 200
    except Exception:
        return False


def _record_restart() -> bool:
    """记录一次重启，返回是否仍允许重启（未触发 crash-loop 保护）。"""
    now = time.time()
    _recent_restarts[:] = [t for t in _recent_restarts if now - t < _RESTART_WINDOW]
    _recent_restarts.append(now)
    return len(_recent_restarts) <= _MAX_RESTARTS_IN_WINDOW


async def _supervise_loop() -> None:
    global _proc, _stop
    logger.info("[mcp-supervisor] loop started")
    _proc = await _spawn_runtime()
    while not _stop:
        await asyncio.sleep(_HEALTH_INTERVAL)
        if _stop:
            break
        # 进程已退出
        if _proc and _proc.returncode is not None:
            logger.warning(f"[mcp-supervisor] runtime exited rc={_proc.returncode}, attempting restart")
            if not _record_restart():
                logger.error(
                    f"[mcp-supervisor] crash-loop: {_MAX_RESTARTS_IN_WINDOW} restarts in "
                    f"{int(_RESTART_WINDOW)}s — giving up. Manual intervention required."
                )
                break
            try:
                _proc = await _spawn_runtime()
            except Exception as e:
                logger.error(f"[mcp-supervisor] respawn failed: {e}")
                if not _record_restart():
                    break
            continue
        # 进程在但健康检查失败。冷启动给 Runtime 一段宽限期，避免 uvicorn/DB 初始化慢时被误重启。
        if time.time() - _last_spawn_at < _STARTUP_GRACE:
            continue
        if not await _health_check():
            logger.warning("[mcp-supervisor] health check failed, restarting runtime")
            if _proc and _proc.returncode is None:
                try:
                    _proc.terminate()
                    await asyncio.wait_for(_proc.wait(), timeout=5)
                except Exception:
                    try:
                        _proc.kill()
                    except Exception:
                        pass
            if not _record_restart():
                logger.error("[mcp-supervisor] crash-loop on health failures — giving up.")
                break
            try:
                _proc = await _spawn_runtime()
            except Exception as e:
                logger.error(f"[mcp-supervisor] respawn failed: {e}")


def start() -> None:
    """主服务 lifespan 调用：启动 supervisor。

    受 MCP_RUNTIME_AUTOSTART 环境变量控制（默认开启）。
    """
    import os as _os
    if _os.environ.get("MCP_RUNTIME_AUTOSTART", "1") in ("0", "false", "False"):
        logger.info("[mcp-supervisor] MCP_RUNTIME_AUTOSTART=0, skip spawning mcp runtime")
        return
    global _task, _stop
    if _task and not _task.done():
        return
    _stop = False
    _task = asyncio.create_task(_supervise_loop())


# 主服务 lifespan 使用的别名（async，便于 await）
async def start_mcp_runtime_supervisor() -> None:
    start()


async def stop_mcp_runtime_supervisor() -> None:
    await stop()


async def stop() -> None:
    """主服务关闭时调用：停止 watchdog，但**不杀 Runtime 子进程**。

    用户要求主服务挂了 MCP 不挂——所以这里只取消 watchdog，让 Runtime 继续运行。
    Runtime 的最终回收交给部署层（systemd/supervisord）。
    """
    global _task, _stop
    _stop = True
    if _task:
        _task.cancel()
        try:
            await _task
        except (asyncio.CancelledError, Exception):
            pass
        _task = None
    logger.info("[mcp-supervisor] watchdog stopped (runtime left running)")
