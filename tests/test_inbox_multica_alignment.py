"""收件箱对齐 multica 后端四改的行为测试（sqlite::memory:，无 PG、无外网）。

运行：``.venv/Scripts/python.exe -m pytest tests/test_inbox_multica_alignment.py -q``

覆盖：
1. 收件箱单条已读（collab 域 mark_read）：本人可标；别人的通知/非 collab 事件
   /不存在的 id → False（路由转 404）。
2. squad 受理自动流转：assign_to_squad 后 todo → in_progress 恰一次
   （leader 唤醒失败也不影响流转已发生）；in_progress 不重复动；backlog 不动。
3. Squad Operating Protocol 文本包含新等待纪律（接管先确保 in_progress +
   缺输入转 blocked，拿到输入回 in_progress）。
4. collab.status_changed 通知的 metadata 补 to_status（activity_notify 透传）。

路由面（`PUT /api/v1/users/notifications/{id}/read`）用户面端点已存在
（routes_user_notifications，owner 域硬校验），不重复建；本轮补的 collab 域
入口 `PUT /api/v1/users/collab/inbox/{id}/read` 是 service 层行为，DB 层走
sqlite Tortoise 模拟（notifications 表在 PG，服务层方法用 fake pool 验 SQL）。
"""
from __future__ import annotations

import sys
import uuid
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio

_PROJECT = Path(__file__).resolve().parents[1]
if str(_PROJECT) not in sys.path:
    sys.path.insert(0, str(_PROJECT))

from tortoise import Tortoise  # noqa: E402


@pytest_asyncio.fixture
async def wt_db():
    """sqlite::memory:，work_task + collab 模型（受理流转要真行；activity 落新表）。"""
    await Tortoise.init(
        db_url="sqlite://:memory:",
        modules={"user_platform": [
            "user_platform.models_work_task",
            "user_platform.models_collab",
        ]},
    )
    await Tortoise.generate_schemas()
    try:
        yield
    finally:
        await Tortoise.close_connections()


def _fake_pool():
    from unittest.mock import AsyncMock, MagicMock

    conn = AsyncMock()
    pool = MagicMock()
    pool.acquire.return_value.__aenter__ = AsyncMock(return_value=conn)
    pool.acquire.return_value.__aexit__ = AsyncMock(return_value=False)
    return pool, conn


# ── 1) 收件箱单条已读（权限 + 域限定） ──────────────────────────────


@pytest.mark.asyncio
async def test_inbox_mark_read_own_notification():
    from user_platform import service_collab

    me, stranger = uuid.uuid4(), uuid.uuid4()
    pool, conn = _fake_pool()

    async def execute(sql, *args):
        # UPDATE ... WHERE id=$1 AND owner_type='user' AND user_id=$2 AND event_type LIKE 'collab.%'
        nid, uid = args[0], str(args[1])
        if nid == 7 and uid == str(me):
            return "UPDATE 1"
        return "UPDATE 0"

    conn.execute = AsyncMock(side_effect=execute)
    with patch("db.PostgresClient") as fake_pc:
        fake_pc.pool = pool
        svc = service_collab.collab_service
        # 本人 + collab 事件 → True
        assert await svc.mark_read(user_id=str(me), notification_id=7) is True
        sql = conn.execute.await_args.args[0]
        assert "event_type LIKE 'collab.%'" in sql  # 只动收件箱域
        assert "owner_type='user'" in sql
        # 别人的通知 / 不存在 → False
        assert await svc.mark_read(user_id=str(stranger), notification_id=7) is False
        assert await svc.mark_read(user_id=str(me), notification_id=999) is False


@pytest.mark.asyncio
async def test_inbox_mark_read_rejects_bad_id_and_no_pool():
    from user_platform import service_collab

    svc = service_collab.collab_service
    with patch("db.PostgresClient") as fake_pc:
        fake_pc.pool = None
        with pytest.raises(service_collab.CollabError):
            await svc.mark_read(user_id=str(uuid.uuid4()), notification_id=1)
    with patch("db.PostgresClient") as fake_pc:
        pool, _ = _fake_pool()
        fake_pc.pool = pool
        with pytest.raises(service_collab.CollabError):
            await svc.mark_read(user_id=str(uuid.uuid4()), notification_id="abc")


# ── 2) squad 受理自动流转 ────────────────────────────────────────────


def _fake_squad_row(squad_id: str, project_id, leader_id: int):
    from types import SimpleNamespace

    return SimpleNamespace(
        id=squad_id, code="SQD-1", project_id=project_id, name="s",
        description="", instructions="", owner_user_id=None, icon=None,
        leader_agent_id=leader_id, members=[{"type": "agent", "id": str(leader_id)}],
        enabled=True, created_by=uuid.uuid4(),
        created_at=None, updated_at=None,
    )


@pytest.mark.asyncio
async def test_assign_to_squad_auto_transitions_todo_once(wt_db, monkeypatch):
    """todo 任务派给 squad → in_progress 恰一次；leader 唤醒失败流转已在。"""
    from user_platform import service_squad
    from user_platform.models_work_task import WorkTask
    from user_platform.service_work_task import WorkTaskService

    svc = WorkTaskService()
    uid = str(uuid.uuid4())
    task = await svc.create(user_id=uid, title="受理流转", start_lifecycle=False,
                            assignee_type="squad", assignee_id=str(uuid.uuid4()))
    tid = task["id"]
    assert task["status"] == "todo"

    squad_id = str(uuid.uuid4())
    monkeypatch.setattr(service_squad, "_load_squad_for_actor",
                        AsyncMock(return_value=_fake_squad_row(squad_id, task["project_id"], 1)))
    monkeypatch.setattr(service_squad, "_ensure_leader_in_members", AsyncMock(return_value=None))
    monkeypatch.setattr(service_squad, "_build_squad_briefing", AsyncMock(return_value="brief"))

    async def boom(**kw):
        raise service_squad.SquadError("dispatch down")

    monkeypatch.setattr(service_squad, "_dispatch_to_leader", boom)

    # leader 唤醒失败 → SquadError 抛给调用方；**受理流转在派发成功之后**才做，
    # 派发失败就不改状态（代码注释：避免「任务已 in_progress 但 leader 根本没被
    # 唤醒」的假受理）。本用例钉住这个顺序语义。
    with pytest.raises(service_squad.SquadError):
        await service_squad.assign_to_squad(squad_id=squad_id, task_id=tid, requester_id=uid)
    row = await WorkTask.get(id=uuid.UUID(tid))
    assert row.status == "todo"

    # 派发成功后：todo → in_progress 恰一次，且状态事实落 activity 表
    async def fake_dispatch(**kw):
        return {"session_id": "sess-2", "run_started": True}

    monkeypatch.setattr(service_squad, "_dispatch_to_leader", fake_dispatch)
    out2 = await service_squad.assign_to_squad(squad_id=squad_id, task_id=tid, requester_id=uid)
    assert out2["accepted_transition"] is True
    row2 = await WorkTask.get(id=uuid.UUID(tid))
    assert row2.status == "in_progress"
    assert row2.status_category == "started"
    # 2026-11-23：受理流转从 reviews 轨迹改落 mc_work_task_activity 表。
    from user_platform.models_collab import TaskActivity

    acts = await TaskActivity.filter(task_id=row2.id, action="status_changed").all()
    assert len(acts) == 1
    assert acts[0].details["from"] == "todo" and acts[0].details["to"] == "in_progress"
    assert acts[0].details["reason"] == "squad 受理自动流转"

    # 再派一次（状态已是 in_progress）→ 不重复流转
    out3 = await service_squad.assign_to_squad(squad_id=squad_id, task_id=tid, requester_id=uid)
    assert out3["accepted_transition"] is False
    acts2 = await TaskActivity.filter(task_id=row2.id, action="status_changed").all()
    assert len(acts2) == 1  # 恰一次


@pytest.mark.asyncio
async def test_assign_to_squad_leaves_backlog_alone(wt_db, monkeypatch):
    """backlog 是停车场：squad 受理不动它的状态。"""
    from user_platform import service_squad
    from user_platform.models_work_task import WorkTask
    from user_platform.service_work_task import WorkTaskService

    svc = WorkTaskService()
    uid = str(uuid.uuid4())
    task = await svc.create(user_id=uid, title="backlog 不动", start_lifecycle=False,
                            status="backlog", assignee_type="squad",
                            assignee_id=str(uuid.uuid4()))
    tid = task["id"]

    squad_id = str(uuid.uuid4())
    monkeypatch.setattr(service_squad, "_load_squad_for_actor",
                        AsyncMock(return_value=_fake_squad_row(squad_id, task["project_id"], 1)))
    monkeypatch.setattr(service_squad, "_ensure_leader_in_members", AsyncMock(return_value=None))
    monkeypatch.setattr(service_squad, "_build_squad_briefing", AsyncMock(return_value="brief"))

    async def fake_dispatch(**kw):
        return {"session_id": "sess-3", "run_started": True}

    monkeypatch.setattr(service_squad, "_dispatch_to_leader", fake_dispatch)
    out = await service_squad.assign_to_squad(squad_id=squad_id, task_id=tid, requester_id=uid)
    assert out["accepted_transition"] is False
    row = await WorkTask.get(id=uuid.UUID(tid))
    assert row.status == "backlog"


# ── 3) Protocol 文本含等待纪律 ────────────────────────────────────────


def test_squad_protocol_has_wait_discipline():
    from user_platform.service_squad import _SQUAD_PROTOCOL

    text = _SQUAD_PROTOCOL.lower()
    # 接管先确保 in_progress（现文案：平台自动流转 + 仍是 todo 时不要自己转）
    assert "in_progress" in text and "todo" in text
    assert "automatically" in text
    # 缺输入转 blocked + 评论说明缺什么
    assert "blocked" in text and "what is missing" in text
    # 拿到输入（评论/mention）后回 in_progress
    assert "mention" in text


def test_squad_protocol_numbering_consistent():
    """编号连续（加了新条目后 1..11 不断档）。"""
    import re

    from user_platform.service_squad import _SQUAD_PROTOCOL

    nums = [int(m) for m in re.findall(r"^(\d+)\. ", _SQUAD_PROTOCOL, flags=re.M)]
    assert nums == list(range(1, len(nums) + 1))


def test_user_single_read_endpoint_is_user_face_and_admin_face_gated():
    """单条已读用户面端点存在（owner 域硬校验）；admin 面同形端点必须 admin 守卫。"""
    user_src = (_PROJECT / "user_platform" / "routes_user_notifications.py").read_text(
        encoding="utf-8")
    assert '@router.put("/{notification_id}/read")' in user_src
    assert "mark_notification_read_for_owner" in user_src

    admin_src = (_PROJECT / "server" / "admin.py").read_text(encoding="utf-8")
    block = admin_src.split('@router.put("/notifications/{notification_id}/read")', 1)[1]
    body = block.split("@router.", 1)[0]
    assert "await _require_admin(token)" in body  # 用户面不能借道 admin 端点


def test_system_def_status_notify_nodes_declare_to_status():
    from agent_service_v2.system_workflows import build_definition
    from agent_service_v2.workflow_schema import validate_def

    defn = build_definition()
    validate_def(defn)  # 加了 to_status 参数后仍过静态校验
    nodes = {n["id"]: n for n in defn["nodes"]}
    assert nodes["notify_review"].get("to_status") == "in_review"
    assert nodes["notify_blocked"].get("to_status") == "blocked"


# ── 4) status_changed 通知 metadata 带 to_status ─────────────────────


@pytest.mark.asyncio
async def test_activity_notify_passes_to_status_into_metadata():
    """status_changed 事件带 to_status → 落进通知 metadata['to_status']。"""
    from user_platform import service_collab

    uid = uuid.uuid4()
    task = {
        "id": str(uuid.uuid4()), "code": "WT-9", "user_id": str(uid),
        "title": "t", "status": "in_review", "assignee_type": None,
        "assignee_id": None, "created_by": str(uid),
    }
    written: list[dict] = []

    async def fake_upsert(data):
        written.append(data)
        return dict(data)

    with patch("db.PostgresClient") as fake_pc:
        fake_pc.upsert_notification = AsyncMock(side_effect=fake_upsert)
        fake_pc.pool = _fake_pool()[0]
        await service_collab._inbox_write(
            user_id=str(uid), event_type="collab.status_changed",
            title="待审核", message="m", task_id=task["id"], task_code=task["code"],
            to_status="in_review",
        )
    assert len(written) == 1
    md = written[0]["metadata"]
    assert md["to_status"] == "in_review"
    assert md["task_id"] == task["id"]


@pytest.mark.asyncio
async def test_activity_notify_omits_to_status_when_absent():
    from user_platform import service_collab

    uid = uuid.uuid4()
    task = {
        "id": str(uuid.uuid4()), "code": "WT-10", "user_id": str(uid),
        "title": "t", "status": "todo", "assignee_type": None,
        "assignee_id": None, "created_by": str(uid),
    }
    written: list[dict] = []

    async def fake_upsert(data):
        written.append(data)
        return dict(data)

    with (
        patch.object(service_collab, "_load_task", AsyncMock(return_value=task)),
        patch.object(service_collab, "_notify_subscribers",
                     AsyncMock(return_value=1)) as m_sub,
    ):
        n = await service_collab.activity_notify(
            task_id=task["id"], event_type="collab.status_changed",
            title="x", message="y",
        )
    assert n == 1
    # 未传 to_status → 调用方参数里没有该键（metadata 不会带 to_status）
    assert "to_status" not in m_sub.await_args.kwargs or m_sub.await_args.kwargs["to_status"] is None
