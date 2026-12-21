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

五张表：

======  ============================================================
表       说明
======  ============================================================
``mc_wiki_doc``          wiki 页面（Tiptap JSON + 纯文本投影 + AI 属性 + 锚向量）
``mc_wiki_module``       **业务模块树**（域→功能模块→子模块；parent_id 自引用 + kind 标层）
``mc_wiki_chunk``        分块（halfvec 向量 + tsvector，检索面）
``mc_wiki_doc_version``  页面版本快照（每次内容实质变更落一条）
``mc_wiki_review_flag``  下游产物溯源 + 失效传播
======  ============================================================

关于 ``mc_wiki_module``：这是**业务模块树**（领域/功能模块/子模块的组织结构，
描述系统由哪些功能模块构成），**不是文件系统目录**——页面挂在模块下表达
「这个页面讲的是哪个功能模块」，不表达「文件放在哪个文件夹」。层级语义固定：

* 第 1 级 ``kind=domain``    —— 域（业务领域，如「内容与社区」）
* 第 2 级 ``kind=module``    —— 功能模块（如「预售计划列表」）
* 第 3 级起 ``kind=submodule`` —— 子模块（允许继续嵌套）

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

#: ``mc_wiki_module.kind`` —— 业务模块树层级（语义固定，见本文件头注释）。
#: domain=域（第 1 级）/ module=功能模块（第 2 级）/ submodule=子模块（第 3 级起）。
MODULE_KINDS = ("domain", "module", "submodule")

#: ``mc_wiki_doc.review_status`` —— 评审标签进度（**纯展示**，不进检索/发布闸门）。
#: pending 待定 / in_review 评审中 / approved 已通过 / changes_requested 需修改。
REVIEW_STATUSES = ("pending", "in_review", "approved", "changes_requested")

#: ``mc_wiki_doc.doc_kind`` —— 页面身份（2026-11 需求体系改造）。
#: page=普通需求/说明页；module=模块说明页（module_id 指向自己的模块）；
#: version=版本说明页（version_id 指向自己的版本）。模块/版本说明页每实体至多一篇
#: （部分唯一索引），它们是检索入口（搜模块/版本先命中说明页看大纲），
#: **不承载任何自动索引内容**——版本/模块下的需求列表由 kb.doc.list 分页现拉。
DOC_KINDS = ("page", "module", "version")

#: ``mc_wiki_doc.source.type`` —— 需求来源类型（figma/飞书地址等结构化进检索面）。
#: figma/feishu 必须带 url；manual 必须带 note（一句话来源说明）。
SOURCE_TYPES = ("figma", "feishu", "docx", "xmind", "manual")

#: pgvector 扩展名（boot 期 ensure_wiki_extension 尝试 CREATE EXTENSION）。
PGVECTOR_EXTENSION = "vector"


# ---------------------------------------------------------------------------
# 裸 DDL（供 PostgresClient.pool 部署建表；Tortoise 初始化走同表 Model）
# ---------------------------------------------------------------------------
#: ``mc_wiki_doc`` —— wiki 页面主表（替代旧 ``mc_kb_doc``；砍 kb_id/source_id）。
#: ``module_id`` 归属业务模块（→ ``mc_wiki_module``；裸 UUID 无 FK——删模块时由
#: service 显式置 NULL 归「未归类」，同 testing_platform TestCatalog 的 idiom）。
_DOC_DDL = f"""
    CREATE TABLE IF NOT EXISTS mc_wiki_doc (
        id                UUID PRIMARY KEY,
        project_id        UUID NOT NULL,
        version_id        UUID,
        module_id         UUID,
        doc_kind          VARCHAR(16) NOT NULL DEFAULT 'page',
        requirement_id    UUID,
        source            JSONB NOT NULL DEFAULT '{{}}'::jsonb,
        title             TEXT,
        content           JSONB NOT NULL DEFAULT '{{}}'::jsonb,
        text              TEXT,
        summary           TEXT NOT NULL DEFAULT '',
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

#: ``mc_wiki_module`` —— **业务模块树**（域→功能模块→子模块；parent_id 自引用）。
#: ``kind`` 标层级（:data:`MODULE_KINDS`，语义固定，见本文件头注释）；``code`` 模块
#: 编号（如 MOD-xxx，项目内唯一——部分唯一索引）；``description`` 模块职责一句话。
#: 页面挂模块走 ``mc_wiki_doc.module_id``（裸 UUID 无 FK，删模块 service 显式归「未归类」）。
_MODULE_DDL = """
    CREATE TABLE IF NOT EXISTS mc_wiki_module (
        id          UUID PRIMARY KEY,
        project_id  UUID NOT NULL,
        parent_id   UUID REFERENCES mc_wiki_module(id) ON DELETE CASCADE,
        kind        VARCHAR(16) NOT NULL DEFAULT 'module',
        name        VARCHAR(128) NOT NULL,
        description TEXT,
        code        VARCHAR(64),
        path        TEXT,
        "order"     INTEGER NOT NULL DEFAULT 0,
        created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """

#: ``mc_wiki_doc_attachment`` —— 需求页附件（文件本体在 OSS，本表只存 URL/元数据）。
#: ``name`` 进检索面（按附件名能搜到页面）；删页面由 service 显式清理。
_DOC_ATTACHMENT_DDL = """
    CREATE TABLE IF NOT EXISTS mc_wiki_doc_attachment (
        id          UUID PRIMARY KEY,
        doc_id      UUID NOT NULL,
        project_id  UUID NOT NULL,
        name        VARCHAR(512) NOT NULL,
        url         TEXT NOT NULL,
        kind        VARCHAR(32) NOT NULL DEFAULT 'file',
        mime_type   VARCHAR(128),
        size_bytes  BIGINT,
        created_by  UUID,
        created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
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

#: ``mc_wiki_doc_comment`` —— wiki 页面评论（评审用）。一行 = 一条评论；作者
#: ``author_id`` 为 users.id 的**字符串**（与 mc_work_task_comment 同 idiom——
#: member 口径统一 VARCHAR(64)，避免 UUID 列类型耦合）。删文档由 service 显式清理。
_DOC_COMMENT_DDL = """
    CREATE TABLE IF NOT EXISTS mc_wiki_doc_comment (
        id          UUID PRIMARY KEY,
        doc_id      UUID        NOT NULL,
        project_id  UUID,
        author_id   VARCHAR(64) NOT NULL,
        author_name VARCHAR(128),
        body        TEXT        NOT NULL,
        created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """

DDL = [_DOC_DDL, _MODULE_DDL, _DOC_ATTACHMENT_DDL, _CHUNK_DDL, _DOC_VERSION_DDL, _REVIEW_FLAG_DDL, _DOC_COMMENT_DDL]

#: 索引（**不依赖 pgvector**）：作用域 / AI 属性 GIN / btree / 版本 / 溯源。
#: 这些在裸 PG 上也能建，缺 pgvector 时仍要建（否则文字功能也退化）。
_INDEX_SQL = [
    # 作用域：按项目/版本/状态过滤（Stage A 硬过滤主路径）。
    "CREATE INDEX IF NOT EXISTS idx_wiki_doc_scope ON mc_wiki_doc (project_id, version_id, status);",
    "CREATE INDEX IF NOT EXISTS idx_wiki_doc_project ON mc_wiki_doc (project_id);",
    # 业务模块树：按项目列树 / 按父节点展开 / 页面挂载点过滤 / 项目内模块编号唯一。
    "CREATE INDEX IF NOT EXISTS idx_wiki_module_project ON mc_wiki_module (project_id);",
    "CREATE INDEX IF NOT EXISTS idx_wiki_module_parent ON mc_wiki_module (parent_id);",
    "CREATE INDEX IF NOT EXISTS idx_wiki_module_kind ON mc_wiki_module (project_id, kind);",
    "CREATE UNIQUE INDEX IF NOT EXISTS ux_wiki_module_project_code "
    "ON mc_wiki_module (project_id, code) WHERE code IS NOT NULL;",
    "CREATE INDEX IF NOT EXISTS idx_wiki_doc_module ON mc_wiki_doc (module_id);",
    # 页面身份与关联（2026-11 需求体系）：doc_kind 过滤 / requirement 关联反查 /
    # 模块版本说明页唯一（每模块/每版本至多一篇说明页）。
    "CREATE INDEX IF NOT EXISTS idx_wiki_doc_kind ON mc_wiki_doc (project_id, doc_kind);",
    "CREATE INDEX IF NOT EXISTS idx_wiki_doc_requirement ON mc_wiki_doc (requirement_id);",
    "CREATE UNIQUE INDEX IF NOT EXISTS ux_wiki_doc_module_page "
    "ON mc_wiki_doc (module_id) WHERE doc_kind = 'module' AND module_id IS NOT NULL;",
    "CREATE UNIQUE INDEX IF NOT EXISTS ux_wiki_doc_version_page "
    "ON mc_wiki_doc (version_id) WHERE doc_kind = 'version' AND version_id IS NOT NULL;",
    "CREATE INDEX IF NOT EXISTS idx_wiki_doc_attachment_doc ON mc_wiki_doc_attachment (doc_id);",
    "CREATE INDEX IF NOT EXISTS idx_wiki_doc_attachment_project ON mc_wiki_doc_attachment (project_id);",
    # 模块物化路径：子树过滤（path 前缀 LIKE）/ 路径文本检索。
    "CREATE INDEX IF NOT EXISTS idx_wiki_module_path ON mc_wiki_module (project_id, path text_pattern_ops);",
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
    # 版本快照 / 溯源 / 评论（同旧表语义）。
    "CREATE INDEX IF NOT EXISTS idx_wiki_doc_version_doc ON mc_wiki_doc_version (doc_id, version DESC);",
    "CREATE INDEX IF NOT EXISTS idx_wiki_review_flag_source ON mc_wiki_review_flag (source_doc_id, state);",
    "CREATE INDEX IF NOT EXISTS idx_wiki_review_flag_target ON mc_wiki_review_flag (target_type, target_id);",
    "CREATE INDEX IF NOT EXISTS idx_wiki_doc_comment_doc ON mc_wiki_doc_comment (doc_id, created_at);",
]

#: 向量索引（**依赖 pgvector**）：HNSW kNN。缺扩展时跳过（向量列与检索都不可用）。
_VECTOR_INDEX_SQL = [
    "CREATE INDEX IF NOT EXISTS idx_wiki_doc_sem ON mc_wiki_doc "
    "USING hnsw (summary_embedding halfvec_cosine_ops);",
    "CREATE INDEX IF NOT EXISTS idx_wiki_chunk_sem ON mc_wiki_chunk "
    "USING hnsw (embedding halfvec_cosine_ops);",
]

#: 旧「文件夹树」→「业务模块树」改造（2026-11，幂等）。**必须先于 DDL 执行**：
#: 旧表 ``mc_wiki_folder`` 存在时先整体改名成 ``mc_wiki_module``（表改名，数据/索引
#: 原样保留），否则 DDL 的 ``CREATE TABLE IF NOT EXISTS`` 会先建出空的新表，改名
#: 就无处可去。只对表名做有守卫的 RENAME；新列（kind/description/code）与页面列
#: ``module_id`` 的补齐在 :data:`_MODULE_MIGRATION_SQL`（DDL 之后）做。
_RENAME_FOLDER_TABLE_SQL = [
    """DO $$
    BEGIN
        IF to_regclass('public.mc_wiki_folder') IS NOT NULL
           AND to_regclass('public.mc_wiki_module') IS NULL THEN
            ALTER TABLE mc_wiki_folder RENAME TO mc_wiki_module;
        END IF;
    END $$;""",
]

#: 模块树改造第二步（DDL 之后执行，全幂等）：
#* ① 旧文件夹索引换名（表改名后索引名还是 folder 旧名，删掉由 _INDEX_SQL 重建新名）；
#* ② 页面列 ``folder_id`` → ``module_id``（补列 → 拷值 → 删旧列，DO 块守卫——
#*    全新库没有 folder_id 列时整块跳过）；
#* ③ 模块表新列：``kind`` / ``description`` / ``code``（旧改名表没有，补上）；
#* ④ ``kind`` 回填：按 parent 链深度定层（1=domain、2=module、≥3=submodule），
#*    全表回填后才 SET NOT NULL（孤儿行由 FK 兜底不存在，兜底 COALESCE 保险）。
_MODULE_MIGRATION_SQL = [
    "DROP INDEX IF EXISTS idx_wiki_folder_project;",
    "DROP INDEX IF EXISTS idx_wiki_folder_parent;",
    "DROP INDEX IF EXISTS idx_wiki_doc_folder;",
    "ALTER TABLE mc_wiki_doc ADD COLUMN IF NOT EXISTS module_id UUID;",
    """DO $$
    BEGIN
        IF EXISTS (SELECT 1 FROM information_schema.columns
                   WHERE table_schema = 'public' AND table_name = 'mc_wiki_doc'
                     AND column_name = 'folder_id') THEN
            UPDATE mc_wiki_doc SET module_id = folder_id WHERE module_id IS NULL;
            ALTER TABLE mc_wiki_doc DROP COLUMN folder_id;
        END IF;
    END $$;""",
    "ALTER TABLE mc_wiki_module ADD COLUMN IF NOT EXISTS kind VARCHAR(16);",
    "ALTER TABLE mc_wiki_module ADD COLUMN IF NOT EXISTS description TEXT;",
    "ALTER TABLE mc_wiki_module ADD COLUMN IF NOT EXISTS code VARCHAR(64);",
    """WITH RECURSIVE tree AS (
        SELECT id, 1 AS depth FROM mc_wiki_module WHERE parent_id IS NULL
        UNION ALL
        SELECT m.id, t.depth + 1 FROM mc_wiki_module m JOIN tree t ON m.parent_id = t.id
    )
    UPDATE mc_wiki_module m
    SET kind = CASE WHEN t.depth = 1 THEN 'domain' WHEN t.depth = 2 THEN 'module' ELSE 'submodule' END
    FROM tree t WHERE m.id = t.id AND (m.kind IS NULL OR m.kind = '')""",
    "UPDATE mc_wiki_module SET kind = 'module' WHERE kind IS NULL OR kind = '';",
    "ALTER TABLE mc_wiki_module ALTER COLUMN kind SET DEFAULT 'module';",
    "ALTER TABLE mc_wiki_module ALTER COLUMN kind SET NOT NULL;",
    # ── 需求体系改造（2026-11，幂等）──────────────────────────────
    # 页面身份/关联/来源列（旧库补列；新库 DDL 已含）。
    "ALTER TABLE mc_wiki_doc ADD COLUMN IF NOT EXISTS doc_kind VARCHAR(16) NOT NULL DEFAULT 'page';",
    "ALTER TABLE mc_wiki_doc ADD COLUMN IF NOT EXISTS requirement_id UUID;",
    "ALTER TABLE mc_wiki_doc ADD COLUMN IF NOT EXISTS source JSONB NOT NULL DEFAULT '{}'::jsonb;",
    # 模块物化路径（「域 › 模块 › 子模块」）：检索子树过滤与路径文本命中。
    "ALTER TABLE mc_wiki_module ADD COLUMN IF NOT EXISTS path TEXT;",
    """WITH RECURSIVE tree AS (
        SELECT id, name::text AS path FROM mc_wiki_module WHERE parent_id IS NULL
        UNION ALL
        SELECT m.id, t.path || ' › ' || m.name FROM mc_wiki_module m JOIN tree t ON m.parent_id = t.id
    )
    UPDATE mc_wiki_module m SET path = tree.path
    FROM tree WHERE m.id = tree.id AND m.path IS DISTINCT FROM tree.path""",
]

#: 列补建（**不依赖 pgvector**）：tsvector 是 PG 内置；hash 普通列。裸 PG 也能建。
_BASE_COLUMN_SQL = [
    "ALTER TABLE mc_wiki_doc ADD COLUMN IF NOT EXISTS ai_tsvector tsvector;",
    "ALTER TABLE mc_wiki_chunk ADD COLUMN IF NOT EXISTS tokens tsvector;",
    "ALTER TABLE mc_wiki_chunk ADD COLUMN IF NOT EXISTS hash VARCHAR(64);",
    # ── 评审标签（2026-11-18，幂等）：纯展示列，默认 pending（待定）。
    "ALTER TABLE mc_wiki_doc ADD COLUMN IF NOT EXISTS review_status VARCHAR(16) NOT NULL DEFAULT 'pending';",
    "CREATE INDEX IF NOT EXISTS idx_wiki_doc_review_status ON mc_wiki_doc (project_id, review_status);",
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
    # ── summary（简述）必填化（2026-11-17，幂等）────────────────────
    # 简述是检索索引核心字段（ai_tsvector A 档权重源 / ILIKE 检索面），创建时就该写。
    # 迁移三步：先存量 NULL → ''，再 SET DEFAULT '' + SET NOT NULL。DO 块守卫：
    # 已是 NOT NULL 时整块跳过，跑两遍结果一致。
    """DO $$
    BEGIN
        IF EXISTS (SELECT 1 FROM information_schema.columns
                   WHERE table_schema = 'public' AND table_name = 'mc_wiki_doc'
                     AND column_name = 'summary' AND is_nullable = 'YES') THEN
            ALTER TABLE mc_wiki_doc ALTER COLUMN summary SET DEFAULT '';
            UPDATE mc_wiki_doc SET summary = '' WHERE summary IS NULL;
            ALTER TABLE mc_wiki_doc ALTER COLUMN summary SET NOT NULL;
        END IF;
    END $$;""",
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
    # 归属业务模块（→ mc_wiki_module）；裸 UUID 无 FK，删模块时 service 显式置 NULL
    # 归「未归类」（不是文件系统目录——见本文件头「业务模块树」说明）。
    module_id = fields.UUIDField(null=True)
    # ── 需求体系（2026-11）：页面身份 / 需求关联 / 来源 ──
    # doc_kind：page（普通需求/说明页）/ module（模块说明页）/ version（版本说明页）。
    #   说明页是检索入口（搜模块/版本先命中说明页看大纲），内容人/agent 写，不承载自动索引。
    doc_kind = fields.CharField(max_length=16, default="page")
    # 关联需求：说明文档挂到需求（requirement 是另一篇 wiki 页 id，裸 UUID 无 FK）。
    requirement_id = fields.UUIDField(null=True)
    # 来源结构化：{type: figma|feishu|docx|xmind|manual, url?, note?}——进检索面。
    source = fields.JSONField(default=dict)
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


class WikiModule(Model):
    """业务模块树（``mc_wiki_module``）——域 → 功能模块 → 子模块（可继续嵌套）。

    **这是业务模块树，不是文件系统目录**：页面挂在模块下表达「这个页面讲的是哪个
    功能模块」，不表达「文件放在哪个文件夹」。层级语义由 ``kind`` 固定
    （:data:`MODULE_KINDS`）：``parent_id IS NULL`` 必为 ``domain``；挂在 domain 下
    必为 ``module``；挂在 module/submodule 下必为 ``submodule``（service 层强校验）。

    idiom 照 :class:`TestCatalog`（mc_test_catalog）：``parent_id`` 自引用（null=根）、
    ``order`` 同级排序；删模块**级联删子模块**（``on_delete=CASCADE``）。挂在模块下
    的页面（``mc_wiki_doc.module_id``）**不设 FK 约束**（裸 UUID），删模块时由
    service 显式把页面的 ``module_id`` 置 NULL 归「未归类」（模块只是组织结构，
    不动页面本体）。

    ``code``：模块编号（如 MOD-xxx，可空；项目内唯一——部分唯一索引
    ``ux_wiki_module_project_code``）。``description``：模块职责一句话（可空）。
    """

    id = fields.UUIDField(pk=True)
    project_id = fields.UUIDField()
    kind = fields.CharField(max_length=16, default="module")
    # 自引用父：Python 属性是 ``parent``（FK 关系对象），DB 列名经 source_field
    # 锁定为 ``parent_id``——同 TestCatalog 的 idiom。
    parent = fields.ForeignKeyField(
        "testing_platform.WikiModule",
        related_name="children",
        null=True,
        on_delete=fields.CASCADE,
        source_field="parent_id",
    )
    name = fields.CharField(max_length=128)
    description = fields.TextField(null=True)
    code = fields.CharField(max_length=64, null=True)
    # 物化路径（「域 › 模块 › 子模块」，写时由 service 重算）：检索子树过滤与路径
    # 文本命中的地基——不用递归 CTE 就能按前缀圈出「本模块 + 全部子孙」。
    path = fields.TextField(null=True)
    order = fields.IntField(default=0)  # 同级排序
    created_at = fields.DatetimeField(auto_now_add=True)
    updated_at = fields.DatetimeField(auto_now=True)

    class Meta:
        table = "mc_wiki_module"
        indexes = (("project_id",), ("parent_id",))


class WikiDocAttachment(Model):
    """需求页附件（``mc_wiki_doc_attachment``）——文件本体在 OSS，本表存 URL/元数据。

    ``name`` 进检索面（按附件名能搜到页面）。删页面由 service 显式清理（无 FK）。
    """

    id = fields.UUIDField(pk=True)
    doc_id = fields.UUIDField()
    project_id = fields.UUIDField()
    name = fields.CharField(max_length=512)
    url = fields.TextField()
    kind = fields.CharField(max_length=32, default="file")  # file|image|docx|xmind
    mime_type = fields.CharField(max_length=128, null=True)
    size_bytes = fields.BigIntField(null=True)
    created_by = fields.UUIDField(null=True)
    created_at = fields.DatetimeField(auto_now_add=True)

    class Meta:
        table = "mc_wiki_doc_attachment"
        indexes = (("doc_id",), ("project_id",))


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


class WikiDocComment(Model):
    """wiki 页面评论（评审用）—— ``mc_wiki_doc_comment``。一行 = 一条评论。

    ``author_id`` 为 users.id 的字符串（同 ``mc_work_task_comment`` 口径）；
    ``author_name`` 冗余存展示名（改名不回溯，评审快照语义）。service 层 CRUD。
    """

    id = fields.UUIDField(pk=True)
    doc_id = fields.UUIDField()
    project_id = fields.UUIDField(null=True)
    author_id = fields.CharField(max_length=64)
    author_name = fields.CharField(max_length=128, null=True)
    body = fields.TextField()
    created_at = fields.DatetimeField(auto_now_add=True)
    updated_at = fields.DatetimeField(auto_now=True)

    class Meta:
        table = "mc_wiki_doc_comment"
        indexes = (("doc_id",),)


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
        for stmt in _RENAME_FOLDER_TABLE_SQL:
            await conn.execute(stmt)
        for stmt in DDL + _INDEX_SQL + _MODULE_MIGRATION_SQL:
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
    executed: list[str] = list(_RENAME_FOLDER_TABLE_SQL) + list(DDL) + _BASE_COLUMN_SQL \
        + _MODULE_MIGRATION_SQL + _INDEX_SQL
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
    "WikiModule",
    "WikiDocAttachment",
    "WikiChunk",
    "WikiDocVersion",
    "WikiReviewFlag",
    "WikiDocComment",
    "DDL",
    "WIKI_EMBEDDING_DIM",
    "AI_STATUSES",
    "MODULE_KINDS",
    "DOC_KINDS",
    "SOURCE_TYPES",
    "REVIEW_STATUSES",
    "PGVECTOR_EXTENSION",
    "create_tables_via_pg",
    "ensure_wiki_columns",
    "ensure_wiki_extension",
    "retire_kb_tables",
]