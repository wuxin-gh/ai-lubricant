"""D12 收件箱 + D13 评论/产物/关系 的行为测试（sqlite::memory:，无 PG、无外网）。

运行：``.venv/Scripts/python.exe -m pytest tests/test_collab_service.py -q``

覆盖（docs/refactor/12-notify-inbox.md + 13-artifacts-comments.md 验收）：
1. 四张表落库（sqlite_master 实证）。
2. 评论：落库 + 正文 @mention 解析（@agent/@member）+ 评论者自动订阅 +
   订阅者收件箱（外部 outbox 写入 mock 计数）。
3. 产物版本化：同名同类型重传 → v2/v3（槽内 max+1）；不同名互不升版。
4. 关系 blocked_by：自引用拒绝、重复边幂等、双向视图（blocked_by/blocks）、移除。
5. 订阅：manual 关注/取关幂等；任务归属校验（别人的任务 404）。
6. my_inbox 分组与未读计数（直接写 notifications 表模拟）。
"""
from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio

import sys
import pathlib

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from tortoise import Tortoise  # noqa: E402


@pytest_asyncio.fixture
async def collab_db():
    """sqlite::memory:，注册 user_platform 协作域 + work_task 模型。"""
    await Tortoise.init(
        db_url="sqlite::memory:",
        modules={
            "user_platform": [
                "user_platform.models_work_task",
                "user_platform.models_collab",
            ],
        },
    )
    await Tortoise.generate_schemas()
    try:
        yield
    finally:
        await Tortoise.close_connections()


def _mk_task(user_id: uuid.UUID, title: str = "任务", **kw) -> dict:
    """同步构造任务 dict（service._load_task 的形状；不走 A2 的 create）。"""
    tid = uuid.uuid4()
    return {
        "id": str(tid),
        "code": kw.get("code", "WT-0001"),
        "user_id": str(user_id),
        "title": title,
        "status": kw.get("status", "todo"),
        "assignee_type": kw.get("assignee_type"),
        "assignee_id": kw.get("assignee_id"),
        "created_by": str(user_id),
    }


# ── 1) 四张表确实建出来 ──────────────────────────────────────────────


@pytest.mark.asyncio
async def collab_tables_registered():
    from tortoise import connections

    await Tortoise.init(
        db_url="sqlite::memory:",
        modules={"user_platform": ["user_platform.models_collab"]},
    )
    await Tortoise.generate_schemas()
    try:
        conn = connections.get("default")
        rows = await conn.execute_query_dict("SELECT name FROM sqlite_master WHERE type='table'")
        names = {r["name"] for r in rows}
        expected = {
            "mc_work_task_comment",
            "mc_work_task_deliverable",
            "mc_work_task_relation",
            "mc_work_task_subscription",
        }
        assert expected <= names, f"缺表：{expected - names}"
    finally:
        await Tortoise.close_connections()


# ── 2) 评论 + @mention 解析 + 自动订阅 ──────────────────────────────


@pytest.mark.asyncio
async def test_comment_mention_and_subscription(collab_db):
    from user_platform import service_collab
    from user_platform.models_collab import TaskComment, TaskSubscription, parse_mentions

    owner = uuid.uuid4()
    task = _mk_task(owner, code="WT-1001")
    agent_id = "42"
    member_id = str(uuid.uuid4())

    # 正文解析：@agent + @member 各一条
    body = f"@agent:{agent_id} 请看一下；@member:{member_id} 你也看看"
    parsed = parse_mentions(body)
    assert {"type": "agent", "id": agent_id} in parsed
    assert {"type": "member", "id": member_id} in parsed

    captured: dict = {}

    async def fake_dispatch(**kw):
        captured.update(kw)
        return None

    with (
        patch.object(service_collab, "_load_task", AsyncMock(return_value=task)),
        patch.object(service_collab, "_dispatch_agent_mention", side_effect=fake_dispatch),
        patch.object(service_collab, "_notify_subscribers", AsyncMock(return_value=1)) as m_sub,
    ):
        out = await service_collab.collab_service.add_comment(
            user_id=str(owner), task_id=task["id"], body=body
        )

    # 评论落库 + mentions 合并去重（正文解析结果进 JSONB）
    row = await TaskComment.get(id=uuid.UUID(out["id"]))
    assert row.body == body
    mentions = row.mentions
    assert {"type": "agent", "id": agent_id} in mentions
    assert {"type": "member", "id": member_id} in mentions

    # @agent 被派发（best-effort dispatch 被调用）
    assert captured.get("agent_id") == agent_id
    assert out["mention_dispatch"]["agents_dispatched"] == 1

    # 评论者自动订阅
    sub = await TaskSubscription.get_or_none(task_id=row.task_id, user_id=owner)
    assert sub is not None and sub.reason == "commenter"

    # 订阅者收件箱被调用（排除评论者本人的计数 ≥0；具体断言在 mock 上）
    assert m_sub.await_count == 1


@pytest.mark.asyncio
async def test_comment_empty_body_rejected(collab_db):
    from user_platform import service_collab

    owner = uuid.uuid4()
    task = _mk_task(owner)
    with (
        patch.object(service_collab, "_load_task", AsyncMock(return_value=task)),
        pytest.raises(service_collab.CollabError),
    ):
        await service_collab.collab_service.add_comment(
            user_id=str(owner), task_id=task["id"], body="   "
        )


# ── 3) 产物版本化：同名同类型重传 = v2/v3 ──────────────────────────


@pytest.mark.asyncio
async def test_deliverable_versioning(collab_db):
    from user_platform import service_collab
    from user_platform.models_collab import TaskDeliverable

    owner = uuid.uuid4()
    task = _mk_task(owner)

    async def fake_load(tid):
        return task

    with (
        patch.object(service_collab, "_load_task", side_effect=fake_load),
        patch.object(service_collab, "_notify_subscribers", AsyncMock(return_value=0)),
    ):
        svc = service_collab.collab_service
        v1 = await svc.add_deliverable(
            user_id=str(owner), task_id=task["id"], name="report.pdf",
            uri="u://1", kind="document", size_bytes=100,
        )
        assert v1["version"] == 1
        # 重传同名同类型 → v2
        v2 = await svc.add_deliverable(
            user_id=str(owner), task_id=task["id"], name="report.pdf",
            uri="u://2", kind="document", size_bytes=120,
        )
        assert v2["version"] == 2
        # 不同名 → 自己的 v1（不蹭 report.pdf 的版本号）
        other = await svc.add_deliverable(
            user_id=str(owner), task_id=task["id"], name="shot.png",
            uri="u://3", kind="image",
        )
        assert other["version"] == 1
        # 同名不同类型 → 新槽 v1
        cross = await svc.add_deliverable(
            user_id=str(owner), task_id=task["id"], name="report.pdf",
            uri="u://4", kind="image",
        )
        assert cross["version"] == 1

        # 列表分槽：latest + versions 升序（同名不同类是不同槽，用 (name,kind) 索引）
        slots = await svc.list_deliverables(user_id=str(owner), task_id=task["id"])
        by_slot = {(s["name"], s["kind"]): s for s in slots}
        assert by_slot[("report.pdf", "document")]["latest_version"]["version"] == 2
        assert by_slot[("report.pdf", "document")]["version_count"] == 2
        assert by_slot[("report.pdf", "document")]["versions"][0]["version"] == 1
        assert by_slot[("report.pdf", "image")]["latest_version"]["version"] == 1
        assert by_slot[("shot.png", "image")]["latest_version"]["version"] == 1

        # 删一个版本：v2 删掉后 latest 回 v1
        await svc.delete_deliverable(
            user_id=str(owner), task_id=task["id"], deliverable_id=v2["id"]
        )
        slots = await svc.list_deliverables(user_id=str(owner), task_id=task["id"])
        by_slot = {(s["name"], s["kind"]): s for s in slots}
        assert by_slot[("report.pdf", "document")]["latest_version"]["version"] == 1

    assert await TaskDeliverable.all().count() == 3


# ── 4) 关系 blocked_by：守卫 + 双向视图 ─────────────────────────────


@pytest.mark.asyncio
async def test_relation_blocked_by_guards(collab_db):
    from user_platform import service_collab

    owner = uuid.uuid4()
    t1 = _mk_task(owner, code="WT-A")
    t2 = _mk_task(owner, code="WT-B")

    async def fake_load(tid):
        return t1 if str(tid) == t1["id"] else t2

    with patch.object(service_collab, "_load_task", side_effect=fake_load):
        svc = service_collab.collab_service

        # 自引用拒绝
        with pytest.raises(service_collab.CollabError):
            await svc.add_relation(user_id=str(owner), from_task_id=t1["id"], to_task_id=t1["id"])

        # 加边
        rel = await svc.add_relation(user_id=str(owner), from_task_id=t1["id"], to_task_id=t2["id"])
        assert rel["rel_type"] == "blocked_by"

        # 重复边幂等（返回既有）
        again = await svc.add_relation(user_id=str(owner), from_task_id=t1["id"], to_task_id=t2["id"])
        assert again["id"] == rel["id"]

        # 双向视图：t1 的 blocked_by 有 t2；t2 的 blocks 有 t1
        v1 = await svc.list_relations(user_id=str(owner), task_id=t1["id"])
        v2 = await svc.list_relations(user_id=str(owner), task_id=t2["id"])
        assert [r["to_task_id"] for r in v1["blocked_by"]] == [t2["id"]]
        assert [r["from_task_id"] for r in v2["blocks"]] == [t1["id"]]

        # 移除
        assert await svc.remove_relation(
            user_id=str(owner), from_task_id=t1["id"], to_task_id=t2["id"]
        )
        v1 = await svc.list_relations(user_id=str(owner), task_id=t1["id"])
        assert v1["blocked_by"] == []


# ── 5) 订阅：manual + 归属校验 ──────────────────────────────────────


@pytest.mark.asyncio
async def test_subscription_manual_and_ownership(collab_db):
    from user_platform import service_collab
    from user_platform.models_collab import TaskSubscription

    owner = uuid.uuid4()
    stranger = uuid.uuid4()
    task = _mk_task(owner)

    with patch.object(service_collab, "_load_task", AsyncMock(return_value=task)):
        svc = service_collab.collab_service
        sub = await svc.subscribe(user_id=str(owner), task_id=task["id"])
        assert sub["reason"] == "manual"
        # 幂等
        sub2 = await svc.subscribe(user_id=str(owner), task_id=task["id"], reason="creator")
        assert sub2["reason"] == "manual"  # 已存在不覆盖
        # 取关
        assert await svc.unsubscribe(user_id=str(owner), task_id=task["id"]) is True
        assert await TaskSubscription.filter(task_id=task["id"]).count() == 0

    # 别人的任务（_load_task 抛 TaskNotFound）→ 404 形
    with patch.object(
        service_collab, "_load_task",
        AsyncMock(side_effect=service_collab.TaskNotFound("任务不存在")),
    ):
        with pytest.raises(service_collab.TaskNotFound):
            await service_collab.collab_service.subscribe(
                user_id=str(stranger), task_id=task["id"]
            )


# ── 6) my_inbox 分组与未读数（直写 notifications 表模拟）────────────


@pytest.mark.asyncio
async def test_my_inbox_groups_and_unread(collab_db):
    from user_platform import service_collab

    me = uuid.uuid4()

    class FakeConn:
        async def fetchval(self, sql, *args):
            if "count(*)" not in sql:
                return 0
            if "status='unread'" in sql:
                return 1
            return 3

        async def fetch(self, sql, *args):
            seq = [0]

            def row(event, status):
                seq[0] += 1
                return {
                    "id": seq[0],
                    "event_type": event,
                    "status": status,
                    "title": "t",
                    "message": "m",
                    "metadata": "{}",
                    "created_at": "2026-10-27T00:00:00",
                }
            return [
                row("collab.mention", "unread"),
                row("collab.comment", "read"),
                row("collab.mention", "read"),
            ]

    class FakePool:
        def acquire(self):
            import contextlib

            @contextlib.asynccontextmanager
            async def _ctx():
                yield FakeConn()
            return _ctx()

    with patch("db.PostgresClient") as fake_pc:
        fake_pc.pool = FakePool()
        out = await service_collab.collab_service.my_inbox(user_id=str(me))

    assert out["total"] == 3 and out["unread"] == 1
    groups = [it["group"] for it in out["items"]]
    assert groups.count("mention") == 2 and groups.count("comment") == 1
