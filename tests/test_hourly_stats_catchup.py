"""小时预聚合的调度语义。

仪表盘以 current_hour 为界：current_hour 之后实时查 request_logs，之前只读
hourly_dashboard_stats。所以“已结束但未聚合”的小时在看板上就是缺数的，
这组测试锁住两件事：补齐范围要覆盖所有这类小时，唤醒要对齐整点。
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path

from db import PostgresClient
from rate_limiter import ModelClientPool

ROOT = Path(__file__).resolve().parents[1]


def _patch_aggregate(monkeypatch, last_hour):
    """记录 aggregate_hourly_logs 收到的区间，并固定聚合表进度。"""
    calls: list[tuple[datetime, datetime]] = []

    async def fake_last_hour():
        return last_hour

    async def fake_aggregate(from_hour, to_hour):
        calls.append((from_hour, to_hour))

    monkeypatch.setattr(PostgresClient, "last_aggregated_dashboard_hour", fake_last_hour)
    monkeypatch.setattr(PostgresClient, "aggregate_hourly_logs", fake_aggregate)
    return calls


def test_catchup_covers_every_unaggregated_hour(monkeypatch):
    """漂移/停机导致落后多个小时时，一轮要把它们全部补上。

    旧实现只算 now-1h，中间被跳过的小时永不回看，看板上是永久空洞。
    """
    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    calls = _patch_aggregate(monkeypatch, now - timedelta(hours=5))

    asyncio.run(ModelClientPool._aggregate_hourly_stats())

    assert len(calls) == 1
    from_hour, to_hour = calls[0]
    # 从落后的那个小时一路补到 current_hour（不含当前小时，它走实时段）。
    assert from_hour == now - timedelta(hours=5)
    assert to_hour == now


def test_catchup_recomputes_last_aggregated_hour(monkeypatch):
    """从 max(hour) 本身重算，而不是它的下一个小时。

    启动 backfill 覆盖到启动那一刻，会把当时的当前小时写成半截数据。
    该桶跨整点后落入预聚合段，只有重算它才能补正。
    """
    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    partial_hour = now - timedelta(hours=1)
    calls = _patch_aggregate(monkeypatch, partial_hour)

    asyncio.run(ModelClientPool._aggregate_hourly_stats())

    assert calls == [(partial_hour, now)]


def test_catchup_is_bounded(monkeypatch):
    """空表/超长停机时单轮区间有上界，避免一次性大事务。"""
    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    calls = _patch_aggregate(monkeypatch, now - timedelta(days=400))

    asyncio.run(ModelClientPool._aggregate_hourly_stats())

    from_hour, _ = calls[0]
    span_hours = (now - from_hour).total_seconds() / 3600
    assert span_hours == ModelClientPool.HOURLY_AGGREGATE_MAX_CATCHUP


def test_current_hour_is_never_aggregated(monkeypatch):
    """当前小时未结束，绝不能进聚合表：它由实时段负责，重复会导致 token 翻倍。"""
    now = datetime.now(timezone.utc)
    current_hour = now.replace(minute=0, second=0, microsecond=0)
    calls = _patch_aggregate(monkeypatch, current_hour)

    asyncio.run(ModelClientPool._aggregate_hourly_stats())

    # 已聚合到当前小时时无事可做，不能把未完成的小时写进去。
    assert calls == []


def test_aggregate_failure_is_swallowed(monkeypatch):
    """单轮失败不能把后台任务打死，下一整点还要继续。"""
    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)

    async def fake_last_hour():
        return now - timedelta(hours=1)

    async def boom(from_hour, to_hour):
        raise RuntimeError("db down")

    monkeypatch.setattr(PostgresClient, "last_aggregated_dashboard_hour", fake_last_hour)
    monkeypatch.setattr(PostgresClient, "aggregate_hourly_logs", boom)

    asyncio.run(ModelClientPool._aggregate_hourly_stats())


def test_hourly_loop_aligns_to_hour_boundary():
    """唤醒必须对齐整点，不能裸 sleep(3600)。

    裸 sleep 把触发时刻锁在进程启动的分钟偏移上，于是每小时开头那段时间里，
    刚结束的小时已被看板划进预聚合段却还没聚合，表现为“最近一小时不及时”；
    且聚合耗时会让触发点累积右移，最终整小时被跳过。
    """
    source = (ROOT / "rate_limiter.py").read_text(encoding="utf-8")
    body = source[source.index("async def _hourly_stats_loop"):source.index("    async def stop(cls):")]

    assert "asyncio.sleep(3600)" not in body
    # 睡到下一个整点，而非固定时长。
    assert "next_hour" in body
    assert "(next_hour - now).total_seconds()" in body
    # 启动即跑一次：覆盖 backfill 留下的半截小时、补齐停机空档。
    assert body.index("await cls._aggregate_hourly_stats()") < body.index("while True:")
