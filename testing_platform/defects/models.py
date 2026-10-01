"""Tortoise models for the testing-platform **defect domain**.

Implements the test-side extension tables defined in
``docs/ai-testing-platform/design.md`` §15.8 (缺陷域) cross-checked against
§21.3 (Bug 与 issue 的关系——**一个东西**) and §04 §4 (失败分流去重指纹):

======  ==========================================================
表      说明
======  ==========================================================
``mc_test_bug_ext``        bug 的测试侧扩展（1:1 挂在 ``mc_project_issues`` 上）
``mc_test_bug_root_cause`` 根因分析（1:N，可迭代；过根因门）
``mc_test_bug_pattern``    缺陷模式（沉淀回流，独立实体）
======  ==========================================================

**核心约束（design §21.3）**：bug 与 issue 是**同一个东西**——
``ProjectIssue(issue_type=bug)`` 已有类型区分、bug 状态机（含
``reason_pending_confirmation`` 人工确认门）、``bug_reason`` / ``resolution_note``、
评论。**测试只是 bug 的一种来源**，不是另一套 bug。因此本包**绝不建
``mc_test_bug`` 本表**——bug 实体唯一是 ``mc_project_issues``（复用现有）。

本包只补"挂在该 issue 上的分析产物"（关联/扩展表，非新 bug 实体）：

* :class:`TestBugExt` —— 失败指纹/复现维度/来源执行（去重用）。
* :class:`TestBugRootCause` —— 根因定位/分类/证据链/修复与自愈建议。
* :class:`TestBugPattern` —— 症状→根因模式沉淀，``hit_count`` 累计命中。

状态机、指派、评论全部**复用现有**（``user_platform.project_service`` /
``user_platform.models_project.ProjectIssue``）——不再自定义。

Conventions follow ``user_platform/models_project.py`` and the sibling
``testing_platform/assets/models.py``:

* ``id`` is a UUID primary key,
* ``mc_`` table prefix,
* JSONB payloads use ``JSONField``,
* every ``issue_id`` points at ``mc_project_issues`` but stays a plain
  ``UUIDField`` (跨包 FK 不在本包建)，由 service 层保证引用一致。

The same tables are exposed to the raw asyncpg path used by the main service:
``DDL`` + :func:`create_tables_via_pg` keep a ``PostgresClient``-only
deployment able to create the schema without Tortoise being initialized.
"""
from __future__ import annotations

from tortoise import fields
from tortoise.models import Model

# --------------------------------------------------------------------------
# 领域异常（base 放在最底层模型包，triage/service 共用，避免循环导入）。
# --------------------------------------------------------------------------
class DefectError(Exception):
    """缺陷域错误基类。"""


class DefectValidationError(DefectError, ValueError):
    """入参不合法（枚举越界、缺必填、引用不存在）。继承 ``ValueError``。"""


class RootCauseEvidenceRequiredError(DefectValidationError):
    """根因门未过：``evidence_chain`` 为空（design §18「根因→根因门」）。

    结构化错误：每条根因结论必须带证据引用，否则拒绝写入。
    """

    code = "root_cause_evidence_required"

    def __init__(self, message: str = "根因门未过：evidence_chain 为空，每条结论必须带证据引用",
                 *, field: str = "evidence_chain") -> None:
        super().__init__(message)
        self.field = field
        self.details = {"code": self.code, "field": field, "message": message}


class DefectNotFoundError(DefectError, LookupError):
    """bug/根因/模式不存在。"""


# --------------------------------------------------------------------------
# 枚举（design §15.8）
# --------------------------------------------------------------------------
#: ``mc_test_bug_root_cause.classification`` 根因分类（design §15.8 固定十类）
ROOT_CAUSE_CLASSIFICATIONS: tuple[str, ...] = (
    "logic",
    "boundary",
    "concurrency",
    "null",
    "config",
    "data",
    "integration",
    "requirement_ambiguity",
    "regression",
    "flaky",
)


# --------------------------------------------------------------------------
# Raw DDL mirroring the models below (for ``PostgresClient.pool`` deployments).
# Order matters: ext 与 root_cause 都挂在 mc_project_issues 上（无本包内依赖），
# pattern 独立。issue_id 不建 FK（跨包），由 service 层保证引用一致。
# --------------------------------------------------------------------------
DDL = [
    """
    CREATE TABLE IF NOT EXISTS mc_test_bug_ext (
        id                    UUID PRIMARY KEY,
        issue_id              UUID         NOT NULL UNIQUE,
        fingerprint           VARCHAR(64),
        repro                 JSONB        NOT NULL DEFAULT '{}'::jsonb,
        from_run_scenario_id  UUID,
        from_run_id           UUID,
        case_refs             JSONB        NOT NULL DEFAULT '[]'::jsonb,
        scenario_refs         JSONB        NOT NULL DEFAULT '[]'::jsonb,
        created_at            TIMESTAMPTZ  NOT NULL DEFAULT now()
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS mc_test_bug_root_cause (
        id                  UUID PRIMARY KEY,
        issue_id            UUID         NOT NULL,
        location            VARCHAR(512),
        classification      VARCHAR(32),
        attributed_commit   VARCHAR(64),
        hypothesis          TEXT,
        confidence          REAL,
        fix_suggestion      TEXT,
        healing_suggestion  TEXT,
        blast_radius        JSONB        NOT NULL DEFAULT '[]'::jsonb,
        evidence_chain      JSONB        NOT NULL DEFAULT '[]'::jsonb,
        created_at          TIMESTAMPTZ  NOT NULL DEFAULT now()
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS mc_test_bug_pattern (
        id                   UUID PRIMARY KEY,
        symptom_pattern      VARCHAR(512) NOT NULL UNIQUE,
        root_cause_kind      VARCHAR(32)  NOT NULL,
        prevention           TEXT,
        regression_template  JSONB        NOT NULL DEFAULT '{}'::jsonb,
        hit_count            INTEGER      NOT NULL DEFAULT 0,
        created_at           TIMESTAMPTZ  NOT NULL DEFAULT now(),
        updated_at           TIMESTAMPTZ  NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_test_bug_ext_fingerprint   ON mc_test_bug_ext(fingerprint)",
    "CREATE INDEX IF NOT EXISTS idx_test_bug_ext_issue         ON mc_test_bug_ext(issue_id)",
    "CREATE INDEX IF NOT EXISTS idx_test_bug_rc_issue          ON mc_test_bug_root_cause(issue_id)",
    "CREATE INDEX IF NOT EXISTS idx_test_bug_rc_classification ON mc_test_bug_root_cause(classification)",
    "CREATE INDEX IF NOT EXISTS idx_test_bug_pattern_kind      ON mc_test_bug_pattern(root_cause_kind)",
]

#: 显式声明：本包**不建** ``mc_test_bug`` 本表（design §21.3 核心——bug 复用 ProjectIssue）。
#: 测试据此断言。任何后续改动若往此列表加 ``mc_test_bug`` 即违背核心约束。
FORBIDDEN_TABLES: tuple[str, ...] = ("mc_test_bug",)


class TestBugExt(Model):
    """bug 的测试侧扩展（1:1 挂在 ``mc_project_issues`` 上）。

    ``issue_id`` 唯一指向 ``mc_project_issues.id``（跨包不建 FK，由 service 保证）；
    ``fingerprint`` 是失败指纹（design §04 §4：``hash(错误签名+步骤类型+响应 diff 特征)``），
    用于**跨 run 去重**——同一签名归并到同一 bug，不重复建 issue；
    ``repro`` 存复现维度（steps/env/data/rate）；``from_run_scenario_id`` /
    ``from_run_id`` 记录来源执行；``case_refs`` / ``scenario_refs`` 记关联用例/场景。
    """

    __test__ = False

    id = fields.UUIDField(pk=True)
    issue_id = fields.UUIDField()  # → mc_project_issues.id（1:1，unique）
    fingerprint = fields.CharField(max_length=64, null=True)  # 失败指纹·去重
    repro = fields.JSONField(default=dict)  # 复现维度: steps/env/data/rate
    from_run_scenario_id = fields.UUIDField(null=True)  # 来源执行（mc_test_run_scenario.id）
    from_run_id = fields.UUIDField(null=True)  # 来源运行（mc_test_run.id）
    case_refs = fields.JSONField(default=list)  # 关联用例 id 列表
    scenario_refs = fields.JSONField(default=list)  # 关联场景 id 列表
    created_at = fields.DatetimeField(auto_now_add=True)

    class Meta:
        app = "testing_platform"
        table = "mc_test_bug_ext"
        unique_together = (("issue_id",),)
        indexes = (("fingerprint",),)


class TestBugRootCause(Model):
    """根因分析（1:N 挂在 issue 上，可迭代——每次诊断追加一行）。

    **根因门**（design §18）：``evidence_chain`` 为空则拒绝写入（service 层强制），
    即每条根因结论必须带证据引用。``classification`` 取 :data:`ROOT_CAUSE_CLASSIFICATIONS`；
    ``healing_suggestion`` 是脚本级自愈方向（hybrid 自愈预算内可自动应用）；
    ``blast_radius`` 记受影响范围（模块/路径列表）。
    """

    __test__ = False

    id = fields.UUIDField(pk=True)
    issue_id = fields.UUIDField()  # → mc_project_issues.id（1:N）
    location = fields.CharField(max_length=512, null=True)  # 代码位置（file:line / module）
    classification = fields.CharField(max_length=32, null=True)  # ROOT_CAUSE_CLASSIFICATIONS
    attributed_commit = fields.CharField(max_length=64, null=True)  # 引入提交 sha
    hypothesis = fields.TextField(null=True)  # 根因假设
    confidence = fields.FloatField(null=True)  # 0.0-1.0
    fix_suggestion = fields.TextField(null=True)  # 修复建议
    healing_suggestion = fields.TextField(null=True)  # 脚本级自愈方向
    blast_radius = fields.JSONField(default=list)  # 受影响范围
    evidence_chain = fields.JSONField(default=list)  # 证据链（必填，根因门）
    created_at = fields.DatetimeField(auto_now_add=True)

    class Meta:
        app = "testing_platform"
        table = "mc_test_bug_root_cause"
        indexes = (("issue_id",), ("classification",))


class TestBugPattern(Model):
    """缺陷模式（沉淀回流，独立实体——不挂在具体 issue 上）。

    ``symptom_pattern`` 是症状签名（如 "断言 status_code 不符"），``root_cause_kind``
    是常见根因分类；``hit_count`` 累计命中次数（service :func:`upsert_pattern` +1）。
    运行结束 → 缺陷模式回流至此表，供后续预防与回归模板生成。
    """

    __test__ = False

    id = fields.UUIDField(pk=True)
    symptom_pattern = fields.CharField(max_length=512)  # 症状签名（唯一）
    root_cause_kind = fields.CharField(max_length=32)  # ROOT_CAUSE_CLASSIFICATIONS
    prevention = fields.TextField(null=True)  # 预防建议
    regression_template = fields.JSONField(default=dict)  # 回归模板（场景片段）
    hit_count = fields.IntField(default=0)
    created_at = fields.DatetimeField(auto_now_add=True)
    updated_at = fields.DatetimeField(auto_now=True)

    class Meta:
        app = "testing_platform"
        table = "mc_test_bug_pattern"
        unique_together = (("symptom_pattern",),)
        indexes = (("root_cause_kind",),)


async def create_tables_via_pg() -> None:
    """Create ``mc_test_bug_*`` tables through the platform raw PG client.

    Used by deployments where Tortoise is not initialized (main service path).
    Matches the platform convention ``from db import PostgresClient``.
    """
    from db import PostgresClient

    if not PostgresClient.pool:
        raise RuntimeError("PostgresClient.pool is not initialized")
    async with PostgresClient.pool.acquire() as conn:
        for stmt in DDL:
            await conn.execute(stmt)
