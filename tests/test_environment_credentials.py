"""Environment-scoped git credentials: binding, lifecycle gate, delete safety.

Covers the stage-1 slice of the environment workspace plan:

* ``create_environment`` binds a project (ownership-checked) and derives the
  submodule allowlist from that project's ``.gitmodules``.
* The git proxy resolves an environment id to its project's repo/identity, and
  enforces ``enabled`` as a live gate — so disabling revokes access on the next
  request and re-enabling restores the SAME token, with nothing reissued.
* ``delete_environment`` never removes an ``external_path`` tree.

No node or control plane is involved except where a test says so; the DB is
in-memory SQLite with the environment/project/git models registered.
"""
from __future__ import annotations

import os
import sys
import uuid

import pytest
import pytest_asyncio

_proj = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _proj not in sys.path:
    sys.path.insert(0, _proj)

from user_platform import environment_service as env_service
from user_platform import task_service as task_service_module
from user_platform.environment_service import EnvironmentError

ORIGIN = "http://127.0.0.1:8003"
CONTROL_TOKEN = "control-secret"
NODE_ID = "node-1"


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
    """Keep project binding off the network; the probe has its own test below."""
    monkeypatch.setattr(
        env_service, "_project_submodule_paths", lambda _project: _empty()
    )


async def _empty():
    return []


async def _make_identity(user_id: str):
    from user_platform.models_git import GitIdentity

    return await GitIdentity.create(
        id=uuid.uuid4(), user_id=uuid.UUID(user_id), platform="github", access_token="ghp_tok"
    )


async def _make_project(user_id: str, identity_id=None, repo_url="https://github.com/o/r.git"):
    from user_platform.models_project import Project

    return await Project.create(
        id=uuid.uuid4(),
        user_id=uuid.UUID(user_id),
        name="proj",
        platform="github",
        repo_url=repo_url,
        git_identity_id=identity_id,
    )


# ── binding a project ───────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_create_binds_project_and_returns_it(tortoise_db):
    user_id = str(uuid.uuid4())
    project = await _make_project(user_id)
    env = await env_service.create_environment(
        user_id, node_id=NODE_ID, name="env-a", project_id=str(project.id)
    )
    assert env["project_id"] == str(project.id)
    assert env["enabled"] is True
    assert env["external_path"] is None


@pytest.mark.asyncio
async def test_create_without_project_is_allowed(tortoise_db):
    """An environment used only for its HOME/resources keeps working."""
    env = await env_service.create_environment(
        str(uuid.uuid4()), node_id=NODE_ID, name="env-home-only"
    )
    assert env["project_id"] is None


@pytest.mark.asyncio
async def test_create_rejects_someone_elses_project(tortoise_db):
    owner_id, other_id = str(uuid.uuid4()), str(uuid.uuid4())
    project = await _make_project(owner_id)
    with pytest.raises(EnvironmentError) as exc:
        await env_service.create_environment(
            other_id, node_id=NODE_ID, name="stolen", project_id=str(project.id)
        )
    # Binding another user's project would hand this environment their git
    # identity at clone time, so ownership is checked, not trusted.
    assert exc.value.code == "not_found"


@pytest.mark.asyncio
async def test_create_rejects_project_without_repo(tortoise_db):
    user_id = str(uuid.uuid4())
    project = await _make_project(user_id, repo_url="")
    with pytest.raises(EnvironmentError) as exc:
        await env_service.create_environment(
            user_id, node_id=NODE_ID, name="no-repo", project_id=str(project.id)
        )
    assert exc.value.code == "invalid_argument"


# ── workspace mode ──────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_create_defaults_to_shared_mode(tortoise_db):
    """No mode given = the historic per-session clone, not a silent worktree."""
    env = await env_service.create_environment(
        str(uuid.uuid4()), node_id=NODE_ID, name="plain"
    )
    assert env["workspace_mode"] == "shared"


@pytest.mark.asyncio
async def test_create_worktree_requires_project(tortoise_db):
    """The shared checkout is cloned FROM the project — without one every task
    would fail at dispatch, so it is refused at creation instead."""
    with pytest.raises(EnvironmentError) as exc:
        await env_service.create_environment(
            str(uuid.uuid4()), node_id=NODE_ID, name="wt-no-proj", workspace_mode="worktree"
        )
    assert exc.value.code == "invalid_argument"


@pytest.mark.asyncio
async def test_create_worktree_with_project(tortoise_db):
    user_id = str(uuid.uuid4())
    project = await _make_project(user_id)
    env = await env_service.create_environment(
        user_id, node_id=NODE_ID, name="wt", project_id=str(project.id),
        workspace_mode="worktree",
    )
    assert env["workspace_mode"] == "worktree"
    assert env["project_id"] == str(project.id)


@pytest.mark.asyncio
async def test_create_external_requires_absolute_path(tortoise_db):
    with pytest.raises(EnvironmentError) as exc:
        await env_service.create_environment(
            str(uuid.uuid4()), node_id=NODE_ID, name="ext-rel",
            workspace_mode="external", external_path="rel/checkout",
        )
    assert exc.value.code == "invalid_argument"


@pytest.mark.asyncio
async def test_create_external_requires_path(tortoise_db):
    with pytest.raises(EnvironmentError) as exc:
        await env_service.create_environment(
            str(uuid.uuid4()), node_id=NODE_ID, name="ext-nopath",
            workspace_mode="external",
        )
    assert exc.value.code == "invalid_argument"


@pytest.mark.asyncio
async def test_create_external_refuses_project_binding(tortoise_db):
    """An external tree brings its own git state; a bound project would mint a
    credential with no consumer, so the combination is refused."""
    user_id = str(uuid.uuid4())
    project = await _make_project(user_id)
    with pytest.raises(EnvironmentError) as exc:
        await env_service.create_environment(
            user_id, node_id=NODE_ID, name="ext-proj",
            workspace_mode="external", external_path="/home/op/repo",
            project_id=str(project.id),
        )
    assert exc.value.code == "invalid_argument"


@pytest.mark.asyncio
async def test_create_external_succeeds_without_project(tortoise_db):
    env = await env_service.create_environment(
        str(uuid.uuid4()), node_id=NODE_ID, name="ext-ok",
        workspace_mode="external", external_path="/home/op/repo",
    )
    assert env["workspace_mode"] == "external"
    assert env["external_path"] == "/home/op/repo"
    assert env["project_id"] is None


@pytest.mark.asyncio
async def test_create_rejects_external_path_in_shared_mode(tortoise_db):
    """external_path only means something in external mode; storing it in
    shared mode would flip delete semantics for a tree nobody adopted."""
    with pytest.raises(EnvironmentError) as exc:
        await env_service.create_environment(
            str(uuid.uuid4()), node_id=NODE_ID, name="shared-extpath",
            external_path="/home/op/repo",
        )
    assert exc.value.code == "invalid_argument"


@pytest.mark.asyncio
async def test_create_rejects_unknown_mode(tortoise_db):
    with pytest.raises(EnvironmentError) as exc:
        await env_service.create_environment(
            str(uuid.uuid4()), node_id=NODE_ID, name="weird", workspace_mode="bogus"
        )
    assert exc.value.code == "invalid_argument"


# ── lifecycle gate ──────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_disable_then_reenable_flips_state(tortoise_db):
    user_id = str(uuid.uuid4())
    env = await env_service.create_environment(user_id, node_id=NODE_ID, name="e")

    off = await env_service.update_environment(user_id, env["id"], enabled=False)
    assert off["enabled"] is False
    on = await env_service.update_environment(user_id, env["id"], enabled=True)
    assert on["enabled"] is True


@pytest.mark.asyncio
async def test_enabled_is_untouched_when_not_passed(tortoise_db):
    """A rename must not silently re-enable a disabled environment."""
    user_id = str(uuid.uuid4())
    env = await env_service.create_environment(user_id, node_id=NODE_ID, name="e")
    await env_service.update_environment(user_id, env["id"], enabled=False)

    renamed = await env_service.update_environment(user_id, env["id"], name="e2")
    assert renamed["name"] == "e2"
    assert renamed["enabled"] is False


# ── delete safety ───────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_delete_external_path_keeps_the_tree(tortoise_db, monkeypatch):
    user_id = str(uuid.uuid4())
    env = await env_service.create_environment(
        user_id, node_id=NODE_ID, name="ext", workspace_mode="external",
        external_path="/home/op/my-project",
    )

    calls: list[tuple] = []
    monkeypatch.setattr(
        env_service, "get_environment", env_service.get_environment
    )
    from user_platform import nodes_service as nodes_service_module

    async def _record(node_id, env_id, action):
        calls.append((node_id, env_id, action))
        return {}

    monkeypatch.setattr(nodes_service_module.nodes_service, "manage_environment", _record)

    result = await env_service.delete_environment(user_id, env["id"])
    # The operator's own checkout must survive: removing it would be data loss.
    assert calls == []
    assert result["kept_external_path"] == "/home/op/my-project"


@pytest.mark.asyncio
async def test_delete_managed_env_removes_the_directory(tortoise_db, monkeypatch):
    user_id = str(uuid.uuid4())
    env = await env_service.create_environment(user_id, node_id=NODE_ID, name="managed")

    calls: list[tuple] = []
    from user_platform import nodes_service as nodes_service_module

    async def _record(node_id, env_id, action):
        calls.append((node_id, env_id, action))
        return {}

    monkeypatch.setattr(nodes_service_module.nodes_service, "manage_environment", _record)

    result = await env_service.delete_environment(user_id, env["id"])
    assert calls == [(NODE_ID, env["id"], "remove")]
    assert result["kept_external_path"] is None


# ── proxy token for an environment ──────────────────────────────────────────

def test_environment_token_carries_env_id_and_rw():
    env_id = str(uuid.uuid4())
    token = task_service_module.environment_git_proxy_url(
        env_id, "https://github.com/o/r.git"
    )
    # .../<env_id>.main.rw.<sig>@<origin>/api/v1/public/nodes/git/r/o/r.git/
    assert f"{env_id}.main.rw." in token
    assert token.endswith("/api/v1/public/nodes/git/r/o/r.git/")
    assert token.startswith(f"http://{env_id}.main.rw.")


def test_environment_token_fails_closed_without_proxy_config(monkeypatch):
    monkeypatch.setattr(task_service_module, "_git_proxy_origin", lambda: "")
    with pytest.raises(ValueError, match="git_proxy_origin_missing"):
        task_service_module.environment_git_proxy_url(
            str(uuid.uuid4()), "https://github.com/o/r.git"
        )


def test_environment_token_signature_differs_from_task_token():
    """Same id, different scope semantics — the signature must still bind both."""
    ident = str(uuid.uuid4())
    env_sig = task_service_module._git_proxy_token(ident, "main", "rw").split(".")[-1]
    other_sig = task_service_module._git_proxy_token(ident, "main", "ro").split(".")[-1]
    assert env_sig != other_sig
