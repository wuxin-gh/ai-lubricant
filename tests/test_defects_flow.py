"""缺陷闭环 flow 测试（design §15.8 + §21.3 + plan 04 §4）。

覆盖：
* fingerprint 去重 —— 同指纹建两次 → 同 issue_id，ext 只一行；
* 根因门 —— ``evidence_chain`` 空抛结构化错误，有则写入；
* 缺陷模式沉淀 —— 首建 hit_count=1，再命中 +1；
* 失败分流映射 —— ``failure_kind`` → 处理动作（纯函数）；
* 表注册实证 —— 三张扩展表存在，**且无 ``mc_test_bug`` 本表**
  （bug 复用 ``mc_project_issues`` 的证明）。

无 PG 依赖（sqlite::memory:，Tortoise 建表）；``project_service.create_issue``
被 mock（不真连平台 issue 流，否则要 PG/真实 user）。
运行：``python -m pytest tests/test_defects_flow.py -q``
"""
from __future__ import annotations

import os
import sys
import uuid

import pytest
import pytest_asyncio

_PROJ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _PROJ not in sys.path:
    sys.path.insert(0, _PROJ)

from testing_platform.defects import (  # noqa: E402
    DefectValidationError,
    RootCauseEvidenceRequiredError,
    TestBugExt,
    TestBugPattern,
    TestBugRootCause,
    attach_root_cause,
    classify_failure,
    compute_fingerprint,
    create_bug_from_failure,
    find_bug_by_fingerprint,
    get_bug,
    list_bugs,
    upsert_pattern,
)
from testing_platform.defects.triage import (  # noqa: E402
    ACTION_CREATE_BUG,
    ACTION_DEPRECATE_CASE,
    ACTION_MARK_FLAKY,
    ACTION_SELF_HEAL,
    FAILURE_KINDS,
)
from user_platform.models_project import ProjectIssue  # noqa: E402
from user_platform.project_service import project_service  # noqa: E402


@pytest_asyncio.fixture
async def tortoise_db():
    """Tortoise sqlite::memory:。

    同时注册缺陷扩展表与平台 ``ProjectIssue``（读侧组合 + fake create_issue
    要往 ``mc_project_issues`` 落真实行，使 ext.issue_id 引用一致）。
    """
    from tortoise import Tortoise

    await Tortoise.init(
        db_url="sqlite::memory:",
        modules={
            "testing_platform": [
                "testing_platform.defects.models",
            ],
            "user_platform": [
                "user_platform.models_project",
            ],
        },
    )
    await Tortoise.generate_schemas()
    try:
        yield
    finally:
        await Tortoise.close_connections()


@pytest_asyncio.fixture
async def fake_create_issue(monkeypatch):
    """把 ``project_service.create_issue`` 换成只落一行 ``ProjectIssue(issue_type=bug)`` 的桩。

    不走真实平台流程（权限 / ``_get_accessible_project`` / ``mc_projects``）——
    直接建 issue 行并返回 ``_issue_dict`` 形态，模拟 create_issue 的返回。
    """
    calls: list[dict] = []

    async def _fake(user_id, project_id, req, *, role=None):
        calls.append({"user_id": user_id, "project_id": project_id, "req": req})
        issue = await ProjectIssue.create(
            id=uuid.uuid4(),
            user_id=uuid.UUID(str(user_id)),
            project_id=uuid.UUID(str(project_id)),
            issue_type=str(req.get("type") or "requirement"),
            status="unassigned",
            title=req.get("title"),
            bug_reason=req.get("bug_reason"),
            summary=req.get("summary"),
            assignee_id=uuid.UUID(str(req["assignee_id"])) if req.get("assignee_id") else None,
            priority=req.get("priority") if req.get("priority") in (1, 2, 3) else 2,
            tags=req.get("tags") or [],
        )
        return {
            "id": str(issue.id),
            "type": issue.issue_type,
            "status": issue.status,
            "title": issue.title,
            "bug_reason": issue.bug_reason,
            "assignee_id": str(issue.assignee_id) if issue.assignee_id else None,
            "priority": issue.priority,
            "tags": issue.tags or [],
        }

    monkeypatch.setattr(project_service, "create_issue", _fake)
    return calls


async def _make_bug(fingerprint="FP-" + "x" * 8, **overrides):
    """建一个 bug（跑一遍完整 create 路径），返回 (issue_id, uid, pid)。"""
    uid, pid = uuid.uuid4(), uuid.uuid4()
    run_sid = uuid.uuid4()
    issue_id = await create_bug_from_failure(
        run_sid,
        overrides.get("title", "下单接口 500"),
        overrides.get("symptom", "POST /orders 返回 500"),
        fingerprint,
        repro={"steps": ["POST /orders"], "env": "staging", "data": {"amount": -1}, "rate": 1},
        case_refs=["TC-0001"],
        scenario_refs=["SCN-0001"],
        user_id=uid,
        project_id=pid,
        **{k: v for k, v in overrides.items() if k in ("from_run_id", "assignee_id")},
    )
    return issue_id, uid, pid


# ── 1) fingerprint 去重：同指纹两次 → 同 issue_id，ext 只一行 ──
@pytest.mark.asyncio
async def test_fingerprint_dedup_creates_one_bug(tortoise_db, fake_create_issue):
    uid, pid, fp = uuid.uuid4(), uuid.uuid4(), "FP-" + "a" * 8

    first = await create_bug_from_failure(
        uuid.uuid4(), "下单 500", "POST /orders → 500", fp,
        repro={"env": "staging"}, case_refs=["TC-0001"], scenario_refs=["SCN-0001"],
        user_id=uid, project_id=pid,
    )
    second = await create_bug_from_failure(
        uuid.uuid4(), "下单 500（再次）", "POST /orders → 500", fp,
        repro={"env": "staging"}, case_refs=["TC-0001"], scenario_refs=["SCN-0001"],
        user_id=uid, project_id=pid,
    )

    assert first == second, "同 fingerprint 必须归并到同一 bug"
    assert await TestBugExt.all().count() == 1, "ext 只应有一行（去重）"
    assert len(fake_create_issue) == 1, "去重命中时不应再次调 create_issue"

    # 指纹查询直接暴露
    assert await find_bug_by_fingerprint(fp) == first
    assert await find_bug_by_fingerprint("FP-not-exist") is None

    # 不同指纹 → 新 bug + 第二行 ext
    other = await create_bug_from_failure(
        uuid.uuid4(), "退款 400", "POST /refunds → 400", "FP-" + "b" * 8,
        user_id=uid, project_id=pid,
    )
    assert other != first
    assert await TestBugExt.all().count() == 2
    assert len(fake_create_issue) == 2


# ── 2) attach_root_cause：evidence_chain 空 → 抛结构化错误；有 → 成功 ──
@pytest.mark.asyncio
async def test_attach_root_cause_evidence_gate(tortoise_db, fake_create_issue):
    issue_id, _, _ = await _make_bug(fingerprint="FP-" + "c" * 8)

    # 根因门：无证据链 → 拒绝
    with pytest.raises(RootCauseEvidenceRequiredError) as ei:
        await attach_root_cause(issue_id, {"classification": "logic", "hypothesis": "空口断言"})
    assert ei.value.code == "root_cause_evidence_required"
    assert ei.value.field == "evidence_chain"
    assert ei.value.details["code"] == "root_cause_evidence_required"
    assert await TestBugRootCause.all().count() == 0, "被拒时不应落任何根因行"

    # 空列表 / 全空条目 同样被拒
    for bad in ({}, {"evidence_chain": []}, {"evidence_chain": [None, "", {}, []]}):
        with pytest.raises(RootCauseEvidenceRequiredError):
            await attach_root_cause(issue_id, bad)

    # 有证据链 → 写入（1:N，可迭代）
    rc1 = await attach_root_cause(issue_id, {
        "location": "services/order.py:88",
        "classification": "logic",
        "attributed_commit": "abc1234",
        "hypothesis": "金额校验在负数分支放行",
        "confidence": 0.9,
        "fix_suggestion": "amount <= 0 时抛 400",
        "healing_suggestion": "断言 expected 400 而非 500",
        "blast_radius": ["orders", "payments"],
        "evidence_chain": [{"step": "create_order", "assertion": "status_code=201"}],
    })
    rc2 = await attach_root_cause(issue_id, {
        "classification": "boundary",
        "hypothesis": "边界重测",
        "evidence_chain": [{"evidence": "log: ValueError"}],
    })
    assert rc1.issue_id == uuid.UUID(issue_id)
    assert rc1.confidence == 0.9
    assert await TestBugRootCause.filter(issue_id=uuid.UUID(issue_id)).count() == 2, "根因 1:N 可迭代"

    # classification 越界 → 结构化校验错
    with pytest.raises(DefectValidationError):
        await attach_root_cause(issue_id, {
            "classification": "made_up",
            "evidence_chain": [{"ref": "x"}],
        })


# ── 3) upsert_pattern：首建 hit_count=1，再命中 +1 ──
@pytest.mark.asyncio
async def test_upsert_pattern_hit_count(tortoise_db):
    p1 = await upsert_pattern("断言 status_code 不符 / 5xx", "logic",
                              prevention="上线前跑冒烟",
                              regression_template={"scenario": "SCN-5xx"})
    assert p1.hit_count == 1

    p2 = await upsert_pattern("断言 status_code 不符 / 5xx", "logic")
    assert p2.id == p1.id, "同症状签名必须 upsert 同一行"
    assert p2.hit_count == 2
    assert p2.prevention == "上线前跑冒烟", "未提供 prevention 时保留既有值"
    assert p2.regression_template == {"scenario": "SCN-5xx"}

    p3 = await upsert_pattern("断言 status_code 不符 / 5xx", "logic")
    assert p3.hit_count == 3
    assert await TestBugPattern.all().count() == 1

    # 第二个不同签名 → 独立行 hit_count=1
    q = await upsert_pattern("null 引用", "null")
    assert q.hit_count == 1 and q.id != p3.id
    assert await TestBugPattern.all().count() == 2

    # 非法根因分类 → 校验错
    with pytest.raises(DefectValidationError):
        await upsert_pattern("未知症状", "not_a_kind")
    with pytest.raises(DefectValidationError):
        await upsert_pattern("   ", "logic")


# ── 4) classify_failure 映射正确（纯函数/常量）──
@pytest.mark.asyncio
async def test_classify_failure_mapping():
    assert set(FAILURE_KINDS) == {"script_issue", "product_bug", "case_outdated", "env_flaky"}

    pb = classify_failure("product_bug")
    assert (pb.action, pb.counts_as_failure, pb.target) == (ACTION_CREATE_BUG, True, "issue")

    si = classify_failure("script_issue")
    assert (si.action, si.counts_as_failure, si.target) == (ACTION_SELF_HEAL, False, "scenario")

    co = classify_failure("case_outdated")
    assert (co.action, co.counts_as_failure, co.target) == (ACTION_DEPRECATE_CASE, False, "case")

    ef = classify_failure("env_flaky")
    assert (ef.action, ef.counts_as_failure, ef.target) == (ACTION_MARK_FLAKY, False, "run_scenario")

    # 只有 product_bug 计失败
    assert [classify_failure(k).counts_as_failure for k in FAILURE_KINDS] == [False, True, False, False]

    # 判据顺序 #1（确定性优先）：重跑即过 → 统一判 flaky
    assert classify_failure("product_bug", retry_passed=True).action == ACTION_MARK_FLAKY

    # 未知 kind → 校验错
    with pytest.raises(DefectValidationError):
        classify_failure("who_knows")


# ── 5) 表注册实证：三表在，且**没有 mc_test_bug 本表** ──
@pytest.mark.asyncio
async def test_defect_tables_registered_without_bug_table(tortoise_db):
    from tortoise import connections

    conn = connections.get("default")
    rows = await conn.execute_query_dict("SELECT name FROM sqlite_master WHERE type='table'")
    names = {r["name"] for r in rows}

    expected = {"mc_test_bug_ext", "mc_test_bug_root_cause", "mc_test_bug_pattern"}
    assert expected <= names, f"缺表：{expected - names}"

    # 核心约束：bug = ProjectIssue，**不另建 mc_test_bug 本表**
    assert "mc_test_bug" not in names, "不应存在 mc_test_bug 本表（bug 复用 ProjectIssue）"
    # bug 实体落在平台 issue 表（复用现有）
    assert "mc_project_issues" in names


# ── 6) 读侧组合：get_bug / list_bugs 返回 issue + ext + 根因 ──
@pytest.mark.asyncio
async def test_get_bug_and_list_bugs_combine(tortoise_db, fake_create_issue):
    issue_id, uid, pid = await _make_bug(fingerprint="FP-" + "d" * 8)
    await attach_root_cause(issue_id, {
        "classification": "null",
        "hypothesis": "空指针",
        "evidence_chain": [{"step": "verify_order", "log": "TypeError"}],
    })

    bug = await get_bug(issue_id)
    assert bug is not None
    assert bug["type"] == "bug" and bug["status"] == "unassigned"
    assert bug["ext"]["fingerprint"] == "FP-" + "d" * 8
    assert bug["ext"]["case_refs"] == ["TC-0001"]
    assert bug["ext"]["from_run_scenario_id"] is not None
    assert len(bug["root_causes"]) == 1
    assert bug["root_causes"][0]["classification"] == "null"

    assert await get_bug(uuid.uuid4()) is None

    bugs = await list_bugs(pid)
    assert len(bugs) == 1
    assert bugs[0]["id"] == issue_id
    assert bugs[0]["ext"]["issue_id"] == issue_id

    # create_issue 被 mock 的调用参数形态（复用平台接口契约）
    assert len(fake_create_issue) == 1
    req = fake_create_issue[0]["req"]
    assert req["type"] == "bug"
    assert "test_discovered" in req["tags"]


# ── 7) 失败指纹：稳定 + 跨 run_scenario 归并（去重语义）──
@pytest.mark.asyncio
async def test_compute_fingerprint_stable_across_runs():
    rsid_a, rsid_b = uuid.uuid4(), uuid.uuid4()  # 同一场景的两次执行
    diff = [{"path": "$.data.status", "expected": "created", "actual": "error"}]

    fp_a = compute_fingerprint(rsid_a, "AssertionError status_code", "request", diff)
    fp_b = compute_fingerprint(rsid_b, "AssertionError status_code", "request", diff)

    assert fp_a == fp_b, "指纹必须跨 run 稳定（run_scenario_id 不进哈希），否则去重失效"
    assert fp_a != compute_fingerprint(rsid_a, "AssertionError status_code", "page", diff)
    assert fp_a != compute_fingerprint(rsid_a, "ValueError", "request", diff)
    assert fp_a != compute_fingerprint(rsid_a, "AssertionError status_code", "request",
                                       [{"path": "$.data.total"}])
    assert len(fp_a) == 64  # sha256 hex，与 ext.fingerprint 列宽对齐
