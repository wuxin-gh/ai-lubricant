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
