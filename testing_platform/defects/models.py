"""Tortoise models for the testing-platform **defect domain**.

⚠️ **解耦改版（用户定版）**：测试缺陷与 coding 平台彻底无关——
``mc_test_bug`` 是测试域**自己的缺陷实体**，`project_id` 直接是**测试项目 id**，
**不需要也不再有任何 coding 项目桥**（``coding_project_id``）。

（旧设计 design §21.3「bug=ProjectIssue(issue_type=bug)，唯一实体」已被推翻：
测试缺陷不与 coding 项目共享 issue 流。见本会话对齐。）

======  ==========================================================
表      说明
======  ==========================================================
``mc_test_bug``             测试缺陷主表（测试项目自持，独立于 coding）
``mc_test_bug_root_cause``  根因分析（1:N 挂 bug，可迭代；过根因门）
``mc_test_bug_pattern``     缺陷模式（沉淀回流，独立实体）
======  ==========================================================

Conventions follow the sibling ``testing_platform/assets/models.py``:

* ``id`` is a UUID primary key,
* ``mc_`` table prefix,
* JSONB payloads use ``JSONField``,
* 无跨包 FK —— 由 service 层保证引用一致。

The same tables are exposed to the raw asyncpg path used by the main service:
``DDL`` + :func:`create_tables_via_pg` keep a ``PostgresClient``-only
deployment able to create the schema without Tortoise being initialized.

**迁移**：``mc_test_bug`` / ``bug_id`` 列为新增；``_ensure_additive_columns``
（user_platform/database.py）在启动时幂等补列。历史 coding 侧 bug 不迁移（清空重建）。
``mc_test_bug_ext`` 旧表退役，字段并入 ``mc_test_bug``。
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
# 枚举（design §15.8 保留 + 新增状态/严重度）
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

#: ``mc_test_bug.status`` 状态机（测试域自有，简化闭环）
BUG_STATUSES: tuple[str, ...] = (
    "open",
    "triaged",
    "fixed",
    "verified",
    "closed",
    "rejected",
)

#: ``mc_test_bug.severity`` 严重度
BUG_SEVERITIES: tuple[str, ...] = ("blocker", "critical", "major", "minor", "trivial")


# --------------------------------------------------------------------------
# Raw DDL mirroring the models below (for ``PostgresClient.pool`` deployments).
# order: root_cause 依赖 bug（逻辑上，无硬 FK）。
# --------------------------------------------------------------------------
DDL = [
    """
    CREATE TABLE IF NOT EXISTS mc_test_bug (
        id                   UUID PRIMARY KEY,
        code                 VARCHAR(32)  NOT NULL,
        project_id           UUID         NOT NULL,
        title                VARCHAR(512) NOT NULL,
        symptom              TEXT,
        status               VARCHAR(32)  NOT NULL DEFAULT 'open',
        severity             VARCHAR(32)  NOT NULL DEFAULT 'major',
        priority             INTEGER      NOT NULL DEFAULT 2,
        summary              TEXT,
        resolution_note      TEXT,
        fingerprint          VARCHAR(64),
        repro                JSONB        NOT NULL DEFAULT '{}'::jsonb,
        case_refs            JSONB        NOT NULL DEFAULT '[]'::jsonb,
        scenario_refs        JSONB        NOT NULL DEFAULT '[]'::jsonb,
        scenario_id          UUID,
        from_run_scenario_id UUID,
        from_run_id          UUID,
        assignee_id          UUID,
        created_by           UUID,
        module               VARCHAR(128),
        version_id           UUID,
        requirement_id       UUID,
        tags                 JSONB        NOT NULL DEFAULT '[]'::jsonb,
        created_at           TIMESTAMPTZ  NOT NULL DEFAULT now(),
        updated_at           TIMESTAMPTZ  NOT NULL DEFAULT now(),
        closed_at            TIMESTAMPTZ
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS mc_test_bug_root_cause (
        id                  UUID PRIMARY KEY,
        bug_id              UUID,
        issue_id            UUID,  -- legacy（旧 coding issue 桥）；本表已不用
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
    "CREATE INDEX IF NOT EXISTS idx_test_bug_project   ON mc_test_bug(project_id)",
    "CREATE INDEX IF NOT EXISTS idx_test_bug_requirement ON mc_test_bug(requirement_id)",
    "CREATE INDEX IF NOT EXISTS idx_test_bug_fingerprint ON mc_test_bug(fingerprint)",
    "CREATE INDEX IF NOT EXISTS idx_test_bug_status     ON mc_test_bug(status)",
    "CREATE INDEX IF NOT EXISTS idx_test_bug_rc_bug     ON mc_test_bug_root_cause(bug_id)",
    "CREATE INDEX IF NOT EXISTS idx_test_bug_rc_class   ON mc_test_bug_root_cause(classification)",
    "CREATE INDEX IF NOT EXISTS idx_test_bug_pattern_kind ON mc_test_bug_pattern(root_cause_kind)",
]


class TestBug(Model):
    """测试缺陷主表（**测试项目自持，独立于 coding**）。

    ``project_id`` 是**测试项目 id**（不再桥接 coding 项目）；``code`` 形如
    ``BUG-0001``（按 project 内 max+1，service 层生成）。``fingerprint`` 是失败指纹
    （design §04 §4），跨 run 去重——同签名归并到同一 bug。
    ``repro`` 存复现维度（steps/env/data/rate）；``case_refs``/``scenario_refs`` 记
    关联用例/场景；``scenario_id``/``from_run_scenario_id``/``from_run_id`` 记来源执行。
    ``root_causes`` 由 :class:`TestBugRootCause` 1:N 关联。
    """

    __test__ = False

    id = fields.UUIDField(pk=True)
    code = fields.CharField(max_length=32)  # BUG-0001
    project_id = fields.UUIDField()  # → mc_test_project.id（测试项目，非 coding）
    title = fields.CharField(max_length=512)
    symptom = fields.TextField(null=True)  # 症状描述
    status = fields.CharField(max_length=32, default="open")
    severity = fields.CharField(max_length=32, default="major")
    priority = fields.IntField(default=2)  # 1/2/3
    summary = fields.TextField(null=True)
    resolution_note = fields.TextField(null=True)
    fingerprint = fields.CharField(max_length=64, null=True)  # 失败指纹·去重
    repro = fields.JSONField(default=dict)  # 复现维度 steps/env/data/rate
    case_refs = fields.JSONField(default=list)
    scenario_refs = fields.JSONField(default=list)
    scenario_id = fields.UUIDField(null=True)  # 关联场景
    from_run_scenario_id = fields.UUIDField(null=True)  # 来源执行
    from_run_id = fields.UUIDField(null=True)  # 来源运行
    assignee_id = fields.UUIDField(null=True)
    created_by = fields.UUIDField(null=True)
    module = fields.CharField(max_length=128, null=True)  # 所属功能模块（分组维度）
    version_id = fields.UUIDField(null=True)  # → mc_test_project_version（缺陷关联版本）
    requirement_id = fields.UUIDField(null=True)  # → mc_test_requirement（挂到需求，主脊）
    tags = fields.JSONField(default=list)
    created_at = fields.DatetimeField(auto_now_add=True)
    updated_at = fields.DatetimeField(auto_now=True)
    closed_at = fields.DatetimeField(null=True)

    class Meta:
        app = "testing_platform"
        table = "mc_test_bug"
        unique_together = (("project_id", "code"),)
        indexes = (("project_id",), ("fingerprint",), ("status",))


class TestBugRootCause(Model):
    """根因分析（1:N 挂 bug，可迭代——每次诊断追加一行）。

    **根因门**（design §18）：``evidence_chain`` 为空则拒绝写入（service 层强制）。
    ``bug_id`` 指向 :class:`TestBug.id`。``issue_id`` 为 legacy 列（旧 coding 桥），
    本版已不使用，留列避免破坏既有表。
    """

    __test__ = False

    id = fields.UUIDField(pk=True)
    bug_id = fields.UUIDField()  # → mc_test_bug.id（1:N）
    issue_id = fields.UUIDField(null=True)  # legacy（弃用）
    location = fields.CharField(max_length=512, null=True)
    classification = fields.CharField(max_length=32, null=True)
    attributed_commit = fields.CharField(max_length=64, null=True)
    hypothesis = fields.TextField(null=True)
    confidence = fields.FloatField(null=True)
    fix_suggestion = fields.TextField(null=True)
    healing_suggestion = fields.TextField(null=True)
    blast_radius = fields.JSONField(default=list)
    evidence_chain = fields.JSONField(default=list)
    created_at = fields.DatetimeField(auto_now_add=True)

    class Meta:
        app = "testing_platform"
        table = "mc_test_bug_root_cause"
        indexes = (("bug_id",), ("classification",))


class TestBugPattern(Model):
    """缺陷模式（沉淀回流，独立实体——不挂在具体 bug 上）。

    ``symptom_pattern`` 是症状签名；``hit_count`` 累计命中次数。
    """

    __test__ = False

    id = fields.UUIDField(pk=True)
    symptom_pattern = fields.CharField(max_length=512)
    root_cause_kind = fields.CharField(max_length=32)
    prevention = fields.TextField(null=True)
    regression_template = fields.JSONField(default=dict)
    hit_count = fields.IntField(default=0)
    created_at = fields.DatetimeField(auto_now_add=True)
    updated_at = fields.DatetimeField(auto_now=True)

    class Meta:
        app = "testing_platform"
        table = "mc_test_bug_pattern"
        unique_together = (("symptom_pattern",),)
        indexes = (("root_cause_kind",),)


async def create_tables_via_pg() -> None:
    """Create ``mc_test_bug*`` tables through the platform raw PG client."""
    from db import PostgresClient

    if not PostgresClient.pool:
        raise RuntimeError("PostgresClient.pool is not initialized")
    async with PostgresClient.pool.acquire() as conn:
        for stmt in DDL:
            await conn.execute(stmt)
