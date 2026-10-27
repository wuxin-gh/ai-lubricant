"""Tortoise models for the collaboration domain (D12 收件箱 + D13 产物/评论/关系).

四张表，全部围绕 ``mc_work_task``（任务/Issue，A2 域）做**旁挂**——不外键、
不回写 A2 的表，与本仓「裸 UUID 无 FK」惯例一致：

======  ====================================================================
表      说明
======  ====================================================================
``mc_work_task_comment``       任务评论流（@mention 解析结果存 JSONB）
``mc_work_task_deliverable``   评论上传的产物，**按 (task, name, kind) 版本化**：
                               重传同名同类型 = 同一产物的 v2/v3（Multica 语义）
``mc_work_task_relation``      任务关系（blocked_by）；父子/duplicate 在 A2
                               的 ``parent_task_id`` / ``duplicate_of_id``，不在此重复建模
``mc_work_task_subscription``  收件箱订阅：成员关注一个任务 → 任务活动
                               （评论/状态变更/指派）进他的通知中心（D12）
======  ====================================================================

@mention 约定（评论正文里）：
* ``@agent:42``  → 触发 agents#42 起一轮 run（best-effort，失败不挡评论）；
* ``@member:<uuid>`` → 该成员收件箱出现一条 mention 通知。

收件箱复用既有 ``notifications`` 表（``server/db.py``，owner_type='user'），
经 ``PostgresClient.upsert_notification`` 直写——铃铛/收件箱确定性填充，
不依赖事件-渠道配置；外部通道（钉钉/飞书/企微/webhook/Expo）另走
``notify_core.emit_notification`` outbox，按既有订阅规则分发。
"""
from __future__ import annotations

from tortoise import fields
from tortoise.models import Model

__all__ = [
    "DDL",
    "COMMENT_AUTHOR_TYPES",
    "DELIVERABLE_KINDS",
    "RELATION_TYPES",
    "RELATION_BLOCKED_BY",
    "SUBSCRIPTION_REASONS",
    "parse_mentions",
    "TaskComment",
    "TaskDeliverable",
    "TaskRelation",
    "TaskSubscription",
    "create_tables_via_pg",
]

# --------------------------------------------------------------------------
# 取值域
# --------------------------------------------------------------------------

#: 评论作者类型：member=平台用户（user_id 是 users.id UUID），agent=智能体
#: （author_id 存 agents.id 整数的字符串形式，同 squad.members 口径）。
COMMENT_AUTHOR_TYPES: tuple[str, ...] = ("member", "agent")

#: 产物类型（详情按版本切换 + 类型过滤用；对齐 Multica Deliverables 分组）。
DELIVERABLE_KINDS: tuple[str, ...] = ("image", "document", "video", "other")

#: 关系类型。duplicate 不在此（A2 的 ``duplicate_of_id`` 列 + service 已实现）。
RELATION_BLOCKED_BY = "blocked_by"
RELATION_TYPES: tuple[str, ...] = (RELATION_BLOCKED_BY,)

#: 订阅来源（进订阅的路径；面板分组 + 自动订阅判断用）。
SUBSCRIPTION_REASONS: tuple[str, ...] = (
    "manual",      # 成员主动关注
    "creator",     # 创建人自动订阅
    "assignee",    # 被指派自动订阅
    "commenter",   # 评论过自动订阅（讨论中的人持续跟进）
    "mentioned",   # 被 @mention 自动订阅
)


def parse_mentions(body: str) -> list[dict[str, str]]:
    """解析评论正文里的 @mention 标记。

    语法：``@agent:<agents.id>`` / ``@member:<users.id>``。返回去重后的
    ``[{type, id}]``（id 一律 str，同 squad.members JSONB 口径）；非法条目
    静默丢弃。前端发评时也可直接传 mentions 数组（见 service 层），这里
    兜底从正文解析，两条路合并去重。
    """
    import re

    out: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    if not body:
        return out
    for m in re.finditer(r"@(agent|member):([0-9a-zA-Z_-]+)", body):
        mtype = m.group(1)
        mid = m.group(2).strip()
        if not mid:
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
    CREATE TABLE IF NOT EXISTS mc_work_task_comment (
        id           UUID PRIMARY KEY,
        task_id      UUID        NOT NULL,
        author_type  VARCHAR(16) NOT NULL DEFAULT 'member',
        author_id    VARCHAR(64) NOT NULL,
        body         TEXT        NOT NULL,
        mentions     JSONB       NOT NULL DEFAULT '[]'::jsonb,
        created_by   UUID,
        created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at   TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_wt_comment_task ON mc_work_task_comment(task_id, created_at)",
    """
    CREATE TABLE IF NOT EXISTS mc_work_task_deliverable (
        id           UUID PRIMARY KEY,
        task_id      UUID         NOT NULL,
        name         VARCHAR(512) NOT NULL,
        kind         VARCHAR(32)  NOT NULL DEFAULT 'other',
        version      INTEGER      NOT NULL DEFAULT 1,
        uri          TEXT         NOT NULL,
        mime         VARCHAR(255) NOT NULL DEFAULT '',
        size_bytes   BIGINT       NOT NULL DEFAULT 0,
        comment_id   UUID,
        created_by   UUID,
        created_at   TIMESTAMPTZ  NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_wt_deliv_task ON mc_work_task_deliverable(task_id, name, kind, version)",
    """
    CREATE TABLE IF NOT EXISTS mc_work_task_relation (
        id              UUID PRIMARY KEY,
        from_task_id    UUID        NOT NULL,
        to_task_id      UUID        NOT NULL,
        rel_type        VARCHAR(32) NOT NULL DEFAULT 'blocked_by',
        created_by      UUID,
        created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (from_task_id, to_task_id, rel_type)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_wt_rel_from ON mc_work_task_relation(from_task_id, rel_type)",
    "CREATE INDEX IF NOT EXISTS idx_wt_rel_to   ON mc_work_task_relation(to_task_id, rel_type)",
    """
    CREATE TABLE IF NOT EXISTS mc_work_task_subscription (
        id          UUID PRIMARY KEY,
        task_id     UUID        NOT NULL,
        user_id     UUID        NOT NULL,
        reason      VARCHAR(32) NOT NULL DEFAULT 'manual',
        created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (task_id, user_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_wt_sub_task ON mc_work_task_subscription(task_id)",
    "CREATE INDEX IF NOT EXISTS idx_wt_sub_user ON mc_work_task_subscription(user_id)",
)


class TaskComment(Model):
    """任务评论 —— ``mc_work_task_comment``。一行 = 一条评论。"""

    id = fields.UUIDField(pk=True)
    task_id = fields.UUIDField()                      # → mc_work_task.id（裸 UUID）
    author_type = fields.CharField(max_length=16, default="member")
    author_id = fields.CharField(max_length=64)       # member=users.id / agent=agents.id(str)
    body = fields.TextField()
    mentions = fields.JSONField(default=list)         # [{type: agent|member, id}]
    created_by = fields.UUIDField(null=True)
    created_at = fields.DatetimeField(auto_now_add=True)
    updated_at = fields.DatetimeField(auto_now=True)

    class Meta:
        app = "user_platform"
        table = "mc_work_task_comment"
        indexes = (("task_id",),)


class TaskDeliverable(Model):
    """任务产物（版本化）—— ``mc_work_task_deliverable``。

    ``(task_id, name, kind)`` 唯一确定一个「产物槽」；每次重传插入新行，
    ``version`` = 槽内 max+1。侧栏默认每槽取最新版，详情可切历史版本。
    """

    id = fields.UUIDField(pk=True)
    task_id = fields.UUIDField()
    name = fields.CharField(max_length=512)
    kind = fields.CharField(max_length=32, default="other")
    version = fields.IntField(default=1)
    uri = fields.TextField()
    mime = fields.CharField(max_length=255, default="")
    size_bytes = fields.BigIntField(default=0)
    comment_id = fields.UUIDField(null=True)          # 哪条评论带出来的
    created_by = fields.UUIDField(null=True)
    created_at = fields.DatetimeField(auto_now_add=True)

    class Meta:
        app = "user_platform"
        table = "mc_work_task_deliverable"
        indexes = (("task_id",), ("task_id", "name", "kind"))


class TaskRelation(Model):
    """任务关系（blocked_by）—— ``mc_work_task_relation``。

    ``from_task_id`` 被 ``to_task_id`` 阻塞（from 不能动直到 to 收口）。
    父子（``parent_task_id``）与重复（``duplicate_of_id``）在 A2 的任务表上，
    不在此重复。
    """

    id = fields.UUIDField(pk=True)
    from_task_id = fields.UUIDField()
    to_task_id = fields.UUIDField()
    rel_type = fields.CharField(max_length=32, default=RELATION_BLOCKED_BY)
    created_by = fields.UUIDField(null=True)
    created_at = fields.DatetimeField(auto_now_add=True)

    class Meta:
        app = "user_platform"
        table = "mc_work_task_relation"
        unique_together = (("from_task_id", "to_task_id", "rel_type"),)
        indexes = (("from_task_id",), ("to_task_id",))


class TaskSubscription(Model):
    """收件箱订阅 —— ``mc_work_task_subscription``（D12）。

    一行 = 某成员关注某任务。任务活动（评论/状态变更/指派）发生时给每个
    订阅者的通知中心写一行（``notifications``，owner_type='user'）。
    """

    id = fields.UUIDField(pk=True)
    task_id = fields.UUIDField()
    user_id = fields.UUIDField()
    reason = fields.CharField(max_length=32, default="manual")
    created_at = fields.DatetimeField(auto_now_add=True)

    class Meta:
        app = "user_platform"
        table = "mc_work_task_subscription"
        unique_together = (("task_id", "user_id"),)
        indexes = (("task_id",), ("user_id",))


async def create_tables_via_pg() -> None:
    """通过平台原生 PG client 建表（Tortoise 未初始化的部署路径），幂等。"""
    from db import PostgresClient

    if not PostgresClient.pool:
        raise RuntimeError("PostgresClient.pool is not initialized")
    async with PostgresClient.pool.acquire() as conn:
        for stmt in DDL:
            await conn.execute(stmt)
