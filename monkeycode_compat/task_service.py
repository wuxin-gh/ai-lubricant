"""Task domain service (coding-agent 'conversation' unit).

Storage + orchestration weaving for the task surface. The VM/agent runtime
lives in the external ``agent-compose`` service; when that client is disabled
(the default), task creation still persists rows but does NOT start a VM — the
surface degrades to storage/read only and orchestration calls raise a clear
``AgentComposeDisabled`` error.

Multi-user isolation: every query is scoped by ``user_id``. Privileged callers
(admin/enterprise) may read across users via ``is_privileged``.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

from loguru import logger

from .agent_compose_client import AgentComposeDisabled, get_agent_compose_client
from .models_task import ProjectTask, Task, TaskUsageStat, TaskVirtualMachine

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
        "title": task.title,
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
        self, user_id: str, *, role: str | None = None, page: int = 1, page_size: int = 24
    ) -> TaskListResult:
        page = max(1, page)
        page_size = max(1, min(page_size, 200))
        query = Task.all() if self._is_privileged(role) else Task.filter(user_id=uuid.UUID(user_id))
        total = await query.count()
        rows = (
            await query.order_by("-created_at")
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
        return TaskListResult(
            total=total,
            page=page,
            page_size=page_size,
            rows=[_task_summary(row) for row in rows],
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
            content=content,
            status="pending",
            log_store=req.get("log_store") or None,
        )
        # ProjectTask binding (model/image/git/branch/cli). Stored regardless of
        # whether the VM is actually started.
        await ProjectTask.create(
            id=uuid.uuid4(),
            task_id=task.id,
            model_id=_maybe_uuid(req.get("model_id")) or uuid.UUID(int=0),
            image_id=_maybe_uuid(req.get("image_id")) or uuid.UUID(int=0),
            git_identity_id=_maybe_uuid(req.get("git_identity_id")),
            project_id=_maybe_uuid((req.get("extra") or {}).get("project_id")),
            issue_id=_maybe_uuid((req.get("extra") or {}).get("issue_id")),
            repo_url=(req.get("repo") or {}).get("repo_url") or None,
            branch=(req.get("repo") or {}).get("branch") or None,
            cli_name=req.get("cli_name") or "",
        )

        client = get_agent_compose_client()
        if not client.enabled:
            logger.info(
                "[monkeycode-compat] task {} created (storage only; agent-compose disabled)",
                task.id,
            )
            return _task_detail(task)

        try:
            vm = await client.create_vm(
                {
                    "user_id": user_id,
                    "task_id": str(task.id),
                    "host_id": req.get("host_id"),
                    "image_url": req.get("image_url"),
                    "cores": (req.get("resource") or {}).get("core"),
                    "memory": (req.get("resource") or {}).get("memory"),
                }
            )
            vm_id = str(vm.get("id") or "")
            if vm_id:
                await TaskVirtualMachine.create(
                    id=uuid.uuid4(), task_id=task.id, virtualmachine_id=vm_id
                )
            task.status = "processing"
            await task.save(update_fields=["status", "updated_at"])
        except AgentComposeDisabled:
            # Race: disabled between the check and the call. Keep as storage only.
            logger.info("[monkeycode-compat] task {} kept storage-only", task.id)
        except Exception:
            logger.exception("[monkeycode-compat] task {} orchestration failed", task.id)
            task.status = "error"
            await task.save(update_fields=["status", "updated_at"])
        return _task_detail(task)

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

    async def stop_task(self, user_id: str, task_id: str, *, role: str | None = None) -> bool:
        task = await self._owned_task(user_id, task_id, role)
        if task is None:
            return False
        client = get_agent_compose_client()
        if client.enabled:
            try:
                await client.stop_task(str(task.id))
            except Exception:
                logger.exception("[monkeycode-compat] stop_task orchestration failed")
        task.status = "finished"
        await task.save(update_fields=["status", "updated_at"])
        return True

    async def delete_task(self, user_id: str, task_id: str, *, role: str | None = None) -> bool:
        task = await self._owned_task(user_id, task_id, role)
        if task is None:
            return False
        await ProjectTask.filter(task_id=task.id).delete()
        await TaskVirtualMachine.filter(task_id=task.id).delete()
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
