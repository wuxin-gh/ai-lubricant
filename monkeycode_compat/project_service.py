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
from typing import Any

from .models_project import (
    Project,
    ProjectCollaborator,
    ProjectIssue,
    ProjectIssueComment,
)

_PRIVILEGED_ROLES = {"admin", "enterprise"}
_WRITE_ROLES = {"read_write"}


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
        "branch": p.branch,
        "git_identity_id": str(p.git_identity_id) if p.git_identity_id else None,
        "image_id": str(p.image_id) if p.image_id else None,
        "env_variables": p.env_variables,
        "created_at": p.created_at.isoformat() if p.created_at else None,
        "updated_at": p.updated_at.isoformat() if p.updated_at else None,
    }


def _issue_dict(i: ProjectIssue) -> dict:
    return {
        "id": str(i.id),
        "user_id": str(i.user_id),
        "project_id": str(i.project_id),
        "status": i.status,
        "title": i.title,
        "requirement_document": i.requirement_document,
        "design_document": i.design_document,
        "summary": i.summary,
        "assignee_id": str(i.assignee_id) if i.assignee_id else None,
        "priority": i.priority,
        "created_at": i.created_at.isoformat() if i.created_at else None,
        "updated_at": i.updated_at.isoformat() if i.updated_at else None,
    }


def _comment_dict(c: ProjectIssueComment) -> dict:
    return {
        "id": str(c.id),
        "user_id": str(c.user_id),
        "issue_id": str(c.issue_id),
        "parent_id": str(c.parent_id) if c.parent_id else None,
        "comment": c.comment,
        "created_at": c.created_at.isoformat() if c.created_at else None,
        "updated_at": c.updated_at.isoformat() if c.updated_at else None,
    }


def _collaborator_dict(c: ProjectCollaborator) -> dict:
    return {
        "id": str(c.id),
        "project_id": str(c.project_id),
        "user_id": str(c.user_id),
        "role": c.role,
        "created_at": c.created_at.isoformat() if c.created_at else None,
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
            total=total, page=page, page_size=page_size, rows=[_project_dict(r) for r in rows]
        )

    async def get_project(self, user_id: str, project_id: str, *, role: str | None = None) -> dict | None:
        project, access = await self._get_accessible_project(project_id, user_id, role)
        if project is None:
            return None
        data = _project_dict(project)
        data["access_role"] = access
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
            image_id=_maybe_uuid(req.get("image_id")),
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
        self, user_id: str, project_id: str, *, role: str | None = None
    ) -> list[dict] | None:
        project, access = await self._get_accessible_project(project_id, user_id, role)
        if project is None:
            return None
        rows = await ProjectIssue.filter(project_id=project.id).order_by("-created_at")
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
        issue = await ProjectIssue.create(
            id=uuid.uuid4(),
            user_id=uuid.UUID(user_id),
            project_id=project.id,
            status=req.get("status") or "open",
            title=title,
            requirement_document=req.get("requirement_document") or None,
            design_document=req.get("design_document") or None,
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
        for field in ("status", "title", "requirement_document", "design_document", "summary"):
            if field in req:
                setattr(issue, field, req[field])
                changed.append(field)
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


project_service = ProjectService()
