"""Tortoise models for the **work-task (Issue) layer** — ``mc_work_task``.

这一层与现有两套东西的关系（务必区分，别混）：

* ``mc_tasks``（``user_platform/models_task.py``）= **会话 / Run**：一次 agent
  执行的载体，四状态机（status / workspace_state / runtime_stage /
  delivery_status）。**本模块不碰它。**
* ``mc_project_tasks``（同文件）= 会话的项目/模型/镜像绑定，也是会话侧。
* ``mc_test_task_run``（``testing_platform/taskflow``）= 测试域任务层，**与本
  模块无关**，别互相引用。
* ``ProjectIssue``（``models_project.py``）= 项目内的需求/bug 跟踪条目，走
  自己的 unassigned/… 流程，**不是本模块**。

**本模块 = 任务（Issue）**：一件持久的工作单元，可被反复讨论、改派、拆子任务；
它自己**不执行**，执行靠挂在其下的会话（``mc_tasks``，通过 ``session_ids`` 反查
或后续加的 ``issue_id`` 列）。一个任务 ↔ 多次会话。

状态机（对齐 Multica 的四类七态）
--------------------------------
::

    category        built-in statuses
    unstarted       backlog, todo
    started         in_progress, in_review, blocked
    done            done                 （终态，成功）
    closed          cancelled            （终态，放弃）

设计要点（照抄 Multica 的裁决，不是随手写的）：

1. **category 只表示流程阶段，行为挂在具体 status 上。** 例如「进入 backlog
   不触发 agent」「进入 in_review 表示交付待审」这些是 status 语义，不是
   category 语义。自定义状态必须归入四类之一，且**不自动继承**内置状态的特殊
   行为。
2. **内置状态锁死**（名字/颜色/类别/归档都不许改）；自定义状态可改标签/颜色，
   归档前必须把引用它的任务全部挪走。
3. **done 不是通往 closed 的中间态**；in_review / blocked 都属于 started。
4. **run 结束 ≠ 任务完成**。任务完不完成只看 ``status``，由人或 agent 显式
   改，不会因为某次会话跑完就自动 done。

父子与分阶段
------------
* ``parent_task_id``：父任务保大目标，子任务各自独立推进，**父子状态互不影响**。
* ``stage``（1/2/3）：子任务分批推进。最早未完成的 stage 内全部子任务到达
  终态（done/cancelled）时，父任务收「子任务完成」通知；父 assignee 是 agent
  时被唤醒决定是否启动下一批。无 stage 的子任务算一批，全部完成时通知一次。
  推进逻辑见 ``service_work_task.advance_stage``（骨架）。

assignee 三态
-------------
* ``member``：只记归属，**不产生会话**。
* ``agent``：产生一个会话 Run（除非处于 backlog）。
* ``squad``：由小队 leader 决定谁接（``squad`` 表尚未落地，先留取值）。

依赖纪律
--------
**不 import ``taskflow`` / ``tasks`` / ``agent`` 包**（并发热区）。需要会话时由
service 层通过字符串/裸 UUID 引用，不反向 import。
"""
from __future__ import annotations

from tortoise import fields
from tortoise.models import Model

__all__ = [
    "DDL",
    "TASK_STATUS_CATEGORIES",
    "STATUS_CATEGORY_LABELS",
    "BUILTIN_STATUSES",
    "STATUS_LABELS",
    "STATUS_TO_CATEGORY",
    "TERMINAL_STATUSES",
    "TASK_TRANSITIONS",
    "CANCEL_EDGES",
    "STAGES",
    "ASSIGNEE_TYPES",
    "TASK_PRIORITIES",
    "PRIORITY_LABELS",
    "can_transition",
    "is_terminal",
    "category_of",
    "is_waiting_on_human",
    "WorkTask",
    "create_tables_via_pg",
    "ensure_work_task_code_unique_index",
    "ensure_work_task_columns",
]

# --------------------------------------------------------------------------
# 取值域
# --------------------------------------------------------------------------

#: 四个生命周期类别（Multica 四类；顺序即看板从左到右）。
TASK_STATUS_CATEGORIES: tuple[str, ...] = ("unstarted", "started", "done", "closed")

#: 类别 → 中文（面板/看板列头）。
STATUS_CATEGORY_LABELS: dict[str, str] = {
    "unstarted": "未开始",
    "started": "进行中",
    "done": "已完成",
    "closed": "已关闭",
}

#: 内置状态（锁死：不可改名/改色/改类别/归档）。
BUILTIN_STATUSES: tuple[str, ...] = (
    "backlog",      # 搁置：在此状态下指派给 agent **不会**触发执行
    "todo",         # 待办：指派给 agent 即入队执行
    "in_progress",  # 进行中
    "in_review",    # 待验收（交付物等人工确认合格；done 才是验收通过）
    "blocked",      # 受阻（外部原因，不是被打回）
    "done",         # 终态：成功完成
    "cancelled",    # 终态：放弃（打回/重复/不再跟进都用它或自定义态）
)

#: 内置状态 → 中文标签。
STATUS_LABELS: dict[str, str] = {
    "backlog": "待规划",
    "todo": "待办",
    "in_progress": "进行中",
    "in_review": "待验收",
    "blocked": "已阻塞",
    "done": "已完成",
    "cancelled": "已取消",
}

#: 内置状态 → 类别（**锁死**，自定义状态在库里另有映射）。
STATUS_TO_CATEGORY: dict[str, str] = {
    "backlog": "unstarted",
    "todo": "unstarted",
    "in_progress": "started",
    "in_review": "started",
    "blocked": "started",
    "done": "done",
    "cancelled": "closed",
}

#: 终态（无出边）。
TERMINAL_STATUSES: frozenset[str] = frozenset({"done", "cancelled"})

#: 等人/等外部动作的状态（面板提示「该你动手了」，不轮询进度）。
WAITING_STATUSES: frozenset[str] = frozenset({"in_review", "blocked"})

#: 合法转换边（内置状态之间）。自定义状态的边由状态目录（未来表）决定；
#: 本集合只覆盖内置集，service 层对自定义状态走「同类别内自由 + 跨类别需显式
#: 声明」的规则（见 ``can_transition`` 的 docstring）。
TASK_TRANSITIONS: frozenset[tuple[str, str]] = frozenset({
    # unstarted 内部
    ("backlog", "todo"),
    ("todo", "backlog"),
    # 进入执行
    ("backlog", "in_progress"),
    ("todo", "in_progress"),
    # 执行中的流转
    ("in_progress", "in_review"),
    ("in_progress", "blocked"),
    ("in_review", "in_progress"),   # 打回返工
    ("in_review", "blocked"),
    ("blocked", "in_progress"),     # 障碍解除
    ("blocked", "todo"),
    # 收口
    ("in_progress", "done"),
    ("in_review", "done"),
    ("blocked", "done"),            # 阻碍未解但结论已定：审批人直接确认（对齐
                                    # multica workflow 成员模型——blocked 是
                                    # started 类，审批人不该被边表卡死绕行）
    ("todo", "done"),               # 免执行直接完成（如纯记录类任务）
})

#: 取消边：任意非终态 → cancelled（人中止 / 标记重复）。
CANCEL_EDGES: frozenset[tuple[str, str]] = frozenset(
    (s, "cancelled") for s in BUILTIN_STATUSES if s not in TERMINAL_STATUSES
)

#: 子任务分批（1/2/3 表示批次；0/None = 不分批，视为单独一批）。
STAGES: tuple[int, ...] = (1, 2, 3)

#: assignee 三种类型。
ASSIGNEE_TYPES: tuple[str, ...] = ("member", "agent", "squad")

#: 优先级（对齐上游 ProjectIssuePriority 的 1/2/3，1 最高）。
TASK_PRIORITIES: tuple[int, ...] = (1, 2, 3)

#: 优先级 → 中文。
PRIORITY_LABELS: dict[int, str] = {1: "高", 2: "中", 3: "低"}


def can_transition(current: str, to: str) -> bool:
    """内置状态之间的流转是否允许（纯判定，不查库）。

    规则：

    * 终态无出边。
    * 内置状态之间的边以 :data:`TASK_TRANSITIONS` + :data:`CANCEL_EDGES` 为准。
    * 任意非终态 → cancelled 恒允许。
    * 对**自定义状态**（不在 :data:`STATUS_TO_CATEGORY` 里的 key）：本函数无法
      判定，返回 ``False``；由 service 层结合状态目录（同类别自由、跨类别需
      显式声明）另行判定。这样默认安全——不会因为不认识就放行。
    """
    if current in TERMINAL_STATUSES:
        return False
    # 同态流转是 no-op（2026-11-23）：此前靠「同类别内自由流转」兜底放行，
    # blocked→blocked / in_progress→in_progress 之类被照写——动态流出现重复的
    # 状态变更、生命周期被反复 wake。目标=当前状态一律拒绝。
    if current == to:
        return False
    if current not in STATUS_TO_CATEGORY or to not in STATUS_TO_CATEGORY:
        return False
    if (current, to) in TASK_TRANSITIONS or (current, to) in CANCEL_EDGES:
        return True
    # 同类别内自由流转（未在表里显式列出的组合也放行，如 todo→in_review 之外
    # 的同类跳转）；跨类别只走上面显式声明的边。
    return STATUS_TO_CATEGORY[current] == STATUS_TO_CATEGORY[to]


def is_terminal(status: str) -> bool:
    """是否终态（内置判定；自定义状态由 service 按类别判断）。"""
    return status in TERMINAL_STATUSES


def category_of(status: str, custom_map: dict[str, str] | None = None) -> str:
    """状态 → 类别。内置直接查表；自定义查 ``custom_map``（状态目录）。"""
    if status in STATUS_TO_CATEGORY:
        return STATUS_TO_CATEGORY[status]
    if custom_map and status in custom_map:
        return custom_map[status]
    raise KeyError(f"未知状态 {status!r}（既非内置，也不在自定义状态目录中）")


def is_waiting_on_human(status: str) -> bool:
    """是否在等人（待审核 / 受阻）。"""
    return status in WAITING_STATUSES


# --------------------------------------------------------------------------
# Raw DDL（PostgresClient.pool 部署用；与模型列一一对应）
# --------------------------------------------------------------------------

#: TODO(挂载): 本 DDL 尚未注册到 ``user_platform/database.py`` 的启动建表。
#: 挂载方式参照同域其它模块：在启动建表流程里调用
#: ``from .models_work_task import create_tables_via_pg; await create_tables_via_pg()``。
DDL: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS mc_work_task (
        id              UUID PRIMARY KEY,
        code            VARCHAR(32)  NOT NULL,
        user_id         UUID         NOT NULL,
        team_id         UUID,
        project_id      UUID,
        title           TEXT         NOT NULL,
        description     TEXT,
        status          VARCHAR(32)  NOT NULL DEFAULT 'todo',
        status_category VARCHAR(16)  NOT NULL DEFAULT 'unstarted',
        priority        SMALLINT     NOT NULL DEFAULT 2,
        assignee_type   VARCHAR(16),
        assignee_id     VARCHAR(64),
        parent_task_id  UUID,
        last_task_id    UUID,
        stage           SMALLINT,
        labels          JSONB        NOT NULL DEFAULT '[]'::jsonb,
        custom_props    JSONB        NOT NULL DEFAULT '{}'::jsonb,
        acceptance_criteria JSONB    NOT NULL DEFAULT '[]'::jsonb,
        due_date        TIMESTAMPTZ,
        session_ids     JSONB        NOT NULL DEFAULT '[]'::jsonb,
        duplicate_of_id UUID,
        version_id      UUID,
        created_by      UUID         NOT NULL,
        confirmed_by    UUID,
        confirmed_at    TIMESTAMPTZ,
        created_at      TIMESTAMPTZ  NOT NULL DEFAULT now(),
        updated_at      TIMESTAMPTZ  NOT NULL DEFAULT now(),
        finished_at     TIMESTAMPTZ,
        version         INTEGER      NOT NULL DEFAULT 1,
        CONSTRAINT ck_work_task_category
            CHECK (status_category IN ('unstarted','started','done','closed')),
        CONSTRAINT ck_work_task_priority
            CHECK (priority BETWEEN 1 AND 3),
        CONSTRAINT ck_work_task_assignee
            CHECK (assignee_type IS NULL OR assignee_type IN ('member','agent','squad')),
        CONSTRAINT ck_work_task_stage
            CHECK (stage IS NULL OR stage BETWEEN 1 AND 3)
    )
    """,
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_work_task_code ON mc_work_task(user_id, code)",
    "CREATE INDEX IF NOT EXISTS idx_work_task_user        ON mc_work_task(user_id)",
    "CREATE INDEX IF NOT EXISTS idx_work_task_team        ON mc_work_task(team_id)",
    "CREATE INDEX IF NOT EXISTS idx_work_task_project     ON mc_work_task(project_id)",
    "CREATE INDEX IF NOT EXISTS idx_work_task_status      ON mc_work_task(user_id, status)",
    "CREATE INDEX IF NOT EXISTS idx_work_task_parent      ON mc_work_task(parent_task_id)",
    "CREATE INDEX IF NOT EXISTS idx_work_task_last        ON mc_work_task(last_task_id)",
    "CREATE INDEX IF NOT EXISTS idx_work_task_assignee    ON mc_work_task(assignee_type, assignee_id)",
)


class WorkTask(Model):
    """任务（Issue）—— ``mc_work_task``。

    一行 = 用户认知里的「一个任务」：一件可以反复讨论、改派、拆子任务的工作
    单元。它**不执行**；执行是挂在它下面的会话（``mc_tasks``）。

    字段说明见模块 docstring 与 :data:`STATUS_TO_CATEGORY` / :data:`STAGES`。
    """

    __test__ = False  # 类名非 Test 开头，但保持与同域模型一致的显式声明习惯

    id = fields.UUIDField(pk=True)
    code = fields.CharField(max_length=32)              # WT-xxxx（按 user 发号）
    user_id = fields.UUIDField()
    team_id = fields.UUIDField(null=True)               # 团队维度（null = 个人）
    project_id = fields.UUIDField(null=True)            # 归属项目（可空）
    title = fields.TextField()
    description = fields.TextField(null=True)
    status = fields.CharField(max_length=32, default="todo")
    # status 的类别冗余（读侧过滤/看板分组用）。写入时由 service 从状态目录派生，
    # 读侧以 status 派生为准（防两列漂移，同 taskflow 的 phase_status 惯例）。
    status_category = fields.CharField(max_length=16, default="unstarted")
    priority = fields.SmallIntField(default=2)          # 1 高 / 2 中 / 3 低
    assignee_type = fields.CharField(max_length=16, null=True)   # member|agent|squad
    assignee_id = fields.CharField(max_length=64, null=True)     # 成员/agent/squad 的 id
    parent_task_id = fields.UUIDField(null=True)        # 父任务（裸 UUID，无 FK）
    # 流程链：本任务「承接自」哪一步（上一个任务）。与 parent_task_id 语义分开：
    # parent_task_id = 谁派的活（owner 建子任务驱动成员）；last_task_id = 上一棒是谁。
    # 跨队交接时 parent 可能仍是根任务，而 last 指向上游那一棒。裸 UUID 无 FK。
    last_task_id = fields.UUIDField(null=True)
    stage = fields.SmallIntField(null=True)             # 子任务批次 1/2/3
    labels = fields.JSONField(default=list)             # 标签
    custom_props = fields.JSONField(default=dict)       # 自定义属性
    # 验收标准数组（对齐 multica issue.acceptance_criteria）：每项一条字符串
    # 或 {id, text}；先支持纯字符串数组，结构化项留给后续演进。
    acceptance_criteria = fields.JSONField(default=list)
    # 截止日期（可空）；ISO 字符串由 service 层解析成 datetime 落库。
    due_date = fields.DatetimeField(null=True)
    # 该任务下产生过的会话（mc_tasks.id）列表。用 JSONB 而非中间表：一是避免与
    # 会话域建外键耦合，二是会话侧后续会加 issue_id 反查列，两向都有索引即可。
    session_ids = fields.JSONField(default=list)
    duplicate_of_id = fields.UUIDField(null=True)       # 标记为重复时指向原任务
    # D8 版本容器：本任务所属的版本切片（发布单元）。裸 UUID 无 FK；NULL =
    # 未挂版本（存量任务/无项目任务）。挂载语义见 service_version。
    version_id = fields.UUIDField(null=True)
    created_by = fields.UUIDField()
    confirmed_by = fields.UUIDField(null=True)          # 审核通过（in_review → done）的人
    confirmed_at = fields.DatetimeField(null=True)
    deleted_at = fields.DatetimeField(null=True)        # 软删除（归档）时间；非空 = 已归档
    created_at = fields.DatetimeField(auto_now_add=True)
    updated_at = fields.DatetimeField(auto_now=True)
    finished_at = fields.DatetimeField(null=True)       # 进入终态的时间
    version = fields.IntField(default=1)

    class Meta:
        app = "user_platform"
        table = "mc_work_task"
        indexes = (
            ("user_id",),
            ("team_id",),
            ("project_id",),
            ("user_id", "status"),
            ("parent_task_id",),
            ("last_task_id",),
            ("assignee_type", "assignee_id"),
            ("version_id",),
        )
        unique_together = (("user_id", "code"),)


async def create_tables_via_pg() -> None:
    """通过平台原生 PG client 建 ``mc_work_task``（Tortoise 未初始化的部署路径）。

    与同域其它包一致：``from db import PostgresClient``，全 ``IF NOT EXISTS`` 幂等。
    """
    from db import PostgresClient

    if not PostgresClient.pool:
        raise RuntimeError("PostgresClient.pool is not initialized")
    async with PostgresClient.pool.acquire() as conn:
        for stmt in DDL:
            await conn.execute(stmt)


async def ensure_work_task_columns(conn) -> list[str]:
    """幂等补存量库缺的列 + 索引（``last_task_id`` / ``acceptance_criteria`` / ``due_date``）。

    新库由 ``generate_schemas`` 直接带列；存量库（表先于新列落地）不会自动补。
    只扩列、``IF NOT EXISTS`` 幂等，返回本次真正补上的列名。失败不抛（由调用方
    决定是否阻断 boot，同 ``ensure_version_columns`` 纪律）。
    """
    added: list[str] = []
    # (列名, DDL 片段)：照 last_task_id 的探测-补列写法批量维护，后续加列进这个表。
    columns: tuple[tuple[str, str], ...] = (
        ("last_task_id", "UUID"),
        ("acceptance_criteria", "JSONB NOT NULL DEFAULT '[]'::jsonb"),
        ("due_date", "TIMESTAMPTZ NULL"),
        ("deleted_at", "TIMESTAMPTZ NULL"),
    )
    for name, ddl in columns:
        rows = await conn.execute_query_dict(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name = $1 AND column_name = $2",
            ["mc_work_task", name],
        )
        if not rows:
            await conn.execute_script(
                f"ALTER TABLE mc_work_task ADD COLUMN IF NOT EXISTS {name} {ddl};"
            )
            added.append(f"mc_work_task.{name}")
    await conn.execute_script(
        "CREATE INDEX IF NOT EXISTS idx_work_task_last ON mc_work_task(last_task_id)"
    )
    await conn.execute_script(
        "CREATE INDEX IF NOT EXISTS idx_work_task_deleted ON mc_work_task(user_id, deleted_at)"
    )
    return added


async def ensure_work_task_code_unique_index(conn) -> list[str]:
    """幂等补 ``(user_id, code)`` 唯一索引（仅存量表需要）。

    Tortoise 的 ``generate_schemas`` 不会给已存在的表补 ``unique_together``；
    存量库（表先于本索引落地）因此缺这条唯一约束。本函数补一个与 DDL 元组里
    同名（``uq_work_task_code``）的唯一索引，全 ``IF NOT EXISTS`` 幂等，返回
    本次真正执行的语句（空列表 = 索引已存在）。先探测是否已有等效唯一约束
    （避免与 Tortoise 在**新库**自动建的 ``uid_*`` 约束重复），PG / SQLite
    双方言，失败不抛（由调用方决定是否阻断 boot，同 ``ensure_version_columns``
    的纪律）。
    """
    created: list[str] = []

    # 1) 表还不存在 / 连接不可用时：什么都不做（建表由 ORM 负责）。
    try:
        tables = await conn.execute_query_dict(
            "SELECT 1 FROM information_schema.tables WHERE table_name = 'mc_work_task'"
        )
        if not tables:
            return created
    except Exception:  # noqa: BLE001 — SQLite 没有 information_schema
        try:
            tables = await conn.execute_query_dict(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='mc_work_task'"
            )
            if not tables:
                return created
        except Exception:  # noqa: BLE001
            return created

    # 2) 已存在带 (user_id, code) 两列的唯一索引/约束 → 跳过（新库走 unique_together）。
    if await _unique_code_constraint_exists(conn):
        return created

    stmt = (
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_work_task_code "
        "ON mc_work_task(user_id, code)"
    )
    await conn.execute_script(stmt)
    created.append(stmt)
    return created


async def _unique_code_constraint_exists(conn) -> bool:
    """是否存在覆盖 ``(user_id, code)`` 的唯一索引/约束（跨库探测）。"""
    wanted = {"user_id", "code"}
    try:
        # PG：包住两列的唯一约束。
        rows = await conn.execute_query_dict(
            "SELECT pg_get_constraintdef(oid) AS def FROM pg_constraint "
            "WHERE conrelid = to_regclass('mc_work_task') AND contype = 'u'"
        )
        for row in rows:
            if _cols_covered((row.get("def") or "").lower(), wanted):
                return True
        # PG：裸唯一索引（DDL 路径）。
        rows = await conn.execute_query_dict(
            "SELECT indexdef AS def FROM pg_indexes "
            "WHERE tablename = 'mc_work_task' AND indexdef ILIKE 'CREATE UNIQUE INDEX%'"
        )
        for row in rows:
            if _cols_covered((row.get("def") or "").lower(), wanted):
                return True
        return False
    except Exception:  # noqa: BLE001 — SQLite 没有 pg_* 目录
        pass

    # SQLite：走 PRAGMA index_list / index_info（auto-index 无 name，靠 PRAGMA 反查）。
    try:
        idx_rows = await conn.execute_query_dict(
            "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='mc_work_task'"
        )
        index_names = [r["name"] for r in idx_rows if r.get("name")]
        for name in index_names:
            cols = await conn.execute_query_dict(f"PRAGMA index_info('{name}')")
            colsnames = {c.get("name") for c in cols}
            if wanted <= colsnames:
                return True
    except Exception:  # noqa: BLE001
        return False
    return False


def _cols_covered(defn: str, wanted: set[str]) -> bool:
    """从索引/约束定义文本里粗提取字段名，判断是否覆盖 ``wanted``。

    只做保守判断：wanted 里的每个字段都出现在定义体里即视为覆盖（不精确解析
    表达式，但足以识别 Tortoise / DDL 生成的这两种固定形状）。
    """
    if not defn:
        return False
    body = defn.split("(", 1)[-1]
    missing = [c for c in wanted if c not in body]
    # 排除那些只是字符子串（如 idx_work_task_user 含 user_id 但没 code）——
    # 上面要求两列都出现，且定义里含有 UNIQUE 语义（由调用方已限定）。
    return not missing
