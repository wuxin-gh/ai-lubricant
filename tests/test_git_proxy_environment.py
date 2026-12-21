"""Proxy-side resolution: an environment token resolves to its project's repo.

This is the half of the environment credential that runs in the *control*
service (``node_server.git_proxy``), where it reads raw SQL rather than the
gateway's ORM. The pool is faked so the resolution rules can be exercised
without PostgreSQL: which table the id lands in decides the path, and the
environment's ``enabled`` flag is the live revocation gate.

The credential itself is never invented here — it is read from
``mc_git_identities`` at request time, exactly as the task path does.
"""
from __future__ import annotations

import os
import sys
import uuid

import pytest

_proj = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _proj not in sys.path:
    sys.path.insert(0, _proj)

from node_server import git_proxy


class _FakeConn:
    """Answers the handful of ``fetchrow`` queries ``_resolve`` issues.

    Keyed by a substring of the SQL so a test declares only the rows it cares
    about; anything unmatched returns None, which is what a missing row does.

    Needle matching is first-match-wins in declaration order. Careful with
    supersets: the multi-git config query embeds ``FROM agents WHERE env_id``
    in a subquery, so the agents needle must stay BELOW any dedicated
    ``mc_agent_git_repos`` needle in the list (or test rows can shadow the
    config lookup).
    """

    def __init__(self, rows: list[tuple[str, dict | None]]):
        self.rows = rows

    async def fetchval(self, sql: str, *args):
        row = await self.fetchrow(sql, *args)
        if not row:
            return None
        return next(iter(row.values()), None)

    async def fetchrow(self, sql: str, *args):
        for needle, row in self.rows:
            if needle in sql:
                # A callable row inspects the bound args, so a test can prove
                # *which* id the resolver chose (precedence, not just "a token").
                # A callable returning None DECLINES (fall through to the next
                # needle) — that is how the agents needle defers the multi-git
                # config query to its own entry.
                answer = row(sql, args) if callable(row) else row
                if answer is not None or not callable(row):
                    return answer
        return None


class _FakePool:
    def __init__(self, conn: _FakeConn):
        self._conn = conn

    def acquire(self):
        return _Acquire(self._conn)


class _Acquire:
    def __init__(self, conn):
        self._conn = conn

    async def __aenter__(self):
        return self._conn

    async def __aexit__(self, *exc):
        return False


@pytest.fixture
def fake_pool(monkeypatch):
    def _install(rows):
        # ``_resolve*`` do ``from .shared_store import pool`` inside the function
        # body, so the patch has to land on shared_store — patching the git_proxy
        # module attribute would have no effect on the already-bound local name.
        from node_server import shared_store

        monkeypatch.setattr(shared_store, "pool", lambda: _FakePool(_FakeConn(rows)))

    return _install


ENV_ID = uuid.uuid4()
PROJECT_ID = uuid.uuid4()
IDENTITY_ID = uuid.uuid4()
AGENT_IDENTITY_ID = uuid.uuid4()
OWNER_ID = str(uuid.uuid4())


def _env_rows(
    *,
    enabled=True,
    project_id=PROJECT_ID,
    submodule_paths=None,
    git_identity_id=None,
    repo_url=None,
    project_identity_id=IDENTITY_ID,
):
    # Keys mirror the real SELECT (agents row carries the runtime columns since
    # the D6 merge); a fake that omits one makes the resolver raise KeyError,
    # which is a test-shape bug, not a product bug.

    # The identity fetchrow is callable so it can answer by id: precedence is
    # *which identity the resolver asked for*, not just "it got a token". The
    # agent identity returns a distinct token so the test asserts it wins.
    def _identity_row(sql: str, args):
        asked = str(args[0]) if args else ""
        if asked == str(AGENT_IDENTITY_ID):
            return {"username": "agent-user", "access_token": "ghp_agent_token"}
        if asked == str(project_identity_id):
            return {"username": "project-user", "access_token": "ghp_project_token"}
        return None

    return [
        ("FROM mc_tasks WHERE id", None),  # id is not a task → environment path
        (
            "FROM agents WHERE env_id",
            # The multi-git config query embeds this needle in a subquery
            # (… agent_id=(SELECT id FROM agents WHERE env_id=$2)); a config
            # lookup must fall through to its own needle, not get the agents
            # row shadowed onto it.
            lambda sql, args: None if "mc_agent_git_repos" in sql else {
                "enabled": enabled,
                "project_id": project_id,
                "submodule_paths": submodule_paths,
                "git_identity_id": git_identity_id,
                "repo_url": repo_url,
                "user_id": OWNER_ID,
            },
        ),
        (
            "FROM mc_projects WHERE id",
            {"repo_url": "https://github.com/o/r.git", "git_identity_id": project_identity_id},
        ),
        ("FROM mc_git_identities WHERE id", _identity_row),
    ]


@pytest.mark.asyncio
async def test_environment_resolves_to_its_projects_repo(fake_pool):
    fake_pool(_env_rows())
    target = await git_proxy._resolve(str(ENV_ID), "main")
    assert target.repo_url == "https://github.com/o/r.git"
    # The real credential is read at request time and injected upstream; the
    # node only ever held the signed proxy token. No agent identity bound →
    # the project's identity answers.
    assert target.access_token == "ghp_project_token"
    assert target.username == "project-user"


@pytest.mark.asyncio
async def test_disabled_environment_is_revoked(fake_pool):
    fake_pool(_env_rows(enabled=False))
    with pytest.raises(git_proxy._GitProxyError) as exc:
        await git_proxy._resolve(str(ENV_ID), "main")
    assert exc.value.status == 403
    # The message names the switch to flip, rather than sending the operator
    # looking at the token.
    assert "disabled" in exc.value.message


@pytest.mark.asyncio
async def test_missing_environment_is_revoked(fake_pool):
    fake_pool([("FROM mc_tasks WHERE id", None), ("FROM agents WHERE env_id", None)])
    with pytest.raises(git_proxy._GitProxyError) as exc:
        await git_proxy._resolve(str(ENV_ID), "main")
    assert exc.value.status == 403


@pytest.mark.asyncio
async def test_environment_without_project_has_no_repo(fake_pool):
    fake_pool(_env_rows(project_id=None))
    with pytest.raises(git_proxy._GitProxyError) as exc:
        await git_proxy._resolve(str(ENV_ID), "main")
    assert exc.value.status == 404
    assert "no bound project" in exc.value.message


@pytest.mark.asyncio
async def test_environment_submodule_allowlist_is_carried(fake_pool):
    # The environment stores the paths in their own column, so the value IS the
    # list (unlike the task path, which digs it out of config_snapshot).
    fake_pool(_env_rows(submodule_paths=["o/sib.git"]))
    target = await git_proxy._resolve(str(ENV_ID), "main")
    assert target.submodule_paths == ["o/sib.git"]


# ── 智能体自己的 git 绑定（用户口径：git 跟人走，一个智能体一个仓库）──
# 智能体显式绑了 repo_url / git_identity_id 时，以智能体为准，不再回落项目。
# 都空时才回落项目（历史行为）。「按用户任意取一个」的隐式兜底不做——
# 多凭据时猜错会把代码推到错误的账号下。


@pytest.mark.asyncio
async def test_agent_repo_url_takes_precedence_over_project(fake_pool):
    # 智能体显式绑了仓库地址 + 自己的 identity：两者都以智能体为准，
    # 不碰项目仓库、不用项目凭据。
    fake_pool(
        _env_rows(
            repo_url="https://github.com/me/agent-repo.git",
            git_identity_id=AGENT_IDENTITY_ID,
        )
    )
    target = await git_proxy._resolve(str(ENV_ID), "main")
    assert target.repo_url == "https://github.com/me/agent-repo.git"
    assert target.access_token == "ghp_agent_token"


@pytest.mark.asyncio
async def test_agent_identity_wins_while_repo_still_from_project(fake_pool):
    # 智能体只绑了 identity、没绑 repo_url：仓库仍来自项目，凭据用智能体自己的。
    fake_pool(_env_rows(git_identity_id=AGENT_IDENTITY_ID))
    target = await git_proxy._resolve(str(ENV_ID), "main")
    assert target.repo_url == "https://github.com/o/r.git"  # 项目仓库
    assert target.access_token == "ghp_agent_token"  # 智能体凭据优先


@pytest.mark.asyncio
async def test_agent_repo_url_rejects_unknown_scope(fake_pool):
    # 智能体绑了自己的仓库时，「项目关联」不可达：未命中多 git 配置行的非 main
    # scope 仍然直接拒（签名 token 不能被指向任何别处）。
    fake_pool(_env_rows(
        repo_url="https://github.com/me/agent-repo.git",
        git_identity_id=AGENT_IDENTITY_ID,
    ))
    with pytest.raises(git_proxy._GitProxyError) as exc:
        await git_proxy._resolve(str(ENV_ID), str(uuid.uuid4()))
    assert exc.value.status == 403


@pytest.mark.asyncio
async def test_agent_git_config_scope_resolves_named_repo(fake_pool):
    # 多 git 配置：scope = mc_agent_git_repos.id 命中该智能体的配置行 → 路由到
    # 该行的 repo_url/git_identity_id（r/ 子模块白名单是主仓专属，追加仓为空）。
    config_id = uuid.uuid4()
    extra_identity = uuid.uuid4()

    def _config_row(sql: str, args):
        if "FROM mc_agent_git_repos" in sql:
            return {"repo_url": "https://github.com/me/docs-site.git", "git_identity_id": extra_identity}
        return None

    def _identity_row(sql: str, args):
        asked = str(args[0]) if args else ""
        if asked == str(extra_identity):
            return {"username": "docs-user", "access_token": "ghp_docs_token"}
        return None

    fake_pool(_env_rows(repo_url="https://github.com/me/agent-repo.git") + [
        ("FROM mc_agent_git_repos", _config_row),
        ("FROM mc_git_identities WHERE id", _identity_row),
    ])
    target = await git_proxy._resolve(str(ENV_ID), str(config_id))
    assert target.repo_url == "https://github.com/me/docs-site.git"
    assert target.access_token == "ghp_docs_token"
    assert target.username == "docs-user"
    assert target.submodule_paths == []


@pytest.mark.asyncio
async def test_agent_git_config_scope_must_belong_to_agent(fake_pool):
    # 别人的配置行（agent_id 不匹配 → 查不到行）绝不可达。
    fake_pool(_env_rows(repo_url="https://github.com/me/agent-repo.git"))
    with pytest.raises(git_proxy._GitProxyError) as exc:
        await git_proxy._resolve(str(ENV_ID), str(uuid.uuid4()))
    assert exc.value.status == 403


@pytest.mark.asyncio
async def test_environment_without_project_and_without_repo_is_404(fake_pool):
    # 智能体没绑仓库、项目也没了 → 既无从 clone 也无关联，404 报明白。
    fake_pool(_env_rows(project_id=None))
    with pytest.raises(git_proxy._GitProxyError) as exc:
        await git_proxy._resolve(str(ENV_ID), "main")
    assert exc.value.status == 404


@pytest.mark.asyncio
async def test_environment_submodule_allowlist_tolerates_json_string(fake_pool):
    """A driver may hand the JSON column back as text."""
    fake_pool(_env_rows(submodule_paths='["o/sib.git"]'))
    target = await git_proxy._resolve(str(ENV_ID), "main")
    assert target.submodule_paths == ["o/sib.git"]


@pytest.mark.asyncio
async def test_task_id_still_takes_the_task_path(fake_pool):
    """The environment path must not swallow the historic task credential."""
    task_id = uuid.uuid4()
    fake_pool([
        ("FROM mc_tasks WHERE id", {"status": "processing", "deleted_at": None, "config_snapshot": None}),
        (
            "FROM mc_project_tasks",
            {"repo_url": "https://github.com/o/task.git", "git_identity_id": IDENTITY_ID, "project_id": None},
        ),
        ("FROM mc_git_identities WHERE id", {"username": "bot", "access_token": "ghp_task"}),
    ])
    target = await git_proxy._resolve(str(task_id), "main")
    assert target.repo_url == "https://github.com/o/task.git"
    assert target.access_token == "ghp_task"


@pytest.mark.asyncio
async def test_inactive_task_is_still_revoked(fake_pool):
    fake_pool([
        ("FROM mc_tasks WHERE id", {"status": "finished", "deleted_at": None, "config_snapshot": None}),
    ])
    with pytest.raises(git_proxy._GitProxyError) as exc:
        await git_proxy._resolve(str(uuid.uuid4()), "main")
    assert exc.value.status == 403
