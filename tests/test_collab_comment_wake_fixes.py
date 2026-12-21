"""协作评论通道修复的行为测试（sqlite::memory:，无 PG、无外网）。

覆盖两处修复：
1. @mention 唤醒消息里的评论正文截断必须带明确指引（`collab.comment.list`），
   未截断时不加标记、总长度不膨胀。
2. 小队成员 agent 的进度评论不 @ 任何人时，若任务 assignee 正是它所在的小队
   → 兜底唤醒该 squad 的 leader；leader 自己评论 / 显式 @ 了别的 agent /
   作者不是该 squad 成员时都不追加。

运行：``.venv/Scripts/python.exe -m pytest tests/test_collab_comment_wake_fixes.py -q``
"""
from __future__ import annotations

import pathlib
import sys
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from tortoise import Tortoise  # noqa: E402


@pytest_asyncio.fixture
async def collab_db():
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


def _mk_task(user_id: uuid.UUID, **kw) -> dict:
    return {
        "id": str(uuid.uuid4()),
        "code": kw.get("code", "WT-3001"),
        "user_id": str(user_id),
        "title": kw.get("title", "任务"),
        "status": kw.get("status", "todo"),
        "assignee_type": kw.get("assignee_type"),
        "assignee_id": kw.get("assignee_id"),
        "created_by": str(user_id),
    }


def _mk_squad(leader_agent_id: int, members: list[dict[str, str]]):
    """service_squad.to_dict 所需的 Squad 行形状（SimpleNamespace）。"""
    return SimpleNamespace(
        id=uuid.uuid4(),
        code="SQD-TEST",
        project_id=uuid.uuid4(),
        name="测试小队",
        description="",
        instructions="",
        owner_user_id=None,
        icon=None,
        leader_agent_id=leader_agent_id,
        members=members,
        enabled=True,
        created_by=uuid.uuid4(),
        created_at=None,
        updated_at=None,
    )


# ── 1) 截断标记 ──────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_mention_wake_message_marks_truncation():
    from user_platform import service_collab
    from user_platform import agent_dispatch

    owner = uuid.uuid4()
    task = _mk_task(owner)
    long_body = "x" * 3000
    comment = SimpleNamespace(body=long_body)

    with patch.object(agent_dispatch, "start_agent_brief", AsyncMock()) as m_start:
        await service_collab._dispatch_agent_mention(
            agent_id="5", task=task, comment=comment, caller_user_id=str(owner)
        )

    content = m_start.await_args.kwargs["content"]
    assert "truncated" in content
    assert "collab.comment.list" in content
    assert f"task_id={task['id']}" in content
    # 正文被截到 2000 + 明确的截断指引，总长度不爆炸
    assert len(content) < 2400
    assert "x" * 2000 in content
    assert "x" * 2001 not in content


@pytest.mark.asyncio
async def test_mention_wake_message_no_marker_when_short():
    from user_platform import service_collab
    from user_platform import agent_dispatch

    owner = uuid.uuid4()
    task = _mk_task(owner)
    comment = SimpleNamespace(body="短评论，不需要截断")

    with patch.object(agent_dispatch, "start_agent_brief", AsyncMock()) as m_start:
        await service_collab._dispatch_agent_mention(
            agent_id="5", task=task, comment=comment, caller_user_id=str(owner)
        )

    content = m_start.await_args.kwargs["content"]
    assert "truncated" not in content
    assert "短评论，不需要截断" in content


# ── 2) 成员 agent 进度评论唤醒 squad leader ──────────────────────────


async def _add_comment_with_squad(
    *,
    task: dict,
    owner: uuid.UUID,
    body: str,
    author_type: str,
    author_id: str | None,
    squad,
):
    """跑一次 add_comment，返回 (out, captured dispatches)。"""
    from user_platform import service_collab, service_squad

    captured: list[dict] = []

    async def fake_dispatch(**kw):
        captured.append(kw)
        return None

    with (
        patch.object(service_collab, "_load_task", AsyncMock(return_value=task)),
        patch.object(service_collab, "_dispatch_agent_mention", side_effect=fake_dispatch),
        patch.object(service_collab, "_notify_subscribers", AsyncMock(return_value=0)),
        patch.object(service_squad, "get", AsyncMock(return_value=squad)),
    ):
        out = await service_collab.collab_service.add_comment(
            user_id=str(owner),
            task_id=task["id"],
            body=body,
            author_type=author_type,
            author_id=author_id,
        )
    return out, captured


@pytest.mark.asyncio
async def test_agent_member_progress_comment_wakes_squad_leader(collab_db):
    """成员 agent#42 发进度评论不 @ → 兜底唤醒该 squad 的 leader agent#7。"""
    owner = uuid.uuid4()
    squad = _mk_squad(
        leader_agent_id=7,
        members=[{"type": "agent", "id": "7"}, {"type": "agent", "id": "42"}],
    )
    task = _mk_task(owner, assignee_type="squad", assignee_id=str(squad.id))

    out, captured = await _add_comment_with_squad(
        task=task, owner=owner, body="扫描完成，已上报进度",
        author_type="agent", author_id="42", squad=squad,
    )
    assert [kw.get("agent_id") for kw in captured] == ["7"]
    assert out["mention_dispatch"]["agents_dispatched"] == 1


@pytest.mark.asyncio
async def test_squad_leader_own_comment_does_not_self_wake(collab_db):
    """leader 自己评论不唤自己（防自激励）。"""
    owner = uuid.uuid4()
    squad = _mk_squad(
        leader_agent_id=7,
        members=[{"type": "agent", "id": "7"}, {"type": "agent", "id": "42"}],
    )
    task = _mk_task(owner, assignee_type="squad", assignee_id=str(squad.id))

    _, captured = await _add_comment_with_squad(
        task=task, owner=owner, body="继续推进",
        author_type="agent", author_id="7", squad=squad,
    )
    assert captured == []


@pytest.mark.asyncio
async def test_agent_comment_with_explicit_agent_mention_skips_leader_fallback(collab_db):
    """作者已显式 @ 了别的 agent → 不再追加 leader（只派发言明的那个）。"""
    owner = uuid.uuid4()
    squad = _mk_squad(
        leader_agent_id=7,
        members=[{"type": "agent", "id": "7"}, {"type": "agent", "id": "42"}],
    )
    task = _mk_task(owner, assignee_type="squad", assignee_id=str(squad.id))

    _, captured = await _add_comment_with_squad(
        task=task, owner=owner, body="@agent:99 帮忙看一下",
        author_type="agent", author_id="42", squad=squad,
    )
    assert [kw.get("agent_id") for kw in captured] == ["99"]


@pytest.mark.asyncio
async def test_agent_author_not_squad_member_does_not_wake_leader(collab_db):
    """作者不是该 squad 成员（guest agent）→ 不追加 leader 唤醒。"""
    owner = uuid.uuid4()
    squad = _mk_squad(
        leader_agent_id=7,
        members=[{"type": "agent", "id": "7"}, {"type": "agent", "id": "42"}],
    )
    task = _mk_task(owner, assignee_type="squad", assignee_id=str(squad.id))

    _, captured = await _add_comment_with_squad(
        task=task, owner=owner, body="路过留个言",
        author_type="agent", author_id="88", squad=squad,
    )
    assert captured == []


@pytest.mark.asyncio
async def test_human_comment_on_squad_task_still_wakes_leader(collab_db):
    """回归：人评论兜底小队的原有行为不受 agent 分支影响。"""
    owner = uuid.uuid4()
    squad = _mk_squad(
        leader_agent_id=7,
        members=[{"type": "agent", "id": "7"}, {"type": "agent", "id": "42"}],
    )
    task = _mk_task(owner, assignee_type="squad", assignee_id=str(squad.id))

    _, captured = await _add_comment_with_squad(
        task=task, owner=owner, body="进展如何？",
        author_type="member", author_id=None, squad=squad,
    )
    assert [kw.get("agent_id") for kw in captured] == ["7"]


@pytest.mark.asyncio
async def test_agent_comment_on_agent_assigned_task_still_stays_silent(collab_db):
    """回归：任务 assignee 是 agent（非 squad）时，agent 作者仍不兜底。"""
    owner = uuid.uuid4()
    task = _mk_task(owner, assignee_type="agent", assignee_id="42")

    _, captured = await _add_comment_with_squad(
        task=task, owner=owner, body="已完成扫描",
        author_type="agent", author_id="42", squad=None,
    )
    assert captured == []