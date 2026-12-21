"""解冻事件落地契约：cleared 事件不回读 Redis，且 Redis 删除先于广播。

背景（2026-12-02 实网，free-pi 签到）：账号点「签到」成功后仍显示「额度耗尽」。
根因是两段竞态叠在一条链上：

1. ProviderPool.clear_quota_condition 先用 asyncio.create_task 排一个 Redis DEL，
   紧接着又排一个 pubsub 广播；两个任务谁先跑没有保证。广播先到时，接收端（含本
   进程自发自收）按「Redis 为权威」回读，读到尚未删除的旧键，于是把刚清掉的 quota
   条件态 set_condition_raw 装回内存。
2. 60s 对账 restore_runtime_state 的口径是**只加不清**，一旦条件态被装回来，就再
   也不会自己消失——账号永远停在「额度耗尽·待签到」。

修法：账号级 cleared 事件直接清内存镜像、绝不回读；发送侧改为「先 await DEL，再广播」。
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

_PROJ = Path(__file__).resolve().parents[1]
if str(_PROJ) not in sys.path:
    sys.path.insert(0, str(_PROJ))
if str(_PROJ / "server") not in sys.path:
    sys.path.insert(0, str(_PROJ / "server"))

import pytest

import runtime_handlers
from limits.backend import RedisLimitBackend
from rate_limiter import ModelClientPool, ProviderPool


class _FakeClient:
    """只实现事件落地需要的内存操作。"""

    def __init__(self, username: str = "u1"):
        self.username = username
        self._condition = {"kind": "credential", "reason": "token 被吊销", "at": 1.0}
        self.frozen_models: set[str] = set()

    @property
    def condition_kind(self) -> str:
        return str(self._condition.get("kind") or "")

    def clear_condition(self, kind: str | None = None) -> bool:
        if not self._condition.get("kind"):
            return False
        if kind is not None and self._condition.get("kind") != kind:
            return False
        self._condition = {"kind": "", "reason": "", "at": 0.0}
        return True

    def set_condition_raw(self, *, kind: str, reason: str = "", at: float = 0.0) -> None:
        self._condition = {"kind": kind, "reason": reason, "at": at}

    def unfreeze(self, *, kind: str = "account", model_id: str | None = None) -> bool:
        if model_id:
            self.frozen_models.discard(model_id)
        else:
            self.frozen_models.clear()
        return True

    def is_model_frozen(self, model_id: str) -> bool:
        return model_id in self.frozen_models


@pytest.fixture()
def pool(monkeypatch):
    """把一个假池挂到 ModelClientPool 的注册表里（事件处理按 provider 名找池）。"""
    client = _FakeClient("u1")

    class _Pool:
        provider_name = "croli"

        def __init__(self):
            self.clients = [client]

    fake_pool = _Pool()
    monkeypatch.setitem(ModelClientPool._provider_pools, "croli", fake_pool)
    return fake_pool


def _run(coro):
    return asyncio.run(coro)


def test_cleared_account_event_does_not_reread_redis(monkeypatch, pool):
    """cleared 账号级事件必须直接清内存，绝不能回读 Redis。

    回读会在发送端 DEL 尚未落地时把刚清掉的条件态重新装回来（签到成功后仍显示
    额度耗尽，且只加不清的对账再也救不回来）。
    """
    def _boom(cls, provider, username):
        raise AssertionError("cleared 事件不得回读 Redis")

    monkeypatch.setattr(RedisLimitBackend, "get_account_cooldown_info", classmethod(_boom))
    _run(runtime_handlers._on_cooldown_event(
        "croli:u1",
        {"extra": {"provider": "croli", "username": "u1", "cleared": True}},
    ))
    assert pool.clients[0].condition_kind == ""


def test_cleared_account_event_narrows_to_quota(monkeypatch, pool):
    """带 condition_kind=quota 的 cleared 事件只清 quota，不把 credential 一起放掉。"""
    def _boom(cls, provider, username):
        raise AssertionError("cleared 事件不得回读 Redis")

    monkeypatch.setattr(RedisLimitBackend, "get_account_cooldown_info", classmethod(_boom))
    client = pool.clients[0]
    client.set_condition_raw(kind="credential", reason="token 被吊销")
    _run(runtime_handlers._on_cooldown_event(
        "croli:u1",
        {"extra": {"provider": "croli", "username": "u1", "cleared": True,
                   "condition_kind": "quota"}},
    ))
    assert client.condition_kind == "credential", "签到清额度不能顺带放行死凭证"


def test_cleared_model_event_does_not_reread_redis(monkeypatch, pool):
    """模型级 cleared 事件同样不回读（既有行为，防止回退）。"""
    def _boom(cls, provider, username, model_id):
        raise AssertionError("模型级 cleared 事件不得回读 Redis")

    monkeypatch.setattr(RedisLimitBackend, "get_account_model_cooldown_info", classmethod(_boom))
    client = pool.clients[0]
    client.frozen_models.add("m1")
    _run(runtime_handlers._on_cooldown_event(
        "croli:u1",
        {"extra": {"provider": "croli", "username": "u1", "cleared": True, "model_id": "m1"}},
    ))
    assert client.is_model_frozen("m1") is False


def test_non_cleared_event_still_reads_redis(monkeypatch, pool):
    """非 cleared 事件保持「以 Redis 为权威」——读到条件态就应用。"""
    calls: list[tuple] = []

    async def _info(cls, provider, username):
        calls.append((provider, username))
        return {"until": None, "permanent": True, "reason": "额度用完", "category": "quota"}

    monkeypatch.setattr(RedisLimitBackend, "get_account_cooldown_info", classmethod(_info))
    _run(runtime_handlers._on_cooldown_event(
        "croli:u1",
        {"extra": {"provider": "croli", "username": "u1"}},
    ))
    assert calls == [("croli", "u1")]
    assert pool.clients[0].condition_kind == "quota"


def test_clear_then_broadcast_deletes_redis_before_publish(monkeypatch):
    """发送侧顺序契约：先 await Redis DEL，再广播 cleared。

    反了会留出「广播到达时旧键还在」的窗口；事件处理虽然已不回读，但其它按 Redis
    兜底回灌的路径（60s 对账、重启回灌）仍可能把状态带回来。
    """
    events: list[str] = []

    async def _clear(cls, provider, username):
        events.append("del")
        await asyncio.sleep(0)

    class _Provider:
        PROVIDER_NAME = "croli"

        def __init__(self, *a, **k):
            pass

        def is_init(self):
            return True

        def attach_channel(self, channel):
            self._channel = channel

    pool_obj = ProviderPool("croli", _Provider)
    pool_obj.add_accounts([{"username": "u1", "password": "x"}], rpm_limit=0)

    monkeypatch.setattr(RedisLimitBackend, "clear_account_cooldown", classmethod(_clear))

    def _broadcast(username, model_id=None, condition_kind=None):
        events.append("publish")

    monkeypatch.setattr(pool_obj, "_broadcast_cooldown_cleared", _broadcast)

    async def _scenario():
        pool_obj._schedule_clear_and_broadcast("u1", condition_kind="quota")
        await asyncio.sleep(0.01)

    asyncio.run(_scenario())
    assert events == ["del", "publish"], "必须先删 Redis 再广播"
