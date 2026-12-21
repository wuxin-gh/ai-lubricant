"""供应商运行态跨进程同步：控制面拆分与四个同步缺口的回归测试。

覆盖：
1. 控制面路由拆分：供应商/模型域路径归控制面，登录/通知等页留在 main。
2. 事件/对账的「是否需要整体重建池」判定：
   - 本进程没有池（新建渠道）→ missing
   - 代码渠道源码变了（sha1 与 code_loader 缓存不一致）→ code
   - 普通配置变更 → 不重建，只就地刷配置桶
3. 限流策略事件 handler 会清缓存并回源应用到运行池。
"""
from __future__ import annotations

import hashlib

import pytest

import runtime_handlers


def _code_cfg(code: str) -> dict:
    return {"builtin_type": "code", "code": code, "accounts": [], "rate_limit": {}}


def _custom_cfg() -> dict:
    return {"builtin_type": "", "code": "", "accounts": [], "rate_limit": {}}


class _FakePool:
    def __init__(self):
        self.channel = object()
        self.clients = []


@pytest.fixture()
def fake_pool(monkeypatch):
    """替换 ModelClientPool.get_provider_pool / code_loader 缓存。"""
    from rate_limiter import ModelClientPool
    from providers import code_loader

    pools: dict[str, _FakePool] = {}
    monkeypatch.setattr(ModelClientPool, "get_provider_pool", staticmethod(lambda name: pools.get(name)))
    monkeypatch.setattr(code_loader, "_CLASS_CACHE", {})
    return pools, code_loader


# ── 1. 控制面路由拆分 ────────────────────────────────────────────────────

def test_provider_domain_path_matching():
    from control_plane import is_provider_domain_path

    assert is_provider_domain_path("/admin/providers")
    assert is_provider_domain_path("/admin/providers/x/accounts/import-file")
    assert is_provider_domain_path("/admin/config/providers/x")
    assert is_provider_domain_path("/admin/custom-providers")
    assert is_provider_domain_path("/admin/accounts/u/daily-usage")
    assert is_provider_domain_path("/admin/model-metadata/x")
    # 页面（SPA）与其它管理域留在 main
    assert not is_provider_domain_path("/admin/provider/x")
    assert not is_provider_domain_path("/admin/login")
    assert not is_provider_domain_path("/admin/notifications")
    assert not is_provider_domain_path("/admin/chat/conversations")
    # 仅前缀相近不算命中
    assert not is_provider_domain_path("/admin/providers-x")


def test_split_admin_router_keeps_pages_on_main():
    from fastapi import APIRouter
    from control_plane import drop_provider_routes, keep_provider_routes_only

    r = APIRouter(prefix="/admin")
    for path in ("/providers", "/providers/{name}", "/login", "/notifications"):
        r.add_api_route(path, (lambda: None), methods=["GET"])

    from fastapi import FastAPI

    main_app = FastAPI()
    main_app.include_router(r)
    dropped = drop_provider_routes(main_app)
    assert dropped == 2
    left = {route.path for route in main_app.router.routes if getattr(route, "path", "").startswith("/admin")}
    assert left == {"/admin/login", "/admin/notifications"}

    control_app = FastAPI()
    control_app.include_router(r)
    kept = keep_provider_routes_only(control_app)
    assert kept == 2
    kept_paths = {route.path for route in control_app.router.routes}
    assert kept_paths == {"/admin/providers", "/admin/providers/{name}"}


# ── 2. 换类/建池判定 ─────────────────────────────────────────────────────

def test_missing_pool_requires_reload(fake_pool):
    pools, _ = fake_pool
    assert runtime_handlers._needs_full_provider_reload("p", _custom_cfg()) == "missing"
    pools["p"] = _FakePool()
    assert runtime_handlers._needs_full_provider_reload("p", _custom_cfg()) == ""


def _pool_with_code_hash(code_hash):
    """造一个池：其 client_class 带着「该池实际编译自哪版源码」的指纹。"""
    pool = _FakePool()
    cls = type("FakeProvider", (), {})
    if code_hash is not None:
        cls.__code_source_hash__ = code_hash
    pool.client_class = cls
    return pool


def test_code_change_requires_reload(fake_pool):
    pools, _ = fake_pool
    src = "class P:\n    @staticmethod\n    async def init_auth(p): return True\n"
    # 池里挂的类就是 DB 当前源码编出来的 → 无需重建
    pools["p"] = _pool_with_code_hash(hashlib.sha1(src.encode("utf-8")).hexdigest())
    assert runtime_handlers._needs_full_provider_reload("p", _code_cfg(src)) == ""
    # 池里是旧源码（含换行差异也算变了：必须严格与 loader 的 sha1 口径一致）→ 重建
    pools["p"] = _pool_with_code_hash(hashlib.sha1((src + "\n").encode("utf-8")).hexdigest())
    assert runtime_handlers._needs_full_provider_reload("p", _code_cfg(src)) == "code"


def test_code_change_detected_even_when_class_cache_already_bumped(fake_pool):
    """回归（本次修复的 bug）：``_CLASS_CACHE`` 被某个 ``_get_provider_class`` 解析刷新成
    新哈希、但运行池里仍是旧类时，对账**必须仍要求重建池**——否则它判定「源码没变」而
    永不换池，跨进程（gateway / scheduler）的渠道代码改动就永远不生效，表现为「网页里
    改了代码、授权还是跑旧逻辑」。
    """
    pools, code_loader = fake_pool
    src = "class P:\n    @staticmethod\n    async def init_auth(p): return True\n"
    new_hash = hashlib.sha1(src.encode("utf-8")).hexdigest()
    old_hash = hashlib.sha1((src + "\n").encode("utf-8")).hexdigest()
    # 池里挂的是旧类（旧哈希）……
    pools["p"] = _pool_with_code_hash(old_hash)
    # ……但类缓存已被别处解析刷新成新哈希（这正是旧实现误判的根源）。
    code_loader._CLASS_CACHE["p"] = (new_hash, object())
    assert runtime_handlers._needs_full_provider_reload("p", _code_cfg(src)) == "code"


def test_empty_code_never_triggers_code_reload(fake_pool):
    pools, _ = fake_pool
    pools["p"] = _FakePool()
    assert runtime_handlers._needs_full_provider_reload("p", _code_cfg("")) == ""


# ── 3. 限流策略事件 handler ──────────────────────────────────────────────

def test_limit_policy_event_refreshes_policy(fake_pool, monkeypatch):
    pools, _ = fake_pool
    pools["p"] = _FakePool()
    calls = {}

    import limit_policy_store
    import admin

    monkeypatch.setattr(limit_policy_store, "clear_policy_cache", lambda name=None: calls.__setitem__("cleared", name))
    async def _get(name, refresh=False):
        calls["refresh"] = refresh
        return {"provider_name": name, "enabled": True}
    monkeypatch.setattr(limit_policy_store, "get_effective_provider_policy", _get)
    monkeypatch.setattr(admin, "_apply_policy_to_runtime", lambda name, policy: calls.__setitem__("applied", name))

    import asyncio
    asyncio.run(runtime_handlers._on_limit_policy_event("p", {}))
    assert calls["cleared"] == "p"
    assert calls["refresh"] is True
    assert calls["applied"] == "p"