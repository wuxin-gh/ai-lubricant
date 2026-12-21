"""账号刷新动作的跨进程互斥接线（server/admin.py）。

同一账号的换票可能来自：页面手动刷新（main）、定时任务（scheduler）、批量/转发
（scheduler）、初始化探测（recheck_auth）。它们共用同一把 Redis 账号锁，
拿不到锁的那一路必须**跳过**而不是再打一次上游（单次有效 refresh_token 会烧号）。
"""
import asyncio
import sys
from pathlib import Path

_PROJ = Path(__file__).resolve().parents[1]
if str(_PROJ) not in sys.path:
    sys.path.insert(0, str(_PROJ))
if str(_PROJ / "server") not in sys.path:
    sys.path.insert(0, str(_PROJ / "server"))

import admin
import providers.dist_lock as dist_lock


def test_refresh_action_skips_when_lock_is_held_elsewhere(monkeypatch):
    """锁被另一进程持有 → 直接返回 busy/409，绝不调用 provider 换票。"""
    built: list = []

    async def _busy(*args, **kwargs):
        return None

    monkeypatch.setattr(dist_lock, "acquire_account_lock", _busy)
    monkeypatch.setattr(admin, "_provider_instance_for_account", lambda *a, **k: built.append(1))

    result = asyncio.run(
        admin._run_account_action_once(
            "prov", "refresh_token", {"username": "u"},
            cfg={"builtin_type": "code"}, lock_wait=0.0,
        )
    )

    assert result["busy"] is True
    assert result["status"] == 409
    assert built == []


def test_refresh_action_executes_when_lock_acquired(monkeypatch):
    """拿到锁 → 照常换票，并在结束时释放锁。"""
    released: list = []

    async def _acquire(*args, **kwargs):
        return {"key": "k", "token": "t", "degraded": False, "renew": None}

    async def _release(handle):
        released.append(handle)

    calls: list = []

    class _Provider:
        async def refresh_account_token(self, account, cfg):
            calls.append("refresh")
            return {"access_token": "new"}

    monkeypatch.setattr(dist_lock, "acquire_account_lock", _acquire)
    monkeypatch.setattr(dist_lock, "release_account_lock", _release)
    monkeypatch.setattr(admin, "_provider_instance_for_account", lambda *a, **k: _Provider())
    # 落库/入池副作用打桩（本用例只验证锁接线）
    async def _persist(*a, **k):
        return None

    monkeypatch.setattr(admin, "_persist_account", _persist)
    monkeypatch.setattr(admin, "_reload_account_into_pool", lambda *a, **k: None)
    monkeypatch.setattr(admin, "_read_proxies", lambda: [])
    # last_result 双写 Redis 的后台任务与本用例无关，打桩避免事件循环关闭告警。
    monkeypatch.setattr(admin, "_record_account_action_result", lambda *a, **k: None)

    result = asyncio.run(
        admin._run_account_action_once(
            "prov", "refresh_token", {"username": "u"},
            cfg={"builtin_type": "code"}, lock_wait=0.0,
        )
    )

    assert calls == ["refresh"]
    assert result["ok"] is True
    assert released, "锁必须在执行结束后释放"
