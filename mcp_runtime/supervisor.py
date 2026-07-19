"""MCP Runtime supervisor — 由主服务持有。

职责：
1. 主服务启动时 spawn MCP Runtime 子进程（独立进程组）。
2. watchdog 协程按显式生命周期状态监督 Runtime；真正挂了才按 crash-loop 保护策略重启。
3. 主服务优雅关闭 / Ctrl+C 时停止 Runtime；主服务硬崩溃时 Runtime 作为独立进程继续存活。

优雅关闭 = 全停：lifespan shutdown 会调用 stop()，停止 watchdog 并 terminate Runtime。
硬崩溃 = MCP 不挂：主服务被 kill -9 / 段错误等直接结束时，stop() 不会被调用，
Runtime 仍继续运行（由 systemd/supervisord 兜底回收/重启，见部署文档）。

生命周期状态机（修正历史上"单次探测失败即杀""重启期间仍触发重启"两个缺陷）：

    STARTING ──首次健康成功──▶ RUNNING ──连续 N 次健康失败──▶ RESTARTING ──▶ STARTING
       │                          │                                 ▲
       └──启动超时──▶ RESTARTING ──┘        进程真实退出（rc!=None）───┘

- STARTING：spawn 后的初始状态。只等待「首次」健康成功；期间**不**因单次/多次健康
  失败而杀进程，仅当超过独立的、更长的启动超时（默认 120s）才判"起不来"并重启。
  这样启动慢（DB 初始化 / 冷启动）不会被误杀。
- RUNNING：已至少健康过一次。只有此状态下的健康失败才计入连续失败计数；连续达到
  阈值（默认 3 次）才重启，单次抖动（瞬时网络 / supervisor 自身事件循环繁忙）被忽略。
- RESTARTING：terminate 旧进程 → spawn 新进程是**原子的一段**，其间不做任何健康检查；
  下一次检查在新进程回到 STARTING 后才发生。杜绝"重启尚未完成又触发重启"。

crash-loop 保护：真实退出、启动超时、稳态连续健康失败三条重启路径**统一**计入窗口
计数（历史上健康失败路径因间隔过长永远够不到阈值，导致无限重启却从不告警）。
"""
from __future__ import annotations

import asyncio
import enum
import os
import sys
import time
from typing import Awaitable, Callable, Optional

from loguru import logger

# ── 默认调参 ───────────────────────────────────────────────────────────
# 健康检查间隔
_HEALTH_INTERVAL = 10.0
# 单次健康 HTTP 请求超时
_HEALTH_TIMEOUT = 3.0
# STARTING 状态最长等待首次健康的时间；超过判"起不来"并重启
_STARTUP_TIMEOUT = 120.0
# RUNNING 状态连续健康失败达到此次数才重启（单次抖动忽略）
_CONSECUTIVE_FAILURE_THRESHOLD = 3
# crash-loop 保护：窗口内重启超过阈值则停止重启并告警
_RESTART_WINDOW = 60.0
_MAX_RESTARTS_IN_WINDOW = 3

_HEALTH_URL_TMPL = "http://127.0.0.1:{port}/mcp/health"

# Windows 控制台 Ctrl+C 打死子进程时的退出码 STATUS_CONTROL_C_EXIT (0xC000013A)
_STATUS_CONTROL_C_EXIT = 3221225786


def _runtime_port() -> int:
    """读取 MCP 设置中的运行端口；未配置时兼容环境变量并默认 8003。"""
    default = int(os.environ.get("MCP_RUNTIME_PORT", "8003"))
    try:
        import config
        main_config = config.CONFIG_STORE.read_main()
        value = int((main_config.get("mcp_runtime") or {}).get("port") or default)
        return value if 1 <= value <= 65535 else default
    except Exception:
        return default


def _is_ctrl_c_exit(rc: int) -> bool:
    """Windows 控制台 Ctrl+C 会连坐打死子进程（退出码 STATUS_CONTROL_C_EXIT）。
    这不是崩溃，视为关闭信号：停止 watchdog，不 respawn、不计入 crash-loop。"""
    return rc in (_STATUS_CONTROL_C_EXIT, -_STATUS_CONTROL_C_EXIT & 0xFFFFFFFF)


class RuntimeState(enum.Enum):
    STARTING = "starting"
    RUNNING = "running"
    RESTARTING = "restarting"
    STOPPED = "stopped"
    GAVE_UP = "gave_up"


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


async def _default_spawn() -> "asyncio.subprocess.Process":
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
    # 后台读子进程 stdout 转发到日志，避免管道满阻塞
    asyncio.create_task(_pump_stdout(proc))
    return proc


async def _default_health() -> bool:
    import aiohttp
    port = _runtime_port()
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(
                _HEALTH_URL_TMPL.format(port=port),
                timeout=aiohttp.ClientTimeout(total=_HEALTH_TIMEOUT),
            ) as resp:
                return resp.status == 200
    except Exception:
        return False


class RuntimeSupervisor:
    """MCP Runtime 生命周期状态机。

    依赖（spawn / health / clock / sleep）可注入，便于单测用 mock process、mock clock、
    mock health 精确验证状态转换，无需真实子进程或真实时间流逝。
    """

    def __init__(
        self,
        *,
        spawn: Callable[[], Awaitable] = _default_spawn,
        health: Callable[[], Awaitable[bool]] = _default_health,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        health_interval: float = _HEALTH_INTERVAL,
        startup_timeout: float = _STARTUP_TIMEOUT,
        consecutive_failure_threshold: int = _CONSECUTIVE_FAILURE_THRESHOLD,
        restart_window: float = _RESTART_WINDOW,
        max_restarts_in_window: int = _MAX_RESTARTS_IN_WINDOW,
    ) -> None:
        self._spawn = spawn
        self._health = health
        self._clock = clock
        self._sleep = sleep
        self._health_interval = health_interval
        self._startup_timeout = startup_timeout
        self._consecutive_failure_threshold = consecutive_failure_threshold
        self._restart_window = restart_window
        self._max_restarts_in_window = max_restarts_in_window

        self.state = RuntimeState.STOPPED
        self._proc = None
        self._stop = False
        self._spawn_at = 0.0
        self._consecutive_failures = 0
        self._recent_restarts: list[float] = []

    # ── 内部工具 ─────────────────────────────────────────────────────
    def _record_restart(self) -> bool:
        """记录一次重启，返回是否仍允许重启（未触发 crash-loop 保护）。
        真实退出、启动超时、连续健康失败三条路径都经此统一计数。"""
        now = self._clock()
        self._recent_restarts[:] = [t for t in self._recent_restarts if now - t < self._restart_window]
        self._recent_restarts.append(now)
        return len(self._recent_restarts) <= self._max_restarts_in_window

    async def _terminate(self, proc) -> None:
        if proc is None or proc.returncode is not None:
            return
        try:
            proc.terminate()
            await asyncio.wait_for(proc.wait(), timeout=5)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass

    async def _spawn_into_starting(self) -> None:
        """spawn 新进程并进入 STARTING。调用前应已 terminate 旧进程（重启的原子一段）。"""
        self._proc = await self._spawn()
        self._spawn_at = self._clock()
        self._consecutive_failures = 0
        self.state = RuntimeState.STARTING

    # ── 主循环 ───────────────────────────────────────────────────────
    async def run(self) -> None:
        logger.info("[mcp-supervisor] loop started")
        self._stop = False
        await self._spawn_into_starting()

        while not self._stop:
            await self._sleep(self._health_interval)
            if self._stop:
                break

            proc = self._proc

            # 1) 进程真实退出（rc != None）——快速路径，与健康检查无关。
            if proc is not None and proc.returncode is not None:
                rc = proc.returncode
                if _is_ctrl_c_exit(rc):
                    logger.info("[mcp-supervisor] runtime exited via Ctrl+C, stopping watchdog (no respawn)")
                    self._stop = True
                    self.state = RuntimeState.STOPPED
                    break
                logger.warning(f"[mcp-supervisor] runtime exited rc={rc}, restarting")
                if not await self._restart():
                    break
                continue

            # 2) 进程还在——按状态处理。
            if self.state == RuntimeState.STARTING:
                await self._tick_starting()
            elif self.state == RuntimeState.RUNNING:
                await self._tick_running()

        logger.info(f"[mcp-supervisor] loop ended (state={self.state.value})")

    async def _tick_starting(self) -> None:
        """STARTING：只等首次健康成功；不因健康失败杀进程，仅启动超时才重启。"""
        if await self._health():
            self.state = RuntimeState.RUNNING
            self._consecutive_failures = 0
            logger.info("[mcp-supervisor] runtime healthy (STARTING -> RUNNING)")
            return
        # 还没起来：只有超过启动超时才判"起不来"并重启。
        if self._clock() - self._spawn_at >= self._startup_timeout:
            logger.warning(
                f"[mcp-supervisor] runtime failed to become healthy within "
                f"{int(self._startup_timeout)}s, restarting"
            )
            await self._restart()
        # 否则继续等下一轮，不做任何动作。

    async def _tick_running(self) -> None:
        """RUNNING：连续失败达阈值才重启；每次成功清零计数。"""
        if await self._health():
            self._consecutive_failures = 0
            return
        self._consecutive_failures += 1
        logger.warning(
            f"[mcp-supervisor] health check failed "
            f"({self._consecutive_failures}/{self._consecutive_failure_threshold})"
        )
        if self._consecutive_failures < self._consecutive_failure_threshold:
            return
        logger.warning(
            f"[mcp-supervisor] {self._consecutive_failure_threshold} consecutive health "
            f"failures, restarting runtime"
        )
        await self._restart()

    async def _restart(self) -> bool:
        """原子重启：terminate 旧进程 → 计数 → spawn 新进程 → STARTING。
        期间不做任何健康检查。返回 False 表示触发 crash-loop 保护、已放弃。"""
        self.state = RuntimeState.RESTARTING
        await self._terminate(self._proc)
        if not self._record_restart():
            logger.error(
                f"[mcp-supervisor] crash-loop: {self._max_restarts_in_window} restarts in "
                f"{int(self._restart_window)}s — giving up. Manual intervention required."
            )
            self.state = RuntimeState.GAVE_UP
            self._stop = True
            return False
        try:
            await self._spawn_into_starting()
        except Exception as e:
            logger.error(f"[mcp-supervisor] respawn failed: {e}")
            # spawn 失败也计入窗口，避免疯狂重试。
            if not self._record_restart():
                self.state = RuntimeState.GAVE_UP
                self._stop = True
                return False
        return True

    async def stop(self) -> None:
        """置停止标记并 terminate 子进程。watchdog 循环下一轮或本轮结束时退出。"""
        self._stop = True
        self.state = RuntimeState.STOPPED
        await self._terminate(self._proc)
        self._proc = None

    async def restart_now(self) -> dict:
        """管理端主动触发重启（非 watchdog 自动重启）。

        终止当前进程并立即拉起新进程，不经过 crash-loop 计数（管理员操作视为安全）。
        返回重启结果：{"ok": True/False, "state": "...", "error": "..."}。
        """
        if self.state in (RuntimeState.STOPPED, RuntimeState.GAVE_UP):
            return {"ok": False, "state": self.state.value, "error": "supervisor 未运行或已放弃"}
        logger.info("[mcp-supervisor] manual restart requested by admin")
        self.state = RuntimeState.RESTARTING
        await self._terminate(self._proc)
        try:
            await self._spawn_into_starting()
            deadline = self._clock() + self._startup_timeout
            while self._clock() < deadline:
                if self._proc is None or self._proc.returncode is not None:
                    self.state = RuntimeState.GAVE_UP
                    return {"ok": False, "state": self.state.value, "error": "新 MCP Runtime 进程启动后立即退出"}
                if await self._health():
                    self.state = RuntimeState.RUNNING
                    self._consecutive_failures = 0
                    return {"ok": True, "state": self.state.value, "pid": getattr(self._proc, "pid", None)}
                await self._sleep(min(0.5, self._health_interval))
            self.state = RuntimeState.GAVE_UP
            return {"ok": False, "state": self.state.value, "error": "新 MCP Runtime 未在启动超时内通过健康检查"}
        except Exception as e:
            logger.error(f"[mcp-supervisor] manual restart spawn failed: {e}")
            self.state = RuntimeState.GAVE_UP
            self._stop = True
            return {"ok": False, "state": self.state.value, "error": str(e)}


# ── 模块级单例与兼容 API（main.py lifespan 依赖）─────────────────────────
_supervisor: Optional[RuntimeSupervisor] = None
_task: Optional[asyncio.Task] = None


def start() -> None:
    """主服务 lifespan 调用：启动 supervisor。

    受 MCP_RUNTIME_AUTOSTART 环境变量控制（默认开启）。
    """
    if os.environ.get("MCP_RUNTIME_AUTOSTART", "1") in ("0", "false", "False"):
        logger.info("[mcp-supervisor] MCP_RUNTIME_AUTOSTART=0, skip spawning mcp runtime")
        return
    global _supervisor, _task
    if _task and not _task.done():
        return
    _supervisor = RuntimeSupervisor()
    _task = asyncio.create_task(_supervisor.run())


async def start_mcp_runtime_supervisor() -> None:
    start()


async def stop_mcp_runtime_supervisor() -> None:
    await stop()


async def restart() -> dict:
    """由主服务管理 API 主动重启整个 MCP Runtime 子进程。"""
    if _supervisor is None or _task is None or _task.done():
        return {"ok": False, "state": "stopped", "error": "MCP Runtime supervisor 未运行"}
    return await _supervisor.restart_now()


async def stop() -> None:
    """主服务优雅关闭时调用：停止 watchdog 并终止 Runtime 子进程（Ctrl+C 全停）。

    仅在 lifespan shutdown 被调用——也就是优雅关闭路径上，主服务和 Runtime 一起停。
    若主服务硬崩溃（kill -9 / 段错误），本函数不会被调用，Runtime 作为独立进程
    自然存活，由部署层（systemd/supervisord）兜底——"主服务挂了 MCP 不挂"在硬崩溃
    路径下仍然成立。
    """
    global _supervisor, _task
    if _supervisor is not None:
        await _supervisor.stop()
    if _task:
        _task.cancel()
        try:
            await _task
        except (asyncio.CancelledError, Exception):
            pass
        _task = None
    _supervisor = None
    logger.info("[mcp-supervisor] watchdog stopped and runtime terminated")
