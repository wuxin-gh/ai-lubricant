"""多 git 配置（mc_agent_git_repos）核心逻辑测试。

覆盖：
* ``agent_git`` 的子目录名工具（safe_repo_name / repo_name_from_url /
  unique_repo_name——名字既是目录名又是节点 REMOVE_REPO 的 target）。
* 内置准备原语的目录布局：data/agents/<id>/<name>/、旧 repo/ 惰性迁移。
* API 归一层：_normalize_git_configs（多仓 + 单仓旧字段 → 统一形状）、
  _aggregate_provision_state、_write_git_configs 的 diff（删行/复用行/冲突递增）。
* 节点侧REMOVE_REPO 段名校验语义（Go 侧 validateRepoSegment 的 Python 镜像用例，
  真正的 Go 测试在 nodes/execution）。

DB 用内存 SQLite，注册 git/environment/project 模型（与
test_environment_credentials 同一套搭建惯例）。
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

from user_platform import agent_git
from user_platform.models_environment import AgentGitRepo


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


# ── safe_repo_name / repo_name_from_url ──────────────────────────────


def test_safe_repo_name_accepts_plain_names():
    assert agent_git.safe_repo_name("main-app") == "main-app"
    assert agent_git.safe_repo_name("docs.site_2") == "docs.site_2"


@pytest.mark.parametrize("bad", ["", "..", "a/b", "a b", ".hidden", "-lead", "a" * 65, "中文"])
def test_safe_repo_name_rejects_unsafe(bad):
    with pytest.raises(ValueError):
        agent_git.safe_repo_name(bad)


def test_repo_name_from_url():
    assert agent_git.repo_name_from_url("https://github.com/o/foo.git") == "foo"
    assert agent_git.repo_name_from_url("https://github.com/o/foo/") == "foo"
    assert agent_git.repo_name_from_url("git@host:o/bar.git") == "bar"
    # 裸 host 也是合法单段名（rsplit "/" 取 basename）。
    assert agent_git.repo_name_from_url("https://host/") == "host"
    # 空输入回落 repo（与存量单仓目录名一致）。
    assert agent_git.repo_name_from_url("") == "repo"


@pytest.mark.asyncio
async def test_unique_repo_name_increments(tortoise_db):
    agent_id = 7
    await AgentGitRepo.create(
        agent_id=agent_id, name="foo", repo_url="https://x/o/foo.git", is_primary=True,
    )
    got = await agent_git.unique_repo_name(agent_id, "foo")
    assert got == "foo-2"
    # 无冲突时原名可用。
    assert await agent_git.unique_repo_name(agent_id + 1, "foo") == "foo"


# ── repo_dir_for（目录布局）───────────────────────────────────────────


def test_repo_dir_for_layout(tmp_path, monkeypatch):
    import agent_service_v2.file_memory as fm

    monkeypatch.setattr(fm, "agent_root", lambda aid: tmp_path / str(aid))
    d = agent_git.repo_dir_for(3, "docs-site")
    assert d == tmp_path / "3" / "docs-site"
    # 缺省回落历史单仓名（存量调用兼容）。
    assert agent_git.repo_dir_for(3) == tmp_path / "3" / "repo"
    with pytest.raises(ValueError):
        agent_git.repo_dir_for(3, "../escape")


# ── _normalize_git_configs（API 归一层）───────────────────────────────


def _api_module():
    import agent_service_v2.api as api

    return api


def test_normalize_git_configs_from_legacy_fields():
    api = _api_module()
    configs = api._normalize_git_configs(None, "https://github.com/o/foo.git", "id-1")
    assert configs == [
        {"name": "foo", "repo_url": "https://github.com/o/foo.git", "git_identity_id": "id-1",
         "branch": None, "description": None}
    ]


def test_normalize_git_configs_multi_and_name_derive():
    api = _api_module()
    from agent_service_v2.api import GitConfigIn

    configs = api._normalize_git_configs(
        [
            GitConfigIn(repo_url="https://github.com/o/main-app.git"),
            GitConfigIn(name="docs", repo_url="https://github.com/o/docs-site"),
            GitConfigIn(repo_url=""),
        ],
        None, None,
    )
    assert [c["name"] for c in configs] == ["main-app", "docs"]
    assert configs[1]["git_identity_id"] is None


def test_normalize_git_configs_rejects_bad_shape():
    api = _api_module()
    from fastapi import HTTPException

    with pytest.raises(HTTPException):
        api._normalize_git_configs(None, "ftp://bad", None)
    from agent_service_v2.api import GitConfigIn

    with pytest.raises(HTTPException):
        api._normalize_git_configs([GitConfigIn(repo_url="https://x/o/a.git", name="a/b")], None, None)


def test_aggregate_provision_state():
    api = _api_module()
    assert api._aggregate_provision_state(["ready", "ready"]) == "ready"
    assert api._aggregate_provision_state(["ready", "provisioning"]) == "provisioning"
    assert api._aggregate_provision_state(["ready", "failed", "provisioning"]) == "failed"
    assert api._aggregate_provision_state([]) == "ready"


# ── _write_git_configs（行 diff）──────────────────────────────────────


@pytest.mark.asyncio
async def test_write_git_configs_full_replace(tortoise_db):
    api = _api_module()
    agent_id = 42
    # 现库两行：主仓 main-app、追加 docs；请求里删掉 docs、改 main-app、加 third。
    await AgentGitRepo.create(
        agent_id=agent_id, name="main-app", repo_url="https://x/o/old.git", is_primary=True,
    )
    await AgentGitRepo.create(
        agent_id=agent_id, name="docs", repo_url="https://x/o/docs.git", is_primary=False,
    )
    existing = list(await AgentGitRepo.filter(agent_id=agent_id))

    rows, primary_url, primary_identity = await api._write_git_configs(
        agent_id,
        [
            {"name": "main-app", "repo_url": "https://x/o/new.git", "git_identity_id": None, "branch": None},
            {"name": "third", "repo_url": "https://x/o/third.git", "git_identity_id": None, "branch": None},
        ],
        existing=existing,
    )
    names = [r.name for r in rows]
    assert names == ["main-app", "third"]  # docs 行被删
    assert not await AgentGitRepo.filter(agent_id=agent_id, name="docs").exists()
    assert primary_url == "https://x/o/new.git"
    main_row = await AgentGitRepo.get(agent_id=agent_id, name="main-app")
    assert main_row.is_primary is True and main_row.repo_url == "https://x/o/new.git"
    third_row = await AgentGitRepo.get(agent_id=agent_id, name="third")
    assert third_row.is_primary is False
    # 复用行保持 id（目录内容不动）。
    old_main = next(r for r in existing if r.name == "main-app")
    assert str(main_row.id) == str(old_main.id)


@pytest.mark.asyncio
async def test_write_git_configs_name_conflict_increments(tortoise_db):
    api = _api_module()
    agent_id = 43
    await AgentGitRepo.create(
        agent_id=agent_id, name="foo", repo_url="https://x/o/foo.git", is_primary=True,
    )
    existing = list(await AgentGitRepo.filter(agent_id=agent_id))
    rows, _, _ = await api._write_git_configs(
        agent_id,
        [
            {"name": "foo", "repo_url": "https://x/o/bar.git", "git_identity_id": None, "branch": None},
            {"name": "foo", "repo_url": "https://x/o/foo.git", "git_identity_id": None, "branch": None},
        ],
        existing=existing,
    )
    assert [r.name for r in rows] == ["foo", "foo-2"]


# ── remove_builtin_config（目录同步删除）───────────────────────────────


@pytest.mark.asyncio
async def test_remove_builtin_config(tmp_path, monkeypatch):
    import agent_service_v2.file_memory as fm

    monkeypatch.setattr(fm, "agent_root", lambda aid: tmp_path / str(aid))
    target = tmp_path / "9" / "docs"
    target.mkdir(parents=True)
    (target / "x.txt").write_text("data", encoding="utf-8")
    assert await agent_git.remove_builtin_config(9, "docs") is True
    assert not target.exists()
    # 缺失即成功（幂等）。
    assert await agent_git.remove_builtin_config(9, "docs") is True
    with pytest.raises(ValueError):
        await agent_git.remove_builtin_config(9, "../../etc")
