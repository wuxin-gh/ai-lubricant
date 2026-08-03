"""Task domain service (coding-agent 'conversation' unit).

Storage + orchestration weaving for the task surface. The standalone node
control process owns live NodeService state; this data service persists task
rows and dispatches sessions through :mod:`.node_client`. If the control
address/token is missing or the process is unavailable, dispatch raises
``NodeServerUnavailable`` and the task degrades to storage-only cleanly.

Multi-user isolation: every query is scoped by ``user_id``. Privileged callers
(admin/enterprise) may read across users via ``is_privileged``.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

from loguru import logger
from tortoise.exceptions import IntegrityError

from .models_task import ProjectTask, Task, TaskNodeBinding, TaskUsageStat, TaskVirtualMachine
from .node_client import NodeServerUnavailable, get_local_node_client
from .nodes_service import NodesServiceError, nodes_service

# cli_name → agent-compose session provider. The dispatch session REQUIRES a
# provider (the node rejects an empty one); map the C-side CLI choice onto the
# provider names the node understands, defaulting to claude.
_CLI_TO_PROVIDER = {
    "claude": "claude",
    "codex": "codex",
    "gemini": "gemini",
    "opencode": "opencode",
}
_DEFAULT_PROVIDER = "claude"

_PRIVILEGED_ROLES = {"admin", "enterprise"}


@dataclass
class TaskListResult:
    total: int
    page: int
    page_size: int
    rows: list[dict]


def _task_summary(task: Task) -> dict:
    return {
        "id": str(task.id),
        "user_id": str(task.user_id),
        "kind": task.kind,
        "sub_type": task.sub_type,
        "mode": task.mode,
        "mode_label": task.mode_label,
        "title": task.title,
        "content": task.content,
        "summary": task.summary,
        "status": task.status,
        "created_at": task.created_at.isoformat() if task.created_at else None,
        "last_active_at": task.last_active_at.isoformat() if task.last_active_at else None,
        "completed_at": task.completed_at.isoformat() if task.completed_at else None,
    }


def _task_detail(task: Task) -> dict:
    detail = _task_summary(task)
    detail["content"] = task.content
    detail["log_store"] = task.log_store
    return detail


class TaskService:
    """Task lifecycle: create/list/info/stop/cancel/delete/update."""

    def _is_privileged(self, role: str | None) -> bool:
        return (role or "") in _PRIVILEGED_ROLES

    async def list_tasks(
        self,
        user_id: str,
        *,
        role: str | None = None,
        page: int = 1,
        page_size: int = 24,
        project_id: str | None = None,
    ) -> TaskListResult:
        page = max(1, page)
        page_size = max(1, min(page_size, 200))
        query = Task.all() if self._is_privileged(role) else Task.filter(user_id=uuid.UUID(user_id))
        if project_id:
            try:
                pid = uuid.UUID(project_id)
            except (ValueError, TypeError):
                return TaskListResult(total=0, page=page, page_size=page_size, rows=[])
            # ProjectTask is the source of truth for project membership. Collapse
            # duplicate bindings before filtering so total and pagination cannot
            # count the same task more than once.
            task_ids = set(await ProjectTask.filter(project_id=pid).values_list("task_id", flat=True))
            if not task_ids:
                return TaskListResult(total=0, page=page, page_size=page_size, rows=[])
            query = query.filter(id__in=list(task_ids))
        total = await query.count()
        rows = (
            await query.order_by("-created_at")
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
        # Enrich the list in one query. The manager conversations page reuses
        # this task list as its project-conversation source and needs project_id
        # to open project detail. A task may have multiple historical bindings;
        # keep the first non-null project id deterministically.
        project_by_task: dict[uuid.UUID, uuid.UUID] = {}
        if rows:
            bindings = await ProjectTask.filter(task_id__in=[row.id for row in rows]).order_by("created_at")
            for binding in bindings:
                if binding.project_id and binding.task_id not in project_by_task:
                    project_by_task[binding.task_id] = binding.project_id
        summaries = []
        for row in rows:
            item = _task_summary(row)
            project = project_by_task.get(row.id)
            item["project_id"] = str(project) if project else None
            summaries.append(item)
        return TaskListResult(
            total=total,
            page=page,
            page_size=page_size,
            rows=summaries,
        )

    async def get_task(self, user_id: str, task_id: str, *, role: str | None = None) -> dict | None:
        try:
            tid = uuid.UUID(task_id)
        except (ValueError, TypeError):
            return None
        task = await Task.get_or_none(id=tid)
        if task is None:
            return None
        if not self._is_privileged(role) and str(task.user_id) != str(user_id):
            return None
        return _task_detail(task)

    async def create_task(self, user_id: str, req: dict) -> dict:
        """Persist a task; start a VM only when agent-compose is enabled.

        The row is created first so the task is always visible even if the
        external orchestrator is unavailable. Orchestration failures mark the
        task as ``error`` rather than losing the record.
        """
        content = (req.get("content") or "").strip()
        if not content:
            raise ValueError("content_required")

        task = await Task.create(
            id=uuid.uuid4(),
            user_id=uuid.UUID(user_id),
            kind=req.get("task_type") or "develop",
            sub_type=req.get("sub_type") or None,
            mode=(req.get("mode") or None),
            mode_label=(req.get("mode_label") or None),
            mode_capability_snapshot=req.get("mode_capability_snapshot") or None,
            content=content,
            status="pending",
            log_store=req.get("log_store") or None,
        )
        # ProjectTask binding (model/git/branch/cli). Stored regardless of
        # whether the session is actually dispatched. Image binding was removed:
        # the runtime is now a chosen node, not a server-defined image, so
        # ``image_id`` is written as the zero UUID for schema compatibility only.
        await ProjectTask.create(
            id=uuid.uuid4(),
            task_id=task.id,
            model_id=_maybe_uuid(req.get("model_id")) or uuid.UUID(int=0),
            image_id=uuid.UUID(int=0),
            git_identity_id=_maybe_uuid(req.get("git_identity_id")),
            project_id=_maybe_uuid((req.get("extra") or {}).get("project_id")),
            issue_id=_maybe_uuid((req.get("extra") or {}).get("issue_id")),
            task_role=(req.get("task_role") or None),
            repo_url=(req.get("repo") or {}).get("repo_url") or None,
            branch=(req.get("repo") or {}).get("branch") or None,
            cli_name=req.get("cli_name") or "",
        )

        client = get_local_node_client()
        if not client.enabled:
            logger.info(
                "[monkeycode-compat] task {} created (storage only; node server disabled)",
                task.id,
            )
            return _task_detail(task)

        # A node is required to dispatch. The node must be one the user's groups
        # were granted (anti-horizontal-access), and it must be free — nodes are
        # occupied exclusively (one task per node) by our own binding table,
        # since agent-compose itself does not enforce occupancy.
        node_id = (req.get("node_id") or "").strip()
        if not node_id:
            raise ValueError("node_required")
        binding_link = await nodes_service.user_can_use_node(user_id, node_id)
        if binding_link is None:
            raise ValueError("node_forbidden")

        # Claim the node exclusively. The DB-level unique(node_id) is the real
        # guard against the create-check race; a conflict means "already busy".
        try:
            occupation = await TaskNodeBinding.create(
                id=uuid.uuid4(),
                task_id=task.id,
                node_id=node_id,
                group_id=binding_link.group_id,
                user_id=uuid.UUID(user_id),
            )
        except IntegrityError as exc:
            raise ValueError("node_occupied") from exc

        try:
            session = self._build_session(req)
            await self._attach_issue_workflow_mcp(task, req, session)
            resp = await client.dispatch_session(node_id, session)
            if resp.get("accepted") is False:
                raise RuntimeError(resp.get("error") or "node rejected session")
            session_id = str(resp.get("sessionId") or resp.get("session_id") or "")
            if session_id:
                occupation.session_id = session_id
                await occupation.save(update_fields=["session_id"])
                # DispatchSession has no prompt slot; push the task content as the
                # first turn on the interactive session's stdin.
                try:
                    await client.send_session_input(session_id, "human_message", content)
                except Exception:
                    logger.exception(
                        "[monkeycode-compat] task {} initial input push failed", task.id
                    )
            task.status = "processing"
            await task.save(update_fields=["status", "updated_at"])
        except NodeServerUnavailable:
            # Race: node server switched off between the check and the call.
            # Release the occupation and keep the task storage-only.
            await TaskNodeBinding.filter(id=occupation.id).delete()
            logger.info("[monkeycode-compat] task {} kept storage-only", task.id)
        except Exception:
            logger.exception("[monkeycode-compat] task {} orchestration failed", task.id)
            await TaskNodeBinding.filter(id=occupation.id).delete()
            task.status = "error"
            await task.save(update_fields=["status", "updated_at"])
        return _task_detail(task)

    def _build_session(self, req: dict) -> dict:
        """Build the agent-compose CreateSession payload ("下发参数包").

        ``provider`` is required by the node (it rejects an empty one); it is
        derived from the C-side ``cli_name``. The session is ``interactive`` so
        the initial task content can be pushed as a ``human_message`` turn — the
        dispatch message itself has no prompt field. Repo url/branch map onto the
        node git spec; the node self-provisions the workspace (no files pushed).
        """
        provider = _CLI_TO_PROVIDER.get((req.get("cli_name") or "").strip().lower(), _DEFAULT_PROVIDER)
        session: dict[str, Any] = {"provider": provider, "interactive": True}
        mode = (req.get("mode") or "").strip()
        if mode:
            session["mode"] = mode
        model_id = req.get("model_id")
        if model_id:
            session["model"] = str(model_id)
        repo = req.get("repo") or {}
        repo_url = repo.get("repo_url")
        if repo_url:
            git: dict[str, Any] = {"url": repo_url}
            if repo.get("branch"):
                git["branch"] = repo["branch"]
            session["git"] = git
        return session

    async def _attach_issue_workflow_mcp(self, task: Task, req: dict, session: dict) -> None:
        """Attach the session-scoped issue workflow MCP to issue-backed tasks.

        The identity token is bound to exactly this task id. The MCP plugin
        derives ProjectTask.issue_id server-side; no issue id is supplied by the
        agent, preventing cross-issue writes.
        """
        issue_id = _maybe_uuid((req.get("extra") or {}).get("issue_id"))
        if issue_id is None:
            return
        try:
            import builtin_tool_store
            from monkeycode_compat.config import settings

            _row, token = await builtin_tool_store.issue_token(
                "agent", str(task.id), display_token=False
            )
        except Exception:
            logger.exception("[monkeycode-compat] issue-workflow token issuance failed")
            return
        base = (getattr(settings, "server_url", "") or "").rstrip("/")
        if not base:
            return
        entry = {
            "name": "issue-workflow",
            "type": "sse",
            "url": f"{base}/mcp/issue-workflow/sse?token={token}",
        }
        session.setdefault("mcps", []).append(entry)

    async def _owned_task(self, user_id: str, task_id: str, role: str | None) -> Task | None:
        try:
            tid = uuid.UUID(task_id)
        except (ValueError, TypeError):
            return None
        task = await Task.get_or_none(id=tid)
        if task is None:
            return None
        if not self._is_privileged(role) and str(task.user_id) != str(user_id):
            return None
        return task

    async def update_task(
        self, user_id: str, task_id: str, fields: dict, *, role: str | None = None
    ) -> bool:
        task = await self._owned_task(user_id, task_id, role)
        if task is None:
            return False
        changed: list[str] = []
        if "title" in fields:
            task.title = fields["title"]
            changed.append("title")
        if "summary" in fields:
            task.summary = fields["summary"]
            changed.append("summary")
        if not changed:
            return True
        changed.append("updated_at")
        await task.save(update_fields=changed)
        return True

    async def _release_node(self, task_id: uuid.UUID) -> None:
        """Free the node a task occupied (terminal-state hook).

        Deletes the daemon session first (best-effort) so the node stops the
        run, then drops the exclusive ``TaskNodeBinding`` row so the node is
        available to the next task. Safe to call when no binding exists.
        """
        binding = await TaskNodeBinding.get_or_none(task_id=task_id)
        if binding is None:
            return
        if binding.session_id:
            client = get_local_node_client()
            if client.enabled:
                try:
                    await client.delete_node_session(binding.session_id)
                except Exception:
                    logger.exception(
                        "[monkeycode-compat] task {} session delete failed", task_id
                    )
        await TaskNodeBinding.filter(id=binding.id).delete()

    async def stop_task(self, user_id: str, task_id: str, *, role: str | None = None) -> bool:
        task = await self._owned_task(user_id, task_id, role)
        if task is None:
            return False
        # Terminal state: release the exclusively-held node. Stopping the node's
        # session is the real "stop" (the old REST stop_task was a Go daemon
        # relic with no task_id dimension here); _release_node deletes the
        # session on the node and frees the exclusive binding.
        await self._release_node(task.id)
        task.status = "finished"
        await task.save(update_fields=["status", "updated_at"])
        return True

    async def delete_task(self, user_id: str, task_id: str, *, role: str | None = None) -> bool:
        task = await self._owned_task(user_id, task_id, role)
        if task is None:
            return False
        # Release the node before dropping task rows so its session is stopped.
        await self._release_node(task.id)
        await ProjectTask.filter(task_id=task.id).delete()
        await TaskVirtualMachine.filter(task_id=task.id).delete()
        await TaskNodeBinding.filter(task_id=task.id).delete()
        await task.delete()
        return True

    async def task_stats(self, user_id: str, task_id: str, *, role: str | None = None) -> dict:
        task = await self._owned_task(user_id, task_id, role)
        if task is None:
            return {}
        rows = await TaskUsageStat.filter(task_id=task.id)
        return {
            "input_tokens": sum(r.input_tokens for r in rows),
            "output_tokens": sum(r.output_tokens for r in rows),
            "total_tokens": sum(r.total_tokens for r in rows),
        }


def _maybe_uuid(value: Any) -> uuid.UUID | None:
    if not value:
        return None
    try:
        return uuid.UUID(str(value))
    except (ValueError, TypeError):
        return None


task_service = TaskService()
