"""Tortoise models for the task domain (``mc_*`` tables only).

These mirror the MonkeyCode ent schema for the coding-agent task surface so the
ported handlers behave identically. They are storage only: the VM/agent runtime
itself lives in the external ``agent-compose`` service and is not implemented
here. The task rows record orchestration metadata + attribution (``user_id``).

Enums (from MonkeyCode consts):
* TaskType:    develop | design | review
* TaskSubType: generate_docs | generate_requirement | generate_design |
               generate_tasklist | execute_task | pr_review | diagnose_bug |
               fix_bug
* TaskStatus:  pending | processing | error | finished
* CliName:     codex | claude | opencode | cursor
* TaskRole:    design | develop | diagnose | fix | manual

``Task.mode`` is intentionally NOT an enum: editor permission/approval modes are
discovered from the node's reported editor capabilities (custom editor agents
can introduce arbitrary ids), so validity is checked against the target node's
advertised mode set rather than a fixed list here.
"""
from __future__ import annotations

from tortoise import fields
from tortoise.models import Model


class Task(Model):
    """A coding-agent task = the 'conversation' unit of the platform.

    Message history is NOT stored here (it lives in the external log store on
    the MonkeyCode side); this row only holds orchestration metadata + summary.
    """

    id = fields.UUIDField(pk=True)
    user_id = fields.UUIDField()
    kind = fields.CharField(max_length=32)  # TaskType
    sub_type = fields.CharField(max_length=32, null=True)  # TaskSubType
    # Canonical task-owned execution identity. The task is the product work unit;
    # provider/runtime capabilities may still use "editor" terminology internally.
    provider = fields.CharField(max_length=32, default="claude")
    node_id = fields.CharField(max_length=128, null=True)
    node_session_id = fields.CharField(max_length=128, null=True)
    provider_thread_id = fields.CharField(max_length=512, null=True)
    workspace_key = fields.CharField(max_length=255, null=True, unique=True)
    # pending（未派发）→ dispatching（公开创建已受理、后台派发中；DTO 投影为
    # 「准备中 · 正在连接执行节点」）→ ready（runtime 已就绪）→ dispatch_failed。
    workspace_state = fields.CharField(max_length=32, default="pending")
    workspace_source_task_id = fields.CharField(max_length=255, null=True)
    workspace_metadata = fields.JSONField(null=True)
    # Which bring-up step the node last reported for this task, e.g.
    # ``workspace_prepare`` / ``git_clone`` / ``runtime_preflight`` /
    # ``runtime_start`` / ``running``. Empty until the first stage frame arrives.
    #
    # This is a *column*, not a config_snapshot key, because it is queried and
    # rendered on its own: the task list and detail page both need "is this task
    # still preparing, and where is it?" without loading and parsing a JSON blob,
    # and preparation must be distinguishable from a task that is genuinely
    # running a turn. ``status`` cannot carry it — status is the product-level
    # lifecycle (pending/processing/finished/error) and is what filters and the
    # recovery worker key on; overloading it with setup phases would change the
    # meaning of every existing query.
    runtime_stage = fields.CharField(max_length=32, default="")
    # Human-readable detail for the stage above (branch being cloned, or the
    # reason the step failed). Rendered verbatim, so the node redacts credentials
    # before sending it.
    runtime_stage_detail = fields.TextField(null=True)
    # False once a stage reports ok=false, so the UI can show the failing step
    # without re-deriving it from status + snapshot.
    runtime_stage_ok = fields.BooleanField(default=True)
    models_snapshot = fields.JSONField(null=True)
    config_snapshot = fields.JSONField(null=True)
    # Task-owned resource snapshots. These are the authoritative base config
    # for create, restart, and runtime hot-resync; secrets are never rendered
    # back through task DTOs.
    mcp_config = fields.JSONField(default=list)
    skill_config = fields.JSONField(default=list)
    plugin_config = fields.JSONField(default=list)
    # Per-task overlays (currently issue-workflow MCP) survive base updates.
    mcp_overlay_json = fields.JSONField(default=list)
    environment_snapshot = fields.JSONField(null=True)
    # Task-owned MCP principal. The principal itself remains a normal mcp_users row;
    # this foreign key is owned by the task side, not the MCP module.
    mcp_user_id = fields.IntField(null=True)
    api_key_id = fields.IntField(null=True)
    parent_api_key_id = fields.IntField(null=True)
    usage_limit = fields.JSONField(null=True)
    expires_at = fields.DatetimeField(null=True)
    expected_client_id = fields.CharField(max_length=512, null=True)
    bootstrap_content_hash = fields.CharField(max_length=128, null=True)
    first_request_seen = fields.BooleanField(default=False)
    first_request_id = fields.TextField(null=True)
    bootstrap_consumed = fields.BooleanField(default=False)
    last_request_at = fields.DatetimeField(null=True)
    deleted_at = fields.DatetimeField(null=True)
    source_editor_id = fields.CharField(max_length=255, null=True)
    source_editor_session_id = fields.CharField(max_length=255, null=True)
    # Provider-defined permission/approval mode.
    mode = fields.CharField(max_length=128, null=True)
    mode_label = fields.CharField(max_length=255, null=True)
    mode_capability_snapshot = fields.JSONField(null=True)
    content = fields.TextField()
    title = fields.TextField(null=True)
    summary = fields.TextField(null=True)
    status = fields.CharField(max_length=32, default="pending")
    log_store = fields.CharField(max_length=32, null=True)
    created_at = fields.DatetimeField(auto_now_add=True)
    last_active_at = fields.DatetimeField(auto_now_add=True)
    updated_at = fields.DatetimeField(auto_now=True)
    completed_at = fields.DatetimeField(null=True)

    class Meta:
        table = "mc_tasks"
        indexes = (("user_id",), ("status",), ("created_at",))


class ProjectTask(Model):
    """Binding of a task to a project/model/image/git/branch/cli."""

    id = fields.UUIDField(pk=True)
    task_id = fields.UUIDField()
    model_id = fields.UUIDField()
    image_id = fields.UUIDField()
    git_identity_id = fields.UUIDField(null=True)
    project_id = fields.UUIDField(null=True)
    issue_id = fields.UUIDField(null=True)
    # design | develop | diagnose | fix | manual —— which slot in the issue
    # workflow this task fills. Null for tasks created outside that flow.
    task_role = fields.CharField(max_length=32, null=True)
    repo_url = fields.TextField(null=True)
    repo_filename = fields.TextField(null=True)
    branch = fields.TextField(null=True)
    cli_name = fields.CharField(max_length=32, default="")  # CliName
    created_at = fields.DatetimeField(auto_now_add=True)

    class Meta:
        table = "mc_project_tasks"
        indexes = (("task_id",), ("project_id",))


class TaskModelSwitch(Model):
    """Record of switching model mid-task (running switch)."""

    id = fields.UUIDField(pk=True)
    task_id = fields.UUIDField()
    user_id = fields.UUIDField()
    from_model_id = fields.UUIDField(null=True)
    to_model_id = fields.UUIDField()
    request_id = fields.TextField(default="")
    load_session = fields.BooleanField(default=True)
    success = fields.BooleanField(null=True)
    message = fields.TextField(default="")
    session_id = fields.TextField(default="")
    created_at = fields.DatetimeField(auto_now_add=True)
    updated_at = fields.DatetimeField(auto_now=True)

    class Meta:
        table = "mc_task_model_switches"
        indexes = (("task_id", "created_at"), ("user_id", "created_at"))


class TaskUsageStat(Model):
    """Per-task token usage accounting (captured by the model gateway)."""

    id = fields.UUIDField(pk=True)
    task_id = fields.UUIDField()
    user_id = fields.UUIDField()
    model = fields.CharField(max_length=255, default="")
    input_tokens = fields.BigIntField(default=0)
    output_tokens = fields.BigIntField(default=0)
    total_tokens = fields.BigIntField(default=0)
    created_at = fields.DatetimeField(auto_now_add=True)

    class Meta:
        table = "mc_task_usage_stats"
        indexes = (("task_id",), ("user_id",))


class TaskEvent(Model):
    """Persisted agent event for a task (conversation replay + message state).

    The live SSE stream is fire-and-forget; this row is the durable record so a
    client can paginate history on reconnect. Agent conversation items are
    written by node_server's choke point, transport conditions by the gateway,
    and user_input rows (with their end-to-end delivery state) by the gateway's
    send path. Raw stdout deltas are not stored, to keep the table bounded.
    """

    id = fields.UUIDField(pk=True)
    task_id = fields.UUIDField()
    seq = fields.BigIntField()  # monotonic per-task sequence for cursor paging
    kind = fields.CharField(max_length=32)  # output | structured | result | error
    event_type = fields.CharField(max_length=64, default="")
    payload = fields.JSONField(null=True)
    created_at = fields.DatetimeField(auto_now_add=True)
    # 消息投递协议：client_message_id 是发送端生成的端到端幂等键，贯穿
    # 网关 → node_server → 节点 → runtime；delivery_status 记录投递状态机
    # pending → received → running → completed/cancelled/failed。仅 user_input
    # 事件携带；旧行与其它事件两列为 NULL，回放按已完成处理。
    client_message_id = fields.CharField(max_length=64, null=True)
    delivery_status = fields.CharField(max_length=16, null=True)
    # Logical message id stays stable across retries; delivery_attempt increments
    # only when a failed/cancelled turn is explicitly retried. Node/runtime
    # dedupe on (client_message_id, delivery_attempt), so transport replays do
    # not execute twice while a real retry still can.
    delivery_attempt = fields.IntField(default=1)
    received_at = fields.DatetimeField(null=True)
    started_at = fields.DatetimeField(null=True)
    completed_at = fields.DatetimeField(null=True)
    failure_reason = fields.TextField(null=True)

    class Meta:
        table = "mc_task_events"
        indexes = (("task_id", "seq"),)


class TaskVirtualMachine(Model):
    """Task <-> VM association (VM lifecycle owned by agent-compose)."""

    id = fields.UUIDField(pk=True)
    task_id = fields.UUIDField()
    virtualmachine_id = fields.CharField(max_length=64)
    created_at = fields.DatetimeField(auto_now_add=True)

    class Meta:
        table = "mc_task_virtual_machines"
        indexes = (("task_id",),)


class TaskNodeBinding(Model):
    """Exclusive binding of an agent-compose node to a single task.

    A node is a scarce, occupiable resource — unlike images, a user cannot
    freely pick any node; they select one from the nodes their group has been
    granted, and while a task holds it no other task may use it. Exclusivity is
    enforced by the ``node_id`` unique constraint (agent-compose itself does NOT
    enforce occupancy — it happily runs concurrent sessions on one node), so the
    single-column unique index is the lock: a ``get_or_create`` conflict means
    "already occupied". The row is created when a task grabs the node and deleted
    at every terminal exit (stop / delete / orchestration-error) to release it.

    ``group_id`` records which grant the occupation came through (ownership
    check); ``session_id`` is backfilled from the agent-compose dispatch reply.
    """

    id = fields.UUIDField(pk=True)
    task_id = fields.UUIDField()
    node_id = fields.CharField(max_length=128, unique=True)  # ← 独占核心：一节点一任务
    group_id = fields.UUIDField()
    user_id = fields.UUIDField()
    session_id = fields.CharField(max_length=128, null=True)  # dispatch 回填
    created_at = fields.DatetimeField(auto_now_add=True)

    class Meta:
        table = "mc_task_node_bindings"
        indexes = (("task_id",), ("group_id",))
