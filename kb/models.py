"""知识库维度（kb）数据模型 —— ``mc_kb_*``（平台级，不绑测试域）。

定位（定案 2026-10-25）：团队知识库服务，自建 RAG + 自建 Wiki + agent 通过
能力面/MCP 调用；对外走 API key + REST/MCP。语料四源：upload（内部/客户上传）、
web（外部抓取）、api（外部推送）、agent（沉淀，过 candidate 闸）。

四张表：

======  ============================================================
表       说明
======  ============================================================
``mc_kb``            知识库（容器，owner + 可见性）
``mc_kb_source``     源配置（四种 kind + 同步策略）
``mc_kb_doc``        文档页（Tiptap JSON + 纯文本投影，人读 wiki 面）
``mc_kb_chunk``      分块（向量 + tsvector，agent 读检索面）
======  ============================================================

约定照 ``testing_platform/knowledge/models.py``：``id`` UUID PK、``mc_`` 前缀、
JSONB 走 ``JSONField``、pos 列 inline；同一张表的 DDL 裸字符串 + Tortoise Model
双轨（``create_tables_via_pg()`` 供 asyncpg-only 部署建表）。

向量存储：**float[] + numpy 余弦**（spike 定版，2026-10-25）。平台 PG 是
`postgres:16-alpine` 官方裸镜像（`docker-compose.yml:65`）+ 现网那台
`extension "vector" is not available`——pgvector 不可用。退路照
``docs/knowledge-platform/research.md`` 定的"float[] 起步、pgvector 非硬依赖、
接口不变"：列用 ``DOUBLE PRECISION[]``，检索 numpy 算余弦 + PG 内联内积；
等运维把 compose 换成 ``pgvector/pgvector:pg16`` + ``CREATE EXTENSION`` 后，
改列类型 + 加 HNSW/IVFFlat 索引即可，``kb.search`` 入参/出参签名不动。

``tokens`` 用 tsvector（PG 内置，不需扩展）——jieba 预分词进 tsvector，
spike 先以 ``plainto_tsquery('simple', q)`` 起步（中文切词后置调优）。
"""
from __future__ import annotations

from tortoise import fields
from tortoise.models import Model

#: pgvector 建表用的向量维度（Qwen embedding 系列为 1024；实际写入按模型输出长度）。
KB_EMBEDDING_DIM = 1024

# 同步策略（source.sync_policy）：manual / scheduled / webhook / on_demand。
SYNC_POLICIES = ("manual", "scheduled", "webhook", "on_demand")
# 源 kind（source.kind）：upload / web / api / agent。
SOURCE_KINDS = ("upload", "web", "api", "agent")
# chunk 状态：candidate（未审，不进检索池）/ confirmed（已审，可检索）。
CHUNK_STATUSES = ("candidate", "confirmed")


# ---------------------------------------------------------------------------
# 裸 DDL（供 PostgresClient.pool 部署建表；Tortoise 初始化走同表 Model）
# ---------------------------------------------------------------------------
#: ``mc_kb_doc_version`` 建表 DDL——wiki 页面版本快照（wiki-design.md §4）。
#: 每次「内容有实质变更」的保存先落一条快照再 bump ``mc_kb_doc.version``；
#: 恢复 = 用旧快照 content 走一遍保存链路（生成**新** version），不回滚指针。
#: 单独抽成常量：``ensure_kb_columns``（Tortoise 路径）也要执行它，让已存在的
#: 老库不经 generate_schemas 也能补出本表（IF NOT EXISTS 幂等）。
_DOC_VERSION_DDL = """
    CREATE TABLE IF NOT EXISTS mc_kb_doc_version (
        id          UUID PRIMARY KEY,
        doc_id      UUID NOT NULL,
        kb_id       UUID,
        version     INTEGER NOT NULL,
        title       TEXT,
        content     JSONB NOT NULL DEFAULT '{}'::jsonb,
        text        TEXT,
        created_by  UUID,
        created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """

#: ``mc_kb_review_flag`` 建表 DDL——下游产物溯源 + 失效传播（09-knowledge.md §3.5）。
#: 下游产物（用例/需求/其它文档）基于某 KB 文档的某「已发布版本」生成时写一行溯源
#: （target=下游产物，source=KB 文档版本，state=ok）。该 KB 文档发布新版
#: （current_version_id 推进）时，旧版对应的溯源行被 UPDATE 成 ``review_needed``
#: （「待复核」）——只标记，不自动改下游。来源记录仅作溯源，不参与检索读取。
_REVIEW_FLAG_DDL = """
    CREATE TABLE IF NOT EXISTS mc_kb_review_flag (
        id                UUID PRIMARY KEY,
        kb_id             UUID NOT NULL,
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

DDL = [
    """
    CREATE TABLE IF NOT EXISTS mc_kb (
        id          UUID PRIMARY KEY,
        code        VARCHAR(32)  NOT NULL,
        name        VARCHAR(256) NOT NULL,
        description TEXT,
        owner_user_id UUID,
        visibility  VARCHAR(16)  NOT NULL DEFAULT 'private',
        status      VARCHAR(16)  NOT NULL DEFAULT 'active',
        embedding_model  VARCHAR(64),
        embedding_dim    INTEGER,
        embedding_api_key_id INTEGER,
        version     INTEGER      NOT NULL DEFAULT 1,
        created_by  UUID,
        created_at  TIMESTAMPTZ  NOT NULL DEFAULT now(),
        updated_at  TIMESTAMPTZ  NOT NULL DEFAULT now()
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS mc_kb_source (
        id             UUID PRIMARY KEY,
        kb_id          UUID NOT NULL,
        kind           VARCHAR(16)  NOT NULL,
        adapter_type   VARCHAR(32)  NOT NULL,
        name           VARCHAR(256) NOT NULL,
        config         JSONB        NOT NULL DEFAULT '{}'::jsonb,
        sync_policy    VARCHAR(16)  NOT NULL DEFAULT 'manual',
        schedule       JSONB,
        last_synced_at TIMESTAMPTZ,
        status         VARCHAR(16)  NOT NULL DEFAULT 'active',
        created_at     TIMESTAMPTZ  NOT NULL DEFAULT now(),
        updated_at     TIMESTAMPTZ  NOT NULL DEFAULT now()
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS mc_kb_doc (
        id          UUID PRIMARY KEY,
        kb_id       UUID NOT NULL,
        source_id   UUID,
        title       TEXT,
        content     JSONB NOT NULL DEFAULT '{}'::jsonb,
        text        TEXT,
        folder_id   UUID,
        status      VARCHAR(16) NOT NULL DEFAULT 'draft',
        current_version_id UUID,
        version     INTEGER NOT NULL DEFAULT 1,
        created_by  UUID,
        created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    f"""
    CREATE TABLE IF NOT EXISTS mc_kb_chunk (
        id          UUID PRIMARY KEY,
        kb_id       UUID NOT NULL,
        doc_id      UUID,
        source_id   UUID,
        chunk_index INTEGER NOT NULL DEFAULT 0,
        text        TEXT,
        embedding   DOUBLE PRECISION[],
        tokens      tsvector,
        model       VARCHAR(64),
        status      VARCHAR(16) NOT NULL DEFAULT 'candidate',
        created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    _DOC_VERSION_DDL,
    _REVIEW_FLAG_DDL,
]

#: 索引在 Tortoise Model 的 Meta.indexes 与建表后单独 execute 里给出（避免 DDL 里
#: 显式 CREATE INDEX 与 Aerich 冲突）。裸 pgvector 检索走内联 SQL，不用 ORM。
_INDEX_SQL = [
    "CREATE INDEX IF NOT EXISTS idx_kb_chunk_kb ON mc_kb_chunk (kb_id, status);",
    "CREATE INDEX IF NOT EXISTS idx_kb_doc_kb ON mc_kb_doc (kb_id);",
    "CREATE INDEX IF NOT EXISTS idx_kb_source_kb ON mc_kb_source (kb_id);",
    # 版本快照：按 doc 取最近版本（列表 + 恢复都走这条）。DESC 让「最新 N 条」免排序。
    "CREATE INDEX IF NOT EXISTS idx_kb_doc_version_doc ON mc_kb_doc_version (doc_id, version DESC);",
    # 溯源/待复核：按源文档查下游产物（失效传播 UPDATE 走这条）；按 target 查来源（读取用）。
    "CREATE INDEX IF NOT EXISTS idx_kb_review_flag_source ON mc_kb_review_flag (source_doc_id, state);",
    "CREATE INDEX IF NOT EXISTS idx_kb_review_flag_target ON mc_kb_review_flag (target_type, target_id);",
]

#: Tortoise ``generate_schemas(safe=True)`` 只建表不补列，而 ``embedding``/``tokens``
#: 不是 Model 字段（pgvector/tsvector 无原生 Tortoise 字段）→ 走 Tortoise 路径建出
#: 的 ``mc_kb_chunk`` 会缺这两列。这两条 ALTER 在 generate_schemas 之后跑、幂等。
_ADD_COLUMN_SQL = [
    "ALTER TABLE mc_kb_chunk ADD COLUMN IF NOT EXISTS embedding DOUBLE PRECISION[];",
    "ALTER TABLE mc_kb_chunk ADD COLUMN IF NOT EXISTS tokens tsvector;",
    "ALTER TABLE mc_kb ADD COLUMN IF NOT EXISTS embedding_model VARCHAR(64);",
    "ALTER TABLE mc_kb ADD COLUMN IF NOT EXISTS embedding_dim INTEGER;",
    "ALTER TABLE mc_kb ADD COLUMN IF NOT EXISTS embedding_api_key_id INTEGER;",
    "ALTER TABLE mc_kb DROP COLUMN IF EXISTS embedding_api_key;",  # 明文列废弃，改用 api_keys.id 引用
    # 草稿→发布双态：current_version_id 指向当前「已发布」快照（mc_kb_doc_version.id）。
    # NULL = 从未发布（草稿）。发布动作写它；失效传播按它判断旧版溯源行是否标待复核。
    "ALTER TABLE mc_kb_doc ADD COLUMN IF NOT EXISTS current_version_id UUID;",
]


# ---------------------------------------------------------------------------
# Tortoise Models（Tortoise 初始化路径；与 DDL 同表）
# ---------------------------------------------------------------------------
class KB(Model):
    """知识库容器。"""

    id = fields.UUIDField(pk=True)
    code = fields.CharField(max_length=32, unique=True)
    name = fields.CharField(max_length=256)
    description = fields.TextField(null=True)
    owner_user_id = fields.UUIDField(null=True)
    visibility = fields.CharField(max_length=16, default="private")
    status = fields.CharField(max_length=16, default="active")
    # 项目级 embedding 配置：只存模型名 + 维度，key/base_url 在供应商区统一管。
    embedding_model = fields.CharField(max_length=64, null=True)
    embedding_dim = fields.IntField(null=True)
    embedding_api_key_id = fields.IntField(null=True)  # 项目级 API key = api_keys.id 引用（明文不落 kb）
    version = fields.IntField(default=1)
    created_by = fields.UUIDField(null=True)
    created_at = fields.DatetimeField(auto_now_add=True)
    updated_at = fields.DatetimeField(auto_now=True)

    class Meta:
        table = "mc_kb"


class KbSource(Model):
    """源配置（四种 kind）。"""

    id = fields.UUIDField(pk=True)
    kb_id = fields.UUIDField()
    kind = fields.CharField(max_length=16)
    adapter_type = fields.CharField(max_length=32)
    name = fields.CharField(max_length=256)
    config = fields.JSONField(default=dict)
    sync_policy = fields.CharField(max_length=16, default="manual")
    schedule = fields.JSONField(null=True)
    last_synced_at = fields.DatetimeField(null=True)
    status = fields.CharField(max_length=16, default="active")
    created_at = fields.DatetimeField(auto_now_add=True)
    updated_at = fields.DatetimeField(auto_now=True)

    class Meta:
        table = "mc_kb_source"


class KbDoc(Model):
    """文档页（Tiptap JSON + 纯文本投影）。"""

    id = fields.UUIDField(pk=True)
    kb_id = fields.UUIDField()
    source_id = fields.UUIDField(null=True)
    title = fields.TextField(null=True)
    content = fields.JSONField(default=dict)
    text = fields.TextField(null=True)
    folder_id = fields.UUIDField(null=True)
    status = fields.CharField(max_length=16, default="draft")
    current_version_id = fields.UUIDField(null=True)
    version = fields.IntField(default=1)
    created_by = fields.UUIDField(null=True)
    created_at = fields.DatetimeField(auto_now_add=True)
    updated_at = fields.DatetimeField(auto_now=True)

    class Meta:
        table = "mc_kb_doc"


class KbChunk(Model):
    """分块（向量 + tsvector）。embedding/model/dim 记来源；换模型全量重建。"""

    id = fields.UUIDField(pk=True)
    kb_id = fields.UUIDField()
    doc_id = fields.UUIDField(null=True)
    source_id = fields.UUIDField(null=True)
    chunk_index = fields.IntField(default=0)
    text = fields.TextField(null=True)
    model = fields.CharField(max_length=64, null=True)
    status = fields.CharField(max_length=16, default="candidate")
    created_at = fields.DatetimeField(auto_now_add=True)
    updated_at = fields.DatetimeField(auto_now=True)

    # embedding / tokens 两列不进 Tortoise 字段（pgvector / tsvector 无原生字段），
    # 裸 DDL 建表 + 检索全走内联 SQL。

    class Meta:
        table = "mc_kb_chunk"


class KbDocVersion(Model):
    """文档版本快照（wiki-design.md §4）。

    每次「内容有实质变更」的保存落一条（version 与当时的 ``mc_kb_doc.version``
    同值）；恢复 = 用旧快照 content 走一遍保存链路（生成**新** version 快照），
    **不回滚 version 指针**——避免版本号回退打乱 chunk/检索口径。P0 不做清理，
    后续按「每 doc 保留最近 N 条」定时清。
    """

    id = fields.UUIDField(pk=True)
    doc_id = fields.UUIDField()
    kb_id = fields.UUIDField(null=True)
    version = fields.IntField()
    title = fields.TextField(null=True)
    content = fields.JSONField(default=dict)
    text = fields.TextField(null=True)
    created_by = fields.UUIDField(null=True)
    created_at = fields.DatetimeField(auto_now_add=True)

    class Meta:
        table = "mc_kb_doc_version"
        indexes = (("doc_id",),)


class KbReviewFlag(Model):
    """下游产物溯源行（09-knowledge.md §3.5 失效传播）。

    下游产物（用例/需求/其它文档）基于某 KB 文档的「已发布版本」生成时落一行：
    ``state='ok'`` + ``source_version_id`` = 当时的当前版本。该 KB 文档发布新版
    （:func:`kb.service.publish_doc` 推进 ``current_version_id``）时，旧版对应的
    行被 UPDATE 成 ``state='review_needed'``——只标记，不自动改下游。
    """

    id = fields.UUIDField(pk=True)
    kb_id = fields.UUIDField()
    source_doc_id = fields.UUIDField()
    source_version_id = fields.UUIDField(null=True)
    target_type = fields.CharField(max_length=64)
    target_id = fields.CharField(max_length=128)
    state = fields.CharField(max_length=32, default="ok")
    reason = fields.TextField(null=True)
    created_at = fields.DatetimeField(auto_now_add=True)
    updated_at = fields.DatetimeField(auto_now=True)

    class Meta:
        table = "mc_kb_review_flag"
        indexes = (("source_doc_id",), ("target_type", "target_id"))


# ---------------------------------------------------------------------------
# asyncpg-only 部署建表（照 knowledge/models.py 的双轨）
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


async def ensure_kb_columns(conn) -> list[str]:
    """补 Tortoise 建表缺的 ``mc_kb_chunk`` 两列 + 索引 + 版本快照表 + 溯源表。幂等、失败不阻断 boot。

    ``conn`` 是 Tortoise 连接（``Tortoise.get_connection("user_platform")``）。
    必须在 ``generate_schemas`` 之后调用（表已存在才能 ``ADD COLUMN``）；表不存在
    时的异常交给调用方 try/except 兜底（与 generation 域样板一致）。

    ``mc_kb_doc_version`` 在 wiki-design.md §4 定义；P0 只建不暴露，放这里随 kb 全量
    迁移一起 IF NOT EXISTS 建，老库也会补上。``mc_kb_review_flag``（失效传播溯源）
    与 ``mc_kb_doc.current_version_id`` 列（草稿→发布双态）同批补，IF NOT EXISTS 幂等。
    """
    executed: list[str] = [_DOC_VERSION_DDL, _REVIEW_FLAG_DDL] + _ADD_COLUMN_SQL + _INDEX_SQL
    for stmt in executed:
        await conn.execute_script(stmt)
    return executed


__all__ = [
    "KB",
    "KbSource",
    "KbDoc",
    "KbChunk",
    "KbDocVersion",
    "KbReviewFlag",
    "DDL",
    "KB_EMBEDDING_DIM",
    "SOURCE_KINDS",
    "SYNC_POLICIES",
    "CHUNK_STATUSES",
    "create_tables_via_pg",
    "ensure_kb_columns",
]