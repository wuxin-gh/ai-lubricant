"""运行态回灌：请求面启动 + 60s 对账必须从 Redis 恢复冻结/条件态。

回归目标（2026-11-24 CatPaw「额度耗尽账号仍被选中」根因）：
- 冻结/条件态只活在进程内存 + Redis，请求面（online_auth_init=False）过去整段
  跳过 restore_cooldowns → 网关进程对所有历史冻结失明，选路按 CHECKING 放行；
- pubsub 只发变更时刻的增量，无对账兜底时丢一条事件就长期偏离；
- 模型 TPM 冷却只存在内存镜像，选路热路径不查 Redis，同样要回灌/对账。
"""
from __future__ import annotations

import asyncio

import pytest

import config  # noqa: F401  （initialize 依赖其模块存在）
from rate_limiter import ModelClientPool


_TASK_ATTRS = (
    "_account_init_task",
    "_refresh_task",
    "_clean_response_task",
    "_check_task",
    "_scheduled_test_task",
    "_hourly_stats_task",
)


@pytest.fixture(autouse=True)
def _restore_model_client_pool_state():
    pools = ModelClientPool._provider_pools
    task_values = {name: getattr(ModelClientPool, name) for name in _TASK_ATTRS}
    init_done = ModelClientPool._account_init_done
    ModelClientPool._provider_pools = {}
    for name in _TASK_ATTRS:
        setattr(ModelClientPool, name, None)
    yield
    ModelClientPool._provider_pools = pools
    ModelClientPool._account_init_done = init_done
    for name, value in task_values.items():
        setattr(ModelClientPool, name, value)


def test_request_plane_initialize_restores_runtime_state(monkeypatch):
    """请求面启动：先回灌 Redis 运行态，再声明就绪；不 spawn 在线体检任务。"""
    calls: list[str] = []

    async def fake_restore() -> None:
        calls.append("restore")

    async def fake_refresh(*, sync_upstream: bool = True) -> None:
        assert sync_upstream is False

    async def run() -> None:
        monkeypatch.setattr(ModelClientPool, "restore_runtime_state", fake_restore)
        monkeypatch.setattr(ModelClientPool, "refresh_models", fake_refresh)

        await asyncio.wait_for(
            ModelClientPool.initialize(start_loops=False, online_auth_init=False),
            timeout=0.5,
        )
        assert calls == ["restore"]
        assert ModelClientPool._account_init_done.is_set()
        assert ModelClientPool._account_init_task is None
        await ModelClientPool.stop()

    asyncio.run(run())


def test_restore_runtime_state_restores_pools_and_model_tpm(monkeypatch):
    """restore_runtime_state = 每池 restore_cooldowns + 模型 TPM 整表按 Redis 重建。"""
    events: list = []

    class FakePool:
        provider_name = "p1"

        async def restore_cooldowns(self) -> None:
            events.append("pool")

    async def fake_tpm(replace: bool = False) -> None:
        events.append(("tpm", replace))

    async def run() -> None:
        ModelClientPool._provider_pools = {"p1": FakePool()}
        monkeypatch.setattr(ModelClientPool, "restore_model_tpm_cooldowns", fake_tpm)
        await ModelClientPool.restore_runtime_state()
        assert events == ["pool", ("tpm", True)]

    asyncio.run(run())


def test_reconcile_cooldowns_skips_when_redis_unavailable(monkeypatch):
    """Redis 不可用：跳过整轮回灌（读不到 ≠ 没有，绝不能误清）。"""
    import runtime_handlers
    from limits.backend import RedisLimitBackend

    called: list[int] = []

    async def fake_restore() -> None:
        called.append(1)

    monkeypatch.setattr(runtime_handlers, "_cooldowns_reconcile_tick", 0)
    monkeypatch.setattr(RedisLimitBackend, "redis", classmethod(lambda cls: None))
    monkeypatch.setattr(ModelClientPool, "restore_runtime_state", fake_restore)
    asyncio.run(runtime_handlers._reconcile_cooldowns())
    assert called == []


def test_reconcile_cooldowns_restores_when_redis_up(monkeypatch):
    """Redis 可用：60s 对账执行整轮回灌（丢事件兜底）。"""
    import runtime_handlers
    from limits.backend import RedisLimitBackend

    called: list[int] = []

    async def fake_restore() -> None:
        called.append(1)

    monkeypatch.setattr(runtime_handlers, "_cooldowns_reconcile_tick", 0)
    monkeypatch.setattr(RedisLimitBackend, "redis", classmethod(lambda cls: object()))
    monkeypatch.setattr(ModelClientPool, "restore_runtime_state", fake_restore)
    asyncio.run(runtime_handlers._reconcile_cooldowns())
    assert called == [1]