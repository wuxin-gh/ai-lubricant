"""agent_dispatch 派发去重的投递语义（2026-11-15 评论闭环）。

去重命中（同任务同智能体在途会话）不再静默吞掉唤醒内容——改为投递到在途
会话（multica Continue 语义）；投递失败降级放行走新建会话路径，绝不吞内容。
"""
from __future__ import annotations

import sys
import pathlib
from unittest.mock import AsyncMock, patch

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from user_platform import agent_dispatch  # noqa: E402


@pytest.mark.asyncio
async def test_deduped_delivers_content_to_active_session():
    """去重命中 → 内容投递到在途会话（不新建、不吞）。"""
    with (
        patch.object(
            agent_dispatch, "_find_active_issue_session", AsyncMock(return_value=("sess-active", "00000000-0000-0000-0000-000000000002"))
        ),
        patch.object(
            agent_dispatch, "_deliver_to_active_session", AsyncMock(return_value=True)
        ) as m_deliver,
        patch(
            "user_platform.service_work_task._resolve_agent_runtime",
            AsyncMock(return_value={"env_id": "11111111-1111-1111-1111-111111111111"}),
        ),
    ):
        out = await agent_dispatch.start_agent_brief(
            agent_id=41,
            owner_user_id="00000000-0000-0000-0000-000000000001",
            content="New comment on task ...",
            extra={"issue_id": "00000000-0000-0000-0000-000000000002"},
        )
    assert out["action"] == "deduped"
    assert out["session_id"] == "sess-active"
    # 投递带原文内容
    assert m_deliver.await_count == 1
    assert "New comment" in m_deliver.await_args.kwargs["content"]


@pytest.mark.asyncio
async def test_deduped_delivery_failure_falls_through_to_fresh_session():
    """投递失败（runtime 不可用等）→ 放行新建会话，内容不吞。"""
    created: dict = {}

    async def fake_create_task(user_id, req, defer_dispatch=False):
        created.update(req)
        return {"id": "sess-new"}

    with (
        patch.object(
            agent_dispatch, "_find_active_issue_session", AsyncMock(return_value=("sess-active", "00000000-0000-0000-0000-000000000002"))
        ),
        patch.object(
            agent_dispatch, "_deliver_to_active_session", AsyncMock(return_value=False)
        ),
        # 唤醒走 create_task 正路（stub 掉避免连库/连节点）
        patch("user_platform.task_service.task_service.create_task", side_effect=fake_create_task),
        patch(
            "user_platform.service_work_task._bind_session_issue", AsyncMock(return_value=None)
        ),
        patch(
            "user_platform.service_work_task._resolve_agent_runtime",
            AsyncMock(return_value={"env_id": "11111111-1111-1111-1111-111111111111"}),
        ),
    ):
        out = await agent_dispatch.start_agent_brief(
            agent_id=41,
            owner_user_id="00000000-0000-0000-0000-000000000001",
            content="New comment on task ...",
            extra={"issue_id": "00000000-0000-0000-0000-000000000002"},
        )
    assert out["action"] == "start_session"
    assert out["session_id"] == "sess-new"
    # 新会话内容完整带上
    assert "New comment" in created["content"]


@pytest.mark.asyncio
async def test_deduped_delivery_failure_keeps_active_session():
    """在途会话投递失败（节点抖动）→ 不新建会话，等重派后自动重投。

    2026-11-23：节点离线期间每次 mention 都回退新建会话，会把一次节点抖动
    放大成会话风暴（TASK-005 实测 7 分钟 6 个会话）。内容已由 send_task_message
    落成 failed 行，重派成功后会由 _deliver_inflight_after_redispatch 重投。
    """
    with (
        patch.object(
            agent_dispatch, "_find_active_issue_session", AsyncMock(return_value=("sess-active", "00000000-0000-0000-0000-000000000002"))
        ),
        patch.object(
            agent_dispatch, "_deliver_to_active_session", AsyncMock(return_value=False)
        ),
        patch.object(agent_dispatch, "_session_still_active", AsyncMock(return_value=True)),
        patch("user_platform.task_service.task_service.create_task", AsyncMock()) as m_create,
        patch(
            "user_platform.service_work_task._resolve_agent_runtime",
            AsyncMock(return_value={"env_id": "11111111-1111-1111-1111-111111111111"}),
        ),
    ):
        out = await agent_dispatch.start_agent_brief(
            agent_id=41,
            owner_user_id="00000000-0000-0000-0000-000000000001",
            content="New comment on task ...",
            extra={"issue_id": "00000000-0000-0000-0000-000000000002"},
        )
    assert out["action"] == "deferred"
    assert out["session_id"] == "sess-active"
    assert m_create.await_count == 0


@pytest.mark.asyncio
async def test_deduped_delivery_carries_task_context():
    """投递正文包含 task_id，智能体能自己定位任务读增量评论。"""
    captured: dict = {}

    async def fake_deliver(**kw):
        captured.update(kw)
        return True

    with (
        patch.object(
            agent_dispatch, "_find_active_issue_session", AsyncMock(return_value=("sess-active", "00000000-0000-0000-0000-000000000002"))
        ),
        patch.object(agent_dispatch, "_deliver_to_active_session", side_effect=fake_deliver),
        patch(
            "user_platform.service_work_task._resolve_agent_runtime",
            AsyncMock(return_value={"env_id": "11111111-1111-1111-1111-111111111111"}),
        ),
    ):
        await agent_dispatch.start_agent_brief(
            agent_id=41,
            owner_user_id="00000000-0000-0000-0000-000000000001",
            content="Task id: 00000000-0000-0000-0000-000000000009\n\nA new comment mentions you.",
            extra={"issue_id": "00000000-0000-0000-0000-000000000009"},
        )
    assert "00000000-0000-0000-0000-000000000009" in captured["content"]
