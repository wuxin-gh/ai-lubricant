"""Tortoise models for the **test-project domain** (``mc_test_project*``).

The Test Project is the **independent project entity for the whole-project
dimension** — **not** the SUT, **not** the coding project (which is dev-only).
It owns **no code**, only **git configuration** (1-N repos); code is fetched as
snapshots when needed. Code / requirements / cases / management are all **new
tables here**, zero overlap with the coding project — coding will plug in later
as a subset.

Tables (defined verbatim in ``docs/ai-testing-platform/test-project-definition.md``
§十):

======  ==========================================================
表      说明
======  ==========================================================
``mc_test_project``          测试项目（项目容器，全维度）
``mc_test_project_git``      git 配置（1-N，URL/branch|tag|commit/凭据引用）
``mc_test_project_source``   源配置（A/B 轨适配器 + 同步策略）
``mc_test_project_release``  版本指针快照（人工版本号 + 各源版本指针）
======  ==========================================================

Conventions follow ``testing_platform/knowledge/models.py``:

* ``id`` UUID PK,
* ``mc_test_`` prefix,
* JSONB payloads via ``JSONField``,
* ``credential_ref`` stores a **reference** (never plaintext) — resolution is
  the git-source layer's job (env var / platform git identity / signed URL).
"""
from __future__ import annotations

from tortoise import fields
from tortoise.models import Model

# --------------------------------------------------------------------------
# Raw DDL mirroring the models below (for ``PostgresClient.pool`` deployments).
# --------------------------------------------------------------------------
DDL = [
    """
    CREATE TABLE IF NOT EXISTS mc_test_project (
        id                UUID PRIMARY KEY,
        code              VARCHAR(32)  NOT NULL,
        name              VARCHAR(256) NOT NULL,
        description       TEXT,
        coding_project_id UUID,
        status            VARCHAR(16)  NOT NULL DEFAULT 'active',
        version           INTEGER      NOT NULL DEFAULT 1,
        created_by        UUID,
        created_at        TIMESTAMPTZ  NOT NULL DEFAULT now(),
        updated_at        TIMESTAMPTZ  NOT NULL DEFAULT now(),
        UNIQUE (code)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS mc_test_project_git (
        id             UUID PRIMARY KEY,
        project_id     UUID         NOT NULL,
        name           VARCHAR(128) NOT NULL,
        repo_url       VARCHAR(1024) NOT NULL,
        ref_type       VARCHAR(16)  NOT NULL DEFAULT 'branch',
        ref_value      VARCHAR(512) NOT NULL,
        credential_ref JSONB        NOT NULL DEFAULT '{}'::jsonb,
        status         VARCHAR(16)  NOT NULL DEFAULT 'active',
        created_at     TIMESTAMPTZ  NOT NULL DEFAULT now(),
        updated_at     TIMESTAMPTZ  NOT NULL DEFAULT now(),
        UNIQUE (project_id, name)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS mc_test_project_source (
        id             UUID PRIMARY KEY,
        project_id     UUID         NOT NULL,
        kind           VARCHAR(16)  NOT NULL,
        adapter        VARCHAR(16)  NOT NULL DEFAULT 'builtin',
        adapter_type   VARCHAR(32)  NOT NULL DEFAULT 'custom',
        name           VARCHAR(256) NOT NULL,
        config         JSONB        NOT NULL DEFAULT '{}'::jsonb,
        sync_policy    VARCHAR(16)  NOT NULL DEFAULT 'manual',
        schedule       JSONB        NOT NULL DEFAULT '{}'::jsonb,
        last_synced_at TIMESTAMPTZ,
        last_sync_result JSONB      NOT NULL DEFAULT '{}'::jsonb,
        status         VARCHAR(16)  NOT NULL DEFAULT 'active',
        created_at     TIMESTAMPTZ  NOT NULL DEFAULT now(),
        updated_at     TIMESTAMPTZ  NOT NULL DEFAULT now(),
        UNIQUE (project_id, kind, name)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS mc_test_project_release (
        id            UUID PRIMARY KEY,
        project_id    UUID         NOT NULL,
        version_code  VARCHAR(64)  NOT NULL,
        git_tags      JSONB        NOT NULL DEFAULT '[]'::jsonb,
        prd_versions  JSONB        NOT NULL DEFAULT '[]'::jsonb,
        case_versions JSONB        NOT NULL DEFAULT '[]'::jsonb,
        note          TEXT,
        created_by    UUID,
        created_at    TIMESTAMPTZ  NOT NULL DEFAULT now(),
        UNIQUE (project_id, version_code)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_test_project_git_project    ON mc_test_project_git(project_id)",
    "CREATE INDEX IF NOT EXISTS idx_test_project_source_project ON mc_test_project_source(project_id)",
    "CREATE INDEX IF NOT EXISTS idx_test_project_source_kind    ON mc_test_project_source(kind)",
    "CREATE INDEX IF NOT EXISTS idx_test_project_release_project ON mc_test_project_release(project_id)",
]

#: ``mc_test_project.status``
PROJECT_STATUSES: tuple[str, ...] = ("active", "archived")

#: ``mc_test_project_git.ref_type``
GIT_REF_TYPES: tuple[str, ...] = ("branch", "tag", "commit")

#: ``mc_test_project_git.status`` / ``mc_test_project_source.status``
GIT_STATUSES: tuple[str, ...] = ("active", "paused", "archived")
SOURCE_STATUSES: tuple[str, ...] = ("active", "paused", "archived")

#: ``mc_test_project_source.kind`` — 源性质（与 mc_knowledge_source.kind 解耦）
SOURCE_KINDS: tuple[str, ...] = ("prd", "case", "code")

#: ``mc_test_project_source.adapter`` — A 轨 builtin / B 轨 agent
SOURCE_ADAPTERS: tuple[str, ...] = ("builtin", "agent")

#: ``mc_test_project_source.sync_policy``
SOURCE_SYNC_POLICIES: tuple[str, ...] = ("manual", "scheduled", "webhook")


class TestProject(Model):
    """测试项目（项目容器，全维度，与 coding 零重合）。

    ``coding_project_id`` 是「将来 coding 作为子集接入」的桥（design 二）：测试域
    发现的 bug 复用 ``ProjectIssue(issue_type=bug)``，挂在 coding 项目下，故测试项目
    指向一个 coding 项目做桥。空表示尚未关联（bug 域会拒建）。
    """

    id = fields.UUIDField(pk=True)
    code = fields.CharField(max_length=32, unique=True)  # TP-xxxx
    name = fields.CharField(max_length=256)
    description = fields.TextField(null=True)
    coding_project_id = fields.UUIDField(null=True)  # → mc_project（design 二：桥）
    status = fields.CharField(max_length=16, default="active")  # active|archived
    version = fields.IntField(default=1)
    created_by = fields.UUIDField(null=True)
    created_at = fields.DatetimeField(auto_now_add=True)
    updated_at = fields.DatetimeField(auto_now=True)

    class Meta:
        app = "testing_platform"
        table = "mc_test_project"


class TestProjectGit(Model):
    """git 配置（1-N）。``credential_ref`` 是引用（env/identity id），不存明文。"""

    id = fields.UUIDField(pk=True)
    project_id = fields.UUIDField()
    name = fields.CharField(max_length=128)  # 仓库名如 backend
    repo_url = fields.CharField(max_length=1024)
    ref_type = fields.CharField(max_length=16, default="branch")  # branch|tag|commit
    ref_value = fields.CharField(max_length=512)  # 分支名 / tag / commit sha
    credential_ref = fields.JSONField(default=dict)  # {"kind":"env","name":"GIT_TOKEN"|...}
    status = fields.CharField(max_length=16, default="active")
    created_at = fields.DatetimeField(auto_now_add=True)
    updated_at = fields.DatetimeField(auto_now=True)

    class Meta:
        app = "testing_platform"
        table = "mc_test_project_git"
        unique_together = (("project_id", "name"),)
        indexes = (("project_id",),)


class TestProjectSource(Model):
    """源配置（A/B 轨 + 同步策略）。"""

    id = fields.UUIDField(pk=True)
    project_id = fields.UUIDField()
    kind = fields.CharField(max_length=16)  # prd|case|code
    adapter = fields.CharField(max_length=16, default="builtin")  # builtin|agent
    adapter_type = fields.CharField(max_length=32, default="custom")  # excel|word|json|xmind|feishu|...|custom
    name = fields.CharField(max_length=256)
    config = fields.JSONField(default=dict)
    sync_policy = fields.CharField(max_length=16, default="manual")  # manual|scheduled|webhook
    schedule = fields.JSONField(default=dict)
    last_synced_at = fields.DatetimeField(null=True)
    last_sync_result = fields.JSONField(default=dict)
    status = fields.CharField(max_length=16, default="active")
    created_at = fields.DatetimeField(auto_now_add=True)
    updated_at = fields.DatetimeField(auto_now=True)

    class Meta:
        app = "testing_platform"
        table = "mc_test_project_source"
        unique_together = (("project_id", "kind", "name"),)
        indexes = (("project_id",), ("kind",))


class TestProjectRelease(Model):
    """版本指针快照（人工版本号 + 各源版本指针，支持 release 间 diff）。"""

    id = fields.UUIDField(pk=True)
    project_id = fields.UUIDField()
    version_code = fields.CharField(max_length=64)  # v1.2
    git_tags = fields.JSONField(default=list)  # [{git_id, tag}]
    prd_versions = fields.JSONField(default=list)  # [{source_id, version}]
    case_versions = fields.JSONField(default=list)
    note = fields.TextField(null=True)
    created_by = fields.UUIDField(null=True)
    created_at = fields.DatetimeField(auto_now_add=True)

    class Meta:
        app = "testing_platform"
        table = "mc_test_project_release"
        unique_together = (("project_id", "version_code"),)
        indexes = (("project_id",),)


async def create_tables_via_pg() -> None:
    """Create ``mc_test_project*`` tables through the platform raw PG client."""
    from db import PostgresClient

    if not PostgresClient.pool:
        raise RuntimeError("PostgresClient.pool is not initialized")
    async with PostgresClient.pool.acquire() as conn:
        for stmt in DDL:
            await conn.execute(stmt)
