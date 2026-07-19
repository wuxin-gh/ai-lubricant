import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

import runtime_handlers
from rate_limiter import ModelClientPool


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("handler", "name", "reason"),
    [
        (runtime_handlers._on_metadata_event, "gpt-test", "sync:metadata:gpt-test"),
        (runtime_handlers._on_group_event, "group-test", "sync:group:group-test"),
    ],
)
async def test_catalog_event_reloads_and_marks_dirty_when_changed(
    monkeypatch, handler, name, reason
):
    reload_from_db = AsyncMock(return_value=True)
    mark_dirty = Mock()
    monkeypatch.setitem(
        sys.modules,
        "model_catalog",
        SimpleNamespace(reload_from_db=reload_from_db),
    )
    monkeypatch.setattr(ModelClientPool, "_mark_models_dirty", mark_dirty)

    await handler(name, {})

    reload_from_db.assert_awaited_once_with(reason=reason)
    mark_dirty.assert_called_once_with()


@pytest.mark.asyncio
async def test_catalog_event_does_not_mark_dirty_when_unchanged(monkeypatch):
    reload_from_db = AsyncMock(return_value=False)
    mark_dirty = Mock()
    monkeypatch.setitem(
        sys.modules,
        "model_catalog",
        SimpleNamespace(reload_from_db=reload_from_db),
    )
    monkeypatch.setattr(ModelClientPool, "_mark_models_dirty", mark_dirty)

    await runtime_handlers._on_group_event("__all__", {})

    reload_from_db.assert_awaited_once_with(reason="sync:group:__all__")
    mark_dirty.assert_not_called()


def test_register_all_is_idempotent(monkeypatch):
    handlers = {}
    reconcilers = []
    monkeypatch.setattr(runtime_handlers.runtime_sync, "_handlers", handlers)
    monkeypatch.setattr(runtime_handlers.runtime_sync, "_reconcilers", reconcilers)

    runtime_handlers.register_all()
    runtime_handlers.register_all()

    assert all(len(items) == 1 for items in handlers.values())
    assert reconcilers == [
        runtime_handlers._reconcile_catalog,
        runtime_handlers._reconcile_providers,
    ]


@pytest.mark.asyncio
async def test_catalog_reconciler_reloads_catalog(monkeypatch):
    reload_and_dirty = AsyncMock(return_value=False)
    monkeypatch.setattr(
        runtime_handlers, "_reload_catalog_and_mark_models_dirty", reload_and_dirty
    )

    await runtime_handlers._reconcile_catalog()

    reload_and_dirty.assert_awaited_once_with("reconcile:catalog")


@pytest.mark.asyncio
async def test_channel_event_deletion_cleans_runtime_pool_and_cache(monkeypatch):
    """删除渠道事件：read_provider_async 抛 FileNotFoundError 时必须清运行池 + 内存快照。

    回归：read_provider_async 对已删渠道抛 FileNotFoundError 而非返回 None，
    若只判 `if cfg is None` 则清理分支是死代码，删渠道后其它实例的运行池残留。
    """
    import config

    pool = object()  # 占位运行池对象，验证会被 pop 掉
    ModelClientPool._provider_pools["lmspeed"] = pool
    store = config.CONFIG_STORE
    had_cache = getattr(store, "_providers_cache", None) is not None
    if had_cache:
        store._providers_cache["lmspeed"] = {"base_url": "https://example.test"}

    async def raise_missing(_name):
        raise FileNotFoundError(f"provider '{_name}' 不存在")

    monkeypatch.setattr(store, "read_provider_async", raise_missing)

    await runtime_handlers._on_channel_event("lmspeed", {})

    assert "lmspeed" not in ModelClientPool._provider_pools
    if had_cache:
        assert "lmspeed" not in store._providers_cache


@pytest.mark.asyncio
async def test_account_event_for_deleted_provider_returns_silently(monkeypatch):
    """账号事件落到已删渠道：read_provider_async 抛 FileNotFoundError 应静默返回，
    不应打成“处理失败”WARNING（渠道级清理由 channel 事件负责）。"""
    import config

    store = config.CONFIG_STORE

    async def raise_missing(_name):
        raise FileNotFoundError(f"provider '{_name}' 不存在")

    monkeypatch.setattr(store, "read_provider_async", raise_missing)

    # 不应抛出，也不应触发任何账号池操作
    await runtime_handlers._on_account_event(
        "lmspeed:u1", {"extra": {"provider": "lmspeed", "username": "u1"}}
    )

