from __future__ import annotations

import pytest

import uuid
from types import SimpleNamespace

from user_platform.routes_task import CreateTaskReq

pytestmark = pytest.mark.asyncio
from user_platform.task_service import TaskService


def _task() -> SimpleNamespace:
    # provider 缺省 = 走 req.provider（claude）——与任务行已有 provider 时的
    # 优先级口径互验。config_snapshot：_build_session 的 env_mode 分支会读
    # （71c01883 起），桩上必须给，否则 AttributeError 先于断言发生。
    return SimpleNamespace(
        id=uuid.UUID("11111111-2222-3333-4444-555555555555"),
        provider="",
        config_snapshot={},
    )


async def test_task_auto_branch_builds_create_branch_payload() -> None:
    session = await TaskService()._build_session(
        {
            "provider": "claude",
            "repo": {
                "repo_url": "https://example.com/acme/repo.git",
                "branch_mode": "auto",
            },
        },
        _task(),
    )

    assert session["git"] == {
        "url": "https://example.com/acme/repo.git",
        "branch": "",
        "createBranch": True,
        "newBranch": "task/11111111-2222-3333-4444-555555555555",
    }


async def test_task_existing_branch_builds_checkout_payload() -> None:
    session = await TaskService()._build_session(
        {
            "provider": "claude",
            "repo": {
                "repo_url": "https://example.com/acme/repo.git",
                "branch_mode": "existing",
                "branch": "feature/existing",
            },
        },
        _task(),
    )

    assert session["git"] == {
        "url": "https://example.com/acme/repo.git",
        "branch": "feature/existing",
    }


def test_create_task_request_allows_empty_content() -> None:
    body = CreateTaskReq()
    assert body.content == ""
