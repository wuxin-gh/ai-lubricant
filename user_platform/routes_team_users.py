"""Team users / audit routes (``/api/v1/teams``).

Pure-CRUD team-admin surface: platform users and the audit log. 分组（groups）
已于 2026-11 权限收敛批次退役。
These endpoints mirror the upstream team handler contract so the ported
frontend behaves identically. They never touch ``/admin/*`` or the ``/v1/*``
model pipeline, and never run any VM/orchestration runtime.

Handlers return plain dict/list; the frontend endpoint map wraps them in the
Go ``web.Resp`` envelope. Timestamps are unix seconds.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel

from .deps import client_meta as _client_meta, get_current_team_id, get_current_user
from .models import User
from .session import USER_SESSION_COOKIE, session_store
from .team_users_service import team_users_service

router = APIRouter(prefix="/api/v1/teams", tags=["user-platform-team-users"])


async def require_team_admin(user: User = Depends(get_current_user)) -> User:
    """用户管理写操作（重置密码/提权/删除/改名封禁）仅平台 admin 可用。

    C 端 session 已解析出当前用户；非 admin 一律 403，杜绝任意用户越权接管他人账号。
    """
    if user.role != "admin":
        raise HTTPException(status_code=403, detail="仅管理员可执行此操作")
    return user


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


class SetGroupApiKeysReq(BaseModel):
    key_ids: list[int]


class SetGroupMcpServicesReq(BaseModel):
    service_ids: list[int]


class SetGroupSkillsReq(BaseModel):
    skill_ids: list[str]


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
    """列出团队成员，可按 ``role`` 过滤。"""
    return await team_users_service.list_users(team_id, role=role)


@router.get("/users/status")
async def users_status(
    user: User = Depends(get_current_user),
    team_id: str = Depends(get_current_team_id),
) -> dict:
    """返回当前用户在本团队的状态摘要。"""
    return await team_users_service.status(user, team_id)


@router.post("/users/logout")
async def users_logout(
    request: Request,
    user: User = Depends(get_current_user),
) -> dict:
    """注销当前会话：删除该用户的会话 cookie 记录。"""
    cookie = request.cookies.get(USER_SESSION_COOKIE) or ""
    await session_store.delete(USER_SESSION_COOKIE, str(user.id), cookie)
    return {}


@router.post("/users/with-password")
async def create_users_with_password(
    body: CreateUsersReq,
    request: Request,
    user: User = Depends(get_current_user),
    team_id: str = Depends(get_current_team_id),
) -> dict:
    """按邮箱批量创建带初始密码的用户，并记录创建审计。

    ``group_id`` 已废弃（分组 2026-11 退役），字段保留仅为兼容旧调用点。
    """
    result = await team_users_service.create_users_with_password(
        team_id, body.emails, body.group_id
    )
    ip, ua = _client_meta(request)
    await team_users_service.record_audit(
        team_id, str(user.id), "user.create_with_password",
        request=body.model_dump(), response=result, source_ip=ip, user_agent=ua,
    )
    return result


@router.delete("/users/{user_id}")
async def delete_user(
    user_id: str,
    request: Request,
    user: User = Depends(require_team_admin),
    team_id: str = Depends(get_current_team_id),
) -> dict:
    """删除团队成员（仅团队管理员），并记录 user.delete 审计。"""
    result = await team_users_service.delete_user(user_id)
    ip, ua = _client_meta(request)
    await team_users_service.record_audit(
        team_id, str(user.id), "user.delete",
        request={"user_id": user_id}, response=result, source_ip=ip, user_agent=ua,
    )
    return result


@router.put("/users/passwords/change")
async def change_password(
    body: ChangePasswordReq,
    request: Request,
    user: User = Depends(get_current_user),
    team_id: str = Depends(get_current_team_id),
) -> dict:
    """当前用户修改自己的密码，并记录 user.change_password 审计。

    密码强度不足（非 8-32 位）返回 400，当前密码不正确返回 403。
    """
    try:
        result = await team_users_service.change_password(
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
    ip, ua = _client_meta(request)
    await team_users_service.record_audit(
        team_id, str(user.id), "user.change_password",
        request={"user_id": str(user.id)}, response=result, source_ip=ip, user_agent=ua,
    )
    return result


@router.put("/users/{user_id}/passwords/reset")
async def reset_password(
    user_id: str,
    request: Request,
    user: User = Depends(require_team_admin),
    team_id: str = Depends(get_current_team_id),
) -> dict:
    """管理员重置指定用户的密码，并记录 user.reset_password 审计；用户不存在返回 404。"""
    try:
        result = await team_users_service.reset_password(user_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail="用户不存在") from exc
    ip, ua = _client_meta(request)
    await team_users_service.record_audit(
        team_id, str(user.id), "user.reset_password",
        request={"user_id": user_id}, response=result, source_ip=ip, user_agent=ua,
    )
    return result


# ── unified users + admin toggle (用户与权限 页) ────────────────────────────────


@router.get("/users/all")
async def list_all_users(
    team_id: str = Depends(get_current_team_id),
) -> dict:
    """一张全量用户表，每行标注是否管理员 / 是否受保护的首个管理员。"""
    return await team_users_service.list_all_users(team_id)


@router.get("/users/pending")
async def list_pending_users(
    user: User = Depends(require_team_admin),
) -> dict:
    """待审核注册池（仅平台 admin）：注册后处于禁用态、尚未启用的用户。"""
    return await team_users_service.list_pending_users()


@router.post("/users/{user_id}/approve")
async def approve_user(
    user_id: str,
    request: Request,
    user: User = Depends(require_team_admin),
    team_id: str = Depends(get_current_team_id),
) -> dict:
    """审核通过注册用户：置为可用并挂入当前团队，并记录 user.approve 审计。

    目标用户不存在返回 404，已处于可用状态返回 409。
    """
    try:
        result = await team_users_service.approve_user(team_id, user_id)
    except ValueError as exc:
        reason = str(exc)
        if reason == "already_active":
            raise HTTPException(status_code=409, detail="该用户已是可用状态") from exc
        raise HTTPException(status_code=404, detail="用户不存在") from exc
    ip, ua = _client_meta(request)
    await team_users_service.record_audit(
        team_id, str(user.id), "user.approve",
        request={"user_id": user_id}, response=result, source_ip=ip, user_agent=ua,
    )
    return result


@router.post("/users")
async def create_user(
    body: CreateUserReq,
    request: Request,
    user: User = Depends(get_current_user),
    team_id: str = Depends(get_current_team_id),
) -> dict:
    """创建单个团队用户，并记录 user.create 审计；邮箱格式不正确返回 400。"""
    try:
        result = await team_users_service.create_user(
            team_id, body.email, body.name, body.is_admin
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="邮箱格式不正确") from exc
    ip, ua = _client_meta(request)
    await team_users_service.record_audit(
        team_id, str(user.id), "user.create",
        request=body.model_dump(), response=result, source_ip=ip, user_agent=ua,
    )
    return result


@router.put("/users/{user_id}/admin")
async def set_user_admin(
    user_id: str,
    body: SetAdminReq,
    request: Request,
    user: User = Depends(require_team_admin),
    team_id: str = Depends(get_current_team_id),
) -> dict:
    """设置成员的管理员身份（仅团队管理员），并记录 user.set_admin 审计。

    受保护的首个管理员不可降权（返回 403），目标用户不存在返回 404。
    """
    try:
        result = await team_users_service.set_admin(team_id, user_id, body.is_admin)
    except ValueError as exc:
        reason = str(exc)
        if reason == "protected_first_admin":
            raise HTTPException(status_code=403, detail="不能取消第一个管理员的管理员权限") from exc
        raise HTTPException(status_code=404, detail="用户不存在") from exc
    ip, ua = _client_meta(request)
    await team_users_service.record_audit(
        team_id, str(user.id), "user.set_admin",
        request={"user_id": user_id, "is_admin": body.is_admin},
        response=result, source_ip=ip, user_agent=ua,
    )
    return result


@router.put("/users/{user_id}")
async def update_user(
    user_id: str,
    body: UpdateUserReq,
    request: Request,
    user: User = Depends(require_team_admin),
    team_id: str = Depends(get_current_team_id),
) -> dict:
    """更新成员的名称或封禁状态（仅团队管理员），并记录 user.update 审计。"""
    try:
        result = await team_users_service.update_user(
            user_id, name=body.name, is_blocked=body.is_blocked
        )
    except ValueError as exc:
        raise HTTPException(status_code=404, detail="用户不存在") from exc
    ip, ua = _client_meta(request)
    await team_users_service.record_audit(
        team_id, str(user.id), "user.update",
        request={"user_id": user_id, **body.model_dump(exclude_none=True)},
        response=result, source_ip=ip, user_agent=ua,
    )
    return result


# ── 分组（groups）端点已于 2026-11 权限收敛批次删除 ──────────────────────────
#
# 分组不再承载任何授权：密钥按人（api_keys.user_id）、资源按归属
# （resource_references.user_id）、节点按 NodeOwner。相关表与端点一并退役。


# ── audits ────────────────────────────────────────────────────────────────────


@router.get("/skills")
async def list_team_skills(team_id: str = Depends(get_current_team_id)) -> dict:
    """列出本团队可用的技能。

    2026-11：技能按归属（``AgentSkill.team_id`` + 可见性规则）下发，不再有
    分组授权表。这里返回团队全部技能元数据，管理端展示用。
    """
    from .models_team_admin import TeamSkill

    rows = await TeamSkill.filter(team_id=team_id).order_by("name")
    return {
        "skills": [
            {
                "id": str(s.id),
                "name": s.name,
                "description": s.description,
                "tags": list(s.tags or []),
                "source_type": s.source_type,
                "source_label": s.source_label,
            }
            for s in rows
        ]
    }


@router.get("/audits")
async def list_audits(
    cursor: str | None = Query(default=None),
    limit: int = Query(default=20),
    operation: str | None = Query(default=None),
    user_id: str | None = Query(default=None),
    team_id: str = Depends(get_current_team_id),
) -> dict:
    """分页列出团队审计日志，可按 operation / user_id 过滤（游标分页）。"""
    return await team_users_service.list_audits(
        team_id,
        cursor=cursor,
        limit=limit,
        operation=operation,
        user_id=user_id,
    )
