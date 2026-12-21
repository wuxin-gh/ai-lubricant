"""卸载重装接回（android_id → 复用旧设备行）单元测试。

只测纯逻辑（owner 过滤/enabled 过滤/标识匹配），DB 语义靠集成环境。
2026-11-14 随 builtin_tool_store.find_device_by_android_id 引入。
"""
from __future__ import annotations

import asyncio
from unittest.mock import patch

import pytest


def _resource(rid: int, owner: str, android_id: str, *, enabled: bool = True) -> dict:
    return {
        "id": rid,
        "owner_user_id": owner,
        "resource_type": "device",
        "enabled": enabled,
        "device_id": f"dev_{rid}",
        "device_info": {"android_id": android_id, "model": f"M{rid}"},
    }


@pytest.mark.asyncio
async def test_find_by_android_id_matches_same_owner():
    import builtin_tool_store as store

    rows = [_resource(61, "u1", "aaa"), _resource(62, "u2", "aaa")]
    with patch.object(store, "list_resources", return_value=rows):
        got = await store.find_device_by_android_id("u1", "aaa")
    assert got is not None and got["id"] == 61  # 同 owner 才接回


@pytest.mark.asyncio
async def test_find_skips_disabled_rows():
    import builtin_tool_store as store

    rows = [_resource(61, "u1", "aaa", enabled=False)]
    with patch.object(store, "list_resources", return_value=rows):
        got = await store.find_device_by_android_id("u1", "aaa")
    assert got is None  # 解绑过的行不复用


@pytest.mark.asyncio
async def test_find_empty_android_id_returns_none():
    import builtin_tool_store as store

    assert await store.find_device_by_android_id("u1", "") is None


@pytest.mark.asyncio
async def test_legacy_fallback_matches_by_model_when_no_android_id():
    import builtin_tool_store as store

    # 旧行无 android_id 字段（0.3.6 前数据），离线足够久 → 按 model 接回
    rows = [{
        "id": 61, "owner_user_id": "u1", "resource_type": "device", "enabled": True,
        "device_id": "dev_61", "device_info": {"model": "PLQ110"}, "last_seen_at": None,
    }]
    with patch.object(store, "list_resources", return_value=rows):
        got = await store.find_legacy_device_by_model("u1", "PLQ110")
    assert got is not None and got["id"] == 61


@pytest.mark.asyncio
async def test_legacy_fallback_skips_recently_seen():
    """同 model 但最近还在线 → 不接回（可能是另一台现役同型号手机）。"""
    import builtin_tool_store as store
    from datetime import datetime, timezone, timedelta

    rows = [{
        "id": 61, "owner_user_id": "u1", "resource_type": "device", "enabled": True,
        "device_id": "dev_61", "device_info": {"model": "PLQ110"},
        "last_seen_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }]
    with patch.object(store, "list_resources", return_value=rows):
        got = await store.find_legacy_device_by_model("u1", "PLQ110")
    assert got is None


@pytest.mark.asyncio
async def test_legacy_fallback_skips_rows_with_android_id():
    """旧行已有 android_id → 只走精确匹配路径，model fallback 不碰它。"""
    import builtin_tool_store as store

    rows = [{
        "id": 61, "owner_user_id": "u1", "resource_type": "device", "enabled": True,
        "device_id": "dev_61", "device_info": {"model": "PLQ110", "android_id": "x"},
        "last_seen_at": None,
    }]
    with patch.object(store, "list_resources", return_value=rows):
        got = await store.find_legacy_device_by_model("u1", "PLQ110")
    assert got is None


@pytest.mark.asyncio
async def test_legacy_fallback_picks_latest_id_among_multiple():
    import builtin_tool_store as store

    rows = [
        {"id": 50, "owner_user_id": "u1", "resource_type": "device", "enabled": True,
         "device_id": "dev_50", "device_info": {"model": "PLQ110"}, "last_seen_at": None},
        {"id": 61, "owner_user_id": "u1", "resource_type": "device", "enabled": True,
         "device_id": "dev_61", "device_info": {"model": "PLQ110"}, "last_seen_at": None},
    ]
    with patch.object(store, "list_resources", return_value=rows):
        got = await store.find_legacy_device_by_model("u1", "PLQ110")
    assert got is not None and got["id"] == 61
