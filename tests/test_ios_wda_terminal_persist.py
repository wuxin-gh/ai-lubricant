"""job 快照终态落库（ios.error_history / ios.last_job）单测（无 PG 无节点）。

背景：WDA job 快照只活在 node_server 内存，服务端重启即 404；前端轮询拿到
失败快照一闪而过；设备轴对 installed=true 的启动失败故意不落 failed。三者叠加
= 用户永远看不到任何错误记录。轮询端点（get_wda_job_status）拿到终态时按
job_id 幂等落库，这里锁住该逻辑：

- failed 终态 → 追加进 error_history（带 job_id/action/error_code/message）；
- 同一 job 反复轮询不重复记（前端 3s 一次、对账也读）；
- completed 终态 → 只写 last_job，不进错误历史；
- running / 非法快照 → 完全不动库（高频轮询正常路径零开销）；
- 历史上限 20 条，最新在前。
"""
from __future__ import annotations

import sys

import pytest

from user_platform import routes_ios


class _FakeStore:
    def __init__(self, rows: dict[int, dict]):
        self.rows = rows
        self.writes = 0

    async def get_resource(self, resource_id: int, *, owner_user_id=None, **_):
        return dict(self.rows[resource_id])

    async def update_resource(self, resource_id: int, patch: dict):
        self.writes += 1
        self.rows[resource_id].update(patch)
        return dict(self.rows[resource_id])


@pytest.fixture
def store(monkeypatch):
    rows = {60: {"id": 60, "ios": {"udid": "U1", "node_id": "n1", "wda_state": "IOS_WDA_STATE_INSTALLED"}}}
    fake = _FakeStore(rows)
    monkeypatch.setitem(sys.modules, "builtin_tool_store", fake)
    return fake


def _snap(**overrides) -> dict:
    base = {
        "job_id": "wda-60-aaaa",
        "action": "prepare",
        "status": "failed",
        "error_code": "wda_unreachable",
        "message": "dial tcp 127.0.0.1:8100: connection refused",
        "completed_at": "2026-11-16T05:03:40Z",
        "stage_reached": "IOS_JOB_STAGE_WAITING_READY",
    }
    base.update(overrides)
    return base


@pytest.mark.asyncio
async def test_failed_terminal_recorded(store):
    await routes_ios._record_terminal_job_snapshot(60, _snap())
    ios = store.rows[60]["ios"]
    assert len(ios["error_history"]) == 1
    item = ios["error_history"][0]
    assert item["error"].startswith("dial tcp")
    assert item["error_code"] == "wda_unreachable"
    assert item["action"] == "prepare"
    assert item["job_id"] == "wda-60-aaaa"
    assert item["source"] == "job"
    assert ios["last_job"]["status"] == "failed"
    assert ios["last_job"]["job_id"] == "wda-60-aaaa"


@pytest.mark.asyncio
async def test_same_job_not_duplicated(store):
    for _ in range(5):  # 前端 3s 一轮，同一失败会被轮询很多次
        await routes_ios._record_terminal_job_snapshot(60, _snap())
    assert len(store.rows[60]["ios"]["error_history"]) == 1


@pytest.mark.asyncio
async def test_different_job_appends(store):
    await routes_ios._record_terminal_job_snapshot(60, _snap())
    await routes_ios._record_terminal_job_snapshot(60, _snap(job_id="wda-60-bbbb", action="renew"))
    history = store.rows[60]["ios"]["error_history"]
    assert [e["job_id"] for e in history] == ["wda-60-bbbb", "wda-60-aaaa"]


@pytest.mark.asyncio
async def test_completed_does_not_enter_error_history(store):
    await routes_ios._record_terminal_job_snapshot(
        60, _snap(status="completed", error_code="", message="WDA ready")
    )
    ios = store.rows[60]["ios"]
    assert "error_history" not in ios or ios["error_history"] == []
    assert ios["last_job"]["status"] == "completed"


@pytest.mark.asyncio
async def test_completed_repeat_no_extra_writes(store):
    await routes_ios._record_terminal_job_snapshot(60, _snap(status="completed", error_code="", message="WDA ready"))
    writes = store.writes
    await routes_ios._record_terminal_job_snapshot(60, _snap(status="completed", error_code="", message="WDA ready"))
    assert store.writes == writes  # 幂等：不重复写库


@pytest.mark.asyncio
async def test_running_snapshot_untouched(store):
    await routes_ios._record_terminal_job_snapshot(60, _snap(status="running", error_code="", message=""))
    assert store.writes == 0


@pytest.mark.asyncio
async def test_history_capped(store):
    for i in range(routes_ios._WDA_ERROR_HISTORY_MAX + 3):
        await routes_ios._record_terminal_job_snapshot(60, _snap(job_id=f"wda-60-{i}", message=f"err-{i}"))
    history = store.rows[60]["ios"]["error_history"]
    assert len(history) == routes_ios._WDA_ERROR_HISTORY_MAX
    assert history[0]["error"] == f"err-{routes_ios._WDA_ERROR_HISTORY_MAX + 2}"


@pytest.mark.asyncio
async def test_error_code_only_failure_still_recorded(store):
    """旧节点不填 message：只有 error_code 也必须留下记录。"""
    await routes_ios._record_terminal_job_snapshot(60, _snap(message=""))
    item = store.rows[60]["ios"]["error_history"][0]
    assert item["error"] == "wda_unreachable"


@pytest.mark.asyncio
async def test_missing_row_does_not_raise(store):
    await routes_ios._record_terminal_job_snapshot(999, _snap())  # 行不存在：静默


# ── 快照丢失兜底（_persisted_job_snapshot / _persist_running_job） ────────────
#
# node_server 内存快照重启即丢 → 轮询端点 404，而自动续签轮询拿的是永久落库的
# last_renew_job_id → 每 5s 一条 404 无限刷。修复：派发即落 running 记录，快照
# 丢失时轮询端点用落库记录兜底重建（终态最权威；running 靠设备轴 READY 或超时
# 判定），不再 404。


def _last_job(**overrides) -> dict:
    base = {
        "job_id": "wda-60-renew1",
        "action": "renew",
        "status": "running",
        "error_code": "",
        "message": "",
        "stage_reached": "",
        "profile_expires_at": "",
        "at": "2026-11-16T05:00:00+00:00",
    }
    base.update(overrides)
    return base


@pytest.mark.asyncio
async def test_persist_running_job_written(store):
    await routes_ios._persist_running_job(60, "wda-60-renew1", "renew")
    last_job = store.rows[60]["ios"]["last_job"]
    assert last_job["job_id"] == "wda-60-renew1"
    assert last_job["status"] == "running"
    assert last_job["action"] == "renew"
    assert last_job["at"]


@pytest.mark.asyncio
async def test_persist_running_job_does_not_clobber_terminal(store):
    """终态轮询先落库、派发记录后到的竞速：running 不能盖掉终态。"""
    store.rows[60]["ios"]["last_job"] = _last_job(status="completed", message="ok")
    await routes_ios._persist_running_job(60, "wda-60-renew1", "renew")
    assert store.rows[60]["ios"]["last_job"]["status"] == "completed"


def test_fallback_terminal_record_is_authoritative(store):
    """丢失前已见过真实终态 → 原样重建（不猜）。"""
    store.rows[60]["ios"]["last_job"] = _last_job(status="failed", error_code="sign_failed", message="boom")
    snap = routes_ios._persisted_job_snapshot(store.rows[60]["ios"]["last_job"], store.rows[60]["ios"])
    assert snap["status"] == "failed"
    assert snap["error_code"] == "sign_failed"
    assert snap["snapshot_lost"] is True


def test_fallback_wda_ready_means_completed(store):
    """running 记录 + 设备轴 READY：node 侧 job 不随 node_server 重启死，做成了
    inventory 就 READY——判完成，别让前端一直转圈。"""
    ios_info = {"wda_state": "IOS_WDA_STATE_READY"}
    snap = routes_ios._persisted_job_snapshot(_last_job(), ios_info)
    assert snap["status"] == "completed"


def test_fallback_running_record_within_grace(store):
    """宽限期内（<1h）：按 running 返回，等真实状态跟上。"""
    from datetime import datetime, timedelta, timezone as tz
    recent = (datetime.now(tz.utc) - timedelta(minutes=5)).isoformat()
    snap = routes_ios._persisted_job_snapshot(_last_job(at=recent), {"wda_state": "IOS_WDA_STATE_PREPARING"})
    assert snap["status"] == "running"


def test_fallback_stale_running_record_judged_lost(store):
    """超 1h 还没有真实终态 → job_tracking_lost 失败收尾，前端轮询停。"""
    snap = routes_ios._persisted_job_snapshot(_last_job(), {"wda_state": "IOS_WDA_STATE_PREPARING"})
    assert snap["status"] == "failed"
    assert snap["error_code"] == "job_tracking_lost"
    assert snap["retryable"] is True


def test_fallback_unparseable_at_treated_as_stale(store):
    """派发时刻解析不了 → 按「早就过期」判失败，别把丢失 job 当 running 挂着。"""
    snap = routes_ios._persisted_job_snapshot(_last_job(at="not-a-date"), {})
    assert snap["status"] == "failed"
    assert snap["error_code"] == "job_tracking_lost"


@pytest.mark.asyncio
async def test_fallback_terminal_persists_error_history(store):
    """兜底判出的失败也要进 error_history（不然错误又一次不可见）。"""
    store.rows[60]["ios"]["last_job"] = _last_job()  # running、超期
    snap = routes_ios._persisted_job_snapshot(_last_job(), store.rows[60]["ios"])
    await routes_ios._record_terminal_job_snapshot(60, snap)
    history = store.rows[60]["ios"]["error_history"]
    assert len(history) == 1
    assert history[0]["error_code"] == "job_tracking_lost"


@pytest.mark.asyncio
async def test_route_fallback_avoids_404_for_known_job(store, monkeypatch):
    """node_server 内存快照丢了（报 not_found）→ 落库记录兜底，不再回 404。

    这就是用户日志里 ``GET .../wda/jobs/wda-60-c7fe46e5 404`` 的修复点：
    自动续签轮询拿的是永久落库的 last_renew_job_id，内存快照一丢就 404 刷屏。
    """
    from types import SimpleNamespace
    from fastapi import HTTPException
    from user_platform.node_client import RPCError
    import user_platform.node_client as node_client_module

    store.rows[60]["resource_type"] = "device"
    store.rows[60]["ios"]["node_id"] = "n1"
    store.rows[60]["ios"]["last_job"] = _last_job(status="completed", message="ok")

    class _FakeClient:
        async def get_ios_wda_job_status(self, node_id, job_id):
            raise RPCError("not_found", f"job {job_id} not found or already expired")

    monkeypatch.setattr(node_client_module, "get_node_client", lambda: _FakeClient())

    snap = await routes_ios.get_wda_job_status(60, "wda-60-renew1", user=SimpleNamespace(id="u1"))
    assert snap["job_id"] == "wda-60-renew1"
    assert snap["status"] == "completed"
    assert snap["snapshot_lost"] is True

    # 库里没有这个 job → 如实 404（前端停轮）
    with pytest.raises(HTTPException) as excinfo:
        await routes_ios.get_wda_job_status(60, "wda-60-unknown", user=SimpleNamespace(id="u1"))
    assert excinfo.value.status_code == 404
