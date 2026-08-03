"""apply_freeze_policy 冻结通知的单元测试。

覆盖 _notify_freeze 的语义：
- 仅渠道级冻结（channel / channel_model）落通知（固定时长 error，永久 critical）；
- 单账号 / 单账号模型冻结不发通知（无论固定时长还是永久，避免刷屏）；
- 同步无事件循环路径不抛异常、不调度通知（best-effort）。

冻结决策本身由 Channel.match_freeze 提供，这里 monkeypatch 它返回受控的
matched 字典，只验证 apply_freeze_policy 的通知分支，不重复覆盖策略匹配。
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from rate_limiter import AccountClient, ProviderPool
import rate_limiter


def _make_provider(provider_name: str = "custom", username: str = "acct1") -> SimpleNamespace:
    p = SimpleNamespace()
    p.PROVIDER_NAME = provider_name
    p.username = username
    p.quotas = None
    return p


def _make_pool(provider_name: str = "custom", username: str = "acct1") -> tuple[ProviderPool, AccountClient]:
    pool = ProviderPool(provider_name, object)
    client = AccountClient(_make_provider(provider_name, username), rpm_limit=0)
    pool.clients = [client]
    return pool, client


def _patch_match(pool: ProviderPool, matched: dict) -> None:
    """让渠道的冻结匹配返回受控结果。"""
    pool.channel.match_freeze = lambda **_kw: matched


def _capture_notifications(monkeypatch) -> list[dict]:
    captured: list[dict] = []

    async def _fake_upsert(data: dict):
        captured.append(data)
        return None

    monkeypatch.setattr(rate_limiter.PostgresClient, "upsert_notification", _fake_upsert)
    return captured


def test_no_loop_notify_freeze_does_not_raise_or_schedule(monkeypatch):
    """同步无事件循环：_notify_freeze 直接 return，不抛异常也不调度通知。

    ``apply_freeze_policy`` 走的 ``_freeze_account`` 本就依赖运行中的事件循环
    （无条件 ``asyncio.create_task``），生产中总在 async 路径调用；这里直接对
    ``_notify_freeze`` 施压，验证它在无 loop 时的 best-effort 守卫。
    """
    pool, _ = _make_pool()
    captured = _capture_notifications(monkeypatch)

    # 无 running loop 时应直接跳过，不抛异常。
    pool._notify_freeze("account", "acct1", None, 999, "auth", permanent=True)

    assert captured == []


@pytest.mark.asyncio
async def test_permanent_account_freeze_emits_no_notification(monkeypatch):
    """单账号永久冻结：账号级 → 不发通知（仅渠道级才通知）。"""
    pool, _ = _make_pool()
    _patch_match(pool, {"scope": "account", "seconds": 999, "permanent": True, "freeze_mode": "account_permanent"})
    captured = _capture_notifications(monkeypatch)

    pool.apply_freeze_policy("acct1", status_code=403, reason="auth")
    await asyncio.sleep(0)

    assert captured == []


@pytest.mark.asyncio
async def test_channel_permanent_freeze_emits_critical_notification(monkeypatch):
    pool, _ = _make_pool()
    _patch_match(pool, {"scope": "channel", "seconds": 999, "permanent": True, "freeze_mode": "channel_fixed"})
    captured = _capture_notifications(monkeypatch)

    pool.apply_freeze_policy("acct1", status_code=403, reason="auth")
    await asyncio.sleep(0)

    assert len(captured) == 1
    note = captured[0]
    assert note["severity"] == "critical"
    assert note["kind"] == "account"
    assert note["source"] == "freeze_policy"
    assert note["provider_name"] == "custom"
    assert note["metadata"]["permanent"] is True
    assert note["metadata"]["scope"] == "channel"


@pytest.mark.asyncio
async def test_account_model_freeze_emits_no_notification(monkeypatch):
    """单账号模型冻结：账号模型级 → 不发通知。"""
    pool, _ = _make_pool()
    _patch_match(pool, {"scope": "account_model", "seconds": 60, "permanent": False, "freeze_mode": "account_model_fixed"})
    captured = _capture_notifications(monkeypatch)

    pool.apply_freeze_policy("acct1", status_code=429, reason="rate_limit", model_id="m-1")
    await asyncio.sleep(0)

    assert captured == []


@pytest.mark.asyncio
async def test_channel_model_freeze_emits_error_notification(monkeypatch):
    pool, _ = _make_pool()
    _patch_match(pool, {"scope": "channel_model", "seconds": 60, "permanent": False, "freeze_mode": "channel_model_fixed"})
    captured = _capture_notifications(monkeypatch)

    pool.apply_freeze_policy("acct1", status_code=500, reason="server", model_id="m-1")
    await asyncio.sleep(0)

    assert len(captured) == 1
    note = captured[0]
    assert note["severity"] == "error"
    assert note["metadata"]["scope"] == "channel_model"
    assert note["account_username"] is None


@pytest.mark.asyncio
async def test_plain_account_fixed_freeze_emits_no_notification(monkeypatch):
    """普通账号固定时长冻结：非永久、非渠道级 → 不发通知。"""
    pool, _ = _make_pool()
    _patch_match(pool, {"scope": "account", "seconds": 60, "permanent": False, "freeze_mode": "fixed_duration"})
    captured = _capture_notifications(monkeypatch)

    pool.apply_freeze_policy("acct1", status_code=429, reason="rate_limit")
    await asyncio.sleep(0)

    assert captured == []
