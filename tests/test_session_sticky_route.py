"""会话→线路记忆（session route stickiness）的单元测试（Redis 存储版）。

背景：同一会话在多个候选线路之间反复漂移会丢掉上游 prompt cache。这里锁住
「记住会话走过的渠道+账号+模型」的语义：开了硬钉的渠道只走记忆线路，线路不可用
（不在候选）才解钉重选；未开硬钉的渠道只给评分升权；报错即退出该线路。
记忆存 Redis（跨 worker 一致），不在进程内存。
"""

import asyncio
import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest

from limits.backend import RedisLimitBackend
from rate_limiter import AccountClient, ModelClientPool
from limits.manager import begin_routing_redis_scope, end_routing_redis_scope


class FakeRedis:
    """最小内存 Redis：prefix_key=None，set/get/delete 走裸键，sadd/srem/smembers/scard 同裸键。"""

    prefix_key = None

    def __init__(self):
        self.kv: dict[str, tuple[str, float]] = {}
        self.sets: dict[str, set[str]] = {}

    def _alive(self, key):
        entry = self.kv.get(key)
        if entry is None:
            return None
        value, expire_at = entry
        if expire_at - time.time() <= 0:
            self.kv.pop(key, None)
            return None
        return value

    async def set(self, key, value, ex=None, nx=False):
        if nx and self._alive(key) is not None:
            return False
        self.kv[key] = (str(value), time.time() + (ex if ex else 10_000))
        return True

    async def get(self, key):
        return self._alive(key)

    async def delete(self, *keys):
        flat = []
        for k in keys:
            if isinstance(k, (list, tuple)):
                flat.extend(k)
            else:
                flat.append(k)
        n = 0
        for k in flat:
            if self.kv.pop(k, None) is not None:
                n += 1
            if self.sets.pop(k, None) is not None:
                n += 1
        return n

    async def sadd(self, key, members):
        s = self.sets.setdefault(key, set())
        n = 0
        for m in members:
            if str(m) not in s:
                s.add(str(m))
                n += 1
        return n

    async def srem(self, key, members):
        s = self.sets.get(key)
        if not s:
            return 0
        n = 0
        for m in members:
            if str(m) in s:
                s.discard(str(m))
                n += 1
        if not s:
            self.sets.pop(key, None)
        return n

    async def smembers(self, key):
        return set(self.sets.get(key, set()))

    async def scard(self, key):
        return len(self.sets.get(key, set()))


def _make_client(username: str) -> AccountClient:
    provider = SimpleNamespace(PROVIDER_NAME="route", username=username, quotas=None)
    return AccountClient(provider, rpm_limit=0)


def _candidate(provider_name: str, client: AccountClient, model: str = "m1") -> dict:
    return {
        "provider_name": provider_name,
        "account_client": client,
        "routed_model": model,
        "route_info": {},
    }


def _register(provider_name: str, *, stick: bool = True, channel_stick: bool = False):
    """注册一个假渠道池。

    stick 传 None 表示该渠道的 spec 不定义 allow_session_sticky_route 方法；
    传 True/False 表示定义了该方法并恒返回该值（或由 allow 回调动态判断）。"""
    class Client:
        pass
    if stick is not None:
        def allow_session_sticky_route(provider, body):
            return stick(provider, body) if callable(stick) else bool(stick)
        Client.allow_session_sticky_route = staticmethod(allow_session_sticky_route)
    Client.spec = type("Spec", (), {})
    pool = SimpleNamespace(
        client_class=Client,
        clients=[SimpleNamespace(provider=SimpleNamespace(PROVIDER_NAME=provider_name))],
        tool_client=lambda: SimpleNamespace(PROVIDER_NAME=provider_name),
    )
    ModelClientPool._provider_pools[provider_name] = pool
    return pool


@pytest.fixture
def fake_redis(monkeypatch):
    fake = FakeRedis()
    monkeypatch.setattr(RedisLimitBackend, "redis", classmethod(lambda cls: fake))
    return fake


@pytest.fixture
def scope():
    token = begin_routing_redis_scope()
    try:
        yield
    finally:
        end_routing_redis_scope(token)


@pytest.fixture(autouse=True)
def _reset():
    ModelClientPool._session_route_tasks.clear()
    ModelClientPool._session_pin.clear()
    ModelClientPool._session_affinity.clear()
    ModelClientPool._provider_pick_history.clear()
    yield
    ModelClientPool._session_route_tasks.clear()
    ModelClientPool._session_pin.clear()
    ModelClientPool._session_affinity.clear()
    ModelClientPool._provider_pick_history.clear()
    for name in ("route", "plain", "other"):
        ModelClientPool._provider_pools.pop(name, None)


async def _remember(session_id: str, provider_name: str, username: str, model_id: str, routed_model: str | None = None, upstream_model_id: str | None = None) -> None:
    await RedisLimitBackend.remember_session_route(session_id, provider_name, username, model_id, 3600, routed_model=routed_model, upstream_model_id=upstream_model_id)


@pytest.mark.asyncio
async def test_remember_and_read_route_from_redis(fake_redis):
    await _remember("sess-1", "route", "acctA", "m1")
    rec = await RedisLimitBackend.get_session_route("sess-1", "m1")
    assert rec["provider_name"] == "route"
    assert rec["username"] == "acctA"
    routes = await RedisLimitBackend.get_session_routes("sess-1")
    assert routes["m1"]["provider_name"] == "route"


@pytest.mark.asyncio
async def test_release_session_route_by_model(fake_redis):
    await _remember("sess-1", "route", "acctA", "m1")
    await _remember("sess-1", "route", "acctB", "m2")
    deleted = await RedisLimitBackend.release_session_route("sess-1", model_id="m1")
    assert deleted == 1
    routes = await RedisLimitBackend.get_session_routes("sess-1")
    assert "m1" not in routes
    assert "m2" in routes


@pytest.mark.asyncio
async def test_release_session_route_by_provider_and_username(fake_redis):
    await _remember("sess-1", "route", "acctA", "m1")
    await _remember("sess-1", "route", "acctB", "m2")
    deleted = await RedisLimitBackend.release_session_route("sess-1", provider_name="route", username="acctA")
    assert deleted == 1
    routes = await RedisLimitBackend.get_session_routes("sess-1")
    assert "m1" not in routes
    assert "m2" in routes


@pytest.mark.asyncio
async def test_clear_session_routes(fake_redis):
    await _remember("sess-1", "route", "acctA", "m1")
    await _remember("sess-1", "route", "acctB", "m2")
    deleted = await RedisLimitBackend.clear_session_routes("sess-1")
    assert deleted == 2
    assert await RedisLimitBackend.get_session_routes("sess-1") == {}


@pytest.mark.asyncio
async def test_ttl_expiry(fake_redis):
    await RedisLimitBackend.remember_session_route("sess-1", "route", "acctA", "m1", 1)
    await asyncio.sleep(1.1)
    assert await RedisLimitBackend.get_session_route("sess-1", "m1") is None


@pytest.mark.asyncio
async def test_stick_flag_from_spec_or_channel():
    _register("route", stick=True)
    assert await ModelClientPool._provider_allows_session_sticky_route("route", {}) is True
    _register("plain", stick=False)
    assert await ModelClientPool._provider_allows_session_sticky_route("plain", {}) is False
    _register("other", stick=None)
    assert await ModelClientPool._provider_allows_session_sticky_route("other", {}) is False


@pytest.mark.asyncio
async def test_group_kind_sticky_boost_none(fake_redis, scope):
    """spec 要求固定 → sticky；走过一次但不固定 → boost；无记忆 → None。"""
    _register("route", stick=True)
    await _remember("sess-1", "route", "acctA", "m1", routed_model="m1")
    await ModelClientPool._load_session_routes_into_scope("sess-1")
    assert await ModelClientPool._session_route_group_kind("sess-1", "m1", {}) == "sticky"

    _register("route", stick=False)
    assert await ModelClientPool._session_route_group_kind("sess-1", "m1", {}) == "boost"

    _register("route", stick=None)
    assert await ModelClientPool._session_route_group_kind("sess-1", "m1", {}) == "boost"

    assert await ModelClientPool._session_route_group_kind("sess-1", "m2", {}) is None
    assert await ModelClientPool._session_route_group_kind(None, "m1", {}) is None


@pytest.mark.asyncio
async def test_group_kind_passes_body_to_spec(fake_redis, scope):
    seen = {}

    def allow(provider, body):
        seen["body"] = body
        return bool(body and body.get("sticky"))

    _register("route", stick=allow)
    await _remember("sess-1", "route", "acctA", "m1", routed_model="m1")
    await ModelClientPool._load_session_routes_into_scope("sess-1")
    body = {"model": "m1", "sticky": True}
    assert await ModelClientPool._session_route_group_kind("sess-1", "m1", body) == "sticky"
    assert seen["body"] is body
    assert await ModelClientPool._session_route_group_kind("sess-1", "m1", {"sticky": False}) == "boost"


@pytest.mark.asyncio
async def test_sticky_route_contains_full_route(fake_redis, scope):
    """缓存记录的是完整路由：渠道+账号+实际路由模型。"""
    await _remember("sess-1", "route", "acctA", "m1", routed_model="member-m1", upstream_model_id="up-1")
    await ModelClientPool._load_session_routes_into_scope("sess-1")
    route = ModelClientPool._session_route_sticky_route("sess-1", "m1")
    assert route == {
        "provider_name": "route", "username": "acctA",
        "routed_model": "member-m1", "upstream_model_id": "up-1",
    }


def test_inject_session_route_candidates_appends_and_dedupes():
    base = [_candidate("route", _make_client("acctB"))]
    remembered = _candidate("route", _make_client("acctA"))
    merged = ModelClientPool._inject_session_route_candidates(base, [remembered, _candidate("route", _make_client("acctB"))])
    assert [c["account_client"].username for c in merged] == ["acctB", "acctA"]


@pytest.mark.asyncio
async def test_select_first_takes_first_candidate():
    first = _candidate("route", _make_client("acctA"))
    assert await ModelClientPool._select_first([first], None, None) is first
    assert await ModelClientPool._select_first([], None, None) is None

@pytest.mark.asyncio
async def test_entry_admits_session_route():
    rec = {"provider_name": "route", "username": "acctA"}
    assert ModelClientPool._entry_admits_session_route({"provider": "route", "accounts": []}, rec) is True
    assert ModelClientPool._entry_admits_session_route({"provider": "route", "accounts": ["acctA"]}, rec) is True
    assert ModelClientPool._entry_admits_session_route({"provider": "route", "accounts": ["acctB"]}, rec) is False
    assert ModelClientPool._entry_admits_session_route({"provider": "other"}, rec) is False
    assert ModelClientPool._entry_admits_session_route({"provider": "route"}, None) is False


@pytest.mark.asyncio
async def test_record_success_uses_session_route_model_key(fake_redis, scope):
    """备份组/方案降级时按原始请求模型记线路，而不是派生组名。"""
    ModelClientPool.record_account_success(
        "route", "acctA", "g1#scheme:1", session_id="sess-1",
        session_route_model="g1")
    await asyncio.gather(*list(ModelClientPool._session_route_tasks))
    assert await RedisLimitBackend.get_session_route("sess-1", "g1") is not None
    assert await RedisLimitBackend.get_session_route("sess-1", "g1#scheme:1") is None


@pytest.mark.asyncio
async def test_soft_factor_boosts_only_remembered_route(fake_redis, scope):
    _register("plain", stick=False)
    await _remember("sess-1", "plain", "acctA", "m1", routed_model="m1")
    await ModelClientPool._load_session_routes_into_scope("sess-1")
    assert ModelClientPool._session_route_factor("sess-1", "plain", _make_client("acctA"), "m1") == ModelClientPool.SESSION_ROUTE_FACTOR
    assert ModelClientPool._session_route_factor("sess-1", "plain", _make_client("acctB"), "m1") == 1.0
    assert ModelClientPool._session_route_factor("sess-1", "plain", _make_client("acctA"), "m2") == 1.0
    assert ModelClientPool._session_route_factor(None, "plain", _make_client("acctA"), "m1") == 1.0


@pytest.mark.asyncio
async def test_avoid_last_provider_keeps_remembered_route(fake_redis, scope):
    _register("route")
    await _remember("sess-1", "route", "acctA", "m1")
    await ModelClientPool._load_session_routes_into_scope("sess-1")
    ModelClientPool._provider_pick_history = [(time.time(), "route")]
    candidates = [
        _candidate("route", _make_client("acctA")),
        _candidate("other", _make_client("acctC")),
    ]
    assert len(ModelClientPool._avoid_last_provider(candidates, "sess-1")) == 2
    assert len(ModelClientPool._avoid_last_provider(candidates, None)) == 1


@pytest.mark.asyncio
async def test_models_do_not_overwrite_each_other(fake_redis):
    await _remember("sess-1", "route", "acctA", "m1")
    await _remember("sess-1", "other", "acctB", "m2")
    routes = await RedisLimitBackend.get_session_routes("sess-1")
    assert routes["m1"]["provider_name"] == "route"
    assert routes["m2"]["provider_name"] == "other"


@pytest.mark.asyncio
async def test_remember_schedules_redis_write_on_success(fake_redis, scope):
    _register("route")
    ModelClientPool.record_session_success("sess-1", "route", "acctA", "m1")
    await asyncio.gather(*list(ModelClientPool._session_route_tasks))
    rec = await RedisLimitBackend.get_session_route("sess-1", "m1")
    assert rec is not None and rec["provider_name"] == "route"


@pytest.mark.asyncio
async def test_release_on_failure_clears_redis(fake_redis, scope):
    _register("route")
    await _remember("sess-1", "route", "acctA", "m1")
    await ModelClientPool._load_session_routes_into_scope("sess-1")
    ModelClientPool.release_session_route("sess-1", "route", model_id="m1", username="acctA")
    await asyncio.gather(*list(ModelClientPool._session_route_tasks))
    assert await RedisLimitBackend.get_session_route("sess-1", "m1") is None


@pytest.mark.asyncio
async def test_clear_session_route_cache_entry(fake_redis, scope):
    _register("route")
    await _remember("sess-1", "route", "acctA", "m1")
    await ModelClientPool._load_session_routes_into_scope("sess-1")
    assert ModelClientPool._session_route_record("sess-1", "m1") is not None
    ModelClientPool.clear_session_route_cache("sess-1")
    assert ModelClientPool._session_route_record("sess-1", "m1") is None
    await asyncio.gather(*list(ModelClientPool._session_route_tasks))
    assert await RedisLimitBackend.get_session_routes("sess-1") == {}


@pytest.mark.asyncio
async def test_prepare_and_reserve_no_longer_pins_route(fake_redis, scope, monkeypatch):
    """线路处理已上移到策略分组层：prepare 不再按记忆线路裁剪候选。"""
    _register("route")
    await _remember("sess-1", "route", "acctA", "m1")
    seen = {}

    async def _fake_select(cands, *args, **kwargs):
        seen["cands"] = cands
        return None

    monkeypatch.setattr(ModelClientPool, "_select_and_reserve_candidates", staticmethod(_fake_select))
    await ModelClientPool._prepare_and_reserve(
        [_candidate("route", _make_client("acctA")), _candidate("route", _make_client("acctB"))],
        select_fn=lambda *a, **k: None, request_protocol=None, strategy="intelligent",
        volume_factor=0.0, messages=None, session_id="sess-1", reasons={},
        candidate_started=time.monotonic(),
    )
    assert [c["account_client"].username for c in seen["cands"]] == ["acctA", "acctB"]


@pytest.mark.asyncio
async def test_session_age_is_owned_by_spec(fake_redis, scope):
    """框架不额外检查或记录首见时间；是否固定完全由 spec 的 allow_session_sticky_route 决定。"""
    calls = []

    def allow(provider, body):
        calls.append(body)
        return body["allow_pin"]

    _register("route", stick=allow)
    await _remember("sess-1", "route", "acctA", "m1", routed_model="m1")
    await ModelClientPool._load_session_routes_into_scope("sess-1")
    keys_before = set(fake_redis.kv)
    body = {"created_at": time.time() - 365 * 86400, "allow_pin": True}
    assert await ModelClientPool._session_route_group_kind("sess-1", "m1", body) == "sticky"
    assert calls == [body]
    assert await ModelClientPool._session_route_group_kind("sess-1", "m1", {"allow_pin": False}) == "boost"
    assert set(fake_redis.kv) == keys_before
