import asyncio
import time
from types import SimpleNamespace

import pytest

import config
from limits.backend import RedisLimitBackend
from limits.manager import LimitManager
from rate_limiter import ModelClientPool
import runtime_handlers
import runtime_sync


@pytest.fixture(autouse=True)
def _reset_model_tpm_state():
    ModelClientPool._model_tpm_cooldowns.clear()
    yield
    ModelClientPool._model_tpm_cooldowns.clear()


@pytest.mark.asyncio
async def test_model_tpm_selection_is_memory_only(monkeypatch):
    async def _redis_must_not_run(*args, **kwargs):
        raise AssertionError("selection must not query Redis")

    monkeypatch.setattr(RedisLimitBackend, "get_window", classmethod(_redis_must_not_run))
    monkeypatch.setattr(RedisLimitBackend, "sum_events", classmethod(_redis_must_not_run), raising=False)

    assert await ModelClientPool._model_tpm_available("p1", "m1") is True
    ModelClientPool._model_tpm_cooldowns["p1:m1"] = time.time() + 30
    assert await ModelClientPool._model_tpm_available("p1", "m1") is False
    # 渠道隔离：p1 的模型冷却不影响 p2 对同一模型的供给
    assert await ModelClientPool._model_tpm_available("p2", "m1") is True


@pytest.mark.asyncio
async def test_model_tpm_record_uses_fixed_window_backend(monkeypatch):
    calls = []

    async def _record(cls, provider_name, model_id, tokens, ttl_seconds=60):
        calls.append((provider_name, model_id, tokens, ttl_seconds))
        return 120, 41

    monkeypatch.setattr(RedisLimitBackend, "record_model_tpm_window", classmethod(_record))
    result = await LimitManager.record_model_tokens("p1", "m1", 25)

    assert result == (120, 41)
    assert calls == [("p1", "m1", 25, 60)]


@pytest.mark.asyncio
async def test_record_token_usage_freezes_model_and_broadcasts(monkeypatch):
    pool = SimpleNamespace(clients=[])
    monkeypatch.setattr(ModelClientPool, "_provider_pools", {"p1": pool})
    monkeypatch.setattr(ModelClientPool, "_model_tpm_limit", classmethod(lambda cls, provider, model: 100))

    async def _record(cls, provider_name, model_id, tokens):
        return 125, 37

    published = []

    async def _publish(event_type, name=None, version=None, extra=None):
        published.append((event_type, name, extra))

    monkeypatch.setattr(LimitManager, "record_model_tokens", classmethod(_record))
    monkeypatch.setattr(runtime_sync, "publish", _publish)

    await ModelClientPool.record_token_usage("m1", "p1", "u1", 25)
    await asyncio.sleep(0)

    assert ModelClientPool._model_tpm_cooldowns["p1:m1"] > time.time() + 30
    assert published[0][0] == runtime_sync.EVENT_COOLDOWN
    assert published[0][1] == "model-tpm:p1:m1"
    assert published[0][2]["scope"] == "model_tpm"
    assert published[0][2]["provider"] == "p1"
    assert published[0][2]["model_id"] == "m1"
    assert published[0][2]["used"] == 125


@pytest.mark.asyncio
async def test_model_tpm_pubsub_event_updates_memory(monkeypatch):
    until = time.time() + 45

    async def _until(cls, provider_name, model_id):
        assert (provider_name, model_id) == ("p1", "m1")
        return until

    monkeypatch.setattr(RedisLimitBackend, "get_model_tpm_cooldown_until", classmethod(_until))
    await runtime_handlers._on_cooldown_event(
        "model-tpm:p1:m1",
        {"extra": {"scope": "model_tpm", "provider": "p1", "model_id": "m1", "until": until}},
    )
    assert ModelClientPool._model_tpm_cooldowns["p1:m1"] == until


@pytest.mark.asyncio
async def test_model_tpm_pubsub_event_without_provider_is_ignored():
    await runtime_handlers._on_cooldown_event(
        "model-tpm:m1",
        {"extra": {"scope": "model_tpm", "model_id": "m1", "until": time.time() + 45}},
    )
    assert ModelClientPool._model_tpm_cooldowns == {}


@pytest.mark.asyncio
async def test_restore_model_tpm_cooldown_uses_freeze_keys(monkeypatch):
    async def _freezes(cls, *, strict=False):
        return [("p1", "m1", 25), ("p2", "m2", 30)]

    monkeypatch.setattr(RedisLimitBackend, "list_model_tpm_freezes", classmethod(_freezes))

    await ModelClientPool.restore_model_tpm_cooldowns()

    assert ModelClientPool._is_model_tpm_cooling("p1", "m1")
    assert ModelClientPool._is_model_tpm_cooling("p2", "m2")
    assert not ModelClientPool._is_model_tpm_cooling("p1", "m2")


@pytest.mark.asyncio
async def test_restore_model_tpm_replace_drops_stale_and_keeps_live(monkeypatch):
    """replace=True（60s 对账）：Redis 权威整表重建——过期/已清的镜像条目被丢弃。"""
    async def _freezes(cls, *, strict=False):
        assert strict is True
        return [("p1", "m1", 25)]

    monkeypatch.setattr(RedisLimitBackend, "list_model_tpm_freezes", classmethod(_freezes))
    ModelClientPool._model_tpm_cooldowns = {
        ModelClientPool._model_tpm_mirror_key("p1", "gone"): time.time() + 999,
    }

    await ModelClientPool.restore_model_tpm_cooldowns(replace=True)

    assert ModelClientPool._is_model_tpm_cooling("p1", "m1")
    assert not ModelClientPool._is_model_tpm_cooling("p1", "gone")
    ModelClientPool._model_tpm_cooldowns = {}


@pytest.mark.asyncio
async def test_restore_model_tpm_replace_aborts_on_scan_failure(monkeypatch):
    """扫描失败必须上抛而不是返回 []：否则整表替换会把所有活冻结误清。"""
    async def _boom(cls, *, strict=False):
        if strict:
            raise RuntimeError("redis blip")
        return []

    monkeypatch.setattr(RedisLimitBackend, "list_model_tpm_freezes", classmethod(_boom))
    ModelClientPool._model_tpm_cooldowns = {
        ModelClientPool._model_tpm_mirror_key("p1", "live"): time.time() + 999,
    }

    with pytest.raises(RuntimeError):
        await ModelClientPool.restore_model_tpm_cooldowns(replace=True)
    assert ModelClientPool._is_model_tpm_cooling("p1", "live"), "扫描失败不得清空镜像"
    ModelClientPool._model_tpm_cooldowns = {}


@pytest.mark.asyncio
async def test_model_tpm_lua_window_is_atomic_under_concurrency(monkeypatch):
    class FakeRedis:
        prefix_key = "test"

        def __init__(self):
            self.value = 0
            self.ttl = None
            self.expire_calls = 0
            self.lock = asyncio.Lock()

        async def eval(self, script, keys=None, args=None):
            assert "INCRBY" in script
            key = keys[0]
            amount, ttl_seconds = args
            async with self.lock:
                await asyncio.sleep(0)
                self.value += int(amount)
                if self.value == int(amount):
                    self.ttl = int(ttl_seconds)
                    self.expire_calls += 1
                return [self.value, self.ttl]

    redis = FakeRedis()
    monkeypatch.setattr(RedisLimitBackend, "redis", staticmethod(lambda: redis))

    results = await asyncio.gather(*(
        RedisLimitBackend.record_model_tpm_window("p1", "m1", 7, 60)
        for _ in range(100)
    ))

    assert redis.value == 700
    assert redis.expire_calls == 1
    assert sorted(value for value, _ in results) == list(range(7, 701, 7))
    assert {ttl for _, ttl in results} == {60}


def test_get_providers_snapshot_reads_underlying_store_cache(monkeypatch):
    snapshot = {"p1": {"rate_limit": {}}}
    monkeypatch.setattr(config.CONFIG_STORE.store, "_providers_cache", snapshot)
    assert config.Config.get_providers_snapshot() is snapshot


@pytest.mark.asyncio
async def test_get_providers_uses_memory_cache_without_database(monkeypatch):
    snapshot = {"p1": {"rate_limit": {}}}
    monkeypatch.setattr(config.CONFIG_STORE.store, "_providers_cache", snapshot)

    async def _must_not_reload():
        raise AssertionError("warm provider cache must not reload PostgreSQL")

    monkeypatch.setattr(config.CONFIG_STORE, "list_providers_async", _must_not_reload)
    assert await config.Config.get_providers() is snapshot


def test_model_tpm_limit_reads_memory_snapshots(monkeypatch):
    monkeypatch.setattr(config.CONFIG_STORE.store, "_providers_cache", {
        "p1": {"rate_limit": {"tpm_per_model": 100}},
        "p2": {"rate_limit": {"tpm_per_model": 200}},
    })
    monkeypatch.setattr(
        "rate_limiter.get_effective_provider_policy_sync",
        lambda provider: {"model_tpm": 150 if provider == "p1" else 0},
    )

    # 每渠道各取各的限额（渠道「限流策略」·每模型 TPM），不再跨渠道取 max：
    # p1 用策略值 150，p2 策略为 0 回落渠道档 200，p3 完全未配置 = 0。
    assert ModelClientPool._model_tpm_limit("p1", "m1") == 150
    assert ModelClientPool._model_tpm_limit("p2", "m1") == 200
    assert ModelClientPool._model_tpm_limit("p3", "m1") == 0
