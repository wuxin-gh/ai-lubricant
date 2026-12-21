"""公共代理同步服务的回归测试。

背景：``ProxyManager`` 是进程内单例，代理池只在有接线的地方被灌入。统一后的
``server/proxy_runtime.py`` 承担「事件更新 + 60s 对账 + 账号绑定同步」，所有出站
进程只调一个入口。这里覆盖：启动灌池、账号绑定随代理池热更新、登记幂等，以及
市场环境代理不会被全量对账剪掉。
"""
import sys
import types

import pytest

import providers.proxy_manager as pm_mod
import proxy_utils
from providers.proxy_manager import ProxyManager
from proxy_runtime import on_event, refresh, register

PROXIES = [
    {"id": "proxy_a", "name": "A", "mode": "network", "url": "http://127.0.0.1:7890"},
]


@pytest.fixture
def shared(monkeypatch):
    """隔离全局共享 ProxyManager，每个用例从空实例开始。"""
    manager = ProxyManager()
    monkeypatch.setattr(pm_mod, "_shared_manager", manager)
    return manager


def _fake_config(monkeypatch, proxies=PROXIES, provider_configs=None):
    """用假 config 模块替换 sys.modules，隔离真实 Postgres/Redis。"""

    async def read_main():
        return {"proxies": proxies}

    store = types.SimpleNamespace(read_main_async=read_main,
                                  list_providers=lambda: provider_configs or {})
    monkeypatch.setitem(sys.modules, "config", types.SimpleNamespace(CONFIG_STORE=store))
    return store


@pytest.mark.asyncio
async def test_refresh_hydrates_shared_manager(shared, monkeypatch):
    """事件/对账 → 重读主配置并灌给共享 ProxyManager（改地址即时生效）。"""
    _fake_config(monkeypatch)

    assert await refresh() is True
    cfg = shared._current_config("proxy_a")
    assert cfg["mode"] == "network"
    assert cfg["proxy_url"] == "http://127.0.0.1:7890"


@pytest.mark.asyncio
async def test_refresh_failure_keeps_old_snapshot(shared, monkeypatch):
    """回源失败只告警不抛出，保留旧快照等下一轮对账。"""
    async def broken_read():
        raise RuntimeError("postgres down")

    monkeypatch.setitem(sys.modules, "config", types.SimpleNamespace(
        CONFIG_STORE=types.SimpleNamespace(read_main_async=broken_read),
    ))

    assert await refresh() is False
    assert shared._proxy_configs == {}


@pytest.mark.asyncio
async def test_refresh_failure_keeps_old_snapshot(shared, monkeypatch):
    """回源失败只告警不抛出，保留旧快照等下一轮对账。"""
    async def broken_read():
        raise RuntimeError("postgres down")

    monkeypatch.setitem(sys.modules, "config", types.SimpleNamespace(
        CONFIG_STORE=types.SimpleNamespace(read_main_async=broken_read),
    ))

    assert await refresh() is False
    assert shared._proxy_configs == {}


@pytest.mark.asyncio
async def test_refresh_delegates_account_bindings_to_admin(shared, monkeypatch):
    """持有账号池的进程（已 import rate_limiter）：账号绑定刷新复用 admin 的权威实现。"""
    _fake_config(monkeypatch)

    calls: list[str] = []
    fake_admin = types.SimpleNamespace(
        _hot_update_proxy_pool=lambda: calls.append("hot_update"),
    )
    monkeypatch.setitem(sys.modules, "rate_limiter", types.SimpleNamespace())
    monkeypatch.setitem(sys.modules, "admin", fake_admin)

    assert await refresh() is True
    assert calls == ["hot_update"]


@pytest.mark.asyncio
async def test_refresh_without_account_pool_skips_admin(shared, monkeypatch):
    """没有账号池的进程（MCP/市场）：不导入整套管理端，只收敛代理池。"""
    _fake_config(monkeypatch)
    monkeypatch.delitem(sys.modules, "rate_limiter", raising=False)
    monkeypatch.delitem(sys.modules, "admin", raising=False)

    assert await refresh() is True
    assert sys.modules.get("admin") is None


def test_register_is_idempotent(monkeypatch):
    """重复登记不产生重复 handler / 对账回调（进程内嵌与独立进程共存时幂等）。"""
    import runtime_sync

    monkeypatch.setattr(runtime_sync, "_handlers", {})
    monkeypatch.setattr(runtime_sync, "_reconcilers", [])

    register()
    register()

    handlers = runtime_sync._handlers[runtime_sync.EVENT_PROXY]
    assert handlers == [on_event]
    assert runtime_sync._reconcilers == [refresh]


@pytest.mark.asyncio
async def test_marketplace_env_proxy_survives_and_registers(shared, monkeypatch):
    """环境变量合成代理：随每次收敛自动注册，且不会被当成已删除条目剪掉。"""
    env = types.SimpleNamespace(
        MARKETPLACE_ENV_PROXY_ID="__marketplace_env_proxy_url__",
        MARKETPLACE_ENV_PROXY_URL="http://127.0.0.1:7890",
    )
    monkeypatch.setitem(sys.modules, "user_platform.marketplace.config", types.SimpleNamespace(
        MARKETPLACE_ENV_PROXY_ID=env.MARKETPLACE_ENV_PROXY_ID,
        MARKETPLACE_ENV_PROXY_URL=env.MARKETPLACE_ENV_PROXY_URL,
    ))

    await proxy_utils.sync_proxy_manager_configs([])

    cfg = shared._current_config("__marketplace_env_proxy_url__")
    assert cfg["mode"] == "network"
    assert cfg["proxy_url"] == "http://127.0.0.1:7890"


@pytest.mark.asyncio
async def test_marketplace_env_proxy_absent_when_unconfigured(shared, monkeypatch):
    """未配置 MARKETPLACE_PROXY_URL 时不应出现该条目。"""
    monkeypatch.setitem(sys.modules, "user_platform.marketplace.config", types.SimpleNamespace(
        MARKETPLACE_ENV_PROXY_ID="__marketplace_env_proxy_url__",
        MARKETPLACE_ENV_PROXY_URL="",
    ))

    await proxy_utils.sync_proxy_manager_configs([])

    assert "__marketplace_env_proxy_url__" not in shared._proxy_configs
