"""git 仓库注册表（mc_git_repos）+ AI 简介状态机测试。

覆盖：
* URL 归一化（去 .git 尾/小写 host/统一 https/scp 与 ssh 形态/大小写路径保留）。
* find_or_create_repo 去重（同 URL 多形态 → 同一行；并发语义走唯一索引兜底）。
* ensure_registry_backfill 幂等（存量绑定收敛、同 URL 多绑定 → 同一 repo_id、
  二次运行 no-op）。
* 简介状态机（pending→generated/failed、manual 永不覆盖、generated 零成本复用）。
* get_repo_summaries 批量读。

DB 用内存 SQLite（与 test_agent_git_configs 同一套搭建惯例）；PG 不可用环境下
本套测试照跑（Tortoise sqlite::memory:），生产 PG 行为由 generate_schemas +
_ensure_additive_columns 负责，这里不覆盖。

LLM 生成路径依赖 PG 的 agent_llm_configs + db.PostgresClient，本套测试全部
通过 monkeypatch 掉 _call_summary_llm / schedule_repo_summary 的方式测状态机，
不真调 LLM。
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

from user_platform.models_environment import (
    AgentGitRepo,
    DESC_FAILED,
    DESC_GENERATED,
    DESC_MANUAL,
    DESC_PENDING,
    GitRepoRegistry,
    display_name_from_url,
    ensure_registry_backfill,
    find_or_create_repo,
    get_repo_summaries,
    normalize_repo_url,
)
from user_platform import repo_summary_service


@pytest_asyncio.fixture
async def tortoise_db():
    from tortoise import Tortoise

    await Tortoise.init(
        db_url="sqlite::memory:",
        modules={
            "user_platform": [
                "user_platform.models_environment",
            ]
        },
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


@pytest.fixture(autouse=True)
def _no_background_summary(monkeypatch):
    """测试里绝不真排后台生成任务（无 PG/LLM 环境）。"""
    monkeypatch.setattr(
        repo_summary_service, "schedule_repo_summary", lambda *a, **k: False
    )


async def _flush_background_tasks() -> None:
    """让后台挂接任务（post_save 信号已改 fire-and-forget）跑完。"""
    import asyncio

    for _ in range(100):
        await asyncio.sleep(0.02)
        rows = list(await AgentGitRepo.all())
        pending = []
        for r in rows:
            try:
                if normalize_repo_url(r.repo_url):
                    fresh = await AgentGitRepo.get(id=r.id)
                    pending.append(not fresh.repo_id)
            except Exception:
                pending.append(True)
        if rows and not any(pending):
            return


# ── URL 归一化 ────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("raw", "want"),
    [
        ("https://GitHub.com/O/Repo.git/", "https://github.com/O/Repo"),
        ("https://github.com/o/repo", "https://github.com/o/repo"),
        ("http://github.com/o/repo.git", "https://github.com/o/repo"),
        ("git@github.com:o/repo.git", "https://github.com/o/repo"),
        ("ssh://git@gitlab.com/g/r.git", "https://gitlab.com/g/r"),
        ("https://github.com/o/repo?x=1#frag", "https://github.com/o/repo"),
        ("https://github.com/o/repo.git.git", "https://github.com/o/repo.git"),
    ],
)
def test_normalize_repo_url(raw, want):
    assert normalize_repo_url(raw) == want


@pytest.mark.parametrize("bad", ["", "file:///tmp/x", "/only/path"])
def test_normalize_repo_url_rejects_non_remote(bad):
    assert normalize_repo_url(bad) == ""


def test_display_name_from_url():
    assert display_name_from_url("https://github.com/o/my-repo.git") == "my-repo"
    assert display_name_from_url("git@host:group/sub/proj.git") == "proj"


# ── find_or_create 去重 ───────────────────────────────────────────────


@pytest.mark.asyncio
async def test_find_or_create_dedupes_by_normalized_url(tortoise_db):
    owner = str(uuid.uuid4())
    first, created1 = await find_or_create_repo(
        "https://github.com/o/foo.git", owner_user_id=owner
    )
    assert created1 is True
    assert first.description_state == DESC_PENDING
    # 不同写法（大小写 host / 带 .git / 末斜杠）→ 同一行，不新建
    second, created2 = await find_or_create_repo("HTTPS://GITHUB.COM/o/foo/")
    assert created2 is False
    assert second.id == first.id
    assert await GitRepoRegistry.all().count() == 1
    # path 大小写不同 = 不同仓库（GitLab namespace 大小写敏感）
    _, created3 = await find_or_create_repo("https://github.com/o/Foo")
    assert created3 is True


@pytest.mark.asyncio
async def test_find_or_create_rejects_unnormalizable(tortoise_db):
    with pytest.raises(ValueError):
        await find_or_create_repo("")


# ── 回填幂等 ──────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_backfill_converges_existing_bindings(tortoise_db):
    agent_a, agent_b = 11, 22
    # 同一仓库两个智能体各绑一行（不同写法）+ 一个无主仓库
    await AgentGitRepo.create(
        agent_id=agent_a, name="foo", repo_url="https://github.com/o/foo.git",
        is_primary=True,
    )
    await AgentGitRepo.create(
        agent_id=agent_b, name="foo", repo_url="HTTPS://GITHUB.COM/o/foo/",
        is_primary=True,
    )
    await AgentGitRepo.create(
        agent_id=agent_a, name="bar", repo_url="git@gitlab.com:g/bar.git",
    )
    # 等后台信号任务跑完（create 也各自排了挂接任务），再收敛断言
    await _flush_background_tasks()
    result = await ensure_registry_backfill()
    assert result["ok"] is True
    # 注册表只有 2 行（foo 收敛成一行、bar 一行）
    assert await GitRepoRegistry.all().count() == 2
    rows = list(await AgentGitRepo.all())
    foo_ids = {
        str(r.repo_id) for r in rows
        if normalize_repo_url(r.repo_url) == "https://github.com/o/foo"
    }
    assert len(foo_ids) == 1  # 两个绑定共享同一个 repo_id
    assert all(r.repo_id for r in rows)
    # 幂等：再跑一次 zero-op（标记 done → skipped）
    again = await ensure_registry_backfill()
    assert again.get("skipped") is True
    assert await GitRepoRegistry.all().count() == 2


@pytest.mark.asyncio
async def test_backfill_force_rerun_is_noop(tortoise_db):
    await AgentGitRepo.create(
        agent_id=1, name="x", repo_url="https://h.io/u/x.git", is_primary=True,
    )
    await _flush_background_tasks()
    await ensure_registry_backfill()
    # force 重跑：不再建新行、repo_id 稳定
    await ensure_registry_backfill(force=True)
    assert await GitRepoRegistry.all().count() == 1


@pytest.mark.asyncio
async def test_backfill_skips_unnormalizable_url(tortoise_db):
    await AgentGitRepo.create(agent_id=1, name="bad", repo_url="not a url")
    result = await ensure_registry_backfill()
    assert result["ok"] is True
    assert await GitRepoRegistry.all().count() == 0
    row = await AgentGitRepo.get(agent_id=1)
    assert row.repo_id is None  # 脏数据不动


# ── 绑定行保存 → 信号挂注册表 ─────────────────────────────────────────


@pytest.mark.asyncio
async def test_agent_git_repo_create_hooks_registry(tortoise_db):
    row = await AgentGitRepo.create(
        agent_id=5, name="docs", repo_url="https://github.com/o/docs.git",
    )
    # post_save 信号已把 repo_id 挂上（后台任务，flush 等它跑完）
    fresh = None
    for _ in range(100):
        await asyncio.sleep(0.02)
        fresh = await AgentGitRepo.get(id=row.id)
        if fresh.repo_id:
            break
    assert fresh.repo_id is not None
    reg = await GitRepoRegistry.get(id=fresh.repo_id)
    assert reg.repo_url_normalized == "https://github.com/o/docs"


# ── 简介状态机 ────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_summary_pending_to_generated(tortoise_db, monkeypatch):
    reg, _ = await find_or_create_repo("https://github.com/o/foo.git")
    assert reg.description_state == DESC_PENDING

    async def fake_llm(material):
        return "这是一个测试项目，使用 Python 编写。", "test-model"

    monkeypatch.setattr(repo_summary_service, "_call_summary_llm", fake_llm)
    async def no_material(url):
        return "素材", "local"

    monkeypatch.setattr(repo_summary_service, "_collect_material", no_material)
    result = await repo_summary_service.generate_repo_summary(reg.id)
    assert result["ok"] is True and result["state"] == DESC_GENERATED
    fresh = await GitRepoRegistry.get(id=reg.id)
    assert fresh.description.startswith("这是一个测试项目")
    assert fresh.description_model == "test-model"
    assert fresh.description_at is not None

    # generated 且不 force → 零成本复用（LLM 不会再被调）
    async def boom(material):
        raise AssertionError("generated 状态下不应再调 LLM")

    monkeypatch.setattr(repo_summary_service, "_call_summary_llm", boom)
    again = await repo_summary_service.generate_repo_summary(reg.id)
    assert again.get("skipped") is True


@pytest.mark.asyncio
async def test_summary_failure_marks_failed_and_keeps_old(tortoise_db, monkeypatch):
    reg, _ = await find_or_create_repo("https://github.com/o/foo.git")
    # 先成功一次
    async def ok_llm(material):
        return "旧简介。", "m1"

    monkeypatch.setattr(repo_summary_service, "_call_summary_llm", ok_llm)
    async def no_material(url):
        return "素材", "local"

    monkeypatch.setattr(repo_summary_service, "_collect_material", no_material)
    await repo_summary_service.generate_repo_summary(reg.id)
    # 再强制刷新但失败：落 failed、旧简介保留
    async def bad_llm(material):
        raise RuntimeError("llm down")

    monkeypatch.setattr(repo_summary_service, "_call_summary_llm", bad_llm)
    result = await repo_summary_service.refresh_repo_summary(reg.id)
    assert result["ok"] is False and result["state"] == DESC_FAILED
    fresh = await GitRepoRegistry.get(id=reg.id)
    assert fresh.description_state == DESC_FAILED
    assert fresh.description == "旧简介。"


@pytest.mark.asyncio
async def test_manual_never_overwritten(tortoise_db, monkeypatch):
    reg, _ = await find_or_create_repo("https://github.com/o/foo.git")
    put = await repo_summary_service.set_manual_description(
        reg.id, "人写的简介，别动。"
    )
    assert put["ok"] is True
    fresh = await GitRepoRegistry.get(id=reg.id)
    assert fresh.description_state == DESC_MANUAL

    async def boom(material):
        raise AssertionError("manual 状态下不应触发生成")

    monkeypatch.setattr(repo_summary_service, "_call_summary_llm", boom)
    result = await repo_summary_service.refresh_repo_summary(reg.id)
    assert result.get("skipped") is True
    after = await GitRepoRegistry.get(id=reg.id)
    assert after.description == "人写的简介，别动。"
    assert after.description_state == DESC_MANUAL


@pytest.mark.asyncio
async def test_summary_without_material_fails(tortoise_db, monkeypatch):
    reg, _ = await find_or_create_repo("https://github.com/o/foo.git")
    async def no_material(url):
        return "", ""

    monkeypatch.setattr(repo_summary_service, "_collect_material", no_material)
    result = await repo_summary_service.generate_repo_summary(reg.id)
    assert result["ok"] is False and result["state"] == DESC_FAILED


# ── 批量读 ────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_get_repo_summaries_batch(tortoise_db):
    a, _ = await find_or_create_repo("https://github.com/o/foo.git")
    b, _ = await find_or_create_repo("https://github.com/o/bar.git")
    await GitRepoRegistry.filter(id=a.id).update(
        display_name="Foo", description="foo 的简介"
    )
    out = await get_repo_summaries([str(a.id), b.id, "not-a-uuid", None])
    assert set(out.keys()) == {str(a.id), str(b.id)}
    assert out[str(a.id)] == {
        "display_name": "Foo", "description": "foo 的简介", "description_state": "pending",
    }
    assert out[str(b.id)]["description"] == ""
    assert await get_repo_summaries([]) == {}


# ── 清洗 ──────────────────────────────────────────────────────────────


def test_clean_summary_strips_noise():
    assert repo_summary_service._clean_summary(
        "```markdown\n项目简介：这是 X，用 Go 写。\n```"
    ) == "这是 X，用 Go 写。"
    assert repo_summary_service._clean_summary("多\n\n行\r\n文本") == "多 行 文本"
    assert repo_summary_service._clean_summary("") == ""
