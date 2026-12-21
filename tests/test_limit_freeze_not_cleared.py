"""限额触线冻结（category=limit）与成功路径解冻的边界。

背景（2026-11-23）：RPD 显示 183/100 仍在放行。根因＝限额触线时「放行本次」并给账号
打冻结，但这条请求成功后走 ``clear_runtime_freeze_on_success`` 又无条件解冻（连 Redis
冻结 key 一起清 + 跨实例广播）——等于每条触线请求给自己解冻，RPD 一天内可无限超发。

定案：限额窗口冻结（rpm/rph/rpd/tpm/tph/tpd）打 ``category="limit"``，
成功路径 / 定时探测候选 / zcode quota 对账都**不清它**；只随窗口 TTL 自然到期，
或由管理端手动解冻（clear_account_cooldown / clear_all_cooldowns 不受限制）。
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

from limits.backend import RedisLimitBackend
from limits.manager import _apply_account_freeze, _freeze_account_local_and_broadcast
from rate_limiter import AccountClient, AccountState, ModelClientPool, ProviderPool


def _make_provider(provider_name: str = "custom", username: str = "acct1") -> SimpleNamespace:
    p = SimpleNamespace()
    p.PROVIDER_NAME = provider_name
    p.username = username
    p.quotas = None
    return p


def _make_pool() -> tuple[ProviderPool, AccountClient]:
    pool = ProviderPool("custom", object)
    client = AccountClient(_make_provider(), rpm_limit=0)
    pool.clients = [client]
    return pool, client


def test_trigger_freeze_helpers_tag_limit_category():
    """两个限额冻结写入点都必须打 category=limit，否则成功路径认不出它是配额冻结。"""
    client = AccountClient(_make_provider(), rpm_limit=0)
    _freeze_account_local_and_broadcast(client, 600, "rpd 触线")
    assert client.is_frozen is True
    assert client.freeze_category == "limit"

    client2 = AccountClient(_make_provider(), rpm_limit=0)
    _apply_account_freeze(client2, 600, "tpm 触线 5/5")
    assert client2.is_frozen is True
    assert client2.freeze_category == "limit"


def test_limit_freeze_does_not_shorten_longer_error_freeze():
    """已有更长的错误冻结时，较短的限额冻结不得覆盖（只增不减 + Redis 不重写）。"""
    client = AccountClient(_make_provider(), rpm_limit=0)
    client.freeze(kind="account", seconds=7200, reason="6004 usage", category="temporary")

    _apply_account_freeze(client, 600, "tpm 触线 5/5")

    assert client.cooldown_remaining() > 7000
    assert client.freeze_category == "temporary"


def test_limit_freeze_survives_account_success():
    """触线请求成功后不得解除自己触发的限额冻结。"""
    pool, client = _make_pool()
    client.freeze(kind="account", seconds=3600, reason="rpd 触线", category="limit")

    changed = pool.clear_runtime_freeze_on_success("acct1", "m1")

    assert changed is False
    assert client.is_frozen is True
    assert client.freeze_category == "limit"
    assert client.freeze_reason() == "rpd 触线"


def test_limit_freeze_survives_checkin_style_success_without_model():
    """签到/同步额度这类不带 model_id 的成功路径同样不得清限额冻结。"""
    pool, client = _make_pool()
    client.freeze(kind="account", seconds=3600, reason="rpd 触线", category="limit")

    assert pool.clear_runtime_freeze_on_success("acct1") is False
    assert client.is_frozen is True


def test_error_freeze_still_cleared_by_success():
    """普通错误/规则冻结语义不变：成功即证明账号可达，仍然解冻。"""
    pool, client = _make_pool()
    client.set_cooldown(300, reason="freeze_policy:rate_limit")

    assert pool.clear_runtime_freeze_on_success("acct1") is True
    assert client.is_frozen is False


def test_scheduled_probe_skips_limit_frozen_account():
    """限额冻结解不了，定时探测不应把它当异常账号反复打上游。"""
    _, client = _make_pool()
    client.freeze(kind="account", seconds=3600, reason="rpd 触线", category="limit")

    assert client.state() is AccountState.FROZEN
    assert ModelClientPool._scheduled_test_is_unavailable(client.state(), client) is False

    # 普通冻结仍算异常（探测成功可解冻）
    client2 = AccountClient(_make_provider(), rpm_limit=0)
    client2.set_cooldown(300, reason="freeze_policy:rate_limit")
    assert ModelClientPool._scheduled_test_is_unavailable(client2.state(), client2) is True


def test_legacy_redis_value_maps_to_limit_category(monkeypatch):
    """旧版纯字符串 value（预占 Lua 的 reservation:* / token 窗口的 tpm）回灌为 limit。"""

    class FakeRedis:
        prefix_key = None

        def __init__(self, value):
            self.value = value

        async def get(self, key):
            return self.value

        async def ttl(self, key):
            return 1800

    monkeypatch.setattr(RedisLimitBackend, "redis", staticmethod(lambda: FakeRedis("reservation:rpd")))
    info = asyncio.run(RedisLimitBackend.get_account_cooldown_info("p1", "u1"))
    assert info is not None
    assert info["category"] == "limit"
    assert info["reason"] == "reservation:rpd"

    monkeypatch.setattr(RedisLimitBackend, "redis", staticmethod(lambda: FakeRedis("tpm")))
    info = asyncio.run(RedisLimitBackend.get_account_cooldown_info("p1", "u1"))
    assert info is not None
    assert info["category"] == "limit"

    # 普通错误冻结的旧 value 不误判
    monkeypatch.setattr(RedisLimitBackend, "redis", staticmethod(lambda: FakeRedis("freeze_policy:rate_limit")))
    info = asyncio.run(RedisLimitBackend.get_account_cooldown_info("p1", "u1"))
    assert info is not None
    assert info["category"] == ""
