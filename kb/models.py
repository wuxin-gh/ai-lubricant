"""Wiki 维度（kb 包，表前缀 ``mc_wiki_*``）—— 绑项目的知识库，pgvector 检索。

设计定案（2026-10-31，一次到位重做）：

* **砍掉「知识库容器」**：不再有 ``mc_kb``（库）/ ``mc_kb_source``（源）/
  目录树。wiki 页面直接绑 ``project_id``（必填）——一个项目一份 wiki，
  进项目即可写页面，不需要先建库、选库。
* **状态机不变**：``mc_wiki_doc.status`` = draft/checking/generating/published/
  archived（沿用旧 ``mc_kb_doc`` 语义，见 ``kb/service.py`` 的 DOC_STATUSES）。
* **AI 属性拆独立列**：summary / tags / keywords / function_points / ownership
  各自成列 + 各自索引 = 各自独立的检索维度；``ai_tsvector`` 是它们的加权合成列
  （元数据层 FTS）；``summary_embedding`` 是 doc 级锚向量（两段式检索的 Stage A）。
* **向量一次到位上 pgvector**：列类型 ``halfvec(2048)``（fp16，存储减半，HNSW 支持），
  检索走 HNSW kNN，不再拉全量进 Python 算余弦。

四张表：

======  ============================================================
表       说明
======  ============================================================
``mc_wiki_doc``          wiki 页面（Tiptap JSON + 纯文本投影 + AI 属性 + 锚向量）
``mc_wiki_chunk``        分块（halfvec 向量 + tsvector，检索面）
``mc_wiki_doc_version``  页面版本快照（每次内容实质变更落一条）
``mc_wiki_review_flag``  下游产物溯源 + 失效传播
======  ============================================================

约定照 ``testing_platform/knowledge/models.py``：``id`` UUID PK、``mc_`` 前缀、
JSONB 走 ``JSONField``；同一张表的 DDL 裸字符串 + Tortoise Model 双轨。
``summary_embedding`` / ``embedding`` / ``ai_tsvector`` 三列不是 Tortoise 原生字段
（halfvec/tsvector 无对应），不写进 Model——裸 DDL 建 + ``ensure_wiki_columns`` 补；
检索全走内联 SQL。
"""
from __future__ import annotations

from tortoise import fields
from tortoise.models import Model

#: 向量维度（halfvec(2048)）——当前 embedding 模型 nemotron-3-embed-1b 的输出维度。
#: 一个项目固定一种模型/维度；换模型规则见 ``docs``：#同维度全量重刷#、#异维度新列迁移#。
WIKI_EMBEDDING_DIM = 2048

#: AI 属性生成状态（``mc_wiki_doc.ai_status``）。
#: pending 待生成 / running 生成中 / ready 已成 / failed 失败可重试。
AI_STATUSES = ("pending", "running", "ready", "failed")

#: pgvector 扩展名（boot 期 ensure_wiki_extension 尝试 CREATE EXTENSION）。
PGVECTOR_EXTENSION = "vector"


# ---------------------------------------------------------------------------
# 裸 DDL（供 PostgresClient.pool 部署建表；Tortoise 初始化走同表 Model）
# ---------------------------------------------------------------------------
#: ``mc_wiki_doc`` —— wiki 页面主表（替代旧 ``mc_kb_doc``；砍 kb_id/folder_id/source_id）。
_DOC_DDL = f"""
    CREATE TABLE IF NOT EXISTS mc_wiki_doc (
        id                UUID PRIMARY KEY,
        project_id        UUID NOT NULL,
        version_id        UUID,
        title             TEXT,
        content           JSONB NOT NULL DEFAULT '{{}}'::jsonb,
        text              TEXT,
        summary           TEXT,
        tags              JSONB NOT NULL DEFAULT '[]'::jsonb,
        keywords          JSONB NOT NULL DEFAULT '[]'::jsonb,
        function_points   JSONB NOT NULL DEFAULT '[]'::jsonb,
        ownership         TEXT,
        ai_status         VARCHAR(16) NOT NULL DEFAULT 'pending',
        ai_text_hash      VARCHAR(64),
        ai_error          TEXT,
        ai_tsvector       tsvector,
        status            VARCHAR(16) NOT NULL DEFAULT 'draft',
        doc_version       INTEGER NOT NULL DEFAULT 1,
        current_snap_id   UUID,
        created_by        UUID,
        created_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at        TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """

#: ``mc_wiki_chunk`` —— 分块表（替代旧 ``mc_kb_chunk``；kb_id→project_id 冗余）。
_CHUNK_DDL = f"""
    CREATE TABLE IF NOT EXISTS mc_wiki_chunk (
        id          UUID PRIMARY KEY,
        doc_id      UUID NOT NULL,
        project_id  UUID NOT NULL,
        chunk_index INTEGER NOT NULL DEFAULT 0,
        text        TEXT,
        hash        VARCHAR(64),
        tokens      tsvector,
        model       VARCHAR(64),
        created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (doc_id, chunk_index)
    )
    """

#: ``mc_wiki_doc_version`` —— 版本快照（连 AI 属性一起存，恢复时属性一起回）。
_DOC_VERSION_DDL = """
    CREATE TABLE IF NOT EXISTS mc_wiki_doc_version (
        id              UUID PRIMARY KEY,
        doc_id          UUID NOT NULL,
        project_id      UUID,
        version         INTEGER NOT NULL,
        title           TEXT,
        content         JSONB NOT NULL DEFAULT '{}'::jsonb,
        text            TEXT,
        summary         TEXT,
        tags            JSONB NOT NULL DEFAULT '[]'::jsonb,
        keywords        JSONB NOT NULL DEFAULT '[]'::jsonb,
        function_points JSONB NOT NULL DEFAULT '[]'::jsonb,
        ownership       TEXT,
        created_by      UUID,
        created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """

#: ``mc_wiki_review_flag`` —— 下游产物溯源 + 失效传播。
_REVIEW_FLAG_DDL = """
    CREATE TABLE IF NOT EXISTS mc_wiki_review_flag (
        id                UUID PRIMARY KEY,
        project_id        UUID,
        source_doc_id     UUID NOT NULL,
        source_version_id UUID,
        target_type       VARCHAR(64) NOT NULL,
        target_id         VARCHAR(128) NOT NULL,
        state             VARCHAR(32) NOT NULL DEFAULT 'ok',
        reason            TEXT,
        created_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at        TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """

DDL = [_DOC_DDL, _CHUNK_DDL, _DOC_VERSION_DDL, _REVIEW_FLAG_DDL]

#: 索引（**不依赖 pgvector**）：作用域 / AI 属性 GIN / btree / 版本 / 溯源。
#: 这些在裸 PG 上也能建，缺 pgvector 时仍要建（否则文字功能也退化）。
_INDEX_SQL = [
    # 作用域：按项目/版本/状态过滤（Stage A 硬过滤主路径）。
    "CREATE INDEX IF NOT EXISTS idx_wiki_doc_scope ON mc_wiki_doc (project_id, version_id, status);",
    "CREATE INDEX IF NOT EXISTS idx_wiki_doc_project ON mc_wiki_doc (project_id);",
    # AI 属性：各自独立检索维度（GIN 包含查询 / btree 等值）。
    "CREATE INDEX IF NOT EXISTS idx_wiki_doc_tags ON mc_wiki_doc USING GIN (tags jsonb_path_ops);",
    "CREATE INDEX IF NOT EXISTS idx_wiki_doc_keywords ON mc_wiki_doc USING GIN (keywords jsonb_path_ops);",
    "CREATE INDEX IF NOT EXISTS idx_wiki_doc_fpoints ON mc_wiki_doc USING GIN (function_points jsonb_path_ops);",
    "CREATE INDEX IF NOT EXISTS idx_wiki_doc_ownership ON mc_wiki_doc (ownership);",
    "CREATE INDEX IF NOT EXISTS idx_wiki_doc_ai_fts ON mc_wiki_doc USING GIN (ai_tsvector);",
    # chunk：doc 定位 + FTS（现状缺失）+ 唯一约束（ON CONFLICT (doc_id, chunk_index)
    # 的依赖——Tortoise 建表不带它，必须在此幂等补上，否则摄入/迁移报
    # "no unique or exclusion constraint matching the ON CONFLICT specification"）。
    "CREATE INDEX IF NOT EXISTS idx_wiki_chunk_doc ON mc_wiki_chunk (doc_id);",
    "CREATE INDEX IF NOT EXISTS idx_wiki_chunk_project ON mc_wiki_chunk (project_id);",
    "CREATE INDEX IF NOT EXISTS idx_wiki_chunk_fts ON mc_wiki_chunk USING GIN (tokens);",
    "CREATE UNIQUE INDEX IF NOT EXISTS ux_wiki_chunk_doc_chunk ON mc_wiki_chunk (doc_id, chunk_index);",
    # 版本快照 / 溯源（同旧表语义）。
    "CREATE INDEX IF NOT EXISTS idx_wiki_doc_version_doc ON mc_wiki_doc_version (doc_id, version DESC);",
    "CREATE INDEX IF NOT EXISTS idx_wiki_review_flag_source ON mc_wiki_review_flag (source_doc_id, state);",
    "CREATE INDEX IF NOT EXISTS idx_wiki_review_flag_target ON mc_wiki_review_flag (target_type, target_id);",
]

#: 向量索引（**依赖 pgvector**）：HNSW kNN。缺扩展时跳过（向量列与检索都不可用）。
_VECTOR_INDEX_SQL = [
    "CREATE INDEX IF NOT EXISTS idx_wiki_doc_sem ON mc_wiki_doc "
    "USING hnsw (summary_embedding halfvec_cosine_ops);",
    "CREATE INDEX IF NOT EXISTS idx_wiki_chunk_sem ON mc_wiki_chunk "
    "USING hnsw (embedding halfvec_cosine_ops);",
]

#: 列补建（**不依赖 pgvector**）：tsvector 是 PG 内置；hash 普通列。裸 PG 也能建。
_BASE_COLUMN_SQL = [
    "ALTER TABLE mc_wiki_doc ADD COLUMN IF NOT EXISTS ai_tsvector tsvector;",
    "ALTER TABLE mc_wiki_chunk ADD COLUMN IF NOT EXISTS tokens tsvector;",
    "ALTER TABLE mc_wiki_chunk ADD COLUMN IF NOT EXISTS hash VARCHAR(64);",
    # ── AI 数组列补 DB 默认值 ──────────────────────────────────────
    # 根因：Tortoise ``JSONField(default=list)`` 建出的列是 NOT NULL **但没有
    # DB 默认值**（default 只在 ORM 层生效），本包的裸 SQL INSERT 又刻意不列这些
    # 可选列 → 漏列即 NULL 违约（"null value in column tags ... violates
    # not-null"）。给列补上 ``DEFAULT '[]'::jsonb`` 后，任何漏列 INSERT 都自动填
    # 空数组，从根上杜绝（不靠每条 INSERT 记得写全）。幂等、每次 boot 跑。
    "ALTER TABLE mc_wiki_doc ALTER COLUMN tags SET DEFAULT '[]'::jsonb;",
    "ALTER TABLE mc_wiki_doc ALTER COLUMN keywords SET DEFAULT '[]'::jsonb;",
    "ALTER TABLE mc_wiki_doc ALTER COLUMN function_points SET DEFAULT '[]'::jsonb;",
    "ALTER TABLE mc_wiki_doc_version ALTER COLUMN tags SET DEFAULT '[]'::jsonb;",
    "ALTER TABLE mc_wiki_doc_version ALTER COLUMN keywords SET DEFAULT '[]'::jsonb;",
    "ALTER TABLE mc_wiki_doc_version ALTER COLUMN function_points SET DEFAULT '[]'::jsonb;",
]

#: 向量列补建（**依赖 pgvector**）：halfvec 列。缺扩展时跳过。
_VECTOR_COLUMN_SQL = [
    f"ALTER TABLE mc_wiki_doc ADD COLUMN IF NOT EXISTS summary_embedding halfvec({WIKI_EMBEDDING_DIM});",
    f"ALTER TABLE mc_wiki_chunk ADD COLUMN IF NOT EXISTS embedding halfvec({WIKI_EMBEDDING_DIM});",
]


# ---------------------------------------------------------------------------
# Tortoise Models（Tortoise 初始化路径；与 DDL 同表）
# ---------------------------------------------------------------------------
class WikiDoc(Model):
    """wiki 页面（人读面：Tiptap content + AI 属性 + doc 级锚向量）。"""

    id = fields.UUIDField(pk=True)
    project_id = fields.UUIDField()                       # 绑项目（必填）
    version_id = fields.UUIDField(null=True)             # 绑 mc_version；NULL=全局
    title = fields.TextField(null=True)
    content = fields.JSONField(default=dict)
    text = fields.TextField(null=True)
    # ── AI 属性（独立列，各自检索维度）──
    summary = fields.TextField(null=True)
    tags = fields.JSONField(default=list)
    keywords = fields.JSONField(default=list)
    function_points = fields.JSONField(default=list)
    ownership = fields.CharField(max_length=128, null=True)
    ai_status = fields.CharField(max_length=16, default="pending")
    ai_text_hash = fields.CharField(max_length=64, null=True)
    ai_error = fields.TextField(null=True)
    # summary_embedding（halfvec）/ ai_tsvector 走裸 DDL，不进 Model。
    status = fields.CharField(max_length=16, default="draft")
    doc_version = fields.IntField(default=1)
    current_snap_id = fields.UUIDField(null=True)
    created_by = fields.UUIDField(null=True)
    created_at = fields.DatetimeField(auto_now_add=True)
    updated_at = fields.DatetimeField(auto_now=True)

    class Meta:
        table = "mc_wiki_doc"


class WikiChunk(Model):
    """分块（向量 + tsvector）。embedding/tokens/hash 走裸 DDL + 内联 SQL。"""

    id = fields.UUIDField(pk=True)
    doc_id = fields.UUIDField()
    project_id = fields.UUIDField()
    chunk_index = fields.IntField(default=0)
    text = fields.TextField(null=True)
    model = fields.CharField(max_length=64, null=True)
    created_at = fields.DatetimeField(auto_now_add=True)
    updated_at = fields.DatetimeField(auto_now=True)

    class Meta:
        table = "mc_wiki_chunk"


class WikiDocVersion(Model):
    """页面版本快照（含 AI 属性；恢复 = 走一遍保存链生成新 version，不回滚指针）。"""

    id = fields.UUIDField(pk=True)
    doc_id = fields.UUIDField()
    project_id = fields.UUIDField(null=True)
    version = fields.IntField()
    title = fields.TextField(null=True)
    content = fields.JSONField(default=dict)
    text = fields.TextField(null=True)
    summary = fields.TextField(null=True)
    tags = fields.JSONField(default=list)
    keywords = fields.JSONField(default=list)
    function_points = fields.JSONField(default=list)
    ownership = fields.CharField(max_length=128, null=True)
    created_by = fields.UUIDField(null=True)
    created_at = fields.DatetimeField(auto_now_add=True)

    class Meta:
        table = "mc_wiki_doc_version"
        indexes = (("doc_id",),)


class WikiReviewFlag(Model):
    """下游产物溯源行（失效传播：源文档发新版 → 旧版溯源标 review_needed）。"""

    id = fields.UUIDField(pk=True)
    project_id = fields.UUIDField(null=True)
    source_doc_id = fields.UUIDField()
    source_version_id = fields.UUIDField(null=True)
    target_type = fields.CharField(max_length=64)
    target_id = fields.CharField(max_length=128)
    state = fields.CharField(max_length=32, default="ok")
    reason = fields.TextField(null=True)
    created_at = fields.DatetimeField(auto_now_add=True)
    updated_at = fields.DatetimeField(auto_now=True)

    class Meta:
        table = "mc_wiki_review_flag"
        indexes = (("source_doc_id",), ("target_type", "target_id"))


# ---------------------------------------------------------------------------
# 建表 / 迁移 / 退役
# ---------------------------------------------------------------------------
async def create_tables_via_pg(pool=None) -> None:
    """裸 DDL + 索引建表（Tortoise 未初始化时按此建）。"""
    from db import PostgresClient

    p = pool or (PostgresClient.pool if PostgresClient.pool else None)
    if p is None:
        return
    async with p.acquire() as conn:
        for stmt in DDL + _INDEX_SQL:
            await conn.execute(stmt)


async def ensure_wiki_extension(conn) -> bool:
    """确保 pgvector 扩展在位。已装返回 True（幂等）；装不上返回 False（不阻断 boot）。

    依赖 PG 镜像带 pgvector（``pgvector/pgvector:pg16``）。裸 ``postgres:16-alpine``
    没有 vector 二进制 → ``CREATE EXTENSION`` 报 "extension not found" → 返回 False，
    调用方据此决定是否降级（记录告警，功能不可用但不崩）。幂等。
    """
    try:
        await conn.execute_script(f"CREATE EXTENSION IF NOT EXISTS {PGVECTOR_EXTENSION};")
        return True
    except Exception as exc:  # noqa: BLE001 —— 扩展缺失/无权限都不阻断 boot
        import logging

        logging.getLogger(__name__).warning(
            "[wiki] pgvector 不可用（需 pgvector/pgvector:pg16 镜像）：%s", exc
        )
        return False


async def ensure_wiki_columns(conn, *, vector_ready: bool) -> list[str]:
    """补建 Tortoise 不建的非常规列 + 索引。幂等、失败不阻断 boot。

    必须在 ``generate_schemas``（或裸 DDL 建表）之后调用。``conn`` 是 Tortoise
    连接。``vector_ready`` = pgvector 是否可用（:func:`ensure_wiki_extension` 的结果）：

    * **基础组永远建**：``ai_tsvector`` / ``tokens`` / ``hash`` 列 + 全部非向量索引。
      这样即使没有 pgvector，页面 CRUD / AI 属性 / 文字检索也完全可用（不会 500）。
    * **向量组仅 vector_ready 时建**：``summary_embedding`` / ``embedding`` halfvec 列 +
      HNSW 索引。缺扩展时跳过——检索走文字路径（见 service.search 降级）。

    返回执行的语句数。
    """
    executed: list[str] = list(DDL) + _BASE_COLUMN_SQL + _INDEX_SQL
    if vector_ready:
        executed += _VECTOR_COLUMN_SQL + _VECTOR_INDEX_SQL
    for stmt in executed:
        await conn.execute_script(stmt)
    return executed


async def retire_kb_tables(conn) -> list[str]:
    """删除被本包取代的旧表（mc_kb 容器 / mc_kb_source / mc_kb_doc* / mc_kb_chunk /
    mc_kb_review_flag）。数据迁移由 service 层在重启时先做（见 migrate_kb_to_wiki）。

    幂等（IF EXISTS）；只在本包接管后调用一次。返回被 DROP 的表名（按存在性）。
    """
    dropped: list[str] = []
    for table in (
        "mc_kb_doc_version",
        "mc_kb_review_flag",
        "mc_kb_chunk",
        "mc_kb_doc",
        "mc_kb_source",
        "mc_kb",
    ):
        rows = await conn.execute_query_dict(
            "SELECT to_regclass($1) AS reg", [f"public.{table}"]
        )
        if rows and rows[0].get("reg"):
            await conn.execute_script(f"DROP TABLE IF EXISTS {table} CASCADE;")
            dropped.append(table)
    return dropped


__all__ = [
    "WikiDoc",
    "WikiChunk",
    "WikiDocVersion",
    "WikiReviewFlag",
    "DDL",
    "WIKI_EMBEDDING_DIM",
    "AI_STATUSES",
    "PGVECTOR_EXTENSION",
    "create_tables_via_pg",
    "ensure_wiki_columns",
    "ensure_wiki_extension",
    "retire_kb_tables",
]