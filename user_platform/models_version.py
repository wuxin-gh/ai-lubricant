"""Tortoise models for the **version container** domain (D8 版本与项目).

层级（Q5 拍板：**版本 = 发布切片**）::

    Workspace（团队）→ Project（mc_projects，仓库/资源）→ Version（本表=容器）
        → WorkTask（mc_work_task.version_id）→ Run（mc_tasks.version_id）

版本容器收三类活动：**agent 会话 / 开发（编程）/ 测试**。它们都挂同一个
``version_id``，版本详情页做四 tab 只读投影聚合（数据归属不动，见
``service_version.aggregate``）。

**为什么复用测试平台的版本而不是二选一**：``mc_test_project_version`` 是测试域
的版本一等实体（挂 mc_test_project，经 ``coding_project_id`` 桥到 mc_projects），
A6 的聚合器（``testing_platform.version_bridge``）按它的 id 聚合五张资产表。
本表是**平台级**容器（挂 mc_projects，覆盖纯编程/agent 项目——不一定有测试项目），
并通过可选的 ``test_version_id`` 桥接列引用测试域版本。这样：

* 平台侧唯一版本实体（mc_version.id 是 WorkTask/mc_tasks 的挂载键）；
* 测试资产不搬迁——测试 tab 经桥接列委托 A6 聚合器（数据归属不动）；
* 纯编程/agent 项目没有测试版本也能用版本容器（test_version_id 为 NULL）。

建测试版本时（testing_platform 侧）可回填本表 ``test_version_id`` 建立双向桥。

依赖纪律：不 import ``testing_platform`` / ``agent`` / ``kb``——桥接列是裸 UUID，
聚合由 service 层按需 import（同 B3 的旁挂纪律）。
"""
from __future__ import annotations

from tortoise import fields
from tortoise.models import Model

__all__ = [
    "DDL",
    "VERSION_STATUSES",
    "DOC_LINK_KINDS",
    "Version",
    "VersionDocLink",
    "ensure_version_columns",
    "create_tables_via_pg",
]

# --------------------------------------------------------------------------
# 取值域
# --------------------------------------------------------------------------

#: 版本状态机：planning（规划中，还不接收活动）→ active（工作中）→
#: released（已发布切片）→ archived（归档只读）。默认 active——版本一建就是
#: 工作容器，planning 是显式选择的例外。
VERSION_STATUSES: tuple[str, ...] = ("planning", "active", "released", "archived")

#: 版本编号前缀（项目内发号，同 WT-/RUN- 惯例）。
VERSION_CODE_PREFIX = "V"

#: 版本↔知识库文档关联的种类（桥接表 kind 列）：需求文档 / 设计文档 / 其他。
#: 走桥接表而非给 mc_kb_doc 加 version_id——「关联视图，数据归属不动」：
#: kb doc 本体归 kb 域，本表只记「这个文档属于哪个版本切片」的边。
DOC_LINK_KINDS: tuple[str, ...] = ("requirement", "design", "other")


# --------------------------------------------------------------------------
# ORM
# --------------------------------------------------------------------------


class Version(Model):
    """版本切片（发布单元）——``mc_version``。

    一个版本 = 项目的一个发布切片：它的 WorkTask（开发/需求任务）、Run
    （agent/编程会话）、测试资产（经 ``test_version_id`` 桥接）都挂在这条
    行上，版本详情页聚合展示。

    - ``code``：项目内发号 ``V-0001``…（service 层发号，项目内唯一）。
    - ``status``：:data:`VERSION_STATUSES` 之一；released/archived 是收口态
      （收口态版本上的任务/会话仍可查，但新建任务应挂新版本——service 层
      默认版本解析跳过收口态）。
    - ``test_version_id``：桥接测试域版本（``mc_test_project_version.id``，裸
      UUID 无 FK）。NULL = 该切片暂无测试活动（纯编程/agent 项目）。
    """

    id = fields.UUIDField(pk=True)
    code = fields.CharField(max_length=32)                  # V-xxxx（项目内发号）
    project_id = fields.UUIDField()                         # → mc_projects.id
    name = fields.CharField(max_length=255)                 # v1.2 / 登录重构切片
    status = fields.CharField(max_length=16, default="active")
    description = fields.TextField(null=True)
    # 桥接测试域版本（裸 UUID，无 FK）。NULL = 无测试活动。
    test_version_id = fields.UUIDField(null=True)
    created_by = fields.UUIDField()
    created_at = fields.DatetimeField(auto_now_add=True)
    updated_at = fields.DatetimeField(auto_now=True)

    class Meta:
        app = "user_platform"
        table = "mc_version"
        unique_together = (("project_id", "code"),)
        indexes = (("project_id",), ("status",), ("test_version_id",))


class VersionDocLink(Model):
    """版本 ↔ 知识库文档 的关联边（``mc_version_doc``）。

    「关联视图，数据归属不动」：kb doc 本体归 ``kb`` 域（硬约束不改 kb/），
    本表只记「文档属于哪个版本切片」的边——版本详情页的需求 tab 就列这里
    关联到的 doc，文档内容仍读 kb 的接口。
    """

    id = fields.UUIDField(pk=True)
    version_id = fields.UUIDField()                          # → mc_version.id
    doc_id = fields.UUIDField()                             # → mc_wiki_doc.id（裸 UUID）
    kind = fields.CharField(max_length=16, default="requirement")   # DOC_LINK_KINDS
    created_by = fields.UUIDField()
    created_at = fields.DatetimeField(auto_now_add=True)

    class Meta:
        app = "user_platform"
        table = "mc_version_doc"
        unique_together = (("version_id", "doc_id"),)
        indexes = (("version_id",), ("doc_id",))


# --------------------------------------------------------------------------
# Raw DDL（PostgresClient.pool 部署用；与模型列一一对应）
# --------------------------------------------------------------------------

DDL: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS mc_version (
        id              UUID PRIMARY KEY,
        code            VARCHAR(32)  NOT NULL,
        project_id      UUID         NOT NULL,
        name            VARCHAR(255) NOT NULL,
        status          VARCHAR(16)  NOT NULL DEFAULT 'active',
        description     TEXT,
        test_version_id UUID,
        created_by      UUID         NOT NULL,
        created_at      TIMESTAMPTZ  NOT NULL DEFAULT now(),
        updated_at      TIMESTAMPTZ  NOT NULL DEFAULT now(),
        CONSTRAINT ck_version_status
            CHECK (status IN ('planning','active','released','archived'))
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS mc_version_doc (
        id          UUID PRIMARY KEY,
        version_id  UUID         NOT NULL,
        doc_id      UUID         NOT NULL,
        kind        VARCHAR(16)  NOT NULL DEFAULT 'requirement',
        created_by  UUID         NOT NULL,
        created_at  TIMESTAMPTZ  NOT NULL DEFAULT now(),
        CONSTRAINT ck_version_doc_kind
            CHECK (kind IN ('requirement','design','other'))
    )
    """,
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_version_code ON mc_version(project_id, code)",
    "CREATE INDEX IF NOT EXISTS idx_version_project ON mc_version(project_id)",
    "CREATE INDEX IF NOT EXISTS idx_version_status  ON mc_version(project_id, status)",
    "CREATE INDEX IF NOT EXISTS idx_version_test    ON mc_version(test_version_id)",
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_version_doc ON mc_version_doc(version_id, doc_id)",
    "CREATE INDEX IF NOT EXISTS idx_version_doc_version ON mc_version_doc(version_id)",
    "CREATE INDEX IF NOT EXISTS idx_version_doc_doc     ON mc_version_doc(doc_id)",
)


async def create_tables_via_pg() -> None:
    """通过平台原生 PG client 建 ``mc_version``（Tortoise 未初始化的部署路径）。

    与同域其它包一致：``from db import PostgresClient``，全 ``IF NOT EXISTS`` 幂等。
    """
    from db import PostgresClient

    if not PostgresClient.pool:
        raise RuntimeError("PostgresClient.pool is not initialized")
    async with PostgresClient.pool.acquire() as conn:
        for stmt in DDL:
            await conn.execute(stmt)


async def ensure_version_columns(conn) -> list[str]:
    """给 ``mc_tasks`` / ``mc_work_task`` 幂等补 ``version_id`` 列（D8）。

    两张表的 Tortoise 模型已加列（新库 ``generate_schemas`` 直接带列；既有库走
    ``_ensure_additive_columns`` 通用补列），本函数覆盖**裸 PG 部署路径**（表由
    历史 DDL 建出、没有走 Tortoise 的场景）——与 ``ensure_stage_columns`` /
    ``ensure_testpoint_version_column`` 同纪律：只扩列、IF NOT EXISTS 幂等、
    返回真正补上的列名。
    """
    added: list[str] = []
    for table in ("mc_tasks", "mc_work_task"):
        exists = await _column_exists(conn, table, "version_id")
        if not exists:
            await conn.execute_script(
                f"ALTER TABLE {table} ADD COLUMN version_id UUID;"
            )
            added.append(f"{table}.version_id")
        await conn.execute_script(
            f"CREATE INDEX IF NOT EXISTS idx_{table.removeprefix('mc_')}_version "
            f"ON {table}(version_id)"
        )
    return added


async def _column_exists(conn, table: str, column: str) -> bool:
    """跨库探测列（PG 走 information_schema，SQLite 走 PRAGMA 兜底）。"""
    try:
        rows = await conn.execute_query_dict(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name = $1 AND column_name = $2",
            [table, column],
        )
        return bool(rows)
    except Exception:  # noqa: BLE001 — SQLite 没有 information_schema
        rows = await conn.execute_query_dict(f"PRAGMA table_info({table})")
        return any(r.get("name") == column for r in rows)
