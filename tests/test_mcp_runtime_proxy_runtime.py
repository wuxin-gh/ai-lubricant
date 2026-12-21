"""独立 MCP Runtime 进程的代理池接线回归测试。

背景：``ProxyManager`` 是进程内单例，独立 MCP runtime（``python -m mcp_runtime``）
不经过 bootstrap_providers / main 的 EVENT_PROXY 接线，代理池从未被灌入；邮箱等
内置工具按 ``proxy_id`` 出站时 ``_current_config`` 静默降级直连，表现为「代理设置
不生效」。这里验证接线：启动即灌、事件触发重灌、对账兜底，以及缺失时不再无声。
"""
import sys
import types

import pytest

import proxy_utils
import providers.proxy_manager as pm_mod
from mcp_runtime import proxy_runtime
from providers.proxy_manager import ProxyManager

PROXIES = [
    {"id": "proxy_mail", "name": "邮箱出口", "mode": "network",
     "url": "http://127.0.0.1:7890", "username": "", "password": ""},
]


@pytest.fixture
def shared(monkeypatch):
    """隔离全局共享 ProxyManager：每个测试都从「未灌池」的空实例开始。"""
    manager = ProxyManager()
    monkeypatch.setattr(pm_mod, "_shared_manager", manager)
    return manager


def test_empty_manager_silently_degrades_to_direct(shared):
    """复现原故障：没灌池的进程里，绑了代理的 id 也按直连出站。"""
    cfg = shared._current_config("proxy_mail")
    assert cfg["mode"] == "direct"
    assert "proxy_mail" not in shared._proxy_configs


@pytest.mark.asyncio
async def test_on_proxy_event_hydrates_shared_manager(shared, monkeypatch):
    """EVENT_PROXY → 重新读主配置并灌给共享 ProxyManager（改地址即时生效）。"""
    async def fake_read():
        return {"proxies": PROXIES}

    fake_config = types.SimpleNamespace(
        CONFIG_STORE=types.SimpleNamespace(read_main_async=fake_read),
    )
    monkeypatch.setitem(sys.modules, "config", fake_config)

    await proxy_runtime._on_proxy_event(None, {})
    cfg = shared._current_config("proxy_mail")
    assert cfg["mode"] == "network"
    assert cfg["proxy_url"] == "http://127.0.0.1:7890"


@pytest.mark.asyncio
async def test_start_hydrates_then_registers_handler_and_reconciler(shared, monkeypatch):
    """启动即灌一次，并把事件 handler / 对账回调登记到 runtime_sync。"""
    async def fake_read():
        return {"proxies": PROXIES}

    monkeypatch.setitem(sys.modules, "config", types.SimpleNamespace(
        CONFIG_STORE=types.SimpleNamespace(read_main_async=fake_read),
    ))
    import runtime_sync

    async def fake_start(*_a, **_kw):
        return None

    monkeypatch.setattr(runtime_sync, "start", fake_start)
    monkeypatch.setattr(runtime_sync, "_handlers", {})
    monkeypatch.setattr(runtime_sync, "_reconcilers", [])

    ok = await proxy_runtime.start()

    assert ok is True
    assert shared._current_config("proxy_mail")["mode"] == "network"
    assert proxy_runtime._on_proxy_event in runtime_sync._handlers[runtime_sync.EVENT_PROXY]
    assert proxy_runtime._refresh_proxy_manager in runtime_sync._reconcilers


@pytest.mark.asyncio
async def test_refresh_failure_does_not_raise_and_syncs_later(shared, monkeypatch):
    """读主配置失败只告警（不阻断启动），修复后下一轮对账能补上。"""
    state = {"broken": True}

    async def flaky_read():
        if state["broken"]:
            raise RuntimeError("postgres down")
        return {"proxies": PROXIES}

    monkeypatch.setitem(sys.modules, "config", types.SimpleNamespace(
        CONFIG_STORE=types.SimpleNamespace(read_main_async=flaky_read),
    ))

    assert await proxy_runtime._refresh_proxy_manager() is False
    assert shared._current_config("proxy_mail")["mode"] == "direct"

    state["broken"] = False
    assert await proxy_runtime._refresh_proxy_manager() is True
    assert shared._current_config("proxy_mail")["mode"] == "network"


def test_missing_config_warns_once_per_id(shared):
    """配置缺失仍降级直连（不阻断出站），但每个 id 只告警一次。"""
    captured: list[str] = []

    from loguru import logger

    sink_id = logger.add(lambda m: captured.append(str(m)), level="WARNING")
    try:
        shared._current_config("proxy_ghost")
        shared._current_config("proxy_ghost")
    finally:
        logger.remove(sink_id)

    assert sum("proxy_ghost" in m for m in captured) == 1
    assert "proxy_ghost" in shared._missing_config_warned


def test_sync_from_main_config_uses_authoritative_store(shared, monkeypatch):
    """helper 读 CONFIG_STORE 的 main（Redis 缓存 / PG 兜底都在它后面）。"""
    async def fake_read():
        return {"proxies": PROXIES}

    monkeypatch.setitem(sys.modules, "config", types.SimpleNamespace(
        CONFIG_STORE=types.SimpleNamespace(read_main_async=fake_read),
    ))

    import asyncio

    asyncio.run(proxy_utils.sync_proxy_manager_from_main_config())
    assert pm_mod.get_proxy_manager()._proxy_configs["proxy_mail"]["mode"] == "network"