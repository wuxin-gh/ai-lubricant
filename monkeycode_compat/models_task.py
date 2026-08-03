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
* CliName:     codex | claude | opencode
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
    # Provider-defined editor mode id. Empty means the editor's own default;
    # unlike TaskType this is deliberately not an enum (custom editor agents are
    # discoverable at runtime and may introduce arbitrary ids).
    mode = fields.CharField(max_length=128, null=True)
    mode_label = fields.CharField(max_length=255, null=True)
    mode_capability_snapshot = fields.JSONField(null=True)
    content = fields.TextField()
    title = fields.TextField(null=True)
    summary = fields.TextField(null=True)
    status = fields.CharField(max_length=32, default="pending")  # TaskStatus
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
