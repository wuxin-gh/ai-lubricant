import asyncio
import contextvars
import time
from types import SimpleNamespace

import pytest

from limits.backend import RedisLimitBackend
from limits.manager import LimitManager, begin_routing_redis_scope, end_routing_redis_scope
from limits.rules import LimitLease, LimitSubject
from rate_limiter import AccountClient


class _Provider:
    PROVIDER_NAME = "p1"
    username = "u1"
    quotas = None

    def __init__(self):
        self.limits = SimpleNamespace()

    async def reserve_limits_with_decision(self, model_id, messages, context=None):
        return await LimitManager.acquire_account(context["account_client"], model_id, messages)

    async def reserve_limits(self, model_id, messages, context=None):
        result = await self.reserve_limits_with_decision(model_id, messages, context)
        return result.lease

    async def record_message(self, model_id, messages):
        return None

    async def check_message(self, model_id, messages):
        return True

    async def check_limits(self, model_id=None, messages=None, context=None):
        return SimpleNamespace(allowed=True)

    def is_init(self):
        return True


@pytest.mark.asyncio
async def test_account_lock_does_not_wrap_redis_wait(monkeypatch):
    entered = asyncio.Event()
    finish = asyncio.Event()

    async def _slow_reserve(cls, *args, **kwargs):
        entered.set()
        await finish.wait()
        return {"allowed": True, "reason": "", "ttl": 0, "rpm": 0, "rpd": 0}

    monkeypatch.setattr(RedisLimitBackend, "reserve_account_limits", classmethod(_slow_reserve))
    account = AccountClient(_Provider(), rpm_limit=1)

    reserve_task = asyncio.create_task(account.reserve("m1", []))
    await entered.wait()
    async with asyncio.timeout(0.05):
        async with account._lock:
            assert account._in_flight == 0
    finish.set()
    assert await reserve_task is True
    await account.release()


@pytest.mark.asyncio
async def test_local_fallback_registration_is_atomic(monkeypatch):
    async def _redis_unavailable(cls, *args, **kwargs):
        return None

    monkeypatch.setattr(RedisLimitBackend, "reserve_account_limits", classmethod(_redis_unavailable))
    account = AccountClient(_Provider(), rpm_limit=1, concurrent_limit=0)

    results = await asyncio.gather(*(account.reserve("m1", []) for _ in range(20)))
    assert all(results)
    assert account._in_flight == 20


@pytest.mark.asyncio
async def test_release_uses_context_lease_id_not_completion_order(monkeypatch):
    seq = 0
    released = []

    async def _reserve(cls, account_client, model_id, messages=None, now=None, *, is_test=False):
        nonlocal seq
        seq += 1
        lease = LimitLease(LimitSubject(provider="p1", account="u1", model=model_id), f"lease-{seq}", concurrency_acquired=True)
        return SimpleNamespace(lease=lease, decision=SimpleNamespace(allowed=True), allowed=True)

    async def _release(cls, lease):
        released.append(lease.lease_id)

    monkeypatch.setattr(LimitManager, "acquire_account", classmethod(_reserve))
    monkeypatch.setattr(LimitManager, "release_account_lease", classmethod(_release))
    account = AccountClient(_Provider(), rpm_limit=0, concurrent_limit=10)
    first_ready = asyncio.Event()
    second_done = asyncio.Event()

    async def first():
        assert await account.reserve("m1", [])
        first_ready.set()
        await second_done.wait()
        await account.release()

    async def second():
        await first_ready.wait()
        assert await account.reserve("m1", [])
        await account.release()
        second_done.set()

    await asyncio.gather(first(), second())
    assert released == ["lease-2", "lease-1"]
    assert account._limit_leases == {}
    assert account._in_flight == 0


@pytest.mark.asyncio
async def test_reservation_rechecks_configured_frozen_state_after_candidate_collection():
    account = AccountClient(_Provider(), rpm_limit=0, concurrent_limit=0, is_frozen=False)
    # 模拟候选收集完成后、真正 reserve 前管理员冻结账号。
    account.is_frozen = True

    result = await account.reserve_with_decision("m1", [])

    assert result.allowed is False
    assert result.decision.reason == "account_frozen"
    assert account._in_flight == 0


@pytest.mark.asyncio
async def test_concurrency_redis_uncertainty_fails_closed(monkeypatch):
    async def _uncertain(cls, *args, **kwargs):
        return None

    async def _release(cls, *args, **kwargs):
        return False

    monkeypatch.setattr(RedisLimitBackend, "reserve_account_limits", classmethod(_uncertain))
    monkeypatch.setattr(RedisLimitBackend, "release_account_reservation", classmethod(_release))
    account = AccountClient(_Provider(), rpm_limit=0, concurrent_limit=1)
    assert await account.reserve("m1", []) is False
    assert account._in_flight == 0
    await LimitManager.shutdown()


@pytest.mark.asyncio
async def test_reservation_uncertainty_skips_later_concurrency_waits(monkeypatch):
    calls = 0

    async def _uncertain(cls, *args, **kwargs):
        nonlocal calls
        calls += 1
        return None

    async def _release(cls, *args, **kwargs):
        return True

    monkeypatch.setattr(RedisLimitBackend, "reserve_account_limits", classmethod(_uncertain))
    monkeypatch.setattr(RedisLimitBackend, "release_account_reservation", classmethod(_release))
    account = AccountClient(_Provider(), rpm_limit=0, concurrent_limit=1)
    token = begin_routing_redis_scope()
    try:
        first = await account.reserve_with_decision("m1", [])
        second = await account.reserve_with_decision("m1", [])
        assert first.decision.reason == "redis_uncertain"
        assert second.decision.reason == "redis_uncertain"
        assert second.decision.details["skipped"] is True
        assert calls == 1
    finally:
        end_routing_redis_scope(token)
        await LimitManager.shutdown()


@pytest.mark.asyncio
async def test_confirmed_concurrency_lease_is_renewed_and_released(monkeypatch):
    renewed = asyncio.Event()
    released = []

    async def _reserve(cls, *args, **kwargs):
        return {
            "allowed": True,
            "reason": "",
            "ttl": 0,
            "rpm": 0,
            "rpd": 0,
            "concurrent_used": 0,
            "lease_expires_at": time.time() + 1,
        }

    async def _renew(cls, account_key, lease_id, ttl_seconds):
        renewed.set()
        return time.time() + ttl_seconds

    async def _release(cls, account_key, lease_id):
        released.append(lease_id)
        return True

    monkeypatch.setattr(RedisLimitBackend, "reserve_account_limits", classmethod(_reserve))
    monkeypatch.setattr(RedisLimitBackend, "renew_account_reservation", classmethod(_renew))
    monkeypatch.setattr(RedisLimitBackend, "release_account_reservation", classmethod(_release))
    monkeypatch.setattr(LimitManager, "CONCURRENCY_LEASE_SECONDS", 0.03)

    account = AccountClient(_Provider(), rpm_limit=0, concurrent_limit=1)
    assert await account.reserve("m1", []) is True
    await asyncio.wait_for(renewed.wait(), timeout=0.2)
    await account.release()

    assert len(released) == 1
    assert LimitManager._active_leases == {}
    await LimitManager.shutdown()


def test_atomic_account_lua_checks_freeze_before_increment(monkeypatch):
    captured = {}

    class FakeRedis:
        prefix_key = "test"

        async def eval(self, script, keys=None, args=None):
            captured["script"] = script
            captured["key_count"] = len(keys or [])
            captured["args"] = args
            return [0, "frozen", 32, 0, 0]

    monkeypatch.setattr(RedisLimitBackend, "redis", staticmethod(lambda: FakeRedis()))
    result = asyncio.run(RedisLimitBackend.reserve_account_limits(
        "account:p1:u1", "lease-1",
        freeze_key="limit:cooldown:p1:u1",
        model_freeze_key="limit:model-tpm-freeze:m1",
        account_model_freeze_key="limit:cooldown:p1:u1:model:m1",
        concurrent_limit=2, rpm_limit=3, rpd_limit=10,
    ))

    script = captured["script"]
    assert script.index("TTL', KEYS[4]") < script.index("INCR', KEYS[2]")
    assert script.index("TTL', KEYS[5]") < script.index("INCR', KEYS[2]")
    assert captured["key_count"] == 6
    assert result == {
        "allowed": False,
        "reason": "frozen",
        "ttl": 32,
        "retry_after": 0,
        "rpm": 0,
        "rpd": 0,
        "concurrent_used": 0,
        "lease_expires_at": 0,
    }


def test_tpm_lua_writes_freeze_before_return(monkeypatch):
    captured = {}

    class FakeRedis:
        prefix_key = "test"

        async def eval(self, script, keys=None, args=None):
            captured["script"] = script
            return [100, 40, 200, 40]

    monkeypatch.setattr(RedisLimitBackend, "redis", staticmethod(lambda: FakeRedis()))
    result = asyncio.run(RedisLimitBackend.record_tpm_and_freeze(
        account_key="account:p1:u1", model_id="m1", tokens=50, ttl_seconds=60,
        account_limit=100, model_limit=200,
        account_freeze_key="limit:cooldown:p1:u1",
        model_freeze_key="limit:model-tpm-freeze:m1",
    ))

    assert "redis.call('SET', KEYS[3], 'tpm', 'EX', account_ttl)" in captured["script"]
    assert "redis.call('SET', KEYS[4], 'tpm', 'EX', model_ttl)" in captured["script"]
    assert result["account_used"] == 100
    assert result["model_used"] == 200
