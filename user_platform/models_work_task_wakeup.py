"""Tortoise models for the **work-task wakeup rule layer** — ``mc_work_task_wakeup``.

任务（Issue）域的唤醒规则表：把「子任务收口 → 唤醒父任务承接方」从
``service_work_task.transition`` 的硬编码升级为**可配置规则**（对齐 multica
Issue wakeups 的最小可行版）。一行 = 某任务的一条唤醒规则。

规则字段语义
------------
* ``task_id``：规则所属任务（父任务；子任务收口事件按它聚合）。
* ``kind``：规则类型。三种：``subtasks_finished``（子任务终态收口）/
  ``task_status_change``（任务自身状态变化，spec.from_status/to_status 可通配）/
  ``comment_reply``（新评论到达）。执行器消费全部三种（2026-11-19 接线）。
* ``spec``：匹配参数（JSONB，按 kind 白名单校验，见
  ``service_work_task_wakeup``）：``{"statuses": [...], "cooldown_seconds": n}``。
* ``instruction``：唤醒时附给承接方的一句话（人可改；builtin 默认中文可读）。
* ``source``：``builtin``（系统内置，不可删、同 kind 限一条，由部分唯一索引
  ``uq_work_task_wakeup_builtin`` 兜底）/ ``user``（用户自建）。
* ``last_fire_summary``：上次触发后的子任务状态快照 + 当日计数 +
  ``pending_fire``（父任务在 backlog 时事件挂起、离开 backlog 补跑一次）。

挂载说明（与 ``models_work_task`` 的 DDL 同款纪律）
--------------------------------------------------
模型模块**尚未登记**进 ``user_platform/database.py`` 的 ``MODEL_MODULES``（该文件
不归本批次改）：生产路径由 :func:`ensure_ready` 在首次使用时自举——把模型绑到
已初始化的 Tortoise app（借 ``WorkTask`` 的连接别名）并跑幂等 DDL 建表；
后续该文件归属者把 ``user_platform.models_work_task_wakeup`` 加进
``MODEL_MODULES`` 即走 generate_schemas 常规建表，本函数自动退化成只补索引。
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

from tortoise import fields
from tortoise.models import Model

logger = logging.getLogger("user_platform.work_task_wakeup")

__all__ = [
    "DDL",
    "DDL_SQLITE",
    "WAKEUP_KINDS",
    "WAKEUP_SOURCES",
    "BUILTIN_INSTRUCTION",
    "WorkTaskWakeup",
    "create_tables_via_pg",
    "ensure_ready",
    "to_dict_rule",
]

# --------------------------------------------------------------------------
# 取值域
# --------------------------------------------------------------------------

#: 规则类型（三种；执行器全部消费，2026-11-19）。
WAKEUP_KINDS: tuple[str, ...] = ("subtasks_finished", "task_status_change", "comment_reply")

#: 规则来源。
WAKEUP_SOURCES: tuple[str, ...] = ("builtin", "user")

#: builtin ``subtasks_finished`` 规则的默认 instruction（人可改，agent 不可改）。
BUILTIN_INSTRUCTION = "子任务有新的收口进展时唤醒我，基于下方摘要决定下一步"

# --------------------------------------------------------------------------
# Raw DDL（PG 方言走 PostgresClient.pool / Tortoise PG 连接；与模型列一一对应）
# --------------------------------------------------------------------------

DDL: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS mc_work_task_wakeup (
        id                UUID PRIMARY KEY,
        task_id           UUID         NOT NULL,
        user_id           UUID         NOT NULL,
        kind              VARCHAR(32)  NOT NULL,
        spec              JSONB        NOT NULL DEFAULT '{}'::jsonb,
        instruction       TEXT         NOT NULL DEFAULT '',
        source            VARCHAR(16)  NOT NULL DEFAULT 'user',
        enabled           BOOLEAN      NOT NULL DEFAULT TRUE,
        last_fired_at     TIMESTAMPTZ,
        last_fire_summary JSONB,
        fire_count        INTEGER      NOT NULL DEFAULT 0,
        created_at        TIMESTAMPTZ  NOT NULL DEFAULT now(),
        updated_at        TIMESTAMPTZ  NOT NULL DEFAULT now(),
        CONSTRAINT ck_work_task_wakeup_kind
            CHECK (kind IN ('subtasks_finished','task_status_change','comment_reply')),
        CONSTRAINT ck_work_task_wakeup_source
            CHECK (source IN ('builtin','user'))
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_work_task_wakeup_task_kind "
    "ON mc_work_task_wakeup(task_id, kind)",
    # builtin 同 (task_id, kind) 限一条（部分唯一索引，PG / SQLite 均支持）。
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_work_task_wakeup_builtin "
    "ON mc_work_task_wakeup(task_id, kind) WHERE source = 'builtin'",
)

#: SQLite 方言（测试 / 本地跑）：类型放宽，语义同上。
DDL_SQLITE: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS mc_work_task_wakeup (
        id                CHAR(36) PRIMARY KEY,
        task_id           CHAR(36)    NOT NULL,
        user_id           CHAR(36)    NOT NULL,
        kind              VARCHAR(32) NOT NULL,
        spec              TEXT        NOT NULL DEFAULT '{}',
        instruction       TEXT        NOT NULL DEFAULT '',
        source            VARCHAR(16) NOT NULL DEFAULT 'user',
        enabled           INTEGER     NOT NULL DEFAULT 1,
        last_fired_at     TIMESTAMP,
        last_fire_summary TEXT,
        fire_count        INTEGER     NOT NULL DEFAULT 0,
        created_at        TIMESTAMP   NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at        TIMESTAMP   NOT NULL DEFAULT CURRENT_TIMESTAMP
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_work_task_wakeup_task_kind "
    "ON mc_work_task_wakeup(task_id, kind)",
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_work_task_wakeup_builtin "
    "ON mc_work_task_wakeup(task_id, kind) WHERE source = 'builtin'",
)


class WorkTaskWakeup(Model):
    """任务唤醒规则 — ``mc_work_task_wakeup``。

    一行 = 某任务的一条唤醒规则。``subtasks_finished`` 由系统内置播种
    （``ensure_builtin_wakeup``），instruction 可被人改；``user`` 规则由
    ``POST /work-tasks/{id}/wakeups`` 建。执行逻辑见
    ``service_work_task_wakeup.evaluate_and_fire``。
    """

    id = fields.UUIDField(pk=True)
    task_id = fields.UUIDField()                         # 规则所属任务（父任务）
    user_id = fields.UUIDField()                         # 归属用户（= 任务 owner）
    kind = fields.CharField(max_length=32)               # subtasks_finished / ...
    spec = fields.JSONField(default=dict)                # 匹配参数（statuses / cooldown_seconds）
    instruction = fields.TextField(default="")           # 唤醒时附带的一句话
    source = fields.CharField(max_length=16, default="user")  # builtin | user
    enabled = fields.BooleanField(default=True)
    last_fired_at = fields.DatetimeField(null=True)      # 上次触发时间（冷却窗基准）
    last_fire_summary = fields.JSONField(null=True)      # 上次触发快照 / pending_fire / 当日计数
    fire_count = fields.IntField(default=0)              # 累计触发次数
    created_at = fields.DatetimeField(auto_now_add=True)
    updated_at = fields.DatetimeField(auto_now=True)

    class Meta:
        app = "user_platform"
        table = "mc_work_task_wakeup"
        indexes = (("task_id", "kind"),)


def _iso_utc(value: Any) -> str | None:
    """datetime → 带时区后缀 ISO。Tortoise ``use_tz=False`` 读回 naive UTC，
    原样 ``isoformat()`` 会被前端按本地时区解析（整体早 8 小时）。"""
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.isoformat()
    return str(value)


def to_dict_rule(rule: WorkTaskWakeup) -> dict:
    """规则行 → API 契约 dict（时间 ISO 字符串；JSONB 归一为 dict）。"""
    summary = rule.last_fire_summary
    if isinstance(summary, str):
        import json

        try:
            summary = json.loads(summary)
        except (json.JSONDecodeError, TypeError):
            summary = {}
    spec = rule.spec
    if isinstance(spec, str):
        import json

        try:
            spec = json.loads(spec)
        except (json.JSONDecodeError, TypeError):
            spec = {}
    return {
        "id": str(rule.id),
        "task_id": str(rule.task_id),
        "user_id": str(rule.user_id),
        "kind": rule.kind,
        "spec": spec if isinstance(spec, dict) else {},
        "instruction": rule.instruction or "",
        "source": rule.source,
        "enabled": bool(rule.enabled),
        "last_fired_at": _iso_utc(rule.last_fired_at),
        "last_fire_summary": summary if isinstance(summary, dict) else None,
        "fire_count": int(rule.fire_count or 0),
        "created_at": _iso_utc(rule.created_at),
        "updated_at": _iso_utc(rule.updated_at),
    }


async def create_tables_via_pg() -> None:
    """通过平台原生 PG client 建 ``mc_work_task_wakeup``（Tortoise 未初始化路径）。

    与 ``models_work_task.create_tables_via_pg`` 同款：``from db import
    PostgresClient``，全 ``IF NOT EXISTS`` 幂等。
    """
    from db import PostgresClient

    if not PostgresClient.pool:
        raise RuntimeError("PostgresClient.pool is not initialized")
    async with PostgresClient.pool.acquire() as conn:
        for stmt in DDL:
            await conn.execute(stmt)


# --------------------------------------------------------------------------
# 自举（database.py 未登记本模块时的兜底；登记后自动退化为补索引）
# --------------------------------------------------------------------------

_BUILTIN_TABLE = "mc_work_task_wakeup"


def _bind_model_to_app() -> bool:
    """把模型手动绑进已初始化的 ``user_platform`` app（借 WorkTask 的连接别名）。

    仅在模块未被 ``MODEL_MODULES`` 登记时走到。绑定后 ORM 查询可用；表本身由
    :func:`ensure_ready` 的幂等 DDL 负责。
    """
    try:
        from tortoise import Tortoise
        from pypika_tortoise import Table

        from .models_work_task import WorkTask
    except Exception:  # noqa: BLE001
        return False

    alias = WorkTask._meta.default_connection
    if alias is None:  # Tortoise 尚未 init（boot 未走到）——本次放弃，下次再试
        return False
    meta = WorkTaskWakeup._meta
    if meta.default_connection is None:
        meta.default_connection = alias
        meta.finalise_model()
        meta.basetable = Table(name=meta.db_table, schema=meta.schema)
        basequery = meta.db.query_class.from_(meta.basetable)
        meta.basequery = basequery
        meta.basequery_all_fields = basequery.select(*meta.db_fields)
    try:
        Tortoise.apps.apps.setdefault("user_platform", {})
        Tortoise.apps.apps["user_platform"].setdefault("WorkTaskWakeup", WorkTaskWakeup)
    except Exception:  # noqa: BLE001 — apps 结构不可用时只影响 describe，不影响查询
        pass
    return True


async def _probe_table(conn) -> bool:
    """表是否存在（一次轻查询；失败按不存在处理）。"""
    try:
        await conn.execute_query_dict(f"SELECT 1 FROM {_BUILTIN_TABLE} LIMIT 1")
        return True
    except Exception:  # noqa: BLE001 — 表不存在 / 权限等
        return False


async def ensure_ready() -> bool:
    """确保模型可用 + 表/索引存在（幂等、best-effort；失败返回 False）。

    * 模型未注册（``database.py`` 未登记本模块）→ 手动绑定；
    * 表不存在 → 按连接方言跑幂等 DDL（PG / SQLite）；
    * 表已存在 → 只补 DDL 里的索引语句（IF NOT EXISTS 幂等，零成本跳过）。
    每次调用都轻探表——连接对象随 Tortoise 上下文更换（测试换库 / 重连），
    不做跨连接缓存。
    """
    try:
        from tortoise import Tortoise
    except Exception:  # noqa: BLE001
        return False
    if not Tortoise.apps:  # Tortoise 尚未 init
        return False
    if WorkTaskWakeup._meta.default_connection is None and not _bind_model_to_app():
        return False
    try:
        conn = WorkTaskWakeup._meta.db
    except Exception:  # noqa: BLE001 — 连接别名未就绪
        return False
    if not await _probe_table(conn):
        dialect = str(getattr(getattr(conn, "capabilities", None), "dialect", "") or "")
        statements = DDL_SQLITE if dialect == "sqlite" else DDL
        try:
            for stmt in statements:
                await conn.execute_script(stmt)
        except Exception as exc:  # noqa: BLE001 — 建表失败不炸调用方
            logger.warning("[work-task-wakeup] ensure table failed: %s", exc)
            return False
        return await _probe_table(conn)
    # 表在 → 只补索引（幂等；失败不影响表可用性）
    dialect = str(getattr(getattr(conn, "capabilities", None), "dialect", "") or "")
    statements = DDL_SQLITE if dialect == "sqlite" else DDL
    for stmt in statements[1:]:
        try:
            await conn.execute_script(stmt)
        except Exception:  # noqa: BLE001
            break
    return True
