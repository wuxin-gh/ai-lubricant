"""任务进度聚合（``service_work_task_progress``）的行为测试。

运行：``.venv/Scripts/python.exe -m pytest tests/test_work_task_progress_endpoint.py -q``

覆盖：

1. 纯函数（无 IO，可直接跑）：
   - ``compute_stats``：total / by_status / overdue（终态不过期、自定义 done 类别、
     naive/aware 时间混用）；
   - ``collect_blockers``：status=blocked、``dispatch.last_error`` 非空、两者都命中
     只收一条；
   - ``assemble_tree``：stage 排序、递归嵌套、悬空 parent 丢弃、父子成环不死循环。
2. 异步聚合（sqlite::memory:，无 PG）：``build_progress`` 的返回结构键、树/会话/
   动态/阻塞/统计的串联结果和权限口径。
3. 路由注册：``GET /api/v1/users/work-tasks/{task_id}/progress`` 存在。
"""
from __future__ import annotations

import pathlib
import sys
import uuid
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from tortoise import Tortoise  # noqa: E402

from user_platform.models_collab import TaskComment  # noqa: E402
from user_platform.models_task import Task as Session  # noqa: E402
from user_platform.models_work_task import WorkTask  # noqa: E402
from user_platform.service_work_task import TaskError  # noqa: E402
from user_platform.service_work_task_progress import (  # noqa: E402
    assemble_tree,
    build_progress,
    collect_blockers,
    compute_stats,
)

_STATUS_CATEGORY = {
    "backlog": "unstarted",
    "todo": "unstarted",
    "in_progress": "started",
    "in_review": "started",
    "blocked": "started",
    "done": "done",
    "cancelled": "closed",
}


@pytest_asyncio.fixture
async def progress_db():
    """sqlite::memory:，注册任务层 + 会话层 + 评论表（无 PG）。"""
    await Tortoise.init(
        db_url="sqlite://:memory:",
        modules={
            "user_platform": [
                "user_platform.models_work_task",
                "user_platform.models_task",
                "user_platform.models_collab",
            ]
        },
    )
    await Tortoise.generate_schemas()
    try:
        yield
    finally:
        await Tortoise.close_connections()


async def _mk_task(user_id: uuid.UUID, code: str, **kw) -> WorkTask:
    status = kw.pop("status", "todo")
    return await WorkTask.create(
        id=uuid.uuid4(),
        code=code,
        user_id=user_id,
        title=kw.pop("title", f"任务 {code}"),
        status=status,
        status_category=kw.pop("status_category", _STATUS_CATEGORY.get(status, "unstarted")),
        priority=kw.pop("priority", 2),
        created_by=user_id,
        **kw,
    )


async def _mk_session(
    user_id: uuid.UUID, *, status: str = "processing", **kw
) -> Session:
    return await Session.create(
        id=uuid.uuid4(),
        user_id=user_id,
        kind="develop",
        content="会话内容",
        status=status,
        **kw,
    )


# ──────────────────────────────────────────────────────────────────────────
# 1) 纯函数
# ──────────────────────────────────────────────────────────────────────────


def test_compute_stats_counts_and_overdue():
    now = datetime(2026, 6, 1, tzinfo=timezone.utc)
    nodes = [
        # 非终态 + 已过期 → overdue
        {"status": "in_progress", "status_category": "started", "due_date": "2026-05-01T00:00:00+00:00"},
        # 非终态 + 未到期
        {"status": "todo", "status_category": "unstarted", "due_date": "2026-07-01T00:00:00+00:00"},
        # 内置终态 done：过期也不算 overdue
        {"status": "done", "status_category": "done", "due_date": "2026-01-01T00:00:00+00:00"},
        # 终态 cancelled（closed 类别）：过期也不算
        {"status": "cancelled", "status_category": "closed", "due_date": "2020-01-01T00:00:00+00:00"},
        # 自定义状态但类别 done：按终态处理
        {"status": "shipped", "status_category": "done", "due_date": datetime(2020, 1, 1)},
        # 无截止日期
        {"status": "todo", "status_category": "unstarted", "due_date": None},
    ]

    stats = compute_stats(nodes, now=now)

    assert stats["total"] == 6
    assert stats["by_status"] == {
        "in_progress": 1,
        "todo": 2,
        "done": 1,
        "cancelled": 1,
        "shipped": 1,
    }
    assert stats["overdue"] == 1

    # naive now（sqlite 口径）按 UTC 解释，结果一致
    naive_stats = compute_stats(nodes, now=datetime(2026, 6, 1))
    assert naive_stats["overdue"] == 1


def test_compute_stats_empty():
    stats = compute_stats([], now=datetime(2026, 6, 1, tzinfo=timezone.utc))
    assert stats == {"total": 0, "by_status": {}, "overdue": 0}


def test_collect_blockers_blocked_and_last_error():
    nodes = [
        # blocked，无派发错误
        {"id": "a", "code": "T-1", "status": "blocked", "dispatch": {"last_error": None}},
        # 非 blocked，但派发 last_error 非空（task_service 回写形状）
        {
            "id": "b",
            "code": "T-2",
            "status": "in_progress",
            "dispatch": {
                "last_error": {
                    "status": "blocked",
                    "reason": "dispatch_terminal_rejected",
                    "error": "节点控制面暂不可用",
                    "at": "2026-06-01T00:00:00+00:00",
                }
            },
        },
        # 健康节点
        {"id": "c", "code": "T-3", "status": "in_progress", "dispatch": {"last_error": None}},
        # blocked + last_error：只收一条，原因里附错误文本
        {"id": "d", "code": "T-4", "status": "blocked", "dispatch": {"last_error": {"error": "boom"}}},
    ]

    blockers = collect_blockers(nodes)

    assert [b["task_id"] for b in blockers] == ["a", "b", "d"]
    assert blockers[0] == {"task_id": "a", "code": "T-1", "reason": "任务状态为 blocked"}
    assert blockers[1]["code"] == "T-2"
    assert "节点控制面暂不可用" in blockers[1]["reason"]
    assert blockers[2]["reason"].startswith("任务状态为 blocked")
    assert "boom" in blockers[2]["reason"]


def test_assemble_tree_recursive_ordering_and_orphans():
    nodes = [
        {"id": "root", "code": "T-000", "parent_task_id": None, "stage": None},
        {"id": "c2", "code": "T-002", "parent_task_id": "root", "stage": 2},
        {"id": "c1", "code": "T-001", "parent_task_id": "root", "stage": 1},
        {"id": "g1", "code": "T-001-1", "parent_task_id": "c1", "stage": None},
        # 悬空 parent：不可从 root 到达 → 丢弃
        {"id": "orphan", "code": "T-999", "parent_task_id": "missing", "stage": None},
    ]

    tree = assemble_tree(nodes, "root")

    assert tree is not None
    assert tree["id"] == "root"
    assert [c["id"] for c in tree["children"]] == ["c1", "c2"]  # stage 1 在 2 前
    assert [c["id"] for c in tree["children"][0]["children"]] == ["g1"]
    assert tree["children"][1]["children"] == []


def test_assemble_tree_cycle_is_not_reachable():
    # 父子指针成环（a↔b），root 单独存在：环不可达，不递归死循环。
    nodes = [
        {"id": "root", "code": "T-000", "parent_task_id": None, "stage": None},
        {"id": "a", "code": "T-001", "parent_task_id": "b", "stage": None},
        {"id": "b", "code": "T-002", "parent_task_id": "a", "stage": None},
    ]

    tree = assemble_tree(nodes, "root")

    assert tree is not None
    assert tree["children"] == []


# ──────────────────────────────────────────────────────────────────────────
# 2) 异步聚合（sqlite::memory:）
# ──────────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_build_progress_full_structure(progress_db):
    uid = uuid.uuid4()
    now = datetime.now(timezone.utc)

    session = await _mk_session(
        uid,
        status="processing",
        workspace_state="ready",
        runtime_stage="running",
        runtime_stage_ok=True,
    )

    root = await _mk_task(
        uid,
        "T-001",
        title="根任务",
        status="in_progress",
        due_date=now - timedelta(days=3),  # 过期
        session_ids=[str(session.id)],
        acceptance_criteria=["能跑", "有日志"],
    )
    child1 = await _mk_task(
        uid,
        "T-002",
        title="子任务-阻塞",
        status="blocked",
        stage=1,
        parent_task_id=root.id,
        due_date=now + timedelta(days=3),
    )
    child2 = await _mk_task(
        uid,
        "T-003",
        title="子任务-派发失败",
        status="todo",
        stage=2,
        parent_task_id=root.id,
        due_date=now - timedelta(days=1),  # 过期
        custom_props={
            "system_dispatch": {
                "assignee": "agent:42",
                "session_id": "sess-old",
                "last_error": {
                    "status": "blocked",
                    "reason": "dispatch_terminal_rejected",
                    "error": "节点控制面暂不可用",
                    "at": now.isoformat(),
                },
            }
        },
    )
    grand = await _mk_task(
        uid,
        "T-004",
        title="孙任务-已完成",
        status="done",
        parent_task_id=child1.id,
        due_date=now - timedelta(days=10),  # 终态：不算 overdue
    )

    # 两条动态：child2 的更新（agent 评论，>200 字）+ child1 的 squad 系统动态。
    c_new = await TaskComment.create(
        task_id=child2.id,
        author_type="agent",
        author_id="42",
        body="进度" * 200,  # 400 字，验证截断
    )
    await TaskComment.filter(id=c_new.id).update(created_at=now - timedelta(minutes=5))
    c_old = await TaskComment.create(
        task_id=child1.id,
        author_type="system",
        author_id="squad-activity",
        body="[squad-activity] outcome=action reason=推进中",
    )
    await TaskComment.filter(id=c_old.id).update(created_at=now - timedelta(hours=2))

    result = await build_progress(user_id=str(uid), task_id=str(root.id))

    # —— 顶层结构键 ——
    assert set(result) == {"task", "tree", "recent_activity", "blockers", "stats"}
    assert set(result["task"]) == {
        "id", "code", "title", "status", "status_category", "assignee_type",
        "assignee_id", "priority", "due_date", "acceptance_criteria", "stage",
    }
    assert result["task"]["id"] == str(root.id)
    assert result["task"]["acceptance_criteria"] == ["能跑", "有日志"]

    # —— 树：stage 排序 + 递归孙节点 ——
    tree = result["tree"]
    assert tree["id"] == str(root.id)
    assert [c["id"] for c in tree["children"]] == [str(child1.id), str(child2.id)]
    assert [c["id"] for c in tree["children"][0]["children"]] == [str(grand.id)]

    # —— 会话摘要：来自 mc_tasks（真实列，无 run_status） ——
    sessions = tree["agent_sessions"]
    assert [s["id"] for s in sessions] == [str(session.id)]
    assert sessions[0]["status"] == "processing"
    assert sessions[0]["workspace_state"] == "ready"
    assert sessions[0]["runtime_stage"] == "running"
    assert sessions[0]["runtime_stage_ok"] is True
    assert "run_status" not in sessions[0]  # mc_tasks 没有这个列

    # —— 派发摘要 + 最近动态时间 ——
    child2_node = tree["children"][1]
    assert child2_node["dispatch"]["assignee"] == "agent:42"
    assert child2_node["dispatch"]["last_error"]["error"] == "节点控制面暂不可用"
    assert child2_node["last_activity_at"] is not None
    assert tree["children"][0]["last_activity_at"] is not None
    assert tree["children"][0]["children"][0]["last_activity_at"] is None

    # —— recent_activity：倒序 + 200 字截断 ——
    recent = result["recent_activity"]
    assert [r["task_id"] for r in recent] == [str(child2.id), str(child1.id)]
    assert len(recent[0]["body"]) == 200
    assert recent[0]["truncated"] is True
    assert recent[0]["task_code"] == "T-003"
    assert recent[1]["author_type"] == "system"
    assert recent[1]["truncated"] is False

    # —— blockers ——
    assert [b["task_id"] for b in result["blockers"]] == [str(child1.id), str(child2.id)]
    assert result["blockers"][0]["code"] == "T-002"
    assert "节点控制面暂不可用" in result["blockers"][1]["reason"]

    # —— stats ——
    assert result["stats"]["total"] == 4
    assert result["stats"]["by_status"] == {"in_progress": 1, "blocked": 1, "todo": 1, "done": 1}
    assert result["stats"]["overdue"] == 2  # root + child2；child1 未到期、grand 终态


@pytest.mark.asyncio
async def test_build_progress_permission_and_bad_id(progress_db):
    uid = uuid.uuid4()
    root = await _mk_task(uid, "T-001")

    # 别人的任务 → TaskError（route 层 404）
    with pytest.raises(TaskError):
        await build_progress(user_id=str(uuid.uuid4()), task_id=str(root.id))

    # 非法 UUID → TaskError（不是 500）
    with pytest.raises(TaskError):
        await build_progress(user_id=str(uid), task_id="not-a-uuid")

    # 只返回自己的任务，不会带出别人的子树
    other = await _mk_task(uuid.uuid4(), "T-001")
    await _mk_task(uuid.uuid4(), "T-002", parent_task_id=other.id)
    result = await build_progress(user_id=str(uid), task_id=str(root.id))
    assert result["stats"]["total"] == 1
    assert result["tree"]["children"] == []


# ──────────────────────────────────────────────────────────────────────────
# 3) 路由注册
# ──────────────────────────────────────────────────────────────────────────


def test_progress_route_registered():
    from user_platform.routes_work_task import router

    found = {
        (route.path, tuple(sorted(getattr(route, "methods", ()) or ())) )
        for route in router.routes
    }
    assert ("/api/v1/users/work-tasks/{task_id}/progress", ("GET",)) in found
    # /{task_id} 单任务路由仍在（路径段数不同，不冲突）
    assert ("/api/v1/users/work-tasks/{task_id}", ("GET",)) in found