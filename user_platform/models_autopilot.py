"""智能体自动化（Autopilot）—— 对标 multica autopilot 的「触发器 → 智能体干活」模型。

与既有「自动化 = 带触发器的工作流」（``agent_service_v2.workflow_*``，
``automation.*`` 方法面）**是两套东西**：

* 工作流自动化：触发器点火 → 跑一张图（节点逐个执行，脚本/分支全在图里）。
* 智能体自动化（本模块）：触发器点火 → 把一段**说明书（runbook）**交给一个
  智能体 —— ``create_issue`` 模式下创建一条任务（Issue）指派给该智能体，
  由既有的任务生命周期把人话交到它手上；``run_only`` 模式下直接给智能体起
  一轮会话。人只维护「它叫什么 / 让它干什么 / 谁干 / 什么时候干」。

三张表（对齐 multica ``autopilot`` / ``autopilot_trigger`` / ``autopilot_run``）：

* ``mc_autopilot``         —— 自动化本体（标题/说明书/指派/项目/模式/并发策略）。
* ``mc_autopilot_trigger`` —— 触发器（schedule cron / webhook token / api）。
* ``mc_autopilot_run``     —— 每次触发的运行记录（来源、状态、落出的任务/会话）。

归属轴：``user_id``（owner，与 mc_work_task 同口径）。项目可选（``project_id``）。
裸 UUID 关系无 FK（同任务域纪律），触发器/运行的级联删除在 service 层做。
"""
from __future__ import annotations

from tortoise import fields
from tortoise.models import Model

#: 自动化状态：active 正常调度 / paused 暂停（手动运行仍可用）。
AUTOPILOT_STATUSES: tuple[str, ...] = ("active", "paused", "archived")

#: 执行模式：
#: * create_issue —— 建一条任务指派给智能体（默认，multica 主路径）。
#: * run_only     —— 直接给智能体起一轮会话，不建任务（结果只留运行记录）。
AUTOPILOT_EXECUTION_MODES: tuple[str, ...] = ("create_issue", "run_only")

#: 并发策略（上一次运行还没收口时新触发怎么办）：
#: * skip    跳过（记一条 skipped 运行，不建任务）。
#: * queue   排队（记 pending，等上一次收口后由调度器补跑）。
#: * replace 替换（取消上一次的运行/任务，立刻跑新的）。
AUTOPILOT_CONCURRENCY_POLICIES: tuple[str, ...] = ("skip", "queue", "replace")

#: 触发器种类：schedule（cron 定时）/ webhook（URL + token）/ api（鉴权调用，
#: 与 webhook 同路由但走登录态；本版先落 schedule/webhook）。
AUTOPILOT_TRIGGER_KINDS: tuple[str, ...] = ("schedule", "webhook", "api")

#: 运行状态机：
#: pending → issue_created/running → completed/failed；并发策略/暂停时落 skipped。
AUTOPILOT_RUN_STATUSES: tuple[str, ...] = (
    "pending",
    "issue_created",
    "running",
    "skipped",
    "completed",
    "failed",
    "cancelled",
)

#: 视为「在途」的运行状态（并发判定 / 排队泵用）。
AUTOPILOT_ACTIVE_RUN_STATUSES: tuple[str, ...] = ("issue_created", "running")

#: 运行来源。
AUTOPILOT_RUN_SOURCES: tuple[str, ...] = ("schedule", "manual", "webhook", "api")

#: Raw DDL（PostgresClient-only 部署路径；Tortoise 建表为主，这里幂等补索引）。
#: 与模型列一一对应，``database.init_database`` 在 generate_schemas 之后执行。
DDL: tuple[str, ...] = (
    "CREATE INDEX IF NOT EXISTS idx_autopilot_user ON mc_autopilot(user_id)",
    "CREATE INDEX IF NOT EXISTS idx_autopilot_project ON mc_autopilot(project_id)",
    "CREATE INDEX IF NOT EXISTS idx_autopilot_trigger_ap ON mc_autopilot_trigger(autopilot_id)",
    "CREATE INDEX IF NOT EXISTS idx_autopilot_trigger_next ON mc_autopilot_trigger(next_run_at) "
    "WHERE enabled = TRUE AND kind = 'schedule'",
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_autopilot_webhook_token ON mc_autopilot_trigger(webhook_token) "
    "WHERE webhook_token IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS idx_autopilot_run_ap ON mc_autopilot_run(autopilot_id, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_autopilot_run_status ON mc_autopilot_run(autopilot_id, status)",
    "CREATE INDEX IF NOT EXISTS idx_autopilot_run_issue ON mc_autopilot_run(issue_id)",
)


class Autopilot(Model):
    """智能体自动化本体 —— ``mc_autopilot``。一行 = 人认知里的「一个自动化」。"""

    __test__ = False

    id = fields.UUIDField(pk=True)
    user_id = fields.UUIDField()                      # owner（与 mc_work_task 同口径）
    project_id = fields.UUIDField(null=True)          # 归属项目（可空）
    title = fields.TextField()
    # 说明书（runbook）：触发时原样交给智能体的话。multica 的 description。
    description = fields.TextField(null=True)
    assignee_type = fields.CharField(max_length=16, default="agent")   # agent|squad
    assignee_id = fields.CharField(max_length=64)                      # agent id（字符串）
    priority = fields.SmallIntField(default=2)        # 1 高 / 2 中 / 3 低（任务优先级）
    status = fields.CharField(max_length=16, default="active")         # active|paused|archived
    execution_mode = fields.CharField(max_length=16, default="create_issue")
    # 落出任务的标题模板，支持 {{date}} / {{datetime}} / {{title}} 占位；空则用标题。
    issue_title_template = fields.TextField(null=True)
    concurrency_policy = fields.CharField(max_length=16, default="skip")  # skip|queue|replace
    created_by = fields.UUIDField()
    last_run_at = fields.DatetimeField(null=True)
    created_at = fields.DatetimeField(auto_now_add=True)
    updated_at = fields.DatetimeField(auto_now=True)

    class Meta:
        app = "user_platform"
        table = "mc_autopilot"
        indexes = (
            ("user_id",),
            ("project_id",),
            ("user_id", "status"),
        )


class AutopilotTrigger(Model):
    """触发器 —— ``mc_autopilot_trigger``。一行 = 一种点火方式。"""

    __test__ = False

    id = fields.UUIDField(pk=True)
    autopilot_id = fields.UUIDField()
    kind = fields.CharField(max_length=16)            # schedule|webhook|api
    enabled = fields.BooleanField(default=True)
    cron_expression = fields.TextField(null=True)     # schedule 用（5 位 cron）
    timezone = fields.CharField(max_length=64, default="UTC")
    next_run_at = fields.DatetimeField(null=True)     # schedule 的下次点火（naive UTC）
    webhook_token = fields.CharField(max_length=64, null=True)   # webhook URL 令牌
    label = fields.TextField(null=True)
    last_fired_at = fields.DatetimeField(null=True)
    created_at = fields.DatetimeField(auto_now_add=True)
    updated_at = fields.DatetimeField(auto_now=True)

    class Meta:
        app = "user_platform"
        table = "mc_autopilot_trigger"
        indexes = (
            ("autopilot_id",),
            ("next_run_at",),
        )


class AutopilotRun(Model):
    """一次触发 —— ``mc_autopilot_run``。"""

    __test__ = False

    id = fields.UUIDField(pk=True)
    autopilot_id = fields.UUIDField()
    trigger_id = fields.UUIDField(null=True)
    source = fields.CharField(max_length=16)          # schedule|manual|webhook|api
    status = fields.CharField(max_length=16, default="pending")
    issue_id = fields.UUIDField(null=True)            # create_issue：落出的 mc_work_task.id
    session_id = fields.CharField(max_length=64, null=True)   # run_only：起的会话 id
    triggered_at = fields.DatetimeField(auto_now_add=True)
    completed_at = fields.DatetimeField(null=True)
    failure_reason = fields.TextField(null=True)
    trigger_payload = fields.JSONField(null=True)
    result = fields.JSONField(null=True)
    created_at = fields.DatetimeField(auto_now_add=True)

    class Meta:
        app = "user_platform"
        table = "mc_autopilot_run"
        indexes = (
            ("autopilot_id", "created_at"),
            ("autopilot_id", "status"),
            ("issue_id",),
        )
