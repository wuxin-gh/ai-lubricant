"""Session-scoped requirement/bug workflow MCP built-in.

The caller never supplies project_id/issue_id. The session identity token is
resolved to either a legacy task or an editor session; the server-side binding
is the only authority. This prevents an agent from changing another issue by
editing tool arguments.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any

import builtin_tool_store
from mcp_runtime.plugin_loader import PluginContext, PluginRegistrar, current_request_token
from user_platform.models_project import ProjectIssue, ProjectIssueComment
from user_platform.models_task import ProjectTask, Task
from user_platform.project_service import (
    IssueTransitionError,
    _issue_dict,
    _normalize_pending_items,
    _validate_transition,
)

_AGENT_STATUS_TARGETS = {
    "design": {"design_pending_confirmation"},
    "diagnose": {"reason_pending_confirmation"},
    "develop": {"completed"},
    "fix": {"fixed"},
    # manual（2026-11-20）：worktask 适配对象的默认 task_role（ProjectTask 无
    # task_role / editor session 未标角色时）。此前恒 "manual" 却不在映射里，
    # worktask.update_issue_status 一调必 PermissionError。目标集合与 worktask
    # 自己的状态机（models_work_task.TASK_TRANSITIONS）对齐：agent 只能推进
    # in_progress / in_review（交付待审）；done/cancelled 是人工收口，不对
    # agent 放行。
    "manual": {"in_progress", "in_review"},
}
_ROLE_FIELDS = {
    "design": {"design_document", "pending_items"},
    "diagnose": {"bug_reason", "pending_items"},
    "develop": {"resolution_note"},
    "fix": {"bug_reason", "resolution_note"},
}


async def _scope() -> tuple[Any, Any, ProjectIssue, str]:
    token = current_request_token.get().strip()
    resolved = await builtin_tool_store.resolve_token(token)
    if not resolved or resolved.get("kind") != "identity":
        raise PermissionError("issue-workflow requires a session identity token")
    token_row = resolved.get("token") or {}
    target_id = str(token_row.get("target_id") or "").strip()
    if not target_id:
        raise PermissionError("identity token is not bound to a task or editor session")

    # Current task flow: the identity token targets a Task UUID and the issue
    # binding lives in ProjectTask.
    try:
        tid = uuid.UUID(target_id)
    except (ValueError, TypeError):
        tid = None
    if tid is not None:
        task = await Task.get_or_none(id=tid)
        binding = await ProjectTask.get_or_none(task_id=tid)
        if task is not None and binding is not None and binding.issue_id is not None:
            issue = await ProjectIssue.get_or_none(id=binding.issue_id)
            if issue is not None:
                return task, binding, issue, (binding.task_role or "manual")
            # 统一任务改造后 issue_id 指向**工作任务**（mc_work_task，`/tasks/{id}`
            # 那一套）而非 mc_project_issues：会话由工作任务派发，issue_id 是任务
            # 本身。ProjectIssue 查不到时按工作任务适配一个同形对象——否则插件
            # 报 "identity token target is not linked to an issue"，智能体一调
            # get_issue_context 就 403（TASK-007 实证，16 条错误帧）。
            work_issue = await _worktask_as_issue(binding.issue_id)
            if work_issue is not None:
                return task, binding, work_issue, (binding.task_role or "manual")

    # Unified editor-session flow: only sessions created from「分配任务」carry
    # issue_id and receive this token/MCP. The session row is authoritative.
    from db import PostgresClient

    session = await PostgresClient.get_editor_session_by_id(target_id)
    if not session or not session.get("issue_id"):
        raise PermissionError("identity token target is not linked to an issue")
    # 工作任务 id 与 ProjectIssue 是两个域：editor 会话的 issue_id 同样可能指向
    # mc_work_task（统一任务后的「分配任务」）。顺序与上面任务分支一致——先按
    # ProjectIssue 查，查不到再按工作任务适配，否则编辑会话调用恒报
    # "linked issue no longer exists"（2026-11-20 修）。
    issue = await ProjectIssue.get_or_none(id=session["issue_id"])
    if issue is None:
        work_issue = await _worktask_as_issue(session["issue_id"])
        if work_issue is None:
            raise PermissionError("linked issue no longer exists")
        issue = work_issue
    actor = type("EditorSessionActor", (), {
        "id": target_id,
        "user_id": uuid.UUID(str(session["owner_user_id"])),
        "status": session.get("status"),
    })()
    return actor, session, issue, str(session.get("task_role") or "manual")


async def _worktask_as_issue(issue_id: Any) -> Any | None:
    """工作任务行 → 与 ``ProjectIssue`` 读写同形的适配对象（只读为主）。

    统一任务后，任务会话的 ``ProjectTask.issue_id`` 指向 ``mc_work_task``。插件
    全套逻辑（``_issue_dict`` / ``_update_content`` / ``_update_status`` /
    ``_add_note``）都按 ``ProjectIssue`` 列读写；这里给一个同属性形状的薄壳：
    只暴露插件真正用到的字段，读写都落在 ``mc_work_task`` 行上（``save`` 写回）。

    如实缺失的字段给安全默认（``requirement_document=None`` 等）——工作任务没有
    这些文档列，会话里读到空不会误导，写入则被忽略（字段不在白名单）。
    """
    try:
        from user_platform.models_work_task import WorkTask
    except Exception:  # noqa: BLE001 — 模型模块导入失败按「非工作任务」处理
        return None
    try:
        row = await WorkTask.get_or_none(id=uuid.UUID(str(issue_id)))
    except (ValueError, TypeError):
        return None
    if row is None:
        return None

    class _WorkTaskIssue:
        """把 mc_work_task 行投影成插件期望的 issue 形状。"""

        #: 适配标记：插件按此区分「工作任务」与 ProjectIssue（状态机 / 写入白名单
        #: 不同）。上层投影方法只暴露插件用到的列。
        is_worktask = True

        def __init__(self, w: Any) -> None:
            self._w = w
            self.id = w.id
            self.user_id = w.user_id
            self.project_id = w.project_id
            # 任务的「类型/角色」没有独立列：统一按 develop 处理（只会影响
            # _validate_transition 的目标集合与 _ROLE_FIELDS 白名单；实际情况
            # 以 ProjectTask.task_role 优先，见 _scope 的返回）。worktask 的
            # 状态推进**不走** ProjectIssue 的 _validate_transition（见
            # _update_status），这里只作形状占位。
            self.issue_type = "develop"
            self.status = w.status
            self.title = w.title
            self.summary = w.description
            # 工作任务没有这些文档列：给 None（读空不误导）。写入时字段不在
            # 可持久化白名单 → _update_content fail loud，不静默丢弃。
            self.requirement_document = None
            self.design_document = None
            self.bug_reason = None
            self.resolution_note = None
            self.pending_items = list((w.acceptance_criteria or []))
            self.assignee_id = None
            self.priority = w.priority
            self.tags = list(w.labels or [])
            self.created_at = w.created_at
            self.updated_at = w.updated_at
            self.closed_at = w.finished_at

        async def save(self, update_fields: Any = None) -> None:
            """把 ``status`` 写回 ``mc_work_task``（2026-11-23：补 version/updated_at
            + 落 status_changed 动态）。

            插件其它写字段（design_document / pending_items 等）是 ProjectIssue
            专属列，工作任务没有——**不静默丢弃**：``_update_content`` 在调用
            save 前按 :data:`_WORKTASK_PERSISTABLE_FIELDS` 校验，含不可持久化
            字段直接报错。``pending_items`` 单独映射到 ``acceptance_criteria``。
            """
            fields = set(update_fields or ())
            if "status" in fields and self._w.status != self.status:
                from datetime import datetime, timezone

                from user_platform.models_work_task import category_of

                prev_status = self._w.status
                self._w.status = self.status
                self._w.status_category = category_of(self._w.status)
                # QuerySet.update 绕过 auto_now → 必须显式带 updated_at；顺带 bump
                # version（与 WorkTaskService.transition 的乐观锁口径一致，否则其它
                # 路径拿着旧 version 的 CAS 会静默撞空）。
                await type(self._w).filter(id=self._w.id).update(
                    status=self._w.status,
                    status_category=self._w.status_category,
                    version=self._w.version + 1,
                    updated_at=datetime.now(timezone.utc),
                )
                self._w.version = self._w.version + 1
                # 动态：agent 用 issue-workflow 推进状态此前完全不落痕迹（无 reviews、
                # 无通知、动态空白）。落 status_changed，actor 尽力解析真实 agent。
                try:
                    from user_platform.agent_identity import current_agent_id
                    from user_platform.service_task_activity import record_activity

                    actor = await current_agent_id()
                    await record_activity(
                        task_id=self._w.id,
                        action="status_changed",
                        actor_type="agent" if actor else "system",
                        actor_id=str(actor) if actor else "",
                        details={"from": prev_status, "to": self._w.status, "reason": None},
                    )
                except Exception:  # noqa: BLE001 — 动态是增值路径
                    pass
            if "pending_items" in fields and self.pending_items != list(
                self._w.acceptance_criteria or []
            ):
                await type(self._w).filter(id=self._w.id).update(
                    acceptance_criteria=list(self.pending_items or [])
                )
                self._w.acceptance_criteria = list(self.pending_items or [])

    return _WorkTaskIssue(row)


async def _context(_args: dict, _ctx: PluginContext) -> dict:
    task, binding, issue, role = await _scope()
    comments = await ProjectIssueComment.filter(issue_id=issue.id).order_by("created_at")
    result = _issue_dict(issue)
    result.update({
        "current_task_id": str(task.id),
        "current_task_role": role,
        "comments": [
            {"id": str(c.id), "user_id": str(c.user_id), "comment": c.comment,
             # 带时区后缀：Tortoise use_tz=False 读回 naive UTC，裸 isoformat
             # 会让 agent/前端按本地时区理解，整体早 8 小时。
             "created_at": (
                 (c.created_at if c.created_at.tzinfo else c.created_at.replace(tzinfo=timezone.utc)).isoformat()
                 if isinstance(c.created_at, datetime) else None
             )}
            for c in comments
        ],
        "related_tasks": [],
    })
    return result


#: worktask 适配对象**可持久化**的字段（来自 update_issue_content 的入参键）：
#: pending_items 映射到 mc_work_task.acceptance_criteria；文档三列（design_document
#: / bug_reason / resolution_note）是 ProjectIssue 专属列，工作任务没有——传了
#: 直接报错（fail loud），错误文案指向 worktask.update。
_WORKTASK_PERSISTABLE_FIELDS = {"pending_items"}


async def _update_content(args: dict, _ctx: PluginContext) -> dict:
    task, _binding, issue, role = await _scope()
    is_worktask = bool(getattr(issue, "is_worktask", False))
    if is_worktask:
        # fail loud：工作任务没有文档列。把请求里不可持久化的字段点名报出来，
        # 而不是返回 ok:True 静默丢字段（智能体以为写成功了，任务页永远看不到）。
        dropped = [k for k in ("design_document", "bug_reason", "resolution_note") if k in args]
        if dropped:
            raise PermissionError(
                f"work task 不支持字段 {', '.join(dropped)}（这些是 ProjectIssue 文档列，"
                "工作任务没有对应存储）；如需修改任务正文/验收标准请改用 worktask.update"
            )
        # 唯一可持久化字段：pending_items（→ acceptance_criteria）。文档三列已
        # 在上面按 dropped 报错，不会走到写入分支。
        allowed = set(_WORKTASK_PERSISTABLE_FIELDS)
    else:
        allowed = _ROLE_FIELDS.get(role, set())
    changed: list[str] = []
    for field in ("design_document", "bug_reason", "resolution_note"):
        if field in args:
            if field not in allowed:
                raise PermissionError(f"task role {role} cannot update {field}")
            setattr(issue, field, str(args[field] or "").strip() or None)
            changed.append(field)
    if "pending_items" in args:
        if "pending_items" not in allowed:
            raise PermissionError(f"task role {role} cannot update pending_items")
        issue.pending_items = _normalize_pending_items(args["pending_items"])
        changed.append("pending_items")
    if changed:
        changed.append("updated_at")
        await issue.save(update_fields=changed)
    result: dict[str, Any] = {"ok": True, "task_id": str(task.id), "issue": _issue_dict(issue)}
    if is_worktask:
        # 透出持久化明细：调用方（智能体）能核对哪些字段真正落了库。
        persisted = [f for f in changed if f in _WORKTASK_PERSISTABLE_FIELDS]
        result["persisted_fields"] = persisted
        result["ignored_fields"] = [f for f in changed if f not in _WORKTASK_PERSISTABLE_FIELDS]
        result["note"] = "written to mc_work_task (pending_items → acceptance_criteria)"
    return result


async def _update_status(args: dict, _ctx: PluginContext) -> dict:
    task, _binding, issue, role = await _scope()
    target = str(args.get("status") or "").strip()
    if target not in _AGENT_STATUS_TARGETS.get(role, set()):
        raise PermissionError(f"task role {role} cannot advance issue to {target}")
    if getattr(issue, "is_worktask", False):
        # worktask 适配对象：走工作任务自己的状态机（models_work_task 的
        # TASK_TRANSITIONS / can_transition），不经过 ProjectIssue 的
        # _validate_transition——那是 requirement/bug 的状态机，"develop" 不在
        # 其 ISSUE_TRANSITIONS 里，worktask 一调必失败（2026-11-20 修）。
        # 终态/取消仍人工收口：目标集合（manual → in_progress/in_review）已在
        # 上面闸死；这里再挡终态出边（can_transition 终态恒 False，双保险）。
        from user_platform.models_work_task import can_transition as _wt_can

        if not _wt_can(str(issue.status), target):
            raise PermissionError(
                f"work task 状态机不允许 {issue.status} → {target}"
                f"（agent 只能推进 in_progress/in_review，收口需人工确认）"
            )
        issue.status = target
        await issue.save(update_fields=["status", "updated_at"])
        return {"ok": True, "task_id": str(task.id), "issue": _issue_dict(issue)}
    _validate_transition(issue.issue_type, issue.status, target)
    issue.status = target
    await issue.save(update_fields=["status", "updated_at"])
    return {"ok": True, "task_id": str(task.id), "issue": _issue_dict(issue)}


async def _add_note(args: dict, _ctx: PluginContext) -> dict:
    task, _binding, issue, _role = await _scope()
    comment = str(args.get("comment") or "").strip()
    if not comment:
        raise ValueError("comment is required")
    row = await ProjectIssueComment.create(
        id=uuid.uuid4(), user_id=task.user_id, issue_id=issue.id, comment=comment,
    )
    return {"ok": True, "comment_id": str(row.id), "task_id": str(task.id)}


def register(reg: PluginRegistrar) -> None:
    reg.tool(
        name="get_issue_context",
        description="Read the requirement/bug linked to the current task, including documents, pending items, notes and related tasks.",
        params={"type": "object", "properties": {}},
    )(_context)
    reg.tool(
        name="update_issue_content",
        description="Update workflow content allowed for this task role (design document, bug reason, pending items, or resolution note).",
        params={
            "type": "object",
            "properties": {
                "design_document": {"type": "string"},
                "bug_reason": {"type": "string"},
                "resolution_note": {"type": "string"},
                "pending_items": {"type": "array", "items": {}},
            },
        },
    )(_update_content)
    reg.tool(
        name="update_issue_status",
        description="Advance the linked issue to the single status permitted for the current task role. Confirmation statuses remain human-only.",
        params={
            "type": "object",
            "properties": {"status": {"type": "string"}},
            "required": ["status"],
        },
    )(_update_status)
    reg.tool(
        name="add_issue_note",
        description="Append a note to the requirement/bug linked to the current task.",
        params={
            "type": "object",
            "properties": {"comment": {"type": "string"}},
            "required": ["comment"],
        },
    )(_add_note)


def apply_config(_ctx: PluginContext) -> None:
    """No mutable config: authorization is derived per request from its token."""


__all__ = ["register", "apply_config"]
