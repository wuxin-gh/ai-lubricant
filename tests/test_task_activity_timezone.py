"""任务动态/评论时间写入口径的回归测试（纯函数，无 PG）。

背景（2026-11-23）：Tortoise ``use_tz=False`` 在 Model 实例化时把 aware
datetime 直接 ``replace(tzinfo=None)``（**不换算**），随后 asyncpg 对
timestamptz 的 naive 值按**进程本地时区**编码 —— 显式传 ``datetime.now(timezone.utc)``
反而落成 8 小时前（评论/动态「时间差 8 小时」的根因）。

修复口径（:func:`user_platform.service_task_activity.to_db_datetime`）：
写库一律转 naive 本地墙钟，落库 instant 才正确；内存值由调用方覆盖回 aware UTC
供 ``iso_utc`` 序列化。本文件把该口径钉住。

运行：``python -m pytest tests/test_task_activity_timezone.py -q``
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from user_platform.service_task_activity import (
    aware_utc_now,
    iso_utc,
    to_db_datetime,
)


def test_to_db_datetime_aware_roundtrips_same_instant() -> None:
    """aware UTC → 本地墙钟；按本地解释后必须还是同一个 instant。"""
    now_utc = datetime.now(timezone.utc)
    db_value = to_db_datetime(now_utc)
    assert db_value.tzinfo is None
    # naive 值若被 asyncpg 按本地时区解释，得到的 instant 应等于原值。
    assert db_value.astimezone(timezone.utc) == now_utc


def test_to_db_datetime_naive_treated_as_utc() -> None:
    """本域读回的 naive 值按 UTC 解释（与 iso_utc 同口径）。"""
    naive_utc = datetime(2026, 11, 23, 13, 0, 0)
    aware = naive_utc.replace(tzinfo=timezone.utc)
    assert to_db_datetime(naive_utc) == aware.astimezone().replace(tzinfo=None)


def test_to_db_datetime_none_is_now() -> None:
    before = datetime.now(timezone.utc)
    value = to_db_datetime(None)
    after = datetime.now(timezone.utc)
    assert value.tzinfo is None
    instant = value.astimezone(timezone.utc)
    assert before - timedelta(seconds=1) <= instant <= after + timedelta(seconds=1)


def test_iso_utc_marks_naive_as_utc() -> None:
    """DB 读回值（naive UTC）序列化时必须带时区，前端才不会按本地解析。"""
    assert iso_utc(datetime(2026, 11, 23, 13, 0, 0)) == "2026-11-23T13:00:00+00:00"
    assert iso_utc(datetime(2026, 11, 23, 13, 0, 0, tzinfo=timezone.utc)).startswith(
        "2026-11-23T13:00:00"
    )


def test_aware_utc_now_is_aware() -> None:
    now = aware_utc_now()
    assert now.tzinfo is not None
    assert now.utcoffset() == timedelta(0)
