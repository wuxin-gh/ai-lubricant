"""Project domain service (projects / issues / collaborators / comments).

Storage + access control for the project surface. Multi-user isolation is
enforced by ``user_id``: a project is accessible to its owner, to collaborators
(``mc_project_collaborators``), and to privileged (admin/enterprise) callers.
Write access on issues/comments additionally requires owner or read_write
collaborator role, mirroring the MonkeyCode contract.

This layer is storage only — it never touches the model request pipeline.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlparse

from loguru import logger

from . import git_clients
from .git_service import git_service
from .models import User
from .models_project import (
    Project,
    ProjectCollaborator,
    ProjectIssue,
    ProjectIssueComment,
)
from .models_task import ProjectTask, Task
from .task_service import task_service


def _domain_user(user: User) -> dict:
    """DomainUser shape for project creators (mirrors team_users_service).

    Kept local to avoid a cross-module dependency on a private helper in the
    team admin service; the field layout matches ``DomainUser`` so the manager
    project list renders creator name/email consistently.
    """
    return {
        "id": str(user.id),
        "name": user.name,
        "email": user.email,
        "avatar_url": user.avatar_url,
        "role": user.role,
        "status": user.status,
        "has_password": bool(user.password),
        "is_blocked": bool(user.is_blocked),
        "team": None,
        "identities": [],
    }


async def _enrich_project_rows(rows: list[dict]) -> list[dict]:
    """Attach creator + requirement/task counts to a page of project rows.

    Runs a fixed number of bulk queries over the current page's ids only (no
    N+1). Counts default to 0 when no rows match; creator is ``None`` when the
    owner is missing or soft-deleted. Mutates and returns the input list.
    """
    if not rows:
        return rows

    project_ids = [uuid.UUID(r["id"]) for r in rows if r.get("id")]
    owner_ids = [uuid.UUID(r["user_id"]) for r in rows if r.get("user_id")]

    creators: dict[str, dict] = {}
    if owner_ids:
        owner_rows = await User.filter(id__in=owner_ids, is_deleted=False)
        creators = {str(u.id): _domain_user(u) for u in owner_rows}

    # Requirement-only count: the manager "需求" column must not include bugs.
    requirement_counts: dict[str, int] = {}
    if project_ids:
        req_rows = await ProjectIssue.filter(
            project_id__in=project_ids, issue_type="requirement"
        ).values_list("project_id", flat=True)
        for pid in req_rows:
            requirement_counts[str(pid)] = requirement_counts.get(str(pid), 0) + 1

    # Task count via ProjectTask bindings (one row per task↔project link).
    task_counts: dict[str, int] = {}
    if project_ids:
        task_rows = await ProjectTask.filter(
            project_id__in=project_ids
        ).values_list("project_id", flat=True)
        for pid in task_rows:
            task_counts[str(pid)] = task_counts.get(str(pid), 0) + 1

    for row in rows:
        row["creator"] = creators.get(str(row["user_id"])) if row.get("user_id") else None
        row["issue_count"] = requirement_counts.get(str(row["id"]), 0)
        row["task_count"] = task_counts.get(str(row["id"]), 0)
    return rows

_PRIVILEGED_ROLES = {"admin", "enterprise"}
_WRITE_ROLES = {"read_write"}

ISSUE_TYPES = ("requirement", "bug")

# Terminal-ish states that close an issue out; used to stamp ``closed_at``.
_CLOSING_STATES = {"completed", "fixed", "closed"}

# Requirement and bug each run their own flow. Values are the states a given
# state may transition to; anything else is rejected by ``update_issue``.
# "已确认" transitions are intentionally reachable so a human can confirm, but
# the MCP tool layer restricts agents from performing them (see plan §6).
ISSUE_TRANSITIONS: dict[str, dict[str, set[str]]] = {
    "requirement": {
        "unassigned": {"designing", "developing", "closed"},
        "designing": {"design_pending_confirmation", "closed"},
        "design_pending_confirmation": {"design_confirmed", "designing", "closed"},
        "design_confirmed": {"developing", "closed"},
        "developing": {"completed", "closed"},
        "completed": {"closed"},
        "closed": set(),
    },
    "bug": {
        "unassigned": {"diagnosing", "fixing", "closed"},
        "diagnosing": {"reason_pending_confirmation", "closed"},
        "reason_pending_confirmation": {"reason_confirmed", "diagnosing", "closed"},
        "reason_confirmed": {"fixing", "closed"},
        "fixing": {"fixed", "closed"},
        "fixed": {"closed"},
        "closed": set(),
    },
}

_STATUS_LABELS = {
    "unassigned": "待分配",
    "designing": "设计中",
    "design_pending_confirmation": "设计文档待确认",
    "design_confirmed": "设计文档已确认",
    "developing": "开发中",
    "completed": "已完成",
    "diagnosing": "定位中",
    "reason_pending_confirmation": "原因待确认",
    "reason_confirmed": "原因已确认",
    "fixing": "修复中",
    "fixed": "已完成修复",
    "closed": "已关闭",
}


class IssueTransitionError(ValueError):
    """Raised when a status change is not allowed by the issue's state flow."""


# When a human clicks 分配 on an unassigned issue, we create a task and move the
# issue into its first active state. Keyed by issue type -> the (task_role,
# task_type, sub_type, active status) tuple to apply.
_ASSIGN_PLANS: dict[str, dict[str, dict[str, str]]] = {
    "requirement": {
        "analysis": {
            "task_role": "design",
            "task_type": "design",
            "sub_type": "generate_design",
            "status": "designing",
        },
        "fix": {
            "task_role": "develop",
            "task_type": "develop",
            "sub_type": "execute_task",
            "status": "developing",
        },
    },
    "bug": {
        "analysis": {
            "task_role": "diagnose",
            "task_type": "develop",
            "sub_type": "diagnose_bug",
            "status": "diagnosing",
        },
        "fix": {
            "task_role": "fix",
            "task_type": "develop",
            "sub_type": "fix_bug",
            "status": "fixing",
        },
    },
}

# After a design/reason has been confirmed by a human, this maps the confirmed
# state to the follow-up task to create and the active status to move into.
_FOLLOWUP_PLAN: dict[str, dict[str, dict[str, str]]] = {
    "requirement": {
        "design_confirmed": {
            "task_role": "develop",
            "task_type": "develop",
            "sub_type": "execute_task",
            "status": "developing",
        }
    },
    "bug": {
        "reason_confirmed": {
            "task_role": "fix",
            "task_type": "develop",
            "sub_type": "fix_bug",
            "status": "fixing",
        }
    },
}

# The pending-confirmation state each type sits in before a human confirms, and
# the confirmed state to move to. Confirmation is human-only; agents advance an
# issue INTO the pending state but must never confirm it themselves.
_CONFIRM_FLOW: dict[str, tuple[str, str]] = {
    "requirement": ("design_pending_confirmation", "design_confirmed"),
    "bug": ("reason_pending_confirmation", "reason_confirmed"),
}


def _normalize_issue_type(value: Any) -> str:
    kind = str(value or "").strip().lower()
    return kind if kind in ISSUE_TYPES else "requirement"


def _initial_status(issue_type: str) -> str:
    """Every new issue starts unassigned regardless of type."""
    return "unassigned"


def _validate_transition(issue_type: str, current: str, target: str) -> None:
    """Reject illegal status moves, naming both states in the user's language."""
    if current == target:
        return
    allowed = ISSUE_TRANSITIONS.get(issue_type, {}).get(current)
    if allowed is None:
        # Unknown current state (e.g. a row written before the state machine
        # landed). Let it move to any state this type declares so operators can
        # recover it rather than being stuck.
        if target in ISSUE_TRANSITIONS.get(issue_type, {}):
            return
        raise IssueTransitionError(
            f"未知状态「{current}」无法变更为「{_STATUS_LABELS.get(target, target)}」"
        )
    if target not in allowed:
        raise IssueTransitionError(
            f"当前状态「{_STATUS_LABELS.get(current, current)}」"
            f"不能直接变更为「{_STATUS_LABELS.get(target, target)}」"
        )


def _normalize_pending_items(value: Any) -> list[dict]:
    """Coerce pending items into a list of ``{id, content, status}`` dicts.

    Accepts a list of plain strings (convenience for callers/agents) or a list
    of dicts. Anything else yields an empty list rather than raising, so a bad
    payload cannot wedge an issue update.
    """
    if not isinstance(value, list):
        return []
    items: list[dict] = []
    for entry in value:
        if isinstance(entry, str):
            content = entry.strip()
            if content:
                items.append(
                    {"id": str(uuid.uuid4()), "content": content, "status": "pending"}
                )
            continue
        if not isinstance(entry, dict):
            continue
        content = str(entry.get("content") or "").strip()
        if not content:
            continue
        status = str(entry.get("status") or "pending").strip().lower()
        items.append(
            {
                "id": str(entry.get("id") or uuid.uuid4()),
                "content": content,
                "status": status if status in ("pending", "resolved") else "pending",
            }
        )
    return items


def _unix(dt: Any) -> int | None:
    """Convert a datetime to unix seconds (int), or None when absent.

    The team frontend (``Api.ts`` types + ``formatTime``/``dayjs.unix``) reads
    these fields as unix seconds, matching the rest of the team surface
    (``team_users_service`` / ``team_models_service``). Emitting ISO strings
    here would render as "Invalid Date".
    """
    if dt is None:
        return None
    return int(dt.timestamp())


def _derive_full_name(repo_url: str | None, platform: str | None = None) -> str:
    """Derive ``owner/repo`` (repo full name) from a stored ``repo_url``.

    Takes the URL path, strips the leading ``/`` and any ``.git`` suffix, and
    preserves multi-level namespaces (e.g. GitLab groups/subgroups). Returns an
    empty string when ``repo_url`` is absent or has no path. ``platform`` is
    accepted for future per-platform quirks but currently unused — the path
    heuristic works for all supported platforms.
    """
    if not repo_url:
        return ""
    # urlparse handles scheme://host/path; a bare "owner/repo" (no scheme) lands
    # entirely in ``path`` too, which is what we want.
    parsed = urlparse(repo_url.strip())
    path = parsed.path if parsed.netloc else (parsed.path or repo_url.strip())
    path = path.strip("/")
    if path.endswith(".git"):
        path = path[: -len(".git")]
    return path


@dataclass
class PageResult:
    total: int
    page: int
    page_size: int
    rows: list[dict]


def _project_dict(p: Project) -> dict:
    return {
        "id": str(p.id),
        "user_id": str(p.user_id),
        "name": p.name,
        "description": p.description,
        "platform": p.platform,
        "repo_url": p.repo_url,
        "full_name": _derive_full_name(p.repo_url, p.platform),
        "branch": p.branch,
        "git_identity_id": str(p.git_identity_id) if p.git_identity_id else None,
        "env_variables": p.env_variables,
        "created_at": _unix(p.created_at),
        "updated_at": _unix(p.updated_at),
    }


def _issue_dict(i: ProjectIssue) -> dict:
    return {
        "id": str(i.id),
        "user_id": str(i.user_id),
        "project_id": str(i.project_id),
        "type": i.issue_type,
        "status": i.status,
        "title": i.title,
        "requirement_document": i.requirement_document,
        "design_document": i.design_document,
        "bug_reason": i.bug_reason,
        "pending_items": i.pending_items or [],
        "resolution_note": i.resolution_note,
        "summary": i.summary,
        "assignee_id": str(i.assignee_id) if i.assignee_id else None,
        "priority": i.priority,
        "created_at": _unix(i.created_at),
        "updated_at": _unix(i.updated_at),
        "closed_at": _unix(i.closed_at),
    }


def _comment_dict(c: ProjectIssueComment) -> dict:
    return {
        "id": str(c.id),
        "user_id": str(c.user_id),
        "issue_id": str(c.issue_id),
        "parent_id": str(c.parent_id) if c.parent_id else None,
        "comment": c.comment,
        "created_at": _unix(c.created_at),
        "updated_at": _unix(c.updated_at),
    }


def _collaborator_dict(c: ProjectCollaborator) -> dict:
    return {
        "id": str(c.id),
        "project_id": str(c.project_id),
        "user_id": str(c.user_id),
        "role": c.role,
        "created_at": _unix(c.created_at),
    }


def _maybe_uuid(value: Any) -> uuid.UUID | None:
    if not value:
        return None
    try:
        return uuid.UUID(str(value))
    except (ValueError, TypeError):
        return None


class ProjectService:
    """Projects/issues/collaborators/comments with per-user access control."""

    def _is_privileged(self, role: str | None) -> bool:
        return (role or "") in _PRIVILEGED_ROLES

    async def _access_role(self, project: Project, user_id: str, role: str | None) -> str | None:
        """Return effective access: 'owner' | 'read_write' | 'read_only' | None."""
        if self._is_privileged(role) or str(project.user_id) == str(user_id):
            return "owner"
        collab = await ProjectCollaborator.get_or_none(
            project_id=project.id, user_id=uuid.UUID(user_id)
        )
        return collab.role if collab else None

    async def _get_accessible_project(
        self, project_id: str, user_id: str, role: str | None
    ) -> tuple[Project | None, str | None]:
        pid = _maybe_uuid(project_id)
        if pid is None:
            return None, None
        project = await Project.get_or_none(id=pid)
        if project is None:
            return None, None
        access = await self._access_role(project, user_id, role)
        return (project, access) if access else (None, None)

    # ---- Repository read (tree / blob) ------------------------------------
    async def _resolve_repo_context(
        self, project: Project
    ) -> tuple[str, str, git_clients.RepositoryOptions] | None:
        """Resolve ``(platform, full_name, opts)`` for a project's repository.

        Loads the project's linked git identity for its credentials. Returns
        ``None`` when the project has no linked identity, the identity is gone,
        the platform is unsupported, or credentials/full_name are missing — the
        caller turns that into an empty result rather than an error.
        """
        if not project.git_identity_id:
            return None
        identity = await git_service.load_identity_for_read(str(project.git_identity_id))
        if identity is None or not identity.access_token:
            return None
        platform = (identity.platform or project.platform or "").lower()
        if not git_clients.supports_platform(platform):
            return None
        full_name = _derive_full_name(project.repo_url, project.platform)
        if not full_name:
            return None
        opts = git_service._build_repo_options(identity)
        return platform, full_name, opts

    async def get_tree(
        self,
        user_id: str,
        project_id: str,
        *,
        role: str | None = None,
        ref: str = "",
        path: str = "",
        recursive: bool = False,
    ) -> list[dict] | None:
        """List one tree level for a project's repository.

        Access is enforced via :meth:`_get_accessible_project`. Missing repo
        context or any upstream error degrade to an empty list. Returns ``None``
        only when the project is absent or inaccessible (→ 404 at the route).
        """
        project, access = await self._get_accessible_project(project_id, user_id, role)
        if project is None:
            return None
        ctx = await self._resolve_repo_context(project)
        if ctx is None:
            return []
        platform, full_name, opts = ctx
        try:
            entries = await git_clients.fetch_tree(
                platform, full_name, opts, ref=ref, path=path, recursive=recursive
            )
        except git_clients.GitClientError as exc:
            logger.warning(
                "[monkeycode-compat] get tree failed: platform={} project_id={} error={}",
                platform,
                project.id,
                exc,
            )
            return []
        return [e.to_dict() for e in entries]

    async def get_blob(
        self,
        user_id: str,
        project_id: str,
        *,
        role: str | None = None,
        path: str,
        ref: str = "",
    ) -> dict | None:
        """Fetch one file blob (base64 content) for a project's repository.

        Access is enforced via :meth:`_get_accessible_project`. Returns ``None``
        when the project is absent/inaccessible (→ 404), or an empty-content
        blob dict when the repo context/file is unavailable. A non-file target
        yields ``{"content": ""}``.
        """
        project, access = await self._get_accessible_project(project_id, user_id, role)
        if project is None:
            return None
        ctx = await self._resolve_repo_context(project)
        if ctx is None:
            return {"content": "", "is_binary": False, "sha": ""}
        platform, full_name, opts = ctx
        try:
            blob = await git_clients.fetch_blob(platform, full_name, opts, path=path, ref=ref)
        except git_clients.GitClientError as exc:
            logger.warning(
                "[monkeycode-compat] get blob failed: platform={} project_id={} error={}",
                platform,
                project.id,
                exc,
            )
            return {"content": "", "is_binary": False, "sha": ""}
        if blob is None:
            return {"content": "", "is_binary": False, "sha": ""}
        return blob.to_dict()

    # ---- Projects ---------------------------------------------------------
    async def list_projects(
        self, user_id: str, *, role: str | None = None, page: int = 1, page_size: int = 24
    ) -> PageResult:
        page = max(1, page)
        page_size = max(1, min(page_size, 200))
        if self._is_privileged(role):
            query = Project.all()
        else:
            # Owned projects + projects where the user is a collaborator.
            collab_rows = await ProjectCollaborator.filter(
                user_id=uuid.UUID(user_id)
            ).values_list("project_id", flat=True)
            owned = await Project.filter(user_id=uuid.UUID(user_id)).values_list("id", flat=True)
            ids = set(collab_rows) | set(owned)
            if not ids:
                return PageResult(total=0, page=page, page_size=page_size, rows=[])
            query = Project.filter(id__in=list(ids))
        total = await query.count()
        rows = await query.order_by("-created_at").offset((page - 1) * page_size).limit(page_size)
        return PageResult(
            total=total,
            page=page,
            page_size=page_size,
            rows=await _enrich_project_rows([_project_dict(r) for r in rows]),
        )

    async def get_project(self, user_id: str, project_id: str, *, role: str | None = None) -> dict | None:
        project, access = await self._get_accessible_project(project_id, user_id, role)
        if project is None:
            return None
        data = _project_dict(project)
        data["access_role"] = access
        try:
            from .models_webhook import ProjectWebhook

            webhook = await ProjectWebhook.get_or_none(project_id=project.id)
            data["auto_review_enabled"] = bool(webhook and webhook.review_enabled)
        except Exception:
            data["auto_review_enabled"] = False
        return data

    async def create_project(self, user_id: str, req: dict) -> dict:
        name = (req.get("name") or "").strip()
        if not name:
            raise ValueError("name_required")
        project = await Project.create(
            id=uuid.uuid4(),
            user_id=uuid.UUID(user_id),
            name=name,
            description=req.get("description") or None,
            platform=req.get("platform") or None,
            repo_url=req.get("repo_url") or None,
            branch=req.get("branch") or None,
            git_identity_id=_maybe_uuid(req.get("git_identity_id")),
            env_variables=req.get("env_variables") or None,
        )
        return _project_dict(project)

    async def update_project(
        self, user_id: str, project_id: str, req: dict, *, role: str | None = None
    ) -> bool:
        project, access = await self._get_accessible_project(project_id, user_id, role)
        if project is None or access not in ("owner", "read_write"):
            return False
        changed: list[str] = []
        for field in ("name", "description", "platform", "repo_url", "branch"):
            if field in req:
                setattr(project, field, req[field])
                changed.append(field)
        if "env_variables" in req:
            project.env_variables = req["env_variables"]
            changed.append("env_variables")
        if not changed:
            return True
        changed.append("updated_at")
        await project.save(update_fields=changed)
        return True

    async def delete_project(self, user_id: str, project_id: str, *, role: str | None = None) -> bool:
        project, access = await self._get_accessible_project(project_id, user_id, role)
        if project is None or access != "owner":
            return False
        issue_ids = await ProjectIssue.filter(project_id=project.id).values_list("id", flat=True)
        if issue_ids:
            await ProjectIssueComment.filter(issue_id__in=list(issue_ids)).delete()
        await ProjectIssue.filter(project_id=project.id).delete()
        await ProjectCollaborator.filter(project_id=project.id).delete()
        await project.delete()
        return True

    # ---- Collaborators ----------------------------------------------------
    async def list_collaborators(
        self, user_id: str, project_id: str, *, role: str | None = None
    ) -> list[dict] | None:
        project, access = await self._get_accessible_project(project_id, user_id, role)
        if project is None:
            return None
        rows = await ProjectCollaborator.filter(project_id=project.id).order_by("created_at")
        return [_collaborator_dict(r) for r in rows]

    async def add_collaborator(
        self, user_id: str, project_id: str, target_user_id: str, collab_role: str, *, role: str | None = None
    ) -> dict | None:
        project, access = await self._get_accessible_project(project_id, user_id, role)
        if project is None or access != "owner":
            return None
        target = _maybe_uuid(target_user_id)
        if target is None:
            raise ValueError("invalid_user_id")
        collab_role = collab_role if collab_role in ("read_only", "read_write") else "read_only"
        existing = await ProjectCollaborator.get_or_none(project_id=project.id, user_id=target)
        if existing:
            existing.role = collab_role
            await existing.save(update_fields=["role", "updated_at"])
            return _collaborator_dict(existing)
        collab = await ProjectCollaborator.create(
            id=uuid.uuid4(), project_id=project.id, user_id=target, role=collab_role
        )
        return _collaborator_dict(collab)

    async def remove_collaborator(
        self, user_id: str, project_id: str, target_user_id: str, *, role: str | None = None
    ) -> bool:
        project, access = await self._get_accessible_project(project_id, user_id, role)
        if project is None or access != "owner":
            return False
        target = _maybe_uuid(target_user_id)
        if target is None:
            return False
        deleted = await ProjectCollaborator.filter(project_id=project.id, user_id=target).delete()
        return deleted > 0

    # ---- Issues -----------------------------------------------------------
    async def list_issues(
        self,
        user_id: str,
        project_id: str,
        *,
        role: str | None = None,
        issue_type: str | None = None,
        status: str | None = None,
        priority: int | None = None,
    ) -> list[dict] | None:
        project, access = await self._get_accessible_project(project_id, user_id, role)
        if project is None:
            return None
        query = ProjectIssue.filter(project_id=project.id)
        if issue_type:
            if issue_type not in ISSUE_TYPES:
                raise ValueError("invalid_issue_type")
            query = query.filter(issue_type=issue_type)
        if status:
            query = query.filter(status=status)
        if priority is not None:
            if priority not in (1, 2, 3):
                raise ValueError("invalid_priority")
            query = query.filter(priority=priority)
        rows = await query.order_by("-created_at")
        return [_issue_dict(r) for r in rows]

    async def create_issue(
        self, user_id: str, project_id: str, req: dict, *, role: str | None = None
    ) -> dict | None:
        project, access = await self._get_accessible_project(project_id, user_id, role)
        if project is None or access not in ("owner", "read_write"):
            return None
        title = (req.get("title") or "").strip()
        if not title:
            raise ValueError("title_required")
        priority = req.get("priority")
        priority = priority if priority in (1, 2, 3) else 2
        issue_type = _normalize_issue_type(req.get("type"))
        # New issues always start at the flow's initial state; callers cannot
        # jump straight to a mid-flow status.
        issue = await ProjectIssue.create(
            id=uuid.uuid4(),
            user_id=uuid.UUID(user_id),
            project_id=project.id,
            issue_type=issue_type,
            status=_initial_status(issue_type),
            title=title,
            requirement_document=req.get("requirement_document") or None,
            design_document=req.get("design_document") or None,
            bug_reason=req.get("bug_reason") or None,
            pending_items=_normalize_pending_items(req.get("pending_items")),
            resolution_note=req.get("resolution_note") or None,
            summary=req.get("summary") or None,
            assignee_id=_maybe_uuid(req.get("assignee_id")),
            priority=priority,
        )
        return _issue_dict(issue)

    async def update_issue(
        self, user_id: str, project_id: str, issue_id: str, req: dict, *, role: str | None = None
    ) -> bool:
        project, access = await self._get_accessible_project(project_id, user_id, role)
        if project is None or access not in ("owner", "read_write"):
            return False
        iid = _maybe_uuid(issue_id)
        if iid is None:
            return False
        issue = await ProjectIssue.get_or_none(id=iid, project_id=project.id)
        if issue is None:
            return False
        changed: list[str] = []
        # Status change must be validated against the issue's own flow before we
        # touch anything else, so an illegal move rejects the whole update.
        if "status" in req and req["status"] != issue.status:
            _validate_transition(issue.issue_type, issue.status, str(req["status"]))
            issue.status = str(req["status"])
            changed.append("status")
            # Stamp closed_at once when the issue reaches a closing state.
            if issue.status in _CLOSING_STATES and issue.closed_at is None:
                issue.closed_at = datetime.now(timezone.utc).replace(tzinfo=None)
                changed.append("closed_at")
        for field in ("title", "requirement_document", "design_document",
                      "bug_reason", "resolution_note", "summary"):
            if field in req:
                setattr(issue, field, req[field])
                changed.append(field)
        if "pending_items" in req:
            issue.pending_items = _normalize_pending_items(req["pending_items"])
            changed.append("pending_items")
        if "priority" in req and req["priority"] in (1, 2, 3):
            issue.priority = req["priority"]
            changed.append("priority")
        if "assignee_id" in req:
            issue.assignee_id = _maybe_uuid(req["assignee_id"])
            changed.append("assignee_id")
        if not changed:
            return True
        changed.append("updated_at")
        await issue.save(update_fields=changed)
        return True

    # ---- Issue comments ---------------------------------------------------
    async def list_comments(
        self, user_id: str, project_id: str, issue_id: str, *, role: str | None = None
    ) -> list[dict] | None:
        project, access = await self._get_accessible_project(project_id, user_id, role)
        if project is None:
            return None
        iid = _maybe_uuid(issue_id)
        if iid is None:
            return None
        rows = await ProjectIssueComment.filter(issue_id=iid).order_by("created_at")
        return [_comment_dict(r) for r in rows]

    async def add_comment(
        self, user_id: str, project_id: str, issue_id: str, req: dict, *, role: str | None = None
    ) -> dict | None:
        project, access = await self._get_accessible_project(project_id, user_id, role)
        if project is None or access not in ("owner", "read_write"):
            return None
        iid = _maybe_uuid(issue_id)
        if iid is None:
            return None
        text = (req.get("comment") or "").strip()
        if not text:
            raise ValueError("comment_required")
        comment = await ProjectIssueComment.create(
            id=uuid.uuid4(),
            user_id=uuid.UUID(user_id),
            issue_id=iid,
            parent_id=_maybe_uuid(req.get("parent_id")),
            comment=text,
        )
        return _comment_dict(comment)

    # ---- Issue assignment / confirmation -----------------------------------
    async def _existing_role_task(self, issue_id: uuid.UUID, task_role: str) -> dict | None:
        """Return the live task already filling this slot, if any.

        Idempotency guard: clicking 分配 twice (or a retried request) must not
        spawn a second task for the same issue+role. Only non-terminal tasks
        count — once a task finished or errored the slot is free to be retried.
        """
        bindings = await ProjectTask.filter(issue_id=issue_id, task_role=task_role)
        for binding in bindings:
            task = await Task.get_or_none(id=binding.task_id)
            if task is not None and task.status in ("pending", "processing"):
                return {"id": str(task.id), "status": task.status}
        return None

    async def _spawn_issue_task(
        self,
        user_id: str,
        project: Project,
        issue: ProjectIssue,
        plan: dict[str, str],
        req: dict,
    ) -> dict:
        """Create the task backing an issue transition.

        Delegates to ``task_service`` so node claiming, dispatch and failure
        handling stay in one place. The prompt is assembled from the issue's own
        documents so the agent starts with the full context.
        """
        payload: dict[str, Any] = {
            "content": str(req.get("content") or "").strip() or _issue_prompt(issue, plan["task_role"]),
            "task_type": plan["task_type"],
            "sub_type": plan["sub_type"],
            "task_role": plan["task_role"],
            "extra": {
                "project_id": str(project.id),
                "issue_id": str(issue.id),
                **({"skill_ids": req["skill_ids"]} if req.get("skill_ids") else {}),
            },
        }
        # Caller-selected runtime knobs pass straight through; mode validity is
        # checked against the node's advertised editor capabilities at dispatch.
        for key in (
            "mode", "mode_label", "mode_capability_snapshot",
            "model_id", "node_id", "cli_name", "git_identity_id",
            "parent_api_key_id", "usage_limit", "expires_at",
            "expected_client_id", "bootstrap_content",
            "skill_config", "mcp_config", "plugin_config",
        ):
            if req.get(key) is not None:
                payload[key] = req[key]
        if project.repo_url:
            payload["repo"] = {
                "repo_url": project.repo_url,
                "branch": req.get("branch") if req.get("branch") is not None else (project.branch or ""),
            }
        return await task_service.create_task(user_id, payload)

    async def assign_issue(
        self, user_id: str, project_id: str, issue_id: str, req: dict, *, role: str | None = None
    ) -> dict | None:
        """Assign an unassigned issue: create its first task and activate it.

        Two-phase by design: the task is created first, and the issue only
        advances once that task actually landed in a live state. A dispatch
        failure leaves the issue untouched so it can be assigned again, rather
        than stranding it in 设计中 with no task behind it.
        """
        project, access = await self._get_accessible_project(project_id, user_id, role)
        if project is None or access not in ("owner", "read_write"):
            return None
        iid = _maybe_uuid(issue_id)
        if iid is None:
            return None
        issue = await ProjectIssue.get_or_none(id=iid, project_id=project.id)
        if issue is None:
            return None
        requested_role = str(req.get("task_role") or "").strip()
        intent = "fix" if requested_role in ("develop", "fix") else "analysis"
        plan = _ASSIGN_PLANS.get(issue.issue_type, {}).get(intent)
        if plan is None:
            raise IssueTransitionError(f"未知类型「{issue.issue_type}」无法分配")
        requested_plan = {
            "task_role": str(req.get("task_role") or "").strip(),
            "task_type": str(req.get("task_type") or "").strip(),
            "sub_type": str(req.get("sub_type") or "").strip(),
        }
        if any(requested_plan.values()) and requested_plan != {
            key: plan[key] for key in ("task_role", "task_type", "sub_type")
        }:
            raise IssueTransitionError("任务类型与需求/bug 类型不匹配")
        if issue.status != "unassigned":
            raise IssueTransitionError(
                f"当前状态「{_STATUS_LABELS.get(issue.status, issue.status)}」不可分配"
            )
        existing = await self._existing_role_task(issue.id, plan["task_role"])
        if existing is not None:
            return {"issue": _issue_dict(issue), "task": existing, "reused": True}

        task = await self._spawn_issue_task(user_id, project, issue, plan, req)
        if task.get("status") not in ("pending", "processing"):
            # Orchestration failed; the task row survives for diagnosis but the
            # issue stays assignable.
            return {"issue": _issue_dict(issue), "task": task, "assigned": False}
        await self._advance(issue, plan["status"], assignee_id=req.get("assignee_id"))
        return {"issue": _issue_dict(issue), "task": task, "assigned": True}

    async def confirm_issue(
        self, user_id: str, project_id: str, issue_id: str, req: dict, *, role: str | None = None
    ) -> dict | None:
        """Human confirm / reject of a pending design document or bug reason.

        ``approve=False`` sends the issue back for rework. Approving optionally
        starts the follow-up task (开发 / 修复) in the same call when
        ``start_task`` is set, which is what the console's 确认并开始 does.
        """
        project, access = await self._get_accessible_project(project_id, user_id, role)
        if project is None or access not in ("owner", "read_write"):
            return None
        iid = _maybe_uuid(issue_id)
        if iid is None:
            return None
        issue = await ProjectIssue.get_or_none(id=iid, project_id=project.id)
        if issue is None:
            return None
        flow = _CONFIRM_FLOW.get(issue.issue_type)
        if flow is None:
            raise IssueTransitionError(f"未知类型「{issue.issue_type}」无法确认")
        pending_state, confirmed_state = flow
        if issue.status != pending_state:
            raise IssueTransitionError(
                f"当前状态「{_STATUS_LABELS.get(issue.status, issue.status)}」无待确认内容"
            )

        if not req.get("approve", True):
            # Send back to the working state so the agent can revise.
            rework = "designing" if issue.issue_type == "requirement" else "diagnosing"
            await self._advance(issue, rework)
            await self._maybe_note(user_id, issue, req.get("note"))
            return {"issue": _issue_dict(issue), "approved": False}

        await self._advance(issue, confirmed_state)
        await self._maybe_note(user_id, issue, req.get("note"))
        result: dict[str, Any] = {"issue": _issue_dict(issue), "approved": True}
        if not req.get("start_task"):
            return result

        plan = _FOLLOWUP_PLAN.get(issue.issue_type, {}).get(confirmed_state)
        if plan is None:
            return result
        existing = await self._existing_role_task(issue.id, plan["task_role"])
        if existing is not None:
            result["task"] = existing
            result["reused"] = True
            return result
        task = await self._spawn_issue_task(user_id, project, issue, plan, req)
        result["task"] = task
        if task.get("status") in ("pending", "processing"):
            await self._advance(issue, plan["status"])
            result["issue"] = _issue_dict(issue)
        return result

    async def _advance(
        self, issue: ProjectIssue, target: str, *, assignee_id: Any = None
    ) -> None:
        """Move an issue to ``target`` through the same validation as a manual
        edit, so assignment can never bypass the state machine."""
        _validate_transition(issue.issue_type, issue.status, target)
        changed = ["status", "updated_at"]
        issue.status = target
        if assignee_id is not None:
            issue.assignee_id = _maybe_uuid(assignee_id)
            changed.append("assignee_id")
        if target in _CLOSING_STATES and issue.closed_at is None:
            issue.closed_at = datetime.now(timezone.utc).replace(tzinfo=None)
            changed.append("closed_at")
        await issue.save(update_fields=changed)

    async def _maybe_note(self, user_id: str, issue: ProjectIssue, note: Any) -> None:
        text = str(note or "").strip()
        if not text:
            return
        await ProjectIssueComment.create(
            id=uuid.uuid4(),
            user_id=uuid.UUID(user_id),
            issue_id=issue.id,
            comment=text,
        )


def _issue_prompt(issue: ProjectIssue, task_role: str) -> str:
    """Assemble the opening prompt for an issue-backed task.

    Includes only the documents that exist, so a bug fix task carries the
    confirmed root cause while a design task carries just the requirement.
    """
    header = {
        "design": f"请为以下需求编写设计文档：{issue.title}",
        "diagnose": f"请定位以下缺陷的根本原因：{issue.title}",
        "develop": f"请按已确认的设计文档实现以下需求：{issue.title}",
        "fix": f"请按已确认的原因修复以下缺陷：{issue.title}",
    }.get(task_role, issue.title)
    blocks = [header]
    for label, body in (
        ("需求描述" if issue.issue_type == "requirement" else "问题现象", issue.requirement_document),
        ("设计文档", issue.design_document),
        ("缺陷原因", issue.bug_reason),
    ):
        text = (body or "").strip()
        if text:
            blocks.append(f"\n## {label}\n{text}")
    pending = [i.get("content") for i in (issue.pending_items or []) if i.get("status") == "pending"]
    if pending:
        blocks.append("\n## 待确认项\n" + "\n".join(f"- {p}" for p in pending))
    return "\n".join(blocks)


project_service = ProjectService()
