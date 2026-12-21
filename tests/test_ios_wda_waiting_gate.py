"""初始化前置门禁的「等待用户完成」状态机单测（无 PG 无节点）。

覆盖 2026-11-13 开发者模式等待流：
- prepare 被拦时落 ``ios.wda_waiting``（落库而非内存——弹框/重启都不丢）；
- 对账循环 30s 自动续跑：实时清单确认开发者模式已开 → 派发 → 清标记；
- 续跑派发失败不清标记，落 5 分钟冷却（wda_waiting_next_try），不每 30s 重打；
- 没有签名绑定（用户没配过）时清标记放弃续跑（自动跑不起来，让人工入口处理）。
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from user_platform import routes_ios


@pytest.fixture(autouse=True)
def _restore_waits():
    yield


class _FakeStore:
    """builtin_tool_store 的最小替身：update_resource 写进 saved，get_resource 读 rows。"""

    def __init__(self, rows: dict[int, dict]):
        self.rows = rows
        self.saved: dict[int, dict] = {}

    async def update_resource(self, resource_id: int, patch: dict):
        self.saved.setdefault(resource_id, {}).update(patch)
        row = self.rows[resource_id]
        row.update(patch)
        return dict(row)

    async def get_resource(self, resource_id: int, *, owner_user_id=None, **_):
        return dict(self.rows[resource_id])


@pytest.mark.asyncio
async def test_resume_dispatches_and_clears_waiting(monkeypatch):
    """开发者模式已开 → 派发 prepare → 清 wda_waiting。"""
    rows = {
        60: {
            "id": 60,
            "owner_user_id": "u1",
            "ios": {
                "node_id": "n1",
                "udid": "UDID1",
                "device_id": "dev1",
                "signing_profile_id": 2,
                "wda_waiting": "developer_mode",
            },
        }
    }
    fake_store = _FakeStore(rows)
    import sys
    sys.modules["builtin_tool_store"] = fake_store
    try:
        dispatched: list[dict] = []

        async def fake_dispatch(**kwargs):
            dispatched.append(kwargs)
            return {"job_id": "wda-60-abc", "status": "accepted"}

        monkeypatch.setattr(routes_ios, "_dispatch_prepare", fake_dispatch)
        # 实时清单：开发者模式已开
        async def _dev_on(*a, **k):
            return True
        monkeypatch.setattr(routes_ios, "ios_developer_mode_enabled", _dev_on)

        resumed = await routes_ios.resume_waiting_prepare(dict(rows[60]), dict(rows[60]["ios"]))
        assert resumed is True
        assert len(dispatched) == 1
        assert dispatched[0]["resource_id"] == 60
        assert dispatched[0]["signing_profile_id"] == 2
        ios_after = fake_store.saved[60]["ios"]
        assert "wda_waiting" not in ios_after
        assert "wda_waiting_next_try" not in ios_after
    finally:
        del sys.modules["builtin_tool_store"]


@pytest.mark.asyncio
async def test_resume_skips_when_still_disabled(monkeypatch):
    """实时清单仍显示未开 → 不派发、标记保留。"""
    rows = {
        61: {
            "id": 61,
            "owner_user_id": "u1",
            "ios": {
                "node_id": "n1",
                "udid": "UDID1",
                "signing_profile_id": 2,
                "wda_waiting": "developer_mode",
            },
        }
    }
    fake_store = _FakeStore(rows)
    import sys
    sys.modules["builtin_tool_store"] = fake_store
    try:
        monkeypatch.setattr(routes_ios, "_dispatch_prepare",
                            lambda **k: pytest.fail("must not dispatch"))
        async def _dev_off(*a, **k):
            return False
        monkeypatch.setattr(routes_ios, "ios_developer_mode_enabled", _dev_off)

        assert await routes_ios.resume_waiting_prepare(dict(rows[61]), dict(rows[61]["ios"])) is False
        assert "wda_waiting" in rows[61]["ios"]  # 标记保留，下一轮再查
    finally:
        del sys.modules["builtin_tool_store"]


@pytest.mark.asyncio
async def test_resume_failure_keeps_marker_with_cooldown(monkeypatch):
    """派发失败：标记保留 + 5 分钟冷却，冷却期内不再重试。"""
    rows = {
        62: {
            "id": 62,
            "owner_user_id": "u1",
            "ios": {
                "node_id": "n1",
                "udid": "UDID1",
                "signing_profile_id": 2,
                "wda_waiting": "developer_mode",
            },
        }
    }
    fake_store = _FakeStore(rows)
    import sys
    sys.modules["builtin_tool_store"] = fake_store
    try:
        attempts: list[int] = []

        async def fail_dispatch(**kwargs):
            attempts.append(1)
            raise RuntimeError("node offline")

        monkeypatch.setattr(routes_ios, "_dispatch_prepare", fail_dispatch)
        async def _dev_on(*a, **k):
            return True
        monkeypatch.setattr(routes_ios, "ios_developer_mode_enabled", _dev_on)

        assert await routes_ios.resume_waiting_prepare(dict(rows[62]), dict(rows[62]["ios"])) is False
        assert attempts == [1]
        ios_after = rows[62]["ios"]
        assert ios_after["wda_waiting"] == "developer_mode"
        assert "wda_waiting_next_try" in ios_after

        # 冷却期内：不重试（连派发都不碰）
        before = len(attempts)
        assert await routes_ios.resume_waiting_prepare(dict(rows[62]), dict(ios_after)) is False
        assert len(attempts) == before
    finally:
        del sys.modules["builtin_tool_store"]


@pytest.mark.asyncio
async def test_resume_gives_up_without_signing_profile(monkeypatch):
    """没有签名绑定：清标记放弃（自动跑不起来），并阻止 dispatch 被调。"""
    rows = {
        63: {
            "id": 63,
            "owner_user_id": "u1",
            "ios": {
                "node_id": "n1",
                "udid": "UDID1",
                "wda_waiting": "developer_mode",
            },
        }
    }
    fake_store = _FakeStore(rows)
    import sys
    sys.modules["builtin_tool_store"] = fake_store
    try:
        monkeypatch.setattr(routes_ios, "_dispatch_prepare",
                            lambda **k: pytest.fail("must not dispatch"))

        assert await routes_ios.resume_waiting_prepare(dict(rows[63]), dict(rows[63]["ios"])) is False
        assert "wda_waiting" not in fake_store.saved[63]["ios"]
    finally:
        del sys.modules["builtin_tool_store"]


def _true() -> bool:
    return True


def _false() -> bool:
    return False


# ── prepare 门禁的落库值兜底 ─────────────────────────────────────────────────
# 实时探测（3s 预算）在手机锁屏/重启中会超时返回 None，此前放行了必然失败的
# job。现在 None 时用 inventory 落库的 developer_mode_enabled=False 兜底拦截。


@pytest.mark.asyncio
async def test_prepare_blocks_when_realtime_probe_unknown_but_persisted_false(monkeypatch):
    """实时探测未知 + 落库 False → 拦截进等待态（不派发）。"""
    rows = {
        70: {
            "id": 70,
            "owner_user_id": "u1",
            "resource_type": "device",
            "device_id": "dev1",
            "ios": {
                "node_id": "n1",
                "udid": "UDID1",
                "device_id": "dev1",
                "developer_mode_enabled": False,
            },
        }
    }
    fake_store = _FakeStore(rows)
    import sys
    sys.modules["builtin_tool_store"] = fake_store
    try:
        async def _get_resource(resource_id, *, owner_user_id=None, **_):
            return dict(rows[resource_id])
        # _owned_device / _ensure_ios_device_online / _set_wda_waiting 都走 store
        monkeypatch.setattr(fake_store, "get_resource", _get_resource)

        class _User:
            id = "u1"

        async def _dev_unknown(*a, **k):
            return None  # 实时探测超时=未知
        monkeypatch.setattr(routes_ios, "ios_developer_mode_enabled", _dev_unknown)

        async def _online(ios_info, *, action):
            return None
        # 在线门禁在函数内 from .routes_builtin_tools import，patch 源模块。
        import user_platform.routes_builtin_tools as rbt
        monkeypatch.setattr(rbt, "_ensure_ios_device_online", _online)

        dispatched = []
        async def fake_dispatch(**kwargs):
            dispatched.append(kwargs)
            return {"job_id": "wda-70-abc"}
        monkeypatch.setattr(routes_ios, "_dispatch_prepare", fake_dispatch)

        from user_platform.routes_ios import prepare_wda
        resp = await prepare_wda(70, routes_ios.WdaJobRequest(
            device_id="dev1", action="prepare", signing_profile_id=2
        ), user=_User())
        assert resp["status"] == "waiting_for_developer_mode"
        assert dispatched == []
    finally:
        del sys.modules["builtin_tool_store"]
