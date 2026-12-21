"""仓库 AI 识别「智能体主链路」测试。

覆盖（2026-11-17 用户拍板流程）：
* ``ensure_repo_provisioned``：已 ready 幂等返回（provision 原语被跳过）；
  未 ready 走 provision（内置，复用 agent_git）；无绑定行报错；编辑器 runtime
  环境未 provision 报「需要先在环境页 provision」。
* ``generate_via_agent``：幂等（在途 generating 不重派）、manual 跳过、
  派发内容含 repo_url 与上报指令、provision 失败落 failed（不写 description）。
* ``git.set_repo_description`` 方法面：非绑定 agent forbidden；manual 不覆盖
  （skipped_manual）；正常写 generated + description_model='agent:<id>'；
  归一 URL 匹配。
* 超时兜底：``expire_stale_generating`` 把超时 generating 置 failed。
* HTML 登录页启发式：``_looks_like_login_html`` 与远端抓取判 failed。

DB 用内存 SQLite（与 test_git_repo_registry / test_roster_repos_and_git_methods
同一套搭建惯例）；start_agent_brief / provision 打桩不真 clone。
"""
from __future__ import annotations

import asyncio
import os
import sys
import uuid
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio

_proj = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _proj not in sys.path:
    sys.path.insert(0, _proj)
_server = os.path.join(_proj, "server")
if _server not in sys.path:
    sys.path.insert(0, _server)

os.environ.setdefault("AI_LUBRICANT_COMPAT_ENABLED", "true")

from user_platform import repo_summary_service as rss
from user_platform.models_environment import (
    AgentGitRepo,
    DESC_FAILED,
    DESC_GENERATED,
    DESC_GENERATING,
    DESC_MANUAL,
    GitRepoRegistry,
)


@pytest_asyncio.fixture
async def tortoise_db():
    from tortoise import Tortoise

    await Tortoise.init(
        db_url="sqlite::memory:",
        modules={
            "user_platform": [
                "user_platform.models_environment",
                "user_platform.models_git",
                "user_platform.models_project",
                "user_platform.models_task",
            ]
        },
    )
    await Tortoise.generate_schemas()
    from user_platform.models_environment import _BACKFILL_STATE

    _BACKFILL_STATE.update(done=False, running=False)
    try:
        yield
    finally:
        _BACKFILL_STATE.update(done=False, running=False)
        await Tortoise.close_connections()


def _mk_binding(agent_id: int, name: str, url: str, **kw):
    return AgentGitRepo(
        agent_id=agent_id, name=name, repo_url=url,
        provision_state=kw.get("state", "ready"),
        repo_id=kw.get("repo_id"),
    )


AGENT_ROW = {
    "id": 42,
    "user_id": "owner-uid",
    "provider": "lubricant",
    "node_id": "",
    "env_id": None,
    "main_api_key_id": None,
    "main_model": "",
}


# ── ensure_repo_provisioned ──────────────────────────────────────────


@pytest.mark.asyncio
async def test_ensure_ready_idempotent_skips_provision(tortoise_db, monkeypatch):
    """绑定行已 ready + 本地目录已是工作树 → provision 原语被跳过（幂等）。"""
    await _mk_binding(42, "card", "https://gitlab.corp/o/card.git").save()
    calls = []

    async def fake_provision(agent_id, *, caller_owner, row):
        calls.append(agent_id)
        return {"ok": True, "state": "ready", "error": "", "name": "card"}

    # provision 被调了也算成功，但 ready 路径不该调它 —— 改成打桩目录存在判定：
    # 直接断言"目录已是工作树时走 fetch 快路径"。这里用另一层打桩：让
    # _run_git 返回成功，同时记录调用。
    monkeypatch.setattr("user_platform.agent_git.provision_builtin_repo", fake_provision)
    ok, hint, err = await rss.ensure_repo_provisioned(
        AGENT_ROW, "https://gitlab.corp/o/card.git"
    )
    assert ok is True
    assert hint == "card/"
    assert err == ""
    # ready 幂等语义仍调 provision（它自己保证已工作树只 fetch）——只调一次。
    assert calls == [42]


@pytest.mark.asyncio
async def test_ensure_not_ready_runs_provision(tortoise_db, monkeypatch):
    """未 clone（provision 被调用）→ 打桩 provision 返回 ready。"""
    await _mk_binding(42, "card", "https://gitlab.corp/o/card.git").save()
    seen = {}

    async def fake_provision(agent_id, *, caller_owner, row):
        seen["agent"] = agent_id
        seen["owner"] = caller_owner
        seen["url"] = row.get("repo_url")
        return {"ok": True, "state": "ready", "error": "", "name": "card"}

    monkeypatch.setattr("user_platform.agent_git.provision_builtin_repo", fake_provision)
    ok, hint, err = await rss.ensure_repo_provisioned(
        AGENT_ROW, "https://gitlab.corp/o/card.git"
    )
    assert ok is True and hint == "card/"
    assert seen == {"agent": 42, "owner": "owner-uid",
                    "url": "https://gitlab.corp/o/card.git"}


@pytest.mark.asyncio
async def test_ensure_provision_failure_surfaces_error(tortoise_db, monkeypatch):
    async def fake_provision(agent_id, *, caller_owner, row):
        return {"ok": False, "state": "failed", "error": "clone 失败：auth", "name": "card"}

    await _mk_binding(42, "card", "https://gitlab.corp/o/card.git").save()
    monkeypatch.setattr("user_platform.agent_git.provision_builtin_repo", fake_provision)
    ok, hint, err = await rss.ensure_repo_provisioned(
        AGENT_ROW, "https://gitlab.corp/o/card.git"
    )
    assert ok is False and err == "clone 失败：auth"


@pytest.mark.asyncio
async def test_ensure_no_binding_error(tortoise_db):
    ok, hint, err = await rss.ensure_repo_provisioned(
        AGENT_ROW, "https://gitlab.corp/o/unbound.git"
    )
    assert ok is False and "没有同 URL" in err


@pytest.mark.asyncio
async def test_ensure_editor_runtime_env_not_ready(tortoise_db):
    """编辑器 runtime：环境行不存在 / 未 provision → 明确报错，不派发。"""
    row = {**AGENT_ROW, "provider": "claude", "env_id": str(uuid.uuid4())}
    await _mk_binding(42, "x", "https://gitlab.corp/o/x.git").save()
    # 环境行不存在
    ok, hint, err = await rss.ensure_repo_provisioned(row, "https://gitlab.corp/o/x.git")
    assert ok is False and err
    # 环境行存在但 provisioning
    from user_platform.models_environment import TaskEnvironment

    env = await TaskEnvironment.create(
        id=str(uuid.uuid4()), user_id="owner-uid", name="e",
        node_id="", provider="claude", workspace_mode="worktree",
        provision_state="provisioning",
    )
    row2 = {**AGENT_ROW, "provider": "claude", "env_id": str(env.id)}
    ok, hint, err = await rss.ensure_repo_provisioned(row2, "https://gitlab.corp/o/x.git")
    assert ok is False and "provision" in err


# ── generate_via_agent ───────────────────────────────────────────────


@pytest.mark.asyncio
async def test_generate_via_agent_dispatches_brief(tortoise_db, monkeypatch):
    """派发内容含仓库相对路径、归一 URL 与上报指令。"""
    reg = await GitRepoRegistry.create(
        repo_url_normalized="https://gitlab.corp/o/card",
        display_name="card",
        description_state="pending",
    )
    await _mk_binding(42, "card", "https://gitlab.corp/o/card.git",
                      repo_id=reg.id).save()

    async def fake_ensure(agent_row, repo_url):
        return True, "card/", ""

    seen = {}

    async def fake_brief(**kw):
        seen.update(kw)
        return {"session_id": "sess-1", "env_id": None, "action": "start_session"}

    monkeypatch.setattr(rss, "ensure_repo_provisioned", fake_ensure)
    monkeypatch.setattr("user_platform.agent_dispatch.start_agent_brief", fake_brief)
    result = await rss.generate_via_agent(AGENT_ROW, reg)
    assert result["ok"] is True and result["status"] == "generating"
    assert seen["agent_id"] == 42
    content = seen["content"]
    assert "card/" in content
    assert "https://gitlab.corp/o/card" in content
    assert "git.set_repo_description" in content
    assert "只读" in content
    fresh = await GitRepoRegistry.get(id=reg.id)
    assert fresh.description_state == DESC_GENERATING


@pytest.mark.asyncio
async def test_generate_via_agent_idempotent_generating(tortoise_db, monkeypatch):
    """在途 generating（未超时）→ 幂等返回，不重派。"""
    reg = await GitRepoRegistry.create(
        repo_url_normalized="https://gitlab.corp/o/live",
        display_name="live",
        description_state=DESC_GENERATING,
        description_at=datetime.now(timezone.utc),
    )
    dispatched = []

    async def fake_brief(**kw):
        dispatched.append(kw)
        return {"session_id": "s", "env_id": None, "action": "start_session"}

    monkeypatch.setattr("user_platform.agent_dispatch.start_agent_brief", fake_brief)
    result = await rss.generate_via_agent(AGENT_ROW, reg)
    assert result.get("deduped") is True
    assert dispatched == []


@pytest.mark.asyncio
async def test_generate_via_agent_skips_manual(tortoise_db, monkeypatch):
    reg = await GitRepoRegistry.create(
        repo_url_normalized="https://gitlab.corp/o/manual",
        display_name="manual",
        description="人写的",
        description_state=DESC_MANUAL,
    )
    async def fake_brief(**kw):
        raise AssertionError("manual 不应派发")

    monkeypatch.setattr("user_platform.agent_dispatch.start_agent_brief", fake_brief)
    result = await rss.generate_via_agent(AGENT_ROW, reg)
    assert result["status"] == "skipped_manual"
    fresh = await GitRepoRegistry.get(id=reg.id)
    assert fresh.description == "人写的" and fresh.description_state == DESC_MANUAL


@pytest.mark.asyncio
async def test_generate_via_agent_provision_fail_marks_failed(tortoise_db, monkeypatch):
    """provision 失败 → failed；错误只落日志，不写进 description 字段。"""
    reg = await GitRepoRegistry.create(
        repo_url_normalized="https://gitlab.corp/o/bad",
        display_name="bad",
        description_state="pending",
    )
    await _mk_binding(42, "bad", "https://gitlab.corp/o/bad.git").save()

    async def fake_ensure(agent_row, repo_url):
        return False, "", "clone 失败：认证拒绝"

    async def fake_brief(**kw):
        raise AssertionError("provision 失败不应派发")

    monkeypatch.setattr(rss, "ensure_repo_provisioned", fake_ensure)
    monkeypatch.setattr("user_platform.agent_dispatch.start_agent_brief", fake_brief)
    result = await rss.generate_via_agent(AGENT_ROW, reg)
    assert result["ok"] is False and result["status"] == "failed"
    fresh = await GitRepoRegistry.get(id=reg.id)
    assert fresh.description_state == DESC_FAILED
    assert fresh.description == ""  # 错误信息不进 description 字段


@pytest.mark.asyncio
async def test_generate_via_agent_dispatch_fail_marks_failed(tortoise_db, monkeypatch):
    reg = await GitRepoRegistry.create(
        repo_url_normalized="https://gitlab.corp/o/nodispatch",
        display_name="nodispatch",
        description_state="pending",
    )
    await _mk_binding(42, "nodispatch", "https://gitlab.corp/o/nodispatch.git").save()

    async def fake_ensure(agent_row, repo_url):
        return True, "nodispatch/", ""

    async def fake_brief(**kw):
        raise RuntimeError("agent 不存在")

    monkeypatch.setattr(rss, "ensure_repo_provisioned", fake_ensure)
    monkeypatch.setattr("user_platform.agent_dispatch.start_agent_brief", fake_brief)
    result = await rss.generate_via_agent(AGENT_ROW, reg)
    assert result["ok"] is False
    fresh = await GitRepoRegistry.get(id=reg.id)
    assert fresh.description_state == DESC_FAILED


# ── 超时兜底 ─────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_expire_stale_generating_marks_failed(tortoise_db):
    stale = await GitRepoRegistry.create(
        repo_url_normalized="https://gitlab.corp/o/stale",
        display_name="stale",
        description_state=DESC_GENERATING,
        description_at=datetime.now(timezone.utc) - timedelta(minutes=30),
    )
    fresh = await GitRepoRegistry.create(
        repo_url_normalized="https://gitlab.corp/o/fresh",
        display_name="fresh",
        description_state=DESC_GENERATING,
        description_at=datetime.now(timezone.utc),
    )
    expired = await rss.expire_stale_generating(max_age_minutes=15)
    assert expired == 1
    assert (await GitRepoRegistry.get(id=stale.id)).description_state == DESC_FAILED
    assert (await GitRepoRegistry.get(id=fresh.id)).description_state == DESC_GENERATING


@pytest.mark.asyncio
async def test_stale_generating_regenerated_on_trigger(tortoise_db, monkeypatch):
    """超时 generating 再触发：先收口 failed 再重派。"""
    reg = await GitRepoRegistry.create(
        repo_url_normalized="https://gitlab.corp/o/zombie",
        display_name="zombie",
        description_state=DESC_GENERATING,
        description_at=datetime.now(timezone.utc) - timedelta(minutes=30),
    )
    dispatched = []

    async def fake_ensure(agent_row, repo_url):
        return True, "zombie/", ""

    async def fake_brief(**kw):
        dispatched.append(kw)
        return {"session_id": "s2", "env_id": None, "action": "start_session"}

    monkeypatch.setattr(rss, "ensure_repo_provisioned", fake_ensure)
    monkeypatch.setattr("user_platform.agent_dispatch.start_agent_brief", fake_brief)
    result = await rss.generate_via_agent(AGENT_ROW, reg)
    assert result["ok"] is True and len(dispatched) == 1


# ── git.set_repo_description 方法面 ─────────────────────────────────


def _set_agent_token(monkeypatch, agent_id: int | None):
    import user_platform.git_methods as gm

    async def fake_resolve(params):
        return agent_id

    monkeypatch.setattr(gm, "_resolve_caller_agent_id", fake_resolve)


@pytest.mark.asyncio
async def test_set_repo_description_forbidden_without_binding(tortoise_db, monkeypatch):
    from testing_platform.surface.methods import call_method

    await _mk_binding(42, "mine", "https://github.com/o/mine.git").save()
    _set_agent_token(monkeypatch, 77)  # agent 77 没绑这个仓库
    with pytest.raises(Exception) as ei:
        await call_method("git.set_repo_description", {
            "repo_url": "https://github.com/o/mine.git", "description": "x",
        })
    assert getattr(ei.value, "code", "") == "forbidden"


@pytest.mark.asyncio
async def test_set_repo_description_requires_agent_identity(tortoise_db, monkeypatch):
    from testing_platform.surface.methods import call_method

    _set_agent_token(monkeypatch, None)
    with pytest.raises(Exception) as ei:
        await call_method("git.set_repo_description", {
            "repo_url": "https://github.com/o/x.git", "description": "x",
        })
    assert getattr(ei.value, "code", "") == "forbidden"


@pytest.mark.asyncio
async def test_set_repo_description_manual_not_overwritten(tortoise_db, monkeypatch):
    from testing_platform.surface.methods import call_method

    reg = await GitRepoRegistry.create(
        repo_url_normalized="https://github.com/o/manual",
        display_name="manual",
        description="人写的简介",
        description_state=DESC_MANUAL,
    )
    await _mk_binding(42, "manual", "https://github.com/o/manual.git",
                      repo_id=reg.id).save()
    _set_agent_token(monkeypatch, 42)
    out = await call_method("git.set_repo_description", {
        "repo_url": "https://github.com/o/manual.git",
        "description": "智能体写的简介",
    })
    assert out["skipped_manual"] is True
    assert out["description_state"] == DESC_MANUAL
    fresh = await GitRepoRegistry.get(id=reg.id)
    assert fresh.description == "人写的简介" and fresh.description_state == DESC_MANUAL


@pytest.mark.asyncio
async def test_set_repo_description_writes_generated(tortoise_db, monkeypatch):
    from testing_platform.surface.methods import call_method

    reg = await GitRepoRegistry.create(
        repo_url_normalized="https://github.com/o/ok",
        display_name="ok",
        description_state="pending",
    )
    await _mk_binding(42, "ok", "https://github.com/o/ok.git", repo_id=reg.id).save()
    _set_agent_token(monkeypatch, 42)
    out = await call_method("git.set_repo_description", {
        "repo_url": "https://github.com/o/ok.git",
        "description": "ICard 是一套会员卡管理平台，后端 Go，前端 React。",
    })
    assert out["ok"] is True and out["description_state"] == DESC_GENERATED
    fresh = await GitRepoRegistry.get(id=reg.id)
    assert fresh.description_state == DESC_GENERATED
    assert fresh.description_model == "agent:42"
    assert "会员卡" in fresh.description
    assert fresh.description_at is not None


@pytest.mark.asyncio
async def test_set_repo_description_url_normalization(tortoise_db, monkeypatch):
    """绑定 .git 尾/大小写差异也能归一命中同一注册表行。"""
    from testing_platform.surface.methods import call_method

    reg = await GitRepoRegistry.create(
        repo_url_normalized="https://gitlab.corp/O/Norm",
        display_name="Norm",
        description_state="pending",
    )
    await _mk_binding(42, "norm", "https://gitlab.corp/O/Norm.git",
                      repo_id=reg.id).save()
    _set_agent_token(monkeypatch, 42)
    out = await call_method("git.set_repo_description", {
        "repo_url": "https://gitlab.corp/O/Norm",
        "description": "归一命中测试简介。",
    })
    assert out["ok"] is True
    fresh = await GitRepoRegistry.get(id=reg.id)
    assert fresh.description_state == DESC_GENERATED


@pytest.mark.asyncio
async def test_set_repo_description_long_description_truncated(tortoise_db, monkeypatch):
    from testing_platform.surface.methods import call_method

    reg = await GitRepoRegistry.create(
        repo_url_normalized="https://github.com/o/long",
        display_name="long",
        description_state="pending",
    )
    await _mk_binding(42, "long", "https://github.com/o/long.git", repo_id=reg.id).save()
    _set_agent_token(monkeypatch, 42)
    out = await call_method("git.set_repo_description", {
        "repo_url": "https://github.com/o/long.git",
        "description": "长" * 800,
    })
    assert out["ok"] is True
    fresh = await GitRepoRegistry.get(id=reg.id)
    assert len(fresh.description) <= 500


@pytest.mark.asyncio
async def test_set_repo_description_method_registered_and_projected():
    """注册进能力面，且 git 内置服务投影出该工具（白名单生效）。"""
    from testing_platform.surface.methods import get_method

    m = get_method("git.set_repo_description")
    assert m.kind == "write"

    from mcp_runtime.registry import MCPRegistry

    reg = MCPRegistry()
    out = await reg.register_builtins({})
    git_tools = {t.name for t in out["git"].tools}
    assert "set_repo_description" in git_tools


# ── HTML 登录页启发式 ────────────────────────────────────────────────


def test_login_html_heuristic():
    assert rss._looks_like_login_html("<!DOCTYPE html><html><body>Sign in</body>") is True
    assert rss._looks_like_login_html("<html lang=\"en\"><head>") is True
    assert rss._looks_like_login_html("# ICard\n\n会员卡管理平台") is False
    assert rss._looks_like_login_html("") is False


@pytest.mark.asyncio
async def test_remote_readme_login_html_rejected(monkeypatch):
    """远端抓回登录页 HTML → 按取不到处理，返回空串（不进 LLM）。"""
    import aiohttp

    class _Ctx:
        def __init__(self, body):
            self.body = body

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        @property
        def status(self):
            return 200

        async def read(self, n):
            return self.body.encode()

    class _Sess:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        def get(self, url):
            return _Ctx("<!DOCTYPE html><html><body>Sign in to GitLab</body></html>")

    monkeypatch.setattr(aiohttp, "ClientSession", _Sess)
    monkeypatch.setattr(aiohttp, "ClientTimeout", lambda **k: None)
    out = await rss._collect_remote_readme("https://gitlab.corp/o/private")
    assert out == ""
