"""Tortoise models for the Squad domain (``mc_squad``).

Squad（小队）= agent + 成员的分组，由一个 **agent leader** 领头。对齐 Multica
Squad 语义：把任务 assign 给 squad 时，leader agent 收到并决定派给谁（见
``service_squad.assign_to_squad`` 的 TODO）。

本模块是**框架先行**（2026-10-27 批次）：只建模型与取值域，**不接真业务**——
- 建表未挂载：``create_tables_via_pg`` 写好了但没人调。挂载点 TODO：
  ``user_platform/database.py`` 启动建表唯一入口（见记忆
  testing-platform-startup-migration-path），参照 mc_test_task_run 的接法。
- 路由未挂载：``routes_squad.py`` 的 router 未 include。挂载点 TODO：
  ``user_platform/__init__.py`` / ``main.py`` 的 include_router 处。
- ``mc_tasks`` 尚无 ``assignee_squad_id`` 列；任务层（Issue）落地后由任务侧引用。

字段口径：
* ``project_id``：squad 归属的项目（裸 UUID，无 FK，与本仓惯例一致）。
* ``leader_agent_id``：指向 ``agents.id``（平台 agents 表，SERIAL int）。
  leader 必须是 ``members`` 里 type=agent 的一员，校验在 service 层（TODO）。
* ``members``：``[{type: "member"|"agent", id: str}]``。member 的 id 是用户
  UUID 字符串；agent 的 id 是 agents 表整数 id 的字符串形式（JSONB 统一存
  string，避免两种类型混在一个列里）。
"""
from __future__ import annotations

from tortoise import fields
from tortoise.models import Model

__all__ = [
    "DDL",
    "SQUAD_MEMBER_TYPES",
    "SQUAD_MEMBER_TYPE_MEMBER",
    "SQUAD_MEMBER_TYPE_AGENT",
    "normalize_members",
    "Squad",
    "create_tables_via_pg",
]

#: 成员类型取值域。
SQUAD_MEMBER_TYPE_MEMBER = "member"
SQUAD_MEMBER_TYPE_AGENT = "agent"
SQUAD_MEMBER_TYPES: tuple[str, ...] = (SQUAD_MEMBER_TYPE_MEMBER, SQUAD_MEMBER_TYPE_AGENT)


def normalize_members(raw: object) -> list[dict[str, str]]:
    """把任意来源的成员列表归一成 ``[{type, id}]``（id 一律 str）。

    非法条目静默丢弃——读侧永远拿到干净形状，写侧校验在 service 层做。
    """
    out: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for row in raw if isinstance(raw, list) else []:
        if not isinstance(row, dict):
            continue
        mtype = str(row.get("type") or "").strip().lower()
        mid = str(row.get("id") or "").strip()
        if mtype not in SQUAD_MEMBER_TYPES or not mid:
            continue
        key = (mtype, mid)
        if key in seen:
            continue
        seen.add(key)
        out.append({"type": mtype, "id": mid})
    return out


# --------------------------------------------------------------------------
# Raw DDL（PostgresClient.pool 部署用；与模型列一一对应，全 IF NOT EXISTS 幂等）
# --------------------------------------------------------------------------
DDL: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS mc_squad (
        id               UUID PRIMARY KEY,
        code             VARCHAR(32)  NOT NULL,
        project_id       UUID         NOT NULL,
        name             VARCHAR(255) NOT NULL,
        description      TEXT,
        leader_agent_id  INTEGER      NOT NULL,
        members          JSONB        NOT NULL DEFAULT '[]'::jsonb,
        enabled          BOOLEAN      NOT NULL DEFAULT TRUE,
        created_by       UUID         NOT NULL,
        created_at       TIMESTAMPTZ  NOT NULL DEFAULT now(),
        updated_at       TIMESTAMPTZ  NOT NULL DEFAULT now(),
        UNIQUE (project_id, code)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_squad_project ON mc_squad(project_id)",
    "CREATE INDEX IF NOT EXISTS idx_squad_leader  ON mc_squad(leader_agent_id)",
)


class Squad(Model):
    """小队 —— ``mc_squad``。一行 = 一个 agent+成员分组，leader 是其中一个 agent。"""

    id = fields.UUIDField(pk=True)
    code = fields.CharField(max_length=32)          # SQD-xxxx（项目内发号）
    project_id = fields.UUIDField()                 # 归属项目（裸 UUID，无 FK）
    name = fields.CharField(max_length=255)
    description = fields.TextField(null=True)
    leader_agent_id = fields.IntField()             # → agents.id（SERIAL int）
    members = fields.JSONField(default=list)        # [{type: member|agent, id: str}]
    enabled = fields.BooleanField(default=True)     # 生命周期闸门（对齐环境 enabled 惯例）
    created_by = fields.UUIDField()
    created_at = fields.DatetimeField(auto_now_add=True)
    updated_at = fields.DatetimeField(auto_now=True)

    class Meta:
        app = "user_platform"
        table = "mc_squad"
        unique_together = (("project_id", "code"),)
        indexes = (("project_id",), ("leader_agent_id",))


async def create_tables_via_pg() -> None:
    """通过平台原生 PG client 建 ``mc_squad``（Tortoise 未初始化的部署路径）。

    与同域其它包一致：``from db import PostgresClient``，全 ``IF NOT EXISTS`` 幂等。

    TODO(挂载点)：在 ``user_platform/database.py`` 启动建表处调用本函数——
    那是本仓建表唯一入口（记忆 testing-platform-startup-migration-path），
    框架批次刻意不动该文件以免与并行会话冲突。
    """
    from db import PostgresClient

    if not PostgresClient.pool:
        raise RuntimeError("PostgresClient.pool is not initialized")
    async with PostgresClient.pool.acquire() as conn:
        for stmt in DDL:
            await conn.execute(stmt)
