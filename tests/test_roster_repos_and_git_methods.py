"""Roster 第五段 repos= + git.repos 方法面测试。

覆盖：
* ``_capability_summary`` 的 repos= 段双轨：有 repo_id + 注册表简介 →
  ``repos=name（简介）``；repo_id 未回填/注册表未就绪 → 只给 name；
  无绑定 → 不出现 repos= 段。
* ``_git_repos_bit`` 读失败兜底（不抛，返回空串不影响派发）。
* ``_masked_repo_url`` 打码：host+basename、洗 userinfo、去 .git、SSH 形态。
* ``git.repos`` 方法面：只返回**调用方自己**的绑定（token 解析 agent_id，
  显式指定别的 agent 无门可走——参数根本不接受 agent_id）、无绑定空列表、
  打码字段、非 agent 身份拒绝。

DB 用内存 SQLite（与 test_git_repo_registry / test_squad_member_roles 同一套
搭建惯例）；注册表简介读取用 monkeypatch 的假 get_repo_summaries——真实现
在并行开发（models_environment 已有，双轨防御在 resolver 缺失路径上单独覆盖）。
"""
from __future__ import annotations

import asyncio
import os
import sys
import uuid

import pytest
import pytest_asyncio

_proj = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _proj not in sys.path:
    sys.path.insert(0, _proj)
_server = os.path.join(_proj, "server")
if _server not in sys.path:
    sys.path.insert(0, _server)

os.environ.setdefault("AI_LUBRICANT_COMPAT_ENABLED", "true")

import user_platform.service_squad as ss
from user_platform.models_environment import AgentGitRepo, GitRepoRegistry


@pytest_asyncio.fixture
async def git_db():
    """sqlite::memory:，只注册 models_environment（AgentGitRepo + GitRepoRegistry）。"""
    from tortoise import Tortoise

    await Tortoise.init(
        db_url="sqlite::memory:",
        modules={"user_platform": ["user_platform.models_environment"]},
    )
    await Tortoise.generate_schemas()
    # 回填标记复位（进程级状态，测试间互不影响）
    from user_platform.models_environment import _BACKFILL_STATE

    _BACKFILL_STATE.update(done=False, running=False)
    try:
        yield
    finally:
        _BACKFILL_STATE.update(done=False, running=False)
        await Tortoise.close_connections()


def _mk_binding(agent_id: int, name: str, url: str, *, repo_id=None,
                branch: str | None = None, state: str = "ready",
                error: str | None = None) -> AgentGitRepo:
    return AgentGitRepo(
        agent_id=agent_id, name=name, repo_url=url, repo_id=repo_id,
        branch=branch, provision_state=state, provision_error=error,
    )


# ── Roster repos= 段 ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_capability_summary_repos_with_registry_description(git_db, monkeypatch):
    """repo_id 已回填 + 注册表简介可读 → repos=name（简介截 60 字）。"""
    reg = await GitRepoRegistry.create(
        repo_url_normalized="https://github.com/o/app-server",
        display_name="app-server",
        description="订单服务后端，FastAPI + PG，含结算与对账模块" + "尾" * 60,
        description_state="generated",
    )
    await _mk_binding(41, "app-server", "https://github.com/o/app-server.git",
                      repo_id=reg.id, branch="main").save()

    async def fake_resolver(repo_ids):
        rows = await GitRepoRegistry.filter(id__in=list(repo_ids))
        return {str(r.id): {"display_name": r.display_name, "description": r.description}
                for r in rows}

    monkeypatch.setattr(ss, "_repo_summary_resolver", lambda: fake_resolver)
    cap = await ss._capability_summary(41, 0)
    seg = next(b for b in cap.split("; ") if b.startswith("repos="))
    assert seg == f"repos=app-server（{reg.description[:60]}）"


@pytest.mark.asyncio
async def test_capability_summary_repos_without_registry_falls_back_to_name(git_db):
    """repo_id 未回填（存量行）→ 双轨降级：只给 name，无简介括号。"""
    await _mk_binding(42, "legacy-repo", "https://gitlab.com/g/legacy-repo").save()
    # 不 monkeypatch：真 resolver 在——repo_id=None 时 summaries 查不到，降级只给 name。
    cap = await ss._capability_summary(42, 0)
    seg = next(b for b in cap.split("; ") if b.startswith("repos="))
    assert seg == "repos=legacy-repo"
    assert "（" not in seg


@pytest.mark.asyncio
async def test_capability_summary_no_bindings_no_repos_segment(git_db):
    """没绑定 → 不出现 repos= 段（前四段照常）。"""
    cap = await ss._capability_summary(43, 0)
    assert not any(b.startswith("repos=") for b in cap.split("; "))


@pytest.mark.asyncio
async def test_git_repos_bit_db_failure_is_swallowed(git_db, monkeypatch):
    """绑定读失败 → 空串（不影响派发，异常不上抛）。"""
    from user_platform.models_environment import AgentGitRepo as _AGR

    async def boom(*a, **k):
        raise RuntimeError("db down")

    monkeypatch.setattr(_AGR, "filter", boom)
    assert await ss._git_repos_bit(44) == ""


def test_capability_summary_repos_resolver_missing_degrades(monkeypatch):
    """注册表模块整个不可用（resolver 返回 None）→ git_binding_items 里
    description 为空、name 照常（双轨的「只给 name」轨）。"""
    monkeypatch.setattr(ss, "_repo_summary_resolver", lambda: None)
    row = _mk_binding(45, "solo", "https://github.com/o/solo.git")
    item = ss.git_binding_item(row, {})
    assert item["name"] == "solo"
    assert item["description"] == ""
    assert item["repo_url"] == "github.com/solo"


# ── URL 打码 ─────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("raw", "want"),
    [
        ("https://github.com/org/repo.git", "github.com/repo"),
        ("https://user:ghp_token@github.com/org/repo?x=1#f", "github.com/repo"),
        ("git@github.com:org/repo.git", "github.com/repo"),
        ("https://gitlab.com/g/r", "gitlab.com/r"),
        ("", ""),
    ],
)
def test_masked_repo_url(raw, want):
    assert ss._masked_repo_url(raw) == want


def test_git_binding_item_never_leaks_identity_or_token(git_db):
    """输出字段白名单：绝不带 git_identity_id / token / 本地路径。"""
    ident = uuid.uuid4()
    row = _mk_binding(46, "r1", "https://u:secret@github.com/o/r1.git",
                      branch="dev", state="failed", error="clone boom: https://u:secret@host/x")
    row.git_identity_id = ident
    item = ss.git_binding_item(row, {})
    assert set(item) == {"name", "repo_url", "branch", "provision_state",
                         "provision_error", "description"}
    # userinfo / token 一律不出现在任何字段（provision_error 里内嵌的也不行）
    assert "secret" not in str(item)
    assert item["provision_error"] == "clone boom: https://host/x"


# ── git.repos 方法面 ─────────────────────────────────────────────────


def _set_agent_token(monkeypatch, agent_id: int | None):
    """把身份解析钉成固定 agent（或 None=非 agent 身份）。"""
    import user_platform.git_methods as gm

    async def fake_resolve(params):
        return agent_id

    monkeypatch.setattr(gm, "_resolve_caller_agent_id", fake_resolve)


@pytest.mark.asyncio
async def test_git_repos_returns_only_caller_bindings(git_db, monkeypatch):
    """git.repos 只返回调用方自己的绑定——别的 agent 的行一条不漏。"""
    from testing_platform.surface.methods import call_method

    reg = await GitRepoRegistry.create(
        repo_url_normalized="https://github.com/o/mine",
        display_name="mine",
        description="调用方绑的仓库，负责数据管道",
        description_state="generated",
    )
    await _mk_binding(77, "mine", "https://github.com/o/mine.git",
                      repo_id=reg.id, branch="main").save()
    # 别人的绑定（agent 88）
    await _mk_binding(88, "theirs", "https://github.com/o/theirs.git").save()

    _set_agent_token(monkeypatch, 77)
    out = await call_method("git.repos", {"user_id": str(uuid.uuid4())})
    assert [i["name"] for i in out["items"]] == ["mine"]
    item = out["items"][0]
    assert item["repo_url"] == "github.com/mine"
    assert item["branch"] == "main"
    assert item["provision_state"] == "ready"
    assert item["description"] == "调用方绑的仓库，负责数据管道"


@pytest.mark.asyncio
async def test_git_repos_empty_when_no_bindings(git_db, monkeypatch):
    from testing_platform.surface.methods import call_method

    _set_agent_token(monkeypatch, 90)
    out = await call_method("git.repos", {"user_id": str(uuid.uuid4())})
    assert out == {"items": []}


@pytest.mark.asyncio
async def test_git_repos_requires_agent_identity(git_db, monkeypatch):
    """非 agent 身份（人 session / 外部 token）→ forbidden，不静默返回任何绑定。"""
    from testing_platform.surface.methods import call_method

    await _mk_binding(91, "x", "https://github.com/o/x.git").save()
    _set_agent_token(monkeypatch, None)
    with pytest.raises(Exception) as ei:
        await call_method("git.repos", {"user_id": str(uuid.uuid4())})
    assert "forbidden" in str(getattr(ei.value, "code", "")) or "智能体身份" in str(ei.value)


@pytest.mark.asyncio
async def test_git_repos_ignores_agent_id_param_by_schema(git_db):
    """方法 schema 不声明 agent_id 参数——想指定别的 agent 会被入参校验直接拒。"""
    from testing_platform.surface.methods import get_method, validate_params

    schema = get_method("git.repos").params_schema
    assert "agent_id" not in (schema.get("properties") or {})
    with pytest.raises(Exception):
        validate_params(schema, {"user_id": str(uuid.uuid4()), "agent_id": "88"})


@pytest.mark.asyncio
async def test_git_repos_error_envelope_on_db_failure(git_db, monkeypatch):
    """DB 读失败 → MethodError(code=git_error)，不炸成 500。"""
    from testing_platform.surface.methods import call_method
    from user_platform.models_environment import AgentGitRepo as _AGR

    async def boom(*a, **k):
        raise RuntimeError("db down")

    _set_agent_token(monkeypatch, 92)
    monkeypatch.setattr(_AGR, "filter", boom)
    with pytest.raises(Exception) as ei:
        await call_method("git.repos", {"user_id": str(uuid.uuid4())})
    assert getattr(ei.value, "code", "") == "git_error"


# ── 注册表面 ─────────────────────────────────────────────────────────


def test_git_repos_method_registered_and_projected():
    """git.repos 注册进能力面，且 git 内置服务投影出该工具。"""
    from testing_platform.surface.methods import get_method

    m = get_method("git.repos")
    assert m.kind == "read"

    from mcp_runtime.registry import MCPRegistry

    reg = MCPRegistry()
    out = asyncio.run(reg.register_builtins({}))
    git_tools = {t.name for t in out["git"].tools}
    # repos=查自己绑定；set_repo_description=智能体识别链路的回写上报。
    assert git_tools == {"repos", "set_repo_description"}
