"""Team users / groups / audit routes (``/api/v1/teams``).

Pure-CRUD team-admin surface: platform users, team groups and the audit log.
These endpoints mirror the MonkeyCode team handler contract so the ported
frontend behaves identically. They never touch ``/admin/*`` or the ``/v1/*``
model pipeline, and never run any VM/orchestration runtime.

Handlers return plain dict/list; the frontend endpoint map wraps them in the
Go ``web.Resp`` envelope. Timestamps are unix seconds.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel

from .deps import get_current_team_id, get_current_user
from .models import User
from .session import USER_SESSION_COOKIE, session_store
from .team_users_service import team_users_service

router = APIRouter(prefix="/api/v1/teams", tags=["monkeycode-team-users"])


# ── request bodies ────────────────────────────────────────────────────────────


class CreateUsersReq(BaseModel):
    emails: list[str]
    group_id: str | None = None


class ChangePasswordReq(BaseModel):
    current_password: str | None = None
    new_password: str


class GroupReq(BaseModel):
    name: str


class SetGroupUsersReq(BaseModel):
    user_ids: list[str]


class SetAdminReq(BaseModel):
    is_admin: bool


class CreateUserReq(BaseModel):
    email: str
    name: str | None = None
    is_admin: bool = False


class UpdateUserReq(BaseModel):
    name: str | None = None
    is_blocked: bool | None = None


# ── users ─────────────────────────────────────────────────────────────────────


@router.get("/users")
async def list_users(
    role: str | None = Query(default=None),
    team_id: str = Depends(get_current_team_id),
) -> dict:
    return await team_users_service.list_users(team_id, role=role)


@router.get("/users/status")
async def users_status(
    user: User = Depends(get_current_user),
    team_id: str = Depends(get_current_team_id),
) -> dict:
    return await team_users_service.status(user, team_id)


@router.post("/users/logout")
async def users_logout(
    request: Request,
    user: User = Depends(get_current_user),
) -> dict:
    cookie = request.cookies.get(USER_SESSION_COOKIE) or ""
    await session_store.delete(USER_SESSION_COOKIE, str(user.id), cookie)
    return {}


@router.post("/users/with-password")
async def create_users_with_password(
    body: CreateUsersReq,
    team_id: str = Depends(get_current_team_id),
) -> dict:
    return await team_users_service.create_users_with_password(
        team_id, body.emails, body.group_id
    )


@router.delete("/users/{user_id}")
async def delete_user(
    user_id: str,
    _user: User = Depends(get_current_user),
) -> dict:
    return await team_users_service.delete_user(user_id)


@router.put("/users/passwords/change")
async def change_password(
    body: ChangePasswordReq,
    user: User = Depends(get_current_user),
) -> dict:
    try:
        return await team_users_service.change_password(
            user, body.current_password, body.new_password
        )
    except ValueError as exc:
        reason = str(exc)
        detail = {
            "weak_password": "密码长度需为 8-32 位",
            "invalid_current_password": "当前密码不正确",
        }.get(reason, "修改密码失败")
        status_code = 400 if reason == "weak_password" else 403
        raise HTTPException(status_code=status_code, detail=detail) from exc


@router.put("/users/{user_id}/passwords/reset")
async def reset_password(
    user_id: str,
    _user: User = Depends(get_current_user),
) -> dict:
    try:
        return await team_users_service.reset_password(user_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail="用户不存在") from exc


# ── unified users + admin toggle (用户与权限 页) ────────────────────────────────


@router.get("/users/all")
async def list_all_users(
    team_id: str = Depends(get_current_team_id),
) -> dict:
    """一张全量用户表，每行标注是否管理员 / 是否受保护的首个管理员。"""
    return await team_users_service.list_all_users(team_id)


@router.post("/users")
async def create_user(
    body: CreateUserReq,
    team_id: str = Depends(get_current_team_id),
) -> dict:
    try:
        return await team_users_service.create_user(
            team_id, body.email, body.name, body.is_admin
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="邮箱格式不正确") from exc


@router.put("/users/{user_id}/admin")
async def set_user_admin(
    user_id: str,
    body: SetAdminReq,
    team_id: str = Depends(get_current_team_id),
) -> dict:
    try:
        return await team_users_service.set_admin(team_id, user_id, body.is_admin)
    except ValueError as exc:
        reason = str(exc)
        if reason == "protected_first_admin":
            raise HTTPException(status_code=403, detail="不能取消第一个管理员的管理员权限") from exc
        raise HTTPException(status_code=404, detail="用户不存在") from exc


@router.put("/users/{user_id}")
async def update_user(
    user_id: str,
    body: UpdateUserReq,
    _user: User = Depends(get_current_user),
) -> dict:
    try:
        return await team_users_service.update_user(
            user_id, name=body.name, is_blocked=body.is_blocked
        )
    except ValueError as exc:
        raise HTTPException(status_code=404, detail="用户不存在") from exc


# ── groups ────────────────────────────────────────────────────────────────────


@router.get("/groups")
async def list_groups(
    team_id: str = Depends(get_current_team_id),
) -> dict:
    return await team_users_service.list_groups(team_id)


@router.post("/groups")
async def create_group(
    body: GroupReq,
    team_id: str = Depends(get_current_team_id),
) -> dict:
    try:
        return await team_users_service.create_group(team_id, body.name)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="分组名称不能为空") from exc


@router.put("/groups/{group_id}")
async def rename_group(
    group_id: str,
    body: GroupReq,
    team_id: str = Depends(get_current_team_id),
) -> dict:
    try:
        return await team_users_service.rename_group(team_id, group_id, body.name)
    except ValueError as exc:
        reason = str(exc)
        if reason == "group_not_found":
            raise HTTPException(status_code=404, detail="分组不存在") from exc
        raise HTTPException(status_code=400, detail="分组名称不能为空") from exc


@router.delete("/groups/{group_id}")
async def delete_group(
    group_id: str,
    team_id: str = Depends(get_current_team_id),
) -> dict:
    return await team_users_service.delete_group(team_id, group_id)


@router.put("/groups/{group_id}/users")
async def set_group_users(
    group_id: str,
    body: SetGroupUsersReq,
    team_id: str = Depends(get_current_team_id),
) -> dict:
    try:
        return await team_users_service.set_group_users(team_id, group_id, body.user_ids)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail="分组不存在") from exc


# ── audits ────────────────────────────────────────────────────────────────────


@router.get("/audits")
async def list_audits(
    cursor: str | None = Query(default=None),
    limit: int = Query(default=20),
    operation: str | None = Query(default=None),
    user_id: str | None = Query(default=None),
    team_id: str = Depends(get_current_team_id),
) -> dict:
    return await team_users_service.list_audits(
        team_id,
        cursor=cursor,
        limit=limit,
        operation=operation,
        user_id=user_id,
    )
