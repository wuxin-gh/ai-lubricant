"""Tortoise models for the Memory subsystem (``mc_memory``).

记忆 = 一条可复用、已验证、会过期的断言，agent 干活要用但不该每次重新推一遍。
与 wiki/KB 完全分离（见 ``docs/agent-memory/README.md``）：记忆只存原子条目
（一行 fact 或一段 procedure），成体系文档归 wiki，会话流水归任务记录。

两个作用域 × 两种形态：

* ``scope_type`` —— 组织作用域：``squad``（L1 小队）/ ``project``（L2 项目）。
  L0 会话不入本表（任务记录 + run 进度即是它）。
* ``class`` —— 形态：``fact``（世界是什么样，一行）/ ``procedure``（该怎么做，
  带步骤）。procedure 永不进常驻索引，仅检索可达。

审核状态机（``status``，闸门只在记忆侧；wiki 走自己的发布流）::

    agent memory.propose → candidate
        ├─ 成员 agent 提 → 小队 owner 预筛 → pre_screened
        ├─ 对话中提     → 对话者预筛       → pre_screened
        └─ owner 自提   → 不自审，跳预筛   → pending_human
    pre_screened → pending_human →（人终审）→ confirmed / rejected
    confirmed →(90 天无复现/引用)→ stale →(再被引用)→ confirmed

自动晋升：第二个 agent 独立复现同一 fact → 跳过预筛直接 ``pending_human``
（终审权始终在人，不直接 confirmed）。

字段口径：
* ``title`` 一行，常驻索引的键（confirmed + fact + 非 stale 才进索引段）。
* ``content`` fact 为一段；procedure 为带步骤正文。
* ``evidence`` 必填（「No Execution, No Memory」）——验证它的工具结果引用，
  agent 提出时 ``memory.propose`` 强制要求。
* ``source_ref`` 产生它的任务/对话（溯源），``ref_doc`` 可选指回 wiki/issue。
* ``verified_at`` 衰减计时基准；``use_count`` 被复现/引用次数（晋升与排序依据）。

本模块框架先行：模型 + 取值域 + DDL。建表走 ``user_platform/database.py``
唯一入口（见记忆 testing-platform-startup-migration-path），参照 ``mc_squad``
的接法——``create_tables_via_pg`` 供 asyncpg-only 部署建表，Tortoise 路径靠
注册到 ``MODEL_MODULES`` 后 ``generate_schemas(safe=True)``。
"""
from __future__ import annotations

from tortoise import fields
from tortoise.models import Model

__all__ = [
    "DDL",
    "ADDITIVE_COLUMNS",
    "MEMORY_SCOPES",
    "MEMORY_SCOPE_SQUAD",
    "MEMORY_SCOPE_PROJECT",
    "MEMORY_CLASSES",
    "MEMORY_CLASS_FACT",
    "MEMORY_CLASS_PROCEDURE",
    "MEMORY_STATUSES",
    "STATUS_CANDIDATE",
    "STATUS_PRE_SCREENED",
    "STATUS_PENDING_HUMAN",
    "STATUS_CONFIRMED",
    "STATUS_REJECTED",
    "STATUS_STALE",
    "VISIBLE_STATUSES",
    "CONFIRMED_STATUSES",
    "PRESREEN_NEXT_STATUSES",
    "Memory",
    "create_tables_via_pg",
]

# ── 作用域 ──────────────────────────────────────────────────────────────
MEMORY_SCOPE_SQUAD = "squad"
MEMORY_SCOPE_PROJECT = "project"
MEMORY_SCOPES: tuple[str, ...] = (MEMORY_SCOPE_SQUAD, MEMORY_SCOPE_PROJECT)

# ── 形态 ────────────────────────────────────────────────────────────────
MEMORY_CLASS_FACT = "fact"
MEMORY_CLASS_PROCEDURE = "procedure"
MEMORY_CLASSES: tuple[str, ...] = (MEMORY_CLASS_FACT, MEMORY_CLASS_PROCEDURE)

# ── 审核状态 ────────────────────────────────────────────────────────────
STATUS_CANDIDATE = "candidate"          # 刚提出，未预筛
STATUS_PRE_SCREENED = "pre_screened"    # 预筛通过，待人终审
STATUS_PENDING_HUMAN = "pending_human"  # 待人终审（含 owner 自提 / 自动晋升）
STATUS_CONFIRMED = "confirmed"          # 已通过，进检索池 + 常驻索引（fact）
STATUS_REJECTED = "rejected"            # 人终审驳回
STATUS_STALE = "stale"                  # 90 天无复现/引用，掉出常驻（数据不丢）
MEMORY_STATUSES: tuple[str, ...] = (
    STATUS_CANDIDATE,
    STATUS_PRE_SCREENED,
    STATUS_PENDING_HUMAN,
    STATUS_CONFIRMED,
    STATUS_REJECTED,
    STATUS_STALE,
)

# 进常驻索引的状态：confirmed（stale 不进）。
CONFIRMED_STATUSES: frozenset[str] = frozenset({STATUS_CONFIRMED})

# 对 agent 读取可见的状态（candidate 仅作者自己可见，不在此列）。
VISIBLE_STATUSES: frozenset[str] = frozenset({STATUS_CONFIRMED, STATUS_STALE})

# 预筛后可流转到的状态（pre_screened → pending_human）。
PRESREEN_NEXT_STATUSES: frozenset[str] = frozenset({STATUS_PENDING_HUMAN})


class Memory(Model):
    """一条记忆条目 —— ``mc_memory``。"""

    id = fields.UUIDField(pk=True)
    scope_type = fields.CharField(max_length=16)          # squad | project
    scope_id = fields.UUIDField()                         # 小队 id / 项目 id（裸 UUID）
    class_field = fields.CharField(max_length=16, source_field="class")  # fact | procedure
    title = fields.CharField(max_length=500)              # 一行；常驻索引的键
    content = fields.TextField(default="")                # fact 一段；procedure 带步骤
    evidence = fields.JSONField(default=dict)             # 验证它的工具结果引用（必填）
    source_ref = fields.JSONField(default=dict)           # 产生它的任务/对话（溯源）
    ref_doc = fields.UUIDField(null=True)                 # 可选，指回 wiki 文档 / issue
    status = fields.CharField(max_length=20, default=STATUS_CANDIDATE)
    proposed_by = fields.CharField(max_length=64)         # agent:<id> | user:<id>
    proposed_task_id = fields.UUIDField(null=True)        # 提出时的任务（溯源）
    verified_at = fields.DatetimeField(null=True)         # 衰减计时基准
    use_count = fields.IntField(default=0)                # 被复现/引用次数
    reviewed_by = fields.UUIDField(null=True)             # 人终审者（终审落 confirmed/rejected 时填）
    reject_reason = fields.TextField(null=True)           # rejected/stale 时的说明
    created_at = fields.DatetimeField(auto_now_add=True)
    updated_at = fields.DatetimeField(auto_now=True)

    class Meta:
        app = "user_platform"
        table = "mc_memory"
        indexes = (
            ("scope_type", "scope_id"),
            ("scope_type", "scope_id", "status"),
            ("scope_type", "scope_id", "class_field"),
        )


# --------------------------------------------------------------------------
# Raw DDL（PostgresClient.pool 部署用；与模型列一一对应，全 IF NOT EXISTS 幂等）
# --------------------------------------------------------------------------
DDL: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS mc_memory (
        id                UUID         PRIMARY KEY,
        scope_type        VARCHAR(16)  NOT NULL,
        scope_id          UUID         NOT NULL,
        class             VARCHAR(16)  NOT NULL,
        title             VARCHAR(500) NOT NULL,
        content           TEXT         NOT NULL DEFAULT '',
        evidence          JSONB        NOT NULL DEFAULT '{}'::jsonb,
        source_ref        JSONB        NOT NULL DEFAULT '{}'::jsonb,
        ref_doc           UUID,
        status            VARCHAR(20)  NOT NULL DEFAULT 'candidate',
        proposed_by       VARCHAR(64)  NOT NULL,
        proposed_task_id  UUID,
        verified_at       TIMESTAMPTZ,
        use_count         INTEGER      NOT NULL DEFAULT 0,
        reviewed_by       UUID,
        reject_reason     TEXT,
        created_at        TIMESTAMPTZ  NOT NULL DEFAULT now(),
        updated_at        TIMESTAMPTZ  NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_memory_scope        ON mc_memory(scope_type, scope_id)",
    "CREATE INDEX IF NOT EXISTS idx_memory_scope_status ON mc_memory(scope_type, scope_id, status)",
    "CREATE INDEX IF NOT EXISTS idx_memory_scope_class  ON mc_memory(scope_type, scope_id, class)",
    # 常驻索引渲染按 use_count / verified_at 排序，复合索引支撑该查询。
    "CREATE INDEX IF NOT EXISTS idx_memory_confirmed    ON mc_memory(scope_type, scope_id, status, class, use_count DESC, verified_at DESC)",
)

#: 幂等补列（与 ``user_platform/database.py::_ensure_additive_columns`` 同手法）。
#: 本表为新建，存量无补列需求；保留空元组以对齐同域其他模块的形状。
ADDITIVE_COLUMNS: tuple[tuple[str, str], ...] = ()


async def create_tables_via_pg() -> None:
    """通过平台原生 PG client 建 ``mc_memory``（Tortoise 未初始化的部署路径）。

    与同域其它包一致：``from db import PostgresClient``，全 ``IF NOT EXISTS`` 幂等。
    """
    from db import PostgresClient

    if not PostgresClient.pool:
        raise RuntimeError("PostgresClient.pool is not initialized")
    async with PostgresClient.pool.acquire() as conn:
        for stmt in DDL:
            await conn.execute(stmt)
