"""日志清理的「间隔检测」调度（2026-12-04 从「每天固定整点跑一次」改造）。

历史问题：log_retention.max_entries 只在清理执行的那一刻成立。旧实现每天只在
data_retention.cleanup_hour 整点跑一次，等于这个上限每天有 23 小时不生效——设
5000 的实例白天能涨到一万多，看起来像「上限没生效」；而且服务在那个整点没运行时
（本机夜间关机、容器重启）当天完全不清理，日志会一路涨到保留天数的量级。

这里锁住改造后的三条不变量：
1. 循环按「间隔到点」检测，不再依赖 datetime.now().hour；
2. 到点判定只读内存时间戳，进程重启后首轮必然到点（补做停机期间积压）；
3. 定时空轮不产生通知噪音，手动触发始终回执。
"""
from __future__ import annotations

import time
from pathlib import Path

import pytest

from user_platform import notify_core
import rate_limiter
from rate_limiter import ModelClientPool

RATE_LIMITER_SRC = Path(__file__).resolve().parents[1] / "server" / "rate_limiter.py"


def _loop_body() -> str:
    source = RATE_LIMITER_SRC.read_text(encoding="utf-8")
    return source[
        source.index("async def clean_response_loop")
        : source.index("# 单轮聚合分批的小时数")
    ]


def test_loop_uses_interval_not_fixed_hour():
    body = _loop_body()
    assert "get_cleanup_interval_hours()" in body
    assert "cls._cleanup_due(interval_hours)" in body
    assert "cleanup_hour" not in body
    assert "datetime.now().hour" not in body


def test_loop_ticks_without_3600_sleep():
    body = _loop_body()
    assert "CLEANUP_TICK_SECONDS" in body
    assert "asyncio.sleep(3600)" not in body


def test_cleanup_due_from_in_memory_timestamp():
    original = ModelClientPool._last_response_clean_at
    try:
        ModelClientPool._last_response_clean_at = 0.0
        assert ModelClientPool._cleanup_due(1) is True, "重启后（时间戳归零）首轮必须到点"

        ModelClientPool._last_response_clean_at = time.time() - 60
        assert ModelClientPool._cleanup_due(1) is False

        ModelClientPool._last_response_clean_at = time.time() - 2 * 3600
        assert ModelClientPool._cleanup_due(1) is True
        assert ModelClientPool._cleanup_due(3) is False

        assert ModelClientPool._cleanup_due(0) is False, "0 = 关闭定时清理"
    finally:
        ModelClientPool._last_response_clean_at = original


def test_config_interval_bounds(monkeypatch):
    from config import Config

    cases = [(None, 1), (6, 6), (0, 0), (25, 1), ("x", 1)]
    for raw, expected in cases:
        def _fake_load(cls, _raw=raw):
            return {"data_retention": {"cleanup_interval_hours": _raw}}

        monkeypatch.setattr(Config, "_load", classmethod(_fake_load))
        assert Config.get_cleanup_interval_hours() == expected, raw


def _capture_emits(monkeypatch) -> list[dict]:
    emits: list[dict] = []

    async def _fake_emit(event_type: str, **kwargs):
        emits.append({"event_type": event_type, **kwargs})

    monkeypatch.setattr(notify_core, "emit_notification", _fake_emit)
    return emits


def _patch_cleanup_deps(monkeypatch, deleted: int) -> None:
    config = rate_limiter.config.Config
    monkeypatch.setattr(config, "keep_response_hours", lambda: 24)
    monkeypatch.setattr(config, "get_log_retention_days", lambda: 7)
    monkeypatch.setattr(config, "get_log_retention_max_entries", lambda: 5000)
    monkeypatch.setattr(config, "get_cleanup_interval_hours", lambda: 1)

    async def _no_aggregate():
        return None

    async def _cleanup_payload(_days, _max_entries=0):
        return ""

    async def _cleanup_logs(*args, **kwargs):
        return deleted

    monkeypatch.setattr(ModelClientPool, "_aggregate_hourly_stats", _no_aggregate)
    monkeypatch.setattr(ModelClientPool, "_cleanup_payload_store", _cleanup_payload)
    monkeypatch.setattr(rate_limiter.PostgresClient, "cleanup_request_logs", _cleanup_logs)


@pytest.mark.asyncio
async def test_scheduled_noop_run_is_silent(monkeypatch):
    """定时空轮（没删任何行）不发通知：按小时检测后否则每天几十条噪音。"""
    emits = _capture_emits(monkeypatch)
    _patch_cleanup_deps(monkeypatch, deleted=0)
    monkeypatch.setattr(ModelClientPool, "_last_payload_clean_at", 0.0)

    deleted = await ModelClientPool.clean_response_data("scheduled")

    assert deleted == 0
    assert emits == [], "空轮不该产生 log.cleanup_done"


@pytest.mark.asyncio
async def test_manual_noop_run_still_reports(monkeypatch):
    """手动「立即清理」即使没删数据也要回执：点按钮的人在等结果。"""
    emits = _capture_emits(monkeypatch)
    _patch_cleanup_deps(monkeypatch, deleted=0)

    deleted = await ModelClientPool.clean_response_data("manual")

    assert deleted == 0
    assert [c["event_type"] for c in emits] == ["log.cleanup_done"]
    assert emits[0]["params"]["deleted"] == 0
    assert emits[0]["dedupe_key"].startswith("log_cleanup:manual:")

@pytest.mark.asyncio
async def test_loop_ticks_and_runs_only_when_due(monkeypatch):
    """循环行为：启动先等一拍，到点跑一轮，未到点的下一拍不重复跑。"""
    import asyncio

    calls: list[str] = []
    ticks: list[float] = []

    async def _fake_clean(*args, **kwargs):
        calls.append("clean")
        return 0

    def _fake_sleep(seconds):
        ticks.append(seconds)
        if len(ticks) >= 3:
            raise asyncio.CancelledError

        async def _done():
            return None

        return _done()

    original = ModelClientPool._last_response_clean_at
    try:
        ModelClientPool._last_response_clean_at = 0.0
        monkeypatch.setattr(rate_limiter.asyncio, "sleep", _fake_sleep)
        monkeypatch.setattr(ModelClientPool, "clean_response_data", _fake_clean)
        monkeypatch.setattr(rate_limiter.config.Config, "get_cleanup_interval_hours", lambda: 1)
        with pytest.raises(asyncio.CancelledError):
            await ModelClientPool.clean_response_loop()
    finally:
        ModelClientPool._last_response_clean_at = original

    assert ticks[0] == ModelClientPool.CLEANUP_TICK_SECONDS, "启动先等一拍再首轮"
    assert calls == ["clean"], "同一间隔内只跑一轮"
    assert ticks[1] == ModelClientPool.CLEANUP_TICK_SECONDS
