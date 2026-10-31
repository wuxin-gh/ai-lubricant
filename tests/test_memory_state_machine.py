"""记忆子系统状态机行为测试（离线，Tortoise + sqlite 内存库，不连 PG）。

覆盖 ``user_platform/memory_service.py`` 的全部状态流转 + 闸门：

1. ``propose``：evidence 必填（No Execution, No Memory）；恒落 candidate；
   同 title 被第二个提出者复现 → 自动晋升 pending_human；
   owner 自提 → 跳预筛直接 pending_human。
2. ``screen``：candidate → pre_screened；提出者不能自筛；非 candidate 拒绝。
3. ``verdict``：pre_screened/pending_human → confirmed/rejected；终审者必须是用户 UUID。
4. ``touch``：use_count++、verified_at 刷新；stale → 复活 confirmed。
5. ``search`` / ``index_rows``：confirmed fact 进常驻（procedure/stale 不进常驻）；
   检索按作用域隔离。
6. ``decay_stale``：超期 confirmed → stale。

对齐 ``tests/test_kb_status_machine.py`` 的离线口径——不要求 PG 基线。
"""
from __future__ import annotations

import asyncio
import os
import tempfile
import uuid

import pytest

from tortoise import Tortoise

from user_platform import memory_service as ms
from user_platform.models_memory import (
    STATUS_CANDIDATE,
    STATUS_CONFIRMED,
    STATUS_PENDING_HUMAN,
    STATUS_PRE_SCREENED,
    STATUS_REJECTED,
    STATUS_STALE,
    Memory,
)


_LOOP = None


def run(coro):
    # 单事件循环贯穿整个测试：Tortoise 的 ContextVar 绑定 loop，
    # asyncio.run 每例新建 loop 会让 init 与 query 落在不同 context 里。
    global _LOOP
    if _LOOP is None:
        _LOOP = asyncio.new_event_loop()
    return _LOOP.run_until_complete(coro)


_DB_FILE = None


async def _init_db() -> None:
    global _DB_FILE
    _DB_FILE = tempfile.mktemp(suffix=".sqlite3")
    await Tortoise.init(
        config={
            "connections": {"default": f"sqlite://{_DB_FILE}"},
            "apps": {"user_platform": {"models": ["user_platform.models_memory"],
                                       "default_connection": "default"}},
        },
        use_tz=False,
        _enable_global_fallback=True,
    )
    await Tortoise.generate_schemas(safe=True)


async def _close_db() -> None:
    await Tortoise.close_connections()
    try:
        if _DB_FILE and os.path.exists(_DB_FILE):
            os.remove(_DB_FILE)
    except OSError:
        pass


@pytest.fixture
def db():
    run(_init_db())
    yield
    run(_close_db())


def _pid() -> str:
    return str(uuid.uuid4())


# ── propose 闸门 ────────────────────────────────────────────────────
def test_propose_requires_evidence(db):
    async def _t():
        with pytest.raises(ms.MemoryError):
            await ms.propose(scope_type="project", scope_id=_pid(), memory_class="fact",
                             title="t", evidence=None, proposed_by="agent:1")
        with pytest.raises(ms.MemoryError):
            await ms.propose(scope_type="project", scope_id=_pid(), memory_class="fact",
                             title="t", evidence={}, proposed_by="agent:1")

    run(_t())


def test_propose_lands_candidate(db):
    async def _t():
        row = await ms.propose(scope_type="project", scope_id=_pid(), memory_class="fact",
                               title="本仓测试需要 PG 基线", evidence={"tool": "code_run"},
                               proposed_by="agent:1")
        assert row["status"] == STATUS_CANDIDATE
        assert row["use_count"] == 0

    run(_t())


def test_propose_owner_self_skips_screen(db):
    async def _t():
        row = await ms.propose(scope_type="project", scope_id=_pid(), memory_class="fact",
                               title="t", evidence={"tool": "code_run"},
                               proposed_by="agent:1", proposed_is_owner=True)
        assert row["status"] == STATUS_PENDING_HUMAN

    run(_t())


def test_propose_auto_promote_on_second_author(db):
    async def _t():
        pid = _pid()
        r1 = await ms.propose(scope_type="project", scope_id=pid, memory_class="fact",
                              title="同一条事实", evidence={"tool": "code_run"}, proposed_by="agent:1")
        assert r1["status"] == STATUS_CANDIDATE
        # 同一提出者再提一次不算复现（仍 candidate）
        r2 = await ms.propose(scope_type="project", scope_id=pid, memory_class="fact",
                              title="同一条事实", evidence={"tool": "code_run"}, proposed_by="agent:1")
        assert r2["status"] == STATUS_CANDIDATE
        # 第二个不同提出者独立复现 → 自动晋升（跳预筛，到 pending_human）
        r3 = await ms.propose(scope_type="project", scope_id=pid, memory_class="fact",
                              title="同一条事实", evidence={"tool": "code_run"}, proposed_by="agent:2")
        assert r3["status"] == STATUS_PENDING_HUMAN

    run(_t())


# ── screen ──────────────────────────────────────────────────────────
def test_screen_flow(db):
    async def _t():
        row = await ms.propose(scope_type="project", scope_id=_pid(), memory_class="fact",
                               title="t", evidence={"tool": "code_run"}, proposed_by="agent:1")
        # 提出者不能自筛
        with pytest.raises(ms.MemoryError):
            await ms.screen(row["id"], screened_by="agent:1")
        scr = await ms.screen(row["id"], screened_by="agent:9")
        assert scr["status"] == STATUS_PRE_SCREENED
        # 非 candidate 不可再筛
        with pytest.raises(ms.MemoryError):
            await ms.screen(row["id"], screened_by="agent:9")

    run(_t())


# ── verdict（人终审） ───────────────────────────────────────────────
def test_verdict_accept_and_reject(db):
    async def _t():
        pid = _pid()
        r1 = await ms.propose(scope_type="project", scope_id=pid, memory_class="fact",
                              title="a", evidence={"tool": "code_run"}, proposed_by="agent:1")
        await ms.screen(r1["id"], screened_by="agent:9")
        ok = await ms.verdict(r1["id"], decision="accept", reviewed_by=str(uuid.uuid4()))
        assert ok["status"] == STATUS_CONFIRMED

        r2 = await ms.propose(scope_type="project", scope_id=pid, memory_class="procedure",
                              title="b", evidence={"tool": "code_run"}, proposed_by="agent:1")
        await ms.screen(r2["id"], screened_by="agent:9")
        no = await ms.verdict(r2["id"], decision="reject", reviewed_by=str(uuid.uuid4()),
                              reason="不准")
        assert no["status"] == STATUS_REJECTED
        assert no["reject_reason"] == "不准"

    run(_t())


def test_verdict_requires_user_reviewer(db):
    async def _t():
        row = await ms.propose(scope_type="project", scope_id=_pid(), memory_class="fact",
                               title="t", evidence={"tool": "code_run"},
                               proposed_by="agent:1", proposed_is_owner=True)
        with pytest.raises(ms.MemoryError):
            await ms.verdict(row["id"], decision="accept", reviewed_by="agent:1")

    run(_t())


# ── touch / decay ───────────────────────────────────────────────────
def test_touch_refreshes_and_revives(db):
    async def _t():
        pid = _pid()
        row = await ms.propose(scope_type="project", scope_id=pid, memory_class="fact",
                               title="t", evidence={"tool": "code_run"}, proposed_by="agent:1")
        await ms.screen(row["id"], screened_by="agent:9")
        await ms.verdict(row["id"], decision="accept", reviewed_by=str(uuid.uuid4()))
        touched = await ms.touch(row["id"])
        assert touched["use_count"] == 1
        # 手动置 stale 后再引用 → 复活
        m = await Memory.get(id=row["id"])
        m.status = STATUS_STALE
        await m.save()
        revived = await ms.touch(row["id"])
        assert revived["status"] == STATUS_CONFIRMED

    run(_t())


def test_decay_marks_stale(db):
    async def _t():
        from datetime import datetime, timedelta, timezone
        pid = _pid()
        row = await ms.propose(scope_type="project", scope_id=pid, memory_class="fact",
                               title="t", evidence={"tool": "code_run"}, proposed_by="agent:1")
        await ms.screen(row["id"], screened_by="agent:9")
        await ms.verdict(row["id"], decision="accept", reviewed_by=str(uuid.uuid4()))
        # 把 verified_at 拨到 100 天前
        m = await Memory.get(id=row["id"])
        m.verified_at = datetime.now(timezone.utc) - timedelta(days=100)
        await m.save()
        n = await ms.decay_stale(days=90)
        assert n == 1
        m2 = await Memory.get(id=row["id"])
        assert m2.status == STATUS_STALE

    run(_t())


# ── 常驻索引 vs 检索 ────────────────────────────────────────────────
def test_index_only_confirmed_facts(db):
    async def _t():
        pid = _pid()
        # confirmed fact → 进常驻
        f = await ms.propose(scope_type="project", scope_id=pid, memory_class="fact",
                             title="fact-1", evidence={"tool": "code_run"}, proposed_by="agent:1")
        await ms.screen(f["id"], screened_by="agent:9")
        await ms.verdict(f["id"], decision="accept", reviewed_by=str(uuid.uuid4()))
        # confirmed procedure → 不进常驻
        p = await ms.propose(scope_type="project", scope_id=pid, memory_class="procedure",
                             title="proc-1", evidence={"tool": "code_run"}, proposed_by="agent:1")
        await ms.screen(p["id"], screened_by="agent:9")
        await ms.verdict(p["id"], decision="accept", reviewed_by=str(uuid.uuid4()))
        # candidate → 不可见
        await ms.propose(scope_type="project", scope_id=pid, memory_class="fact",
                         title="cand-1", evidence={"tool": "code_run"}, proposed_by="agent:1")

        idx = await ms.index_rows("project", pid)
        titles = [r["title"] for r in idx]
        assert titles == ["fact-1"], titles

        hits = await ms.search(scope_type="project", scope_id=pid, q="proc")
        assert [h["title"] for h in hits] == ["proc-1"]

    run(_t())


def test_search_scope_isolated(db):
    async def _t():
        a, b = _pid(), _pid()
        for pid, t in ((a, "alpha-fact"), (b, "beta-fact")):
            r = await ms.propose(scope_type="project", scope_id=pid, memory_class="fact",
                                 title=t, evidence={"tool": "code_run"}, proposed_by="agent:1")
            await ms.screen(r["id"], screened_by="agent:9")
            await ms.verdict(r["id"], decision="accept", reviewed_by=str(uuid.uuid4()))
        hits_a = await ms.search(scope_type="project", scope_id=a, q="fact")
        assert [h["title"] for h in hits_a] == ["alpha-fact"]

    run(_t())