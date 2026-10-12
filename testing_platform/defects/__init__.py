"""缺陷域 —— **测试域自持 bug，与 coding 平台彻底解耦**（用户定版）。

⚠️ 旧设计（design §21.3「bug=ProjectIssue(issue_type=bug)，唯一实体，不建
``mc_test_bug``」）**已被推翻**：测试缺陷不与 coding 项目共享 issue 流、不需要
coding 项目桥。本包读写自己的 ``mc_test_bug`` 表（``project_id`` 直接是测试项目 id）。

* :mod:`~testing_platform.defects.models` —— Tortoise 模型 + 等价 DDL
  （``mc_test_bug`` / ``mc_test_bug_root_cause`` / ``mc_test_bug_pattern``）。
* :mod:`~testing_platform.defects.triage` —— 失败分流（纯函数/常量）。
* :mod:`~testing_platform.defects.service` —— 建 bug / 挂根因（过根因门）/ 读 / 沉淀。

对外表面::

    from testing_platform.defects import (
        classify_failure, compute_fingerprint,
        create_bug_from_failure, attach_root_cause, upsert_pattern,
    )

    outcome = classify_failure("product_bug")           # → 建 bug
    fp = compute_fingerprint(rsid, err, "request", diff)
    bug_id = await create_bug_from_failure(rsid, "下单 500", symptom, fp,
                                           project_id=test_project_id)
    await attach_root_cause(bug_id, {"classification": "null",
                                     "evidence_chain": [{"step": "create_order"}]})
"""
from __future__ import annotations

from .models import (
    BUG_SEVERITIES,
    BUG_STATUSES,
    DDL,
    ROOT_CAUSE_CLASSIFICATIONS,
    DefectError,
    DefectNotFoundError,
    DefectValidationError,
    RootCauseEvidenceRequiredError,
    TestBug,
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
    "BUG_SEVERITIES",
    "BUG_STATUSES",
    "DDL",
    "DefectError",
    "DefectNotFoundError",
    "DefectValidationError",
    "FAILURE_KINDS",
    "ROOT_CAUSE_CLASSIFICATIONS",
    "RootCauseEvidenceRequiredError",
    "TRIAGE_OUTCOMES",
    "TestBug",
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
