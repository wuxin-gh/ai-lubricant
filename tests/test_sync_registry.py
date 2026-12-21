"""sync_registry 探针门控与角色过滤的单测（不含 DB：探针用假函数）。"""

import asyncio

import pytest

import sync_registry
from sync_registry import SyncEntity, reconcile_due, sync_status


async def _noop_reconciler():
    return None


def _make(name, reconcile_seconds=60, full_reload_seconds=0, probe=None):
    ent = SyncEntity(
        name=name,
        scope="global",
        subscribers=frozenset({"main", "gateway", "scheduler"}),
        reconciler=_noop_reconciler,
        reconcile_seconds=reconcile_seconds,
        full_reload_seconds=full_reload_seconds,
        probe=probe,
    )
    sync_registry._entity_by_reconciler[_noop_reconciler] = ent
    sync_registry._runtime.pop(name, None)
    return ent


class _Probe:
    def __init__(self, values):
        self.values = list(values)
        self.calls = 0

    async def __call__(self):
        self.calls += 1
        return self.values.pop(0)


@pytest.mark.asyncio
async def test_no_probe_always_runs():
    _make("plain")
    assert await reconcile_due(_noop_reconciler) is True


@pytest.mark.asyncio
async def test_probe_change_triggers_then_skips():
    probe = _Probe([(1, 100), (1, 101), (1, 101)])
    _make("p", probe=probe, reconcile_seconds=0)
    assert await reconcile_due(_noop_reconciler) is True          # 首轮
    assert await reconcile_due(_noop_reconciler) is True          # 版本变了
    assert await reconcile_due(_noop_reconciler) is False         # 版本没变


@pytest.mark.asyncio
async def test_probe_failure_falls_back_to_full():
    async def boom():
        raise RuntimeError("db down")

    _make("p", probe=boom, reconcile_seconds=0)
    assert await reconcile_due(_noop_reconciler) is True
    entry = next(e for e in sync_status() if e["name"] == "p")
    assert entry["errors"] == 1


@pytest.mark.asyncio
async def test_unchanged_without_backstop_keeps_skipping():
    probe = _Probe([(1, 100), (1, 100)])
    _make("p", probe=probe, reconcile_seconds=0, full_reload_seconds=0)
    assert await reconcile_due(_noop_reconciler) is True
    assert await reconcile_due(_noop_reconciler) is False


@pytest.mark.asyncio
async def test_interval_gate_skips_within_window():
    _make("slow", reconcile_seconds=3600)
    assert await reconcile_due(_noop_reconciler) is True
    assert await reconcile_due(_noop_reconciler) is False


def test_unregistered_reconciler_always_runs():
    async def other():
        return None

    assert asyncio.run(reconcile_due(other)) is True
