"""Worktree dispatch: a task on a worktree-mode environment gets shared-checkout
tags and an environment-scoped clone credential.

These are gateway-side units (no node involved). They lock down the contract the
node relies on: ``tags[workspace_mode]`` + ``tags[env_id]`` select the worktree
layout, and ``repo.repo_url`` carries the ENVIRONMENT's token rather than the
task's — that is what makes the shared checkout durable past any single task.
"""
from __future__ import annotations

import os
import sys
import uuid
from types import SimpleNamespace

import pytest
import pytest_asyncio

_proj = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _proj not in sys.path:
    sys.path.insert(0, _proj)

from user_platform import task_service as task_service_module
from user_platform.task_service import TaskService

ORIGIN = "http://127.0.0.1:8003"
CONTROL_TOKEN = "control-secret"
ENV_ID = uuid.uuid4()
PROJECT_ID = uuid.uuid4()


@pytest_asyncio.fixture
async def tortoise_db():
    from tortoise import Tortoise

    await Tortoise.init(
        db_url="sqlite::memory:",
        modules={
            "user_platform": [
                "user_platform.models_git",
                "user_platform.models_project",
                "user_platform.models_environment",
                "user_platform.models_task",
            ]
        },
    )
    await Tortoise.generate_schemas()
    try:
        yield
    finally:
        await Tortoise.close_connections()


@pytest.fixture(autouse=True)
def proxy_configured(monkeypatch):
    monkeypatch.setattr(task_service_module, "_git_proxy_origin", lambda: ORIGIN)
    monkeypatch.setattr(task_service_module, "_git_proxy_control_token", lambda: CONTROL_TOKEN)


@pytest.fixture(autouse=True)
def no_submodule_probe(monkeypatch):
    from user_platform import environment_service as env_service

    async def _empty():
        return []

    monkeypatch.setattr(env_service, "_project_submodule_paths", lambda _p: _empty())


def _task(task_id=uuid.uuid4()):
    return SimpleNamespace(
        id=task_id, user_id=uuid.uuid4(), provider="claude",
        config_snapshot={"env_mode": "shared", "env_id": str(ENV_ID)},
    )


@pytest.mark.asyncio
async def test_worktree_task_gets_env_tags_and_env_credential(tortoise_db):
    user_id = str(uuid.uuid4())
    from user_platform.models_environment import TaskEnvironment
    from user_platform.models_git import GitIdentity
    from user_platform.models_project import Project

    identity = await GitIdentity.create(
        id=uuid.uuid4(), user_id=uuid.UUID(user_id), platform="github", access_token="ghp_tok"
    )
    project = await Project.create(
        id=PROJECT_ID, user_id=uuid.UUID(user_id), name="proj", platform="github",
        repo_url="https://github.com/o/r.git", git_identity_id=identity.id,
    )
    env = await TaskEnvironment.create(
        id=ENV_ID, user_id=uuid.UUID(user_id), node_id="node-1",
        project_id=project.id, name="env",
        workspace_mode="worktree",
    )
    task = _task()
    task.user_id = uuid.UUID(user_id)
    task.config_snapshot = {"env_mode": "shared", "env_id": str(env.id)}
    # The task binding lets _effective_git_identity_id find the identity.
    # That call is `await filter(...).order_by(...).first()` — so `first` is a
    # callable returning an awaitable, not the value itself.
    binding = SimpleNamespace(git_identity_id=identity.id, project_id=project.id)

    class _Query:
        def __init__(self, row):
            self._row = row

        async def first(self):
            return self._row

    monkeypatch = pytest.MonkeyPatch()
    try:
        monkeypatch.setattr(
            task_service_module.ProjectTask, "filter",
            lambda **kw: SimpleNamespace(order_by=lambda _f: _Query(binding)),
        )
        service = TaskService()
        req = {"repo": {"repo_url": "https://github.com/o/r.git"}, "extra": {}}

        await service._apply_environment_workspace(req, task)

        tags = req["_session_tags"]
        assert tags["workspace_mode"] == "worktree"
        assert tags["env_id"] == str(env.id)
        # The URL carries the ENVIRONMENT's token, not the task's — that is what
        # lets the shared checkout outlive this task.
        assert f"{env.id}.main.rw." in req["repo"]["repo_url"]
        # Any direct credential the caller supplied was stripped: the node must
        # never end up with the identity's real token.
        assert "token" not in req["repo"]
    finally:
        monkeypatch.undo()


@pytest.mark.asyncio
async def test_shared_mode_task_keeps_task_scoped_clone(tortoise_db):
    """An environment in the default mode changes nothing."""
    user_id = str(uuid.uuid4())
    from user_platform.models_environment import TaskEnvironment

    env = await TaskEnvironment.create(
        id=ENV_ID, user_id=uuid.UUID(user_id), node_id="node-1",
        project_id=PROJECT_ID, name="env", workspace_mode="shared",
    )
    task = _task()
    task.user_id = uuid.UUID(user_id)
    task.config_snapshot = {"env_mode": "shared", "env_id": str(env.id)}
    monkeypatch = pytest.MonkeyPatch()
    try:
        service = TaskService()
        req = {"repo": {"repo_url": "https://github.com/o/r.git"}, "extra": {}}
        await service._apply_environment_workspace(req, task)
        assert "_session_tags" not in req
    finally:
        monkeypatch.undo()


@pytest.mark.asyncio
async def test_disabled_environment_refuses_worktree(tortoise_db):
    """A disabled env must NOT silently fall back to a per-task clone."""
    user_id = str(uuid.uuid4())
    from user_platform.models_environment import TaskEnvironment

    env = await TaskEnvironment.create(
        id=ENV_ID, user_id=uuid.UUID(user_id), node_id="node-1",
        project_id=PROJECT_ID, name="env", workspace_mode="worktree", enabled=False,
    )
    task = _task()
    task.user_id = uuid.UUID(user_id)
    task.config_snapshot = {"env_mode": "shared", "env_id": str(env.id)}
    monkeypatch = pytest.MonkeyPatch()
    try:
        service = TaskService()
        req = {"repo": {"repo_url": "https://github.com/o/r.git"}, "extra": {}}
        with pytest.raises(ValueError, match="environment_disabled"):
            await service._apply_environment_workspace(req, task)
    finally:
        monkeypatch.undo()


# ── external mode: adopt a directory that already exists on the node ────────


def _ext_env_kwargs(user_uuid, **overrides):
    """An external-path environment: no project, an adopted directory."""
    base = dict(
        id=uuid.uuid4(),
        user_id=user_uuid,
        node_id="node-1",
        project_id=None,
        name="env-ext",
        workspace_mode="external",
        external_path="/home/op/my-checkout",
    )
    base.update(overrides)
    return base


@pytest.mark.asyncio
async def test_external_env_emits_external_tags(tortoise_db):
    """An external-path env points the node at the adopted directory directly.

    No credential is rewritten: the tree already exists and carries its own git
    state, so there is nothing to clone and no token to mint. The tags are what
    the node's external-workdir code reads off the session spec.
    """
    user_id = str(uuid.uuid4())
    from user_platform.models_environment import TaskEnvironment

    env = await TaskEnvironment.create(**_ext_env_kwargs(uuid.UUID(user_id)))
    task = _task()
    task.user_id = uuid.UUID(user_id)
    task.config_snapshot = {"env_mode": "shared", "env_id": str(env.id)}
    service = TaskService()
    req = {"repo": {"repo_url": "https://github.com/o/r.git"}, "extra": {}}
    await service._apply_environment_workspace(req, task)

    tags = req["_session_tags"]
    assert tags["workspace_mode"] == "external"
    assert tags["env_id"] == str(env.id)
    assert tags["external_workdir"] == "/home/op/my-checkout"
    # The repo URL is left untouched: the node must NOT be handed a credential
    # it has no reason to use, and an old node that ignores the tag would clone
    # with whatever the task came with — which is correct for a fallback.
    assert req["repo"]["repo_url"] == "https://github.com/o/r.git"


@pytest.mark.asyncio
async def test_external_env_disabled_refuses(tortoise_db):
    """A disabled external env must refuse — not silently adopt then run."""
    user_id = str(uuid.uuid4())
    from user_platform.models_environment import TaskEnvironment

    env = await TaskEnvironment.create(
        **_ext_env_kwargs(uuid.UUID(user_id), enabled=False)
    )
    task = _task()
    task.user_id = uuid.UUID(user_id)
    task.config_snapshot = {"env_mode": "shared", "env_id": str(env.id)}
    service = TaskService()
    req = {"repo": {"repo_url": "https://github.com/o/r.git"}, "extra": {}}
    with pytest.raises(ValueError, match="environment_disabled"):
        await service._apply_environment_workspace(req, task)


@pytest.mark.asyncio
async def test_external_env_with_worktree_mode_is_conflict(tortoise_db):
    """external_path + workspace_mode=worktree cannot coexist.

    worktree would have to fetch into the operator's tree — the one thing
    adoption promises not to do. This row shape is refused at creation too;
    this test guards the dispatch path against a hand-edited row.
    """
    user_id = str(uuid.uuid4())
    from user_platform.models_environment import TaskEnvironment

    env = await TaskEnvironment.create(
        **_ext_env_kwargs(
            uuid.UUID(user_id), workspace_mode="worktree",
        )
    )
    task = _task()
    task.user_id = uuid.UUID(user_id)
    task.config_snapshot = {"env_mode": "shared", "env_id": str(env.id)}
    service = TaskService()
    req = {"repo": {"repo_url": "https://github.com/o/r.git"}, "extra": {}}
    with pytest.raises(ValueError, match="environment_worktree_external_conflict"):
        await service._apply_environment_workspace(req, task)
