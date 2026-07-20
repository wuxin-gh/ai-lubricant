"""C-side project domain routes (``/api/v1/users/projects``).

Mirrors the MonkeyCode project handler contract: projects + nested issues,
collaborators and issue comments. Access control (owner / collaborator /
privileged) lives in ``project_service``. Storage only — never touches the
model request pipeline.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel

from .deps import get_current_user
from .models import User
from .project_service import project_service

router = APIRouter(prefix="/api/v1/users/projects", tags=["monkeycode-projects"])


class CreateProjectReq(BaseModel):
    name: str
    description: str | None = None
    platform: str | None = None
    repo_url: str | None = None
    branch: str | None = None
    git_identity_id: str | None = None
    image_id: str | None = None
    env_variables: dict | None = None


class UpdateProjectReq(BaseModel):
    name: str | None = None
    description: str | None = None
    platform: str | None = None
    repo_url: str | None = None
    branch: str | None = None
    env_variables: dict | None = None


class AddCollaboratorReq(BaseModel):
    user_id: str
    role: str | None = "read_only"


class CreateIssueReq(BaseModel):
    title: str
    status: str | None = None
    requirement_document: str | None = None
    design_document: str | None = None
    summary: str | None = None
    assignee_id: str | None = None
    priority: int | None = None


class UpdateIssueReq(BaseModel):
    title: str | None = None
    status: str | None = None
    requirement_document: str | None = None
    design_document: str | None = None
    summary: str | None = None
    assignee_id: str | None = None
    priority: int | None = None


class AddCommentReq(BaseModel):
    comment: str
    parent_id: str | None = None


# ---- Projects -------------------------------------------------------------
@router.get("")
async def list_projects(
    user: User = Depends(get_current_user),
    page: int = Query(1, ge=1),
    page_size: int = Query(24, ge=1, le=200),
) -> dict:
    result = await project_service.list_projects(
        str(user.id), role=user.role, page=page, page_size=page_size
    )
    return {
        "total": result.total,
        "page": result.page,
        "page_size": result.page_size,
        "rows": result.rows,
    }


@router.post("")
async def create_project(body: CreateProjectReq, user: User = Depends(get_current_user)) -> dict:
    try:
        return await project_service.create_project(
            str(user.id), body.model_dump(exclude_none=True)
        )
    except ValueError as exc:
        if str(exc) == "name_required":
            raise HTTPException(status_code=400, detail="缺少项目名称") from exc
        raise HTTPException(status_code=400, detail="创建项目失败") from exc


@router.get("/{project_id}")
async def get_project(project_id: str, user: User = Depends(get_current_user)) -> dict:
    project = await project_service.get_project(str(user.id), project_id, role=user.role)
    if project is None:
        raise HTTPException(status_code=404, detail="项目不存在或无权访问")
    return project


@router.put("/{project_id}")
async def update_project(
    project_id: str, body: UpdateProjectReq, user: User = Depends(get_current_user)
) -> dict:
    ok = await project_service.update_project(
        str(user.id), project_id, body.model_dump(exclude_none=True), role=user.role
    )
    if not ok:
        raise HTTPException(status_code=404, detail="项目不存在或无写权限")
    return {"ok": True}


@router.delete("/{project_id}")
async def delete_project(project_id: str, user: User = Depends(get_current_user)) -> dict:
    ok = await project_service.delete_project(str(user.id), project_id, role=user.role)
    if not ok:
        raise HTTPException(status_code=404, detail="项目不存在或非所有者")
    return {"deleted": True}


# ---- Collaborators --------------------------------------------------------
@router.get("/{project_id}/collaborators")
async def list_collaborators(project_id: str, user: User = Depends(get_current_user)) -> list[dict]:
    rows = await project_service.list_collaborators(str(user.id), project_id, role=user.role)
    if rows is None:
        raise HTTPException(status_code=404, detail="项目不存在或无权访问")
    return rows


@router.post("/{project_id}/collaborators")
async def add_collaborator(
    project_id: str, body: AddCollaboratorReq, user: User = Depends(get_current_user)
) -> dict:
    try:
        collab = await project_service.add_collaborator(
            str(user.id), project_id, body.user_id, body.role or "read_only", role=user.role
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="无效的用户 ID") from exc
    if collab is None:
        raise HTTPException(status_code=404, detail="项目不存在或非所有者")
    return collab


@router.delete("/{project_id}/collaborators/{target_user_id}")
async def remove_collaborator(
    project_id: str, target_user_id: str, user: User = Depends(get_current_user)
) -> dict:
    ok = await project_service.remove_collaborator(
        str(user.id), project_id, target_user_id, role=user.role
    )
    if not ok:
        raise HTTPException(status_code=404, detail="协作者不存在或非所有者")
    return {"deleted": True}


# ---- Issues ---------------------------------------------------------------
@router.get("/{project_id}/issues")
async def list_issues(project_id: str, user: User = Depends(get_current_user)) -> list[dict]:
    rows = await project_service.list_issues(str(user.id), project_id, role=user.role)
    if rows is None:
        raise HTTPException(status_code=404, detail="项目不存在或无权访问")
    return rows


@router.post("/{project_id}/issues")
async def create_issue(
    project_id: str, body: CreateIssueReq, user: User = Depends(get_current_user)
) -> dict:
    try:
        issue = await project_service.create_issue(
            str(user.id), project_id, body.model_dump(exclude_none=True), role=user.role
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="缺少 Issue 标题") from exc
    if issue is None:
        raise HTTPException(status_code=404, detail="项目不存在或无写权限")
    return issue


@router.put("/{project_id}/issues/{issue_id}")
async def update_issue(
    project_id: str, issue_id: str, body: UpdateIssueReq, user: User = Depends(get_current_user)
) -> dict:
    ok = await project_service.update_issue(
        str(user.id), project_id, issue_id, body.model_dump(exclude_none=True), role=user.role
    )
    if not ok:
        raise HTTPException(status_code=404, detail="Issue 不存在或无写权限")
    return {"ok": True}


# ---- Issue comments -------------------------------------------------------
@router.get("/{project_id}/issues/{issue_id}/comments")
async def list_comments(
    project_id: str, issue_id: str, user: User = Depends(get_current_user)
) -> list[dict]:
    rows = await project_service.list_comments(str(user.id), project_id, issue_id, role=user.role)
    if rows is None:
        raise HTTPException(status_code=404, detail="项目/Issue 不存在或无权访问")
    return rows


@router.post("/{project_id}/issues/{issue_id}/comments")
async def add_comment(
    project_id: str, issue_id: str, body: AddCommentReq, user: User = Depends(get_current_user)
) -> dict:
    try:
        comment = await project_service.add_comment(
            str(user.id), project_id, issue_id, body.model_dump(exclude_none=True), role=user.role
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="评论内容不能为空") from exc
    if comment is None:
        raise HTTPException(status_code=404, detail="项目/Issue 不存在或无写权限")
    return comment
