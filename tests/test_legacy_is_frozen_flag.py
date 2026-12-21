"""旧版 is_frozen 僵尸种子：不再播种、不再以空原因落地永久冻结。

背景：DB provider_accounts.account->>'is_frozen' 是旧版永久冻结的状态位，当前版本
没有任何写入路径会把它置 True（永久冻结只走 _apply_permanent_freeze，明确不写 DB）。
但建池仍把它当种子（AccountClient(is_frozen=True)）→ 桶里 until=None 且 reason 为空，
管理端显示「账号（无原因）（永久）」、选路永远拦该账号，每次重启/重建池复发。

定案（2026-12-16）：
1. 建池不再从 DB is_frozen 播种永久冻结；运行期冻结真相 = 内存桶 + Redis 回灌。
2. 遗留标记由 admin._purge_legacy_account_frozen_flags 清理（Redis 无冻结键时才清）。
3. 永久冻结必须有原因：回灌/事件/直接调用遇到空原因时补「历史永久冻结（无原因记录）」。
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from limits.backend import RedisLimitBackend
from rate_limiter import (
    LEGACY_PERMANENT_FREEZE_REASON,
    AccountClient,
    ProviderPool,
)


def _make_provider(provider_name: str = "p1", username: str = "u1") -> SimpleNamespace:
    p = SimpleNamespace()
    p.PROVIDER_NAME = provider_name
    p.username = username
    p.quotas = None
    return p


class _StubProviderClass:
    """ProviderPool.add_accounts 需要的最小 provider 类。"""

    USES_ACCOUNT_RPM = True

    def __init__(self, **kwargs):
        self.PROVIDER_NAME = str(kwargs.get("provider_name") or "p1")
        self.username = str(kwargs.get("username") or "")
        self._channel = None
        self.quotas = None

    def attach_channel(self, channel) -> None:
        self._channel = channel

    def is_init(self) -> bool:
        return True


def test_add_accounts_does_not_seed_permanent_freeze_from_db_flag():
    """建池不再把 DB is_frozen=True 当永久冻结种子（旧行为会得到无原因永久冻结）。"""
    pool = ProviderPool("p1", _StubProviderClass)
    pool.add_accounts([{"username": "u1", "is_frozen": True}], 0, {"provider_name": "p1"})

    client = pool.clients[0]
    assert client.is_frozen is False
    assert client.freeze_reason == ""


def test_direct_constructor_is_frozen_still_permanent_but_with_reason():
    """构造参数保留兼容语义，但永久冻结必须带原因（不再出现「无原因」）。"""
    client = AccountClient(_make_provider(), rpm_limit=0, is_frozen=True)
    assert client.is_frozen is True
    assert client.freeze_reason == LEGACY_PERMANENT_FREEZE_REASON


def test_permanent_freeze_without_reason_gets_fallback_reason():
    client = AccountClient(_make_provider(), rpm_limit=0)
    assert client.freeze(kind="account", seconds=None, reason="") is True
    assert client.is_frozen is True
    assert client.freeze_reason == LEGACY_PERMANENT_FREEZE_REASON


def test_restore_cooldowns_fills_reason_for_empty_permanent_key(monkeypatch):
    """Redis 里「无 TTL + 空 value」的历史键回灌后必须带原因，而不是空原因永久冻结。"""
    pool = ProviderPool("p1", object)
    client = AccountClient(_make_provider(), rpm_limit=0)
    pool.clients = [client]

    async def fake_info(provider, username):
        return {"until": None, "remaining": None, "reason": "", "permanent": True}

    async def fake_auth(provider, username):
        return None

    async def fake_models(provider):
        return {}

    monkeypatch.setattr(RedisLimitBackend, "get_account_cooldown_info", fake_info)
    monkeypatch.setattr(RedisLimitBackend, "get_account_auth_state", fake_auth)
    monkeypatch.setattr(RedisLimitBackend, "batch_get_provider_model_cooldowns", fake_models)

    asyncio.run(pool.restore_cooldowns())

    assert client.is_frozen is True
    assert client.freeze_reason == LEGACY_PERMANENT_FREEZE_REASON


def test_purge_legacy_flag_clears_row_without_redis_key(monkeypatch):
    """DB is_frozen=True 且 Redis 无冻结键 → 回写 False（旧版僵尸种子）。"""
    admin = pytest.importorskip("admin")
    persisted = []

    async def fake_info(provider, username):
        return None

    async def fake_persist(name, account):
        persisted.append((name, dict(account)))

    monkeypatch.setattr(admin.RedisLimitBackend, "get_account_cooldown_info", fake_info)
    monkeypatch.setattr(admin, "_persist_account", fake_persist)

    cfg = {"accounts": [{"username": "u1", "is_frozen": True}, {"username": "u2"}]}
    cleared = asyncio.run(admin._purge_legacy_account_frozen_flags("p1", cfg))

    assert cleared == 1
    assert len(persisted) == 1
    assert persisted[0][0] == "p1"
    assert persisted[0][1]["is_frozen"] is False
    assert cfg["accounts"][0]["is_frozen"] is True  # 不清入参对象，只落库修正


def test_purge_keeps_flag_when_redis_key_exists(monkeypatch):
    """Redis 有真实冻结记录时不动标记：冻结由 restore_cooldowns 按真实原因恢复。"""
    admin = pytest.importorskip("admin")

    async def fake_info(provider, username):
        return {"until": None, "remaining": None, "reason": "真原因", "permanent": True}

    async def fake_persist(name, account):
        raise AssertionError("不应回写")

    monkeypatch.setattr(admin.RedisLimitBackend, "get_account_cooldown_info", fake_info)
    monkeypatch.setattr(admin, "_persist_account", fake_persist)

    cfg = {"accounts": [{"username": "u1", "is_frozen": True}]}
    assert asyncio.run(admin._purge_legacy_account_frozen_flags("p1", cfg)) == 0
