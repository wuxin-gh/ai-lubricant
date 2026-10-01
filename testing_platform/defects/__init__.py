"""缺陷域（``design §15.8`` + ``§21.3`` + ``plan 04 §4``）—— **复用 ProjectIssue，不另建 bug 表**。

本包是 AI 测试平台**缺陷侧**的测试域扩展源：bug 实体唯一是
``user_platform.models_project.ProjectIssue(issue_type=bug)``（已有类型区分、
bug 状态机、``reason_pending_confirmation`` 人工确认门、``bug_reason`` /
``resolution_note``、评论）。测试只是 bug 的一种来源之一——**测试侧只补
"挂在该 issue 上的分析产物"（扩展表），不建 ``mc_test_bug`` 本表**。

* :mod:`~testing_platform.defects.models` —— Tortoise 模型 + 等价 DDL
  （``mc_test_bug_ext`` / ``mc_test_bug_root_cause`` / ``mc_test_bug_pattern``，
  ``create_tables_via_pg()`` 兜底，模式同 assets/knowledge）。
* :mod:`~testing_platform.defects.triage` —— 失败分流（纯函数/常量）：
  ``failure_kind → 处理动作``映射 + 失败指纹去重。
* :mod:`~testing_platform.defects.service` —— 建 bug（**复用
  ``project_service.create_issue``**）/ 挂根因（过根因门）/ 读 bug / 沉淀模式。

对外表面::

    from testing_platform.defects import (
        classify_failure, compute_fingerprint,
        create_bug_from_failure, attach_root_cause, upsert_pattern,
    )

    outcome = classify_failure("product_bug")           # → 建 bug
    fp = compute_fingerprint(rsid, err, "request", diff)
    bug_id = await create_bug_from_failure(rsid, "下单 500", symptom, fp,
                                           user_id=uid, project_id=pid)
    await attach_root_cause(bug_id, {"classification": "null",
                                     "evidence_chain": [{"step": "create_order"}]})

**不碰人工确认门**：``reason_pending_confirmation → reason_confirmed`` 由
``project_service.confirm_issue`` 人工推进，本包不调。
"""
from __future__ import annotations

from .models import (
    DDL,
    FORBIDDEN_TABLES,
    ROOT_CAUSE_CLASSIFICATIONS,
    DefectError,
    DefectNotFoundError,
    DefectValidationError,
    RootCauseEvidenceRequiredError,
    TestBugExt,
    TestBugPattern,
    TestBugRootCause,
    create_tables_via_pg,
)
from .service import (
    attach_root_cause,
    create_bug_from_failure,
    find_bug_by_fingerprint,
    get_bug,
    list_bugs,
    list_patterns,
    upsert_pattern,
)
from .triage import (
    ACTION_CREATE_BUG,
    ACTION_DEPRECATE_CASE,
    ACTION_HANDOFF,
    ACTION_MARK_FLAKY,
    ACTION_SELF_HEAL,
    FAILURE_KINDS,
    TRIAGE_OUTCOMES,
    TriageOutcome,
    classify_failure,
    compute_fingerprint,
)

__all__ = [
    "ACTION_CREATE_BUG",
    "ACTION_DEPRECATE_CASE",
    "ACTION_HANDOFF",
    "ACTION_MARK_FLAKY",
    "ACTION_SELF_HEAL",
    "DDL",
    "DefectError",
    "DefectNotFoundError",
    "DefectValidationError",
    "FAILURE_KINDS",
    "FORBIDDEN_TABLES",
    "ROOT_CAUSE_CLASSIFICATIONS",
    "RootCauseEvidenceRequiredError",
    "TRIAGE_OUTCOMES",
    "TestBugExt",
    "TestBugPattern",
    "TestBugRootCause",
    "TriageOutcome",
    "attach_root_cause",
    "classify_failure",
    "compute_fingerprint",
    "create_bug_from_failure",
    "create_tables_via_pg",
    "find_bug_by_fingerprint",
    "get_bug",
    "list_patterns",
    "list_bugs",
    "upsert_pattern",
]
