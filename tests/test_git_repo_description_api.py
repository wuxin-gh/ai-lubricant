"""仓库描述（手填 + AI 识别）API 层测试。

覆盖：
* 绑定保存带 description → 注册表 manual 状态、repo_id 回写；
* 描述写入失败（注册表不可用/写库炸）不影响绑定保存；
* PUT description 端点：成功回 manual 状态；空描述 400；
* POST generate-description 端点：后台触发立即返回 generating；非 owner（可管理
  判定不通过）拒绝（403）；manual 状态不阻塞触发（服务端语义=跳过不覆盖）；
* 信号挂接已改后台：绑定行 create 后保存路径同步返回（注册表挂接丢后台，
  同步等待语义只在 _write_git_configs 的显式调用里保证）。

端点测试用 FastAPI TestClient + 打桩：依赖项（_agent_id_from_path）与鉴权
（_require_agent_manage / _require_agent_access）、注册表服务函数全部 monkeypatch，
不碰 PG；_write_git_configs 用内存 SQLite（与 test_agent_git_configs 同惯例）。
"""
from __future__ import annotations

import asyncio
import os
import sys
import uuid

import pytest
import pytest_asyncio
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

_proj = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _proj not in sys.path:
    sys.path.insert(0, _proj)

import agent_service_v2.api as agent_api
from user_platform import repo_summary_service
from user_platform.models_environment import (
    AgentGitRepo,
    DESC_GENERATED,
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


@pytest.fixture(autouse=True)
def _no_background_summary(monkeypatch):
    """测试里绝不真排后台生成任务（无 PG/LLM 环境）。"""
    monkeypatch.setattr(repo_summary_service, "schedule_repo_summary", lambda *a, **k: False)


def _api_module():
    import agent_service_v2.api as api

    return api


# ── 保存带 description → manual ──────────────────────────────────────


@pytest.mark.asyncio
async def test_write_git_configs_with_description_sets_manual(tortoise_db):
    api = _api_module()
    configs = [{
        "name": "docs", "repo_url": "https://github.com/o/docs.git",
        "git_identity_id": None, "branch": None,
        "description": "文档仓库，放使用说明",
    }]
    rows, primary_url, _ = await api._write_git_configs(31, configs, existing=[])
    assert primary_url == "https://github.com/o/docs.git"
    assert len(rows) == 1
    reg = await GitRepoRegistry.get(id=rows[0].repo_id)
    assert reg.description == "文档仓库，放使用说明"
    assert reg.description_state == DESC_MANUAL


@pytest.mark.asyncio
async def test_write_git_configs_without_description_leaves_pending(tortoise_db):
    api = _api_module()
    configs = [{
        "name": "core", "repo_url": "https://github.com/o/core.git",
        "git_identity_id": None, "branch": None, "description": None,
    }]
    rows, _, _ = await api._write_git_configs(32, configs, existing=[])
    # 无 description：repo_id 只由后台信号挂接（等它跑完）
    fresh = None
    for _ in range(100):
        await asyncio.sleep(0.02)
        fresh = await AgentGitRepo.get(id=rows[0].id)
        if fresh.repo_id:
            break
    assert fresh.repo_id, "后台信号挂接超时"
    reg = await GitRepoRegistry.get(id=fresh.repo_id)
    assert reg.description_state != DESC_MANUAL


@pytest.mark.asyncio
async def test_write_git_configs_description_failure_does_not_break_save(tortoise_db, monkeypatch):
    api = _api_module()

    async def boom(*a, **k):
        raise RuntimeError("registry down")

    monkeypatch.setattr("user_platform.repo_summary_service.set_manual_description", boom)
    configs = [{
        "name": "x", "repo_url": "https://github.com/o/x.git",
        "git_identity_id": None, "branch": None, "description": "应被忽略",
    }]
    rows, _, _ = await api._write_git_configs(33, configs, existing=[])
    # 保存成功：绑定行存在（描述写失败只是日志）
    assert len(rows) == 1
    assert rows[0].repo_url == "https://github.com/o/x.git"


@pytest.mark.asyncio
async def test_signal_save_does_not_block_and_registry_eventually_hooks(tortoise_db):
    """post_save 挂接已改后台：create 同步返回后（挂接任务在事件循环里排队），
    主动 await 一次让队列跑完，注册表行与 repo_id 回写仍应到位。"""
    row = await AgentGitRepo.create(
        agent_id=5, name="docs", repo_url="https://github.com/o/docs.git",
    )
    # 等后台挂接任务跑完（最多 2s；跑完即 close 库前完成）
    for _ in range(100):
        await asyncio.sleep(0.02)
        fresh = await AgentGitRepo.get(id=row.id)
        if fresh.repo_id:
            break
    fresh = await AgentGitRepo.get(id=row.id)
    reg = await GitRepoRegistry.get(id=fresh.repo_id)
    assert reg.repo_url_normalized == "https://github.com/o/docs"


# ── 端点层（打桩，不碰 PG）───────────────────────────────────────────


def _client(caller, monkeypatch=None) -> TestClient:
    app = FastAPI()
    app.include_router(agent_api.router)
    app.dependency_overrides[agent_api.get_agent_caller] = lambda: caller
    app.dependency_overrides[agent_api._agent_id_from_path] = lambda: 42
    if monkeypatch is not None:
        # 端点内直接调用（非 Depends）的鉴权/agent 行读取：打桩不碰 PG。
        async def fake_manage(agent_id, caller_):
            return {"id": agent_id, "user_id": "owner-uid"}

        async def fake_access(agent_id, caller_):
            return None

        monkeypatch.setattr(agent_api, "_require_agent_manage", fake_manage)
        monkeypatch.setattr(agent_api, "_require_agent_access", fake_access)
    return TestClient(app)


class _FakeRepoRow:
    """AgentGitRepo 形状的最小替身。"""

    def __init__(self, repo_id=None):
        self.id = "11111111-1111-1111-1111-111111111111"
        self.agent_id = 42
        self.name = "docs"
        self.repo_url = "https://github.com/o/docs.git"
        self.repo_id = repo_id


@pytest.fixture
def patched_repo_row(monkeypatch):
    row = _FakeRepoRow(repo_id=str(uuid.uuid4()))

    async def fake_row_or_404(agent_id, repo_row_id):
        if str(repo_row_id) != row.id or int(agent_id) != 42:
            raise HTTPException(404, "仓库绑定不存在")
        return row

    monkeypatch.setattr(agent_api, "_repo_row_or_404", fake_row_or_404)
    return row


def test_put_description_sets_manual(monkeypatch, patched_repo_row):
    seen = {}

    async def fake_manual(repo_id, text):
        seen["repo_id"] = str(repo_id)
        seen["text"] = text
        return {"ok": True, "state": DESC_MANUAL, "description": text}

    monkeypatch.setattr(repo_summary_service, "set_manual_description", fake_manual)
    with _client("owner-uid", monkeypatch) as client:
        resp = client.put(
            f"/agent/agents/42/git-repos/{patched_repo_row.id}/description",
            json={"description": "这是一个示例仓库"},
        )
    assert resp.status_code == 200
    body = resp.json()
    assert body["description_state"] == DESC_MANUAL
    assert body["description"] == "这是一个示例仓库"
    assert seen["repo_id"] == patched_repo_row.repo_id
    assert seen["text"] == "这是一个示例仓库"


def test_put_description_empty_rejected(monkeypatch, patched_repo_row):
    async def fake_manual(repo_id, text):
        return {"ok": False, "error": "empty_description"}

    monkeypatch.setattr(repo_summary_service, "set_manual_description", fake_manual)
    with _client("owner-uid", monkeypatch) as client:
        resp = client.put(
            f"/agent/agents/42/git-repos/{patched_repo_row.id}/description",
            json={"description": "   "},
        )
    assert resp.status_code == 400


def test_generate_description_requires_owner(monkeypatch, patched_repo_row):
    """非 owner（可管理判定不过）→ 403，绝不触发生成。"""
    calls = []

    async def fake_manage(agent_id, caller):
        if caller != "owner-uid":
            raise HTTPException(403, "仅创建者与管理员可查看或修改该智能体配置")

    monkeypatch.setattr(agent_api, "_require_agent_manage", fake_manage)

    def fake_schedule(repo_id, *, force=False):
        calls.append(str(repo_id))
        return True

    monkeypatch.setattr(repo_summary_service, "schedule_repo_summary", fake_schedule)
    with _client("intruder") as client:
        resp = client.post(
            f"/agent/agents/42/git-repos/{patched_repo_row.id}/generate-description"
        )
    assert resp.status_code == 403
    assert calls == []


def test_generate_description_returns_generating(monkeypatch, patched_repo_row):
    """use_agent 默认：走智能体识别链路（schedule_via_agent 打桩）。"""
    calls = []

    async def fake_manage(agent_id, caller):
        return {"id": 42, "user_id": "owner-uid", "provider": "lubricant"}

    def fake_via_agent(agent_row, repo_row):
        calls.append((str(getattr(repo_row, "id", "")), agent_row.get("id")))
        return True

    monkeypatch.setattr(agent_api, "_require_agent_manage", fake_manage)
    monkeypatch.setattr(repo_summary_service, "schedule_via_agent", fake_via_agent)
    monkeypatch.setattr(
        repo_summary_service, "expire_stale_generating", lambda: _ok_awaitable()
    )
    with _client("owner-uid", monkeypatch) as client:
        resp = client.post(
            f"/agent/agents/42/git-repos/{patched_repo_row.id}/generate-description"
        )
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "generating"
    assert body["mode"] == "agent"
    assert calls == [(patched_repo_row.repo_id, 42)]


async def _ok_awaitable():
    return 0


def test_generate_description_platform_mode_still_schedules(monkeypatch, patched_repo_row):
    """use_agent=false：显式走旧平台 LLM 链路（schedule_repo_summary）。"""
    calls = []

    async def fake_manage(agent_id, caller):
        return {"id": 42, "user_id": "owner-uid", "provider": "lubricant"}

    def fake_schedule(repo_id, *, force=False):
        calls.append((str(repo_id), force))
        return True

    monkeypatch.setattr(agent_api, "_require_agent_manage", fake_manage)
    monkeypatch.setattr(repo_summary_service, "schedule_repo_summary", fake_schedule)
    monkeypatch.setattr(
        repo_summary_service, "expire_stale_generating", lambda: _ok_awaitable()
    )
    with _client("owner-uid", monkeypatch) as client:
        resp = client.post(
            f"/agent/agents/42/git-repos/{patched_repo_row.id}/generate-description",
            json={"use_agent": False},
        )
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "generating"
    assert body["mode"] == "platform"
    assert calls == [(patched_repo_row.repo_id, True)]


def test_generate_description_force_true_skips_manual_guard(monkeypatch, patched_repo_row):
    """manual 状态也能触发（服务端 generate 层会跳过不覆盖）：端点照常受理。"""
    mode_seen = {}

    async def fake_manage(agent_id, caller):
        return {"id": 42, "user_id": "owner-uid", "provider": "lubricant"}

    def fake_via_agent(agent_row, repo_row):
        mode_seen["called"] = True
        return True

    monkeypatch.setattr(agent_api, "_require_agent_manage", fake_manage)
    monkeypatch.setattr(repo_summary_service, "schedule_via_agent", fake_via_agent)
    monkeypatch.setattr(
        repo_summary_service, "expire_stale_generating", lambda: _ok_awaitable()
    )
    with _client("owner-uid", monkeypatch) as client:
        resp = client.post(
            f"/agent/agents/42/git-repos/{patched_repo_row.id}/generate-description"
        )
    assert resp.status_code == 200
    assert mode_seen.get("called") is True


def test_repo_row_wrong_agent_404(monkeypatch):
    async def fake_row_or_404(agent_id, repo_row_id):
        raise HTTPException(404, "仓库绑定不存在")

    monkeypatch.setattr(agent_api, "_repo_row_or_404", fake_row_or_404)
    with _client("owner-uid", monkeypatch) as client:
        resp = client.get("/agent/agents/42/git-repos")
    # GET 列表不走 _repo_row_or_404，换 PUT 验证 404 语义
    resp = client.put(
        "/agent/agents/42/git-repos/00000000-0000-0000-0000-000000000000/description",
        json={"description": "x"},
    )
    assert resp.status_code == 404


# ── 按 URL 双模式端点（不要求绑定行已存在；TestClient 子线程循环，全打桩）──


class _FakeRegRow:
    """GitRepoRegistry 形状的最小替身。"""

    def __init__(self, normalized):
        self.id = str(uuid.uuid4())
        self.repo_url_normalized = normalized
        self.description = ""
        self.description_state = "pending"


@pytest.fixture
def fake_registry(monkeypatch):
    """进程内注册表替身（SQLite in-memory 不跨 TestClient 线程共享）。"""
    rows: dict[str, _FakeRegRow] = {}

    async def fake_find_or_create(repo_url, *, owner_user_id=None, trigger_summary=True):
        from user_platform.models_environment import normalize_repo_url

        normalized = normalize_repo_url(repo_url)
        if normalized in rows:
            return rows[normalized], False
        row = _FakeRegRow(normalized)
        rows[normalized] = row
        return row, True

    monkeypatch.setattr(
        "user_platform.models_environment.find_or_create_repo", fake_find_or_create
    )
    return rows


@pytest.fixture
def fake_registry_get(monkeypatch):
    """把 fake_registry 的行装进 GitRepoRegistry.get_or_none 替身。"""

    def install(rows):
        from user_platform.models_environment import GitRepoRegistry

        async def fake_get_or_none(*, repo_url_normalized=None, **kw):
            return rows.get(repo_url_normalized)

        monkeypatch.setattr(GitRepoRegistry, "get_or_none", staticmethod(fake_get_or_none))
        return rows

    return install


@pytest.mark.asyncio
async def test_generate_by_url_agent_flow_requires_binding(
    monkeypatch, fake_registry, fake_registry_get
):
    """use_agent=true（默认）且该 agent 没有同 URL 绑定 → 400（先保存仓库配置）。"""
    fake_registry_get(fake_registry)

    async def fake_manage(agent_id, caller):
        return {"id": agent_id, "user_id": "owner-uid", "provider": "lubricant"}

    monkeypatch.setattr(agent_api, "_require_agent_manage", fake_manage)
    with _client("owner-uid", monkeypatch) as client:
        resp = client.post(
            "/agent/agents/42/git-repos/generate-description",
            json={"repo_url": "https://github.com/o/unbound.git", "use_agent": True},
        )
    assert resp.status_code == 400
    assert "绑定" in resp.json()["detail"]


@pytest.mark.asyncio
async def test_generate_by_url_agent_flow_dispatches(
    monkeypatch, fake_registry, fake_registry_get
):
    """use_agent=true 且有绑定行 → schedule_via_agent 被调（智能体识别）。"""
    fake_registry_get(fake_registry)
    seen = {}

    async def fake_manage(agent_id, caller):
        return {"id": agent_id, "user_id": "owner-uid", "provider": "lubricant"}

    async def fake_binding(agent_id, repo_url):
        return object()  # 有同 URL 绑定

    def fake_via_agent(agent_row, repo_row):
        seen["repo"] = str(getattr(repo_row, "id", ""))
        seen["agent"] = agent_row.get("id")
        return True

    monkeypatch.setattr(agent_api, "_require_agent_manage", fake_manage)
    monkeypatch.setattr(repo_summary_service, "find_agent_repo_binding", fake_binding)
    monkeypatch.setattr(repo_summary_service, "schedule_via_agent", fake_via_agent)
    monkeypatch.setattr(
        repo_summary_service, "expire_stale_generating", lambda: _ok_awaitable()
    )
    with _client("owner-uid", monkeypatch) as client:
        resp = client.post(
            "/agent/agents/42/git-repos/generate-description",
            json={"repo_url": "https://github.com/o/new-repo.git", "use_agent": True},
        )
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "generating" and body["mode"] == "agent"
    reg = fake_registry["https://github.com/o/new-repo"]
    assert seen["repo"] == reg.id and seen["agent"] == 42


@pytest.mark.asyncio
async def test_generate_by_url_use_agent_false_passes_platform(
    monkeypatch, fake_registry, fake_registry_get
):
    """use_agent=false：平台链路，不要求绑定行。"""
    fake_registry_get(fake_registry)
    seen = {}

    async def fake_manage(agent_id, caller):
        return {"id": agent_id}

    def fake_schedule(repo_id, *, force=False):
        seen["repo_id"] = str(repo_id)
        return True

    monkeypatch.setattr(agent_api, "_require_agent_manage", fake_manage)
    monkeypatch.setattr(repo_summary_service, "schedule_repo_summary", fake_schedule)
    with _client("owner-uid", monkeypatch) as client:
        resp = client.post(
            "/agent/agents/42/git-repos/generate-description",
            json={"repo_url": "https://github.com/o/plat.git", "use_agent": False},
        )
    assert resp.status_code == 200
    assert seen["repo_id"] == fake_registry["https://github.com/o/plat"].id


def test_generate_by_url_requires_owner(monkeypatch, fake_registry):
    """非 owner（可管理判定不过）→ 403，绝不挂表/触发生成。"""

    async def fake_manage(agent_id, caller):
        if caller != "owner-uid":
            raise HTTPException(403, "仅创建者与管理员可查看或修改该智能体配置")
        return {"id": agent_id}

    monkeypatch.setattr(agent_api, "_require_agent_manage", fake_manage)
    with _client("intruder") as client:
        resp = client.post(
            "/agent/agents/42/git-repos/generate-description",
            json={"repo_url": "https://github.com/o/x.git", "use_agent": True},
        )
    assert resp.status_code == 403
    assert fake_registry == {}


def test_generate_by_url_empty_rejected(monkeypatch, fake_registry):
    async def fake_manage(agent_id, caller):
        return {"id": agent_id}

    monkeypatch.setattr(agent_api, "_require_agent_manage", fake_manage)
    with _client("owner-uid", monkeypatch) as client:
        resp = client.post(
            "/agent/agents/42/git-repos/generate-description",
            json={"repo_url": "   ", "use_agent": True},
        )
    assert resp.status_code == 400


@pytest.mark.asyncio
async def test_get_description_by_url_hit_normalized(monkeypatch, fake_registry, fake_registry_get):
    """GET description?repo_url= 命中归一化（.git 尾/大小写差异同一行）。"""
    rows = fake_registry_get(fake_registry)
    reg = _FakeRegRow("https://github.com/O/Norm")
    reg.description = "AI 写的简介"
    reg.description_state = "generated"
    rows["https://github.com/O/Norm"] = reg

    async def fake_manage(agent_id, caller):
        return {"id": agent_id}

    monkeypatch.setattr(agent_api, "_require_agent_manage", fake_manage)
    with _client("owner-uid", monkeypatch) as client:
        resp = client.get(
            "/agent/agents/42/git-repos/description",
            params={"repo_url": "https://github.com/O/Norm.git"},
        )
    assert resp.status_code == 200
    body = resp.json()
    assert body["repo_id"] == reg.id
    assert body["description"] == "AI 写的简介"
    assert body["description_state"] == "generated"


@pytest.mark.asyncio
async def test_get_description_by_url_miss_404(monkeypatch, fake_registry, fake_registry_get):
    fake_registry_get(fake_registry)

    async def fake_manage(agent_id, caller):
        return {"id": agent_id}

    monkeypatch.setattr(agent_api, "_require_agent_manage", fake_manage)
    with _client("owner-uid", monkeypatch) as client:
        resp = client.get(
            "/agent/agents/42/git-repos/description",
            params={"repo_url": "https://github.com/o/never-registered.git"},
        )
    assert resp.status_code == 404


# ── update_agent 保存 git 配置（占位符错位 500 回归）──────────────────

_AGENT_ROW = {
    "id": 42, "name": "a", "display_name": "A", "description": "", "icon": None,
    "instructions": "", "enabled": True, "user_id": "owner-uid",
    "main_api_key_id": None, "main_model": "", "model_mapping": "{}", "thinking": "",
    "access": "only_me", "access_members": "[]", "access_squad_id": None,
    "node_id": "", "provider": "lubricant", "project_id": None,
    "env_id": "11111111-1111-1111-1111-111111111111", "metadata": "{}",
    "git_identity_id": None, "repo_url": None, "workspace_mode": "server",
    "external_path": None, "provision_state": "ready", "mcp_user_id": None,
    "created_at": None, "updated_at": None,
}


def _assert_placeholders(sql: str, args) -> None:
    """asyncpg 语义：SQL 里出现的 $n 不能超过参数个数（否则整条请求 500）。"""
    import re

    used = {int(m) for m in re.findall(r"\$(\d+)", sql)}
    assert used and max(used) <= len(args), (
        f"SQL 占位符超出参数个数：{sql} params={args}"
    )


class _FakeConn:
    def __init__(self, queries):
        self.queries = queries

    async def fetchrow(self, sql, *args):
        _assert_placeholders(sql, args)
        self.queries.append((sql, args))
        return dict(_AGENT_ROW)

    async def fetchval(self, sql, *args):
        _assert_placeholders(sql, args)
        return args[0] if args else None

    async def execute(self, sql, *args):
        return "UPDATE 1"


class _FakeAcquire:
    def __init__(self, queries):
        self.queries = queries

    async def __aenter__(self):
        return _FakeConn(self.queries)

    async def __aexit__(self, *exc):
        return False


class _FakePool:
    def __init__(self):
        self.queries: list[tuple[str, tuple]] = []

    def acquire(self):
        return _FakeAcquire(self.queries)


def test_update_agent_git_configs_with_null_identity_no_500(monkeypatch):
    """前端「添加 git 配置」保存会显式带 git_identity_id:null。

    旧实现 NULL 分支也递增占位符序号但不追加参数，后续 ``repo_url=$n`` /
    ``external_path=$n`` 全部错位 → ``没有参数 $n`` → 500。这里用会校验占位符
    个数的假连接池把这个根因锁死。
    """
    from db import PostgresClient

    fake_pool = _FakePool()
    monkeypatch.setattr(PostgresClient, "pool", fake_pool)
    synced: dict = {}

    async def fake_sync(agent_id, configs, row_dict, *, caller_owner):
        synced["configs"] = configs

    async def fake_manage(agent_id, caller):
        return dict(_AGENT_ROW)

    monkeypatch.setattr(agent_api, "_git_sync_after_update", fake_sync)
    monkeypatch.setattr(agent_api, "_require_agent_manage", fake_manage)
    with _client("owner-uid") as client:
        resp = client.patch(
            "/agent/agents/42",
            json={
                "git_configs": [{"repo_url": "https://github.com/o/x.git", "name": "x"}],
                "repo_url": None,
                "git_identity_id": None,
                "external_path": None,
            },
        )
    assert resp.status_code == 200, resp.text
    assert synced["configs"][0]["repo_url"] == "https://github.com/o/x.git"
    # NULL 分支必须是字面量，不许占位符。
    update_sql = next(sql for sql, _ in fake_pool.queries if "UPDATE agents SET" in sql)
    assert "git_identity_id=NULL" in update_sql


def test_coerce_uuid_str_rejects_garbage():
    """非 UUID 的身份 id 走 400，不让 asyncpg 抛 invalid input → 500。"""
    assert agent_api._coerce_uuid_str("11111111-1111-1111-1111-111111111111") == (
        "11111111-1111-1111-1111-111111111111"
    )
    assert agent_api._coerce_uuid_str("identity-1") is None
    assert agent_api._coerce_uuid_str("") is None
    assert agent_api._coerce_uuid_str(None) is None


# ── agent 模型解析（_resolve_summary_llm_for_agent）───────────────────


@pytest.mark.asyncio
async def test_resolve_agent_llm_uses_agent_model(monkeypatch):
    """key 存在 + main_model 有值 → 用智能体的网关 key 与模型（source=agent）。"""
    from db import PostgresClient

    async def fake_key(key_id):
        return {"id": int(key_id), "key": "sk-gw-test", "name": "agent-key", "disabled": False}

    monkeypatch.setattr(PostgresClient, "get_api_key_by_id", staticmethod(fake_key))
    resolved = await repo_summary_service._resolve_summary_llm_for_agent(
        {"main_api_key_id": 7, "main_model": "agent-main-model"}
    )
    assert resolved is not None
    kwargs, model, source = resolved
    assert source == "agent" and model == "agent-main-model"
    assert kwargs["api_key"] == "sk-gw-test" and kwargs["model"] == "agent-main-model"


@pytest.mark.asyncio
async def test_resolve_agent_llm_fallback_no_key(monkeypatch):
    """key 缺失 → None（回落平台默认），不查库。"""
    called = {"get": False}

    async def fake_key(key_id):
        called["get"] = True
        return None

    from db import PostgresClient
    monkeypatch.setattr(PostgresClient, "get_api_key_by_id", staticmethod(fake_key))
    resolved = await repo_summary_service._resolve_summary_llm_for_agent(
        {"main_api_key_id": None, "main_model": "m"}
    )
    assert resolved is None
    assert called["get"] is False


@pytest.mark.asyncio
async def test_resolve_agent_llm_fallback_disabled_key(monkeypatch):
    from db import PostgresClient

    async def fake_key(key_id):
        return {"id": int(key_id), "key": "sk-x", "name": "", "disabled": True}

    monkeypatch.setattr(PostgresClient, "get_api_key_by_id", staticmethod(fake_key))
    resolved = await repo_summary_service._resolve_summary_llm_for_agent(
        {"main_api_key_id": 3, "main_model": "m"}
    )
    assert resolved is None


@pytest.mark.asyncio
async def test_generate_summary_with_agent_row_uses_gateway_bridge(monkeypatch, tortoise_db):
    """agent_row 带可用 key → 走 GatewayLLMBridge，落 generated。"""
    from user_platform.models_environment import find_or_create_repo

    reg, _ = await find_or_create_repo("https://github.com/o/agent-model.git")

    class _Resp:
        content = "智能体模型生成的简介。"

    class _FakeGatewayBridge:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

        async def chat(self, messages):
            return _Resp()

    import agent_service_v2.llm_bridge as lb

    from db import PostgresClient

    async def fake_key(key_id):
        return {"id": int(key_id), "key": "sk-gw-test", "name": "k", "disabled": False}

    monkeypatch.setattr(PostgresClient, "get_api_key_by_id", staticmethod(fake_key))
    monkeypatch.setattr(lb, "GatewayLLMBridge", _FakeGatewayBridge)

    async def no_material(url):
        return "素材", "local"

    monkeypatch.setattr(repo_summary_service, "_collect_material", no_material)
    result = await repo_summary_service.generate_repo_summary(
        reg.id, force=True,
        agent_row={"main_api_key_id": 9, "main_model": "agent-m"},
    )
    assert result["ok"] is True and result["state"] == DESC_GENERATED
    fresh = await GitRepoRegistry.get(id=reg.id)
    assert fresh.description_model == "agent-m"
