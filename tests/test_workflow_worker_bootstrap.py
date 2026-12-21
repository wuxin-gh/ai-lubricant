"""独立 workflow-worker 启动必须加载只读的模型/渠道快照。

回归（TASK-008 / 2026-11-28）：独立 worker 进程此前从不加载 ModelClientPool，
任务/小队派发节点（dispatch_task → create_task）里的「模型是否在父 Key 可执行
集合内」校验读到空池，把所有模型都判成 ``model_not_available_for_key``——
新建任务指派给智能体/小队后永远停在待办、没有任何执行会话。

这里只断言 bootstrap 按**请求面参数**（run_loops=False / online_auth_init=False，
不打上游、不启定时循环）加载了 provider 快照，并且先灌了模型目录快照
（自定义模型组/别名依赖它）。
"""
from __future__ import annotations

import pytest

from agent_service_v2 import workflow_worker as ww


@pytest.mark.asyncio
async def test_bootstrap_loads_readonly_model_snapshot(monkeypatch) -> None:
    calls: dict = {}

    async def _init_shared():
        calls["init_shared"] = True

    async def _reload_from_db(reason: str = ""):
        calls["reload_reason"] = reason

    async def _bootstrap_providers(*, run_loops: bool, online_auth_init: bool):
        calls["bootstrap_kw"] = {"run_loops": run_loops, "online_auth_init": online_auth_init}

    async def _restore_plugins():
        calls["restore_plugins"] = True

    async def _ensure_columns():
        calls["ensure_columns"] = True

    async def _reap(**kwargs):
        calls["reap_target"] = kwargs.get("target_runtime")
        return 0

    import shared_init as _shared_init
    import model_catalog as _mc
    import mcp_runtime.startup as _startup
    from llm.gateway import providers_boot as _pb
    from agent_service_v2 import workflow_service as _wsvc, workflow_store as _wstore

    monkeypatch.setattr(_shared_init, "init_shared_services", _init_shared)
    monkeypatch.setattr(_mc, "reload_from_db", _reload_from_db)
    monkeypatch.setattr(_pb, "bootstrap_providers", _bootstrap_providers)
    monkeypatch.setattr(_startup, "restore_active_plugins", _restore_plugins)
    monkeypatch.setattr(_wstore, "ensure_queue_columns", _ensure_columns)
    monkeypatch.setattr(_wsvc, "reap_stale_runs_once", _reap)

    await ww._bootstrap()

    assert calls["init_shared"] is True
    assert calls["reload_reason"] == "workflow-worker-startup"
    assert calls["bootstrap_kw"] == {"run_loops": False, "online_auth_init": False}
    assert calls["restore_plugins"] is True
    assert calls["ensure_columns"] is True
    assert calls["reap_target"] is None