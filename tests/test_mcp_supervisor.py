"""MCP Runtime supervisor 状态机契约测试。

用可注入的 fake spawn / health / clock / sleep 精确驱动 RuntimeSupervisor 的状态机，
不启动真实子进程、不依赖真实时间。覆盖：

- STARTING -> RUNNING：首次健康成功才转 RUNNING。
- STARTING 期间健康失败不重启（只等待，直到启动超时）。
- 启动超时才重启，并计入 crash-loop。
- RUNNING 单次健康失败不重启（低于连续阈值）。
- RUNNING 连续达阈值才重启，且计数每次成功清零。
- 重启是原子的：terminate 旧进程后才 spawn 新进程；重启期间不做健康检查。
- 进程真实退出立即重启（与健康检查无关）。
- Ctrl+C 退出码不 respawn、不计入 crash-loop。
- crash-loop：窗口内超过阈值放弃并进入 GAVE_UP。
"""
import asyncio
import os
import sys

import pytest

_proj = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _proj not in sys.path:
    sys.path.insert(0, _proj)

import mcp_runtime.supervisor as sup
from mcp_runtime.supervisor import RuntimeSupervisor, RuntimeState


class FakeProc:
    """最小子进程替身：可控 returncode，记录 terminate/kill 调用。"""

    _pid_seq = 1000

    def __init__(self):
        FakeProc._pid_seq += 1
        self.pid = FakeProc._pid_seq
        self.returncode = None
        self.stdout = None
        self.terminated = False
        self.killed = False

    def terminate(self):
        self.terminated = True
        # 模拟进程收到信号后退出
        if self.returncode is None:
            self.returncode = -15

    def kill(self):
        self.killed = True
        if self.returncode is None:
            self.returncode = -9

    async def wait(self):
        return self.returncode


class Driver:
    """驱动 supervisor.run()：脚本化每个 tick 的 health 结果，用 fake clock 推进时间。

    health_script：布尔列表，按调用顺序返回；耗尽后用 default_health。
    每次 _sleep 推进 clock，并在达到 max_ticks 后置 _stop 让 run() 干净退出。
    """

    def __init__(self, health_script=None, default_health=True, tick_seconds=10.0, max_ticks=50):
        self.t = 0.0
        self.tick_seconds = tick_seconds
        self.max_ticks = max_ticks
        self.ticks = 0
        self.health_script = list(health_script or [])
        self.default_health = default_health
        self.health_calls = 0
        self.spawned: list[FakeProc] = []
        self.sup: RuntimeSupervisor | None = None

    def clock(self):
        return self.t

    async def spawn(self):
        p = FakeProc()
        self.spawned.append(p)
        return p

    async def health(self):
        self.health_calls += 1
        if self.health_script:
            return self.health_script.pop(0)
        return self.default_health

    async def sleep(self, _interval):
        self.ticks += 1
        self.t += self.tick_seconds
        if self.ticks >= self.max_ticks and self.sup is not None:
            self.sup._stop = True

    def build(self, **kwargs):
        self.sup = RuntimeSupervisor(
            spawn=self.spawn,
            health=self.health,
            clock=self.clock,
            sleep=self.sleep,
            **kwargs,
        )
        return self.sup


def run(sup_obj):
    asyncio.run(sup_obj.run())


# ── STARTING -> RUNNING ────────────────────────────────────────────────
def test_starting_to_running_on_first_health():
    d = Driver(health_script=[True], default_health=True, max_ticks=3)
    s = d.build()
    run(s)
    assert s.state == RuntimeState.RUNNING
    assert len(d.spawned) == 1  # 从未重启


# ── STARTING 期间健康失败不重启（未到启动超时）─────────────────────────
def test_starting_failures_do_not_restart_before_timeout():
    # 每 tick 10s，启动超时 120s；前若干 tick 全失败但都在超时内 -> 不应重启
    d = Driver(health_script=[False] * 5 + [True], default_health=True, tick_seconds=10.0, max_ticks=8)
    s = d.build(startup_timeout=120.0)
    run(s)
    # 最终第 6 次 health True 后应进入 RUNNING，且全程只有一次 spawn（无重启）
    assert len(d.spawned) == 1
    assert s.state == RuntimeState.RUNNING


# ── 启动超时才重启 ─────────────────────────────────────────────────────
def test_startup_timeout_triggers_restart():
    # 一直不健康；startup_timeout=25s，tick=10s -> 第 3 个 tick(t=30) 超时重启
    d = Driver(health_script=None, default_health=False, tick_seconds=10.0, max_ticks=4)
    s = d.build(startup_timeout=25.0)
    run(s)
    assert len(d.spawned) >= 2  # 至少重启过一次
    assert len(s._recent_restarts) >= 1


# ── RUNNING 单次失败不重启 ─────────────────────────────────────────────
def test_running_single_failure_no_restart():
    # True 转 RUNNING，然后单次 False，再 True 恢复 -> 不重启
    d = Driver(health_script=[True, False, True, True], default_health=True, max_ticks=6)
    s = d.build(consecutive_failure_threshold=3)
    run(s)
    assert len(d.spawned) == 1
    assert s.state == RuntimeState.RUNNING
    assert s._consecutive_failures == 0


# ── RUNNING 连续达阈值才重启 ───────────────────────────────────────────
def test_running_consecutive_failures_trigger_restart():
    # True 转 RUNNING，然后连续 3 次 False -> 重启
    d = Driver(
        health_script=[True, False, False, False],
        default_health=True,
        max_ticks=8,
    )
    s = d.build(consecutive_failure_threshold=3)
    run(s)
    assert len(d.spawned) >= 2  # 发生了重启
    old = d.spawned[0]
    assert old.terminated is True  # 旧进程被 terminate


# ── 连续失败计数被中间的成功清零 ───────────────────────────────────────
def test_consecutive_counter_resets_on_success():
    # True(RUNNING), F, F, True(清零), F, F, True -> 从未到 3 连败，不重启
    d = Driver(
        health_script=[True, False, False, True, False, False, True],
        default_health=True,
        max_ticks=9,
    )
    s = d.build(consecutive_failure_threshold=3)
    run(s)
    assert len(d.spawned) == 1
    assert s.state == RuntimeState.RUNNING


# ── 重启原子性：terminate 先于 spawn；重启期间不做健康检查 ──────────────
def test_restart_terminates_old_before_spawning_new():
    d = Driver(health_script=[True, False, False, False], default_health=True, max_ticks=8)
    s = d.build(consecutive_failure_threshold=3)
    run(s)
    assert len(d.spawned) >= 2
    # 第一个进程在第二个 spawn 前已 terminate
    assert d.spawned[0].terminated is True
    # 新进程重新进入 STARTING（spawn 后状态）
    # 到达 max_ticks 结束时可能是 STARTING 或 RUNNING，但不应是 RESTARTING
    assert s.state in (RuntimeState.STARTING, RuntimeState.RUNNING, RuntimeState.STOPPED)


# ── 进程真实退出立即重启 ───────────────────────────────────────────────
def test_process_exit_triggers_restart():
    d = Driver(default_health=True, max_ticks=5)

    orig_sleep = d.sleep

    async def sleep_and_kill(interval):
        # 第一次 sleep 后，让当前进程"退出"（returncode 非 None）
        if d.ticks == 0 and d.spawned:
            d.spawned[0].returncode = 1
        await orig_sleep(interval)

    d.sleep = sleep_and_kill
    s = d.build()
    run(s)
    assert len(d.spawned) >= 2  # 检测到退出并 respawn
    assert len(s._recent_restarts) >= 1


# ── Ctrl+C 退出码：不 respawn、不计入 crash-loop ───────────────────────
def test_ctrl_c_exit_stops_without_respawn():
    d = Driver(default_health=True, max_ticks=5)
    orig_sleep = d.sleep

    async def sleep_and_ctrlc(interval):
        if d.ticks == 0 and d.spawned:
            d.spawned[0].returncode = sup._STATUS_CONTROL_C_EXIT
        await orig_sleep(interval)

    d.sleep = sleep_and_ctrlc
    s = d.build()
    run(s)
    assert len(d.spawned) == 1  # 未 respawn
    assert s.state == RuntimeState.STOPPED
    assert len(s._recent_restarts) == 0  # 未计入 crash-loop


# ── crash-loop：窗口内超阈值放弃 ───────────────────────────────────────
def test_crash_loop_gives_up():
    # 进程持续立即退出；clock 每 tick 只前进 1s，窗口 60s -> 快速累计重启触发保护
    d = Driver(default_health=True, tick_seconds=1.0, max_ticks=50)
    orig_sleep = d.sleep

    async def sleep_kill_every_tick(interval):
        # 每个存活进程一 sleep 就"退出"，制造连续崩溃
        if d.spawned and d.spawned[-1].returncode is None:
            d.spawned[-1].returncode = 1
        await orig_sleep(interval)

    d.sleep = sleep_kill_every_tick
    s = d.build(restart_window=60.0, max_restarts_in_window=3)
    run(s)
    assert s.state == RuntimeState.GAVE_UP
    # 触发保护后不再无限 spawn（受阈值约束，远小于 max_ticks）
    assert len(d.spawned) <= 4


def test_manual_restart_rejected_when_supervisor_stopped():
    d = Driver(default_health=True, max_ticks=1)
    s = d.build()
    result = asyncio.run(s.restart_now())
    assert result["ok"] is False
    assert result["state"] == "stopped"
    assert d.spawned == []


def test_manual_restart_replaces_runtime_process():
    d = Driver(default_health=True, max_ticks=1)
    s = d.build()

    async def scenario():
        s._stop = False
        await s._spawn_into_starting()
        old = s._proc
        result = await s.restart_now()
        assert result == {"ok": True, "state": "running", "pid": s._proc.pid}
        assert old.terminated is True
        assert s._proc is not old
        assert len(d.spawned) == 2
        assert s.state == RuntimeState.RUNNING

    asyncio.run(scenario())


# ── stop() 后循环干净退出 ──────────────────────────────────────────────
def test_stop_terminates_and_marks_stopped():
    d = Driver(default_health=True, max_ticks=3)
    s = d.build()
    run(s)
    proc = d.spawned[-1]
    asyncio.run(s.stop())
    assert s.state == RuntimeState.STOPPED
    assert s._proc is None
    assert proc.terminated is True
