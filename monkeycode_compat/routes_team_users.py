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

from .deps import client_meta as _client_meta, get_current_team_id, get_current_user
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
    request: Request,
    user: User = Depends(get_current_user),
    team_id: str = Depends(get_current_team_id),
) -> dict:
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
    user: User = Depends(get_current_user),
    team_id: str = Depends(get_current_team_id),
) -> dict:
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
    user: User = Depends(get_current_user),
    team_id: str = Depends(get_current_team_id),
) -> dict:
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


@router.post("/users")
async def create_user(
    body: CreateUserReq,
    request: Request,
    user: User = Depends(get_current_user),
    team_id: str = Depends(get_current_team_id),
) -> dict:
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
    user: User = Depends(get_current_user),
    team_id: str = Depends(get_current_team_id),
) -> dict:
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
    user: User = Depends(get_current_user),
    team_id: str = Depends(get_current_team_id),
) -> dict:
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
    request: Request,
    user: User = Depends(get_current_user),
    team_id: str = Depends(get_current_team_id),
) -> dict:
    result = await team_users_service.delete_group(team_id, group_id)
    ip, ua = _client_meta(request)
    await team_users_service.record_audit(
        team_id, str(user.id), "group.delete",
        request={"group_id": group_id}, response=result, source_ip=ip, user_agent=ua,
    )
    return result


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


# ── group → API Key 授权（权限统一在分组侧配，不再从 key 侧配「适用分组」） ──────
#
# 语义：给一个分组勾选它能用哪些系统 Key。写入落到各 key 的 api_keys.group_ids
# （key↔分组多对多），运行时仍由 resolve_system_api_key_for_user 按用户所属分组
# 的并集解析。只增删本分组这一项，不动 key 上的其它分组。


@router.get("/groups/{group_id}/api-keys")
async def list_group_api_keys(
    group_id: str,
    team_id: str = Depends(get_current_team_id),
) -> dict:
    """列出所有系统 Key（脱敏），标记哪些已绑定本分组。供分组配置页勾选。"""
    from db import PostgresClient

    keys = await PostgresClient.list_api_keys_brief(group_id)
    return {"keys": keys}


@router.put("/groups/{group_id}/api-keys")
async def set_group_api_keys(
    group_id: str,
    body: SetGroupApiKeysReq,
    request: Request,
    user: User = Depends(get_current_user),
    team_id: str = Depends(get_current_team_id),
) -> dict:
    """设置本分组能用的系统 Key 集合。只增删本分组这一项，不影响 key 的其它分组。"""
    from db import PostgresClient
    import config

    await PostgresClient.set_group_api_keys(group_id, body.key_ids)
    await config.Config.refresh_api_keys_cache()
    ip, ua = _client_meta(request)
    await team_users_service.record_audit(
        team_id, str(user.id), "group.set_api_keys",
        request={"group_id": group_id, "key_ids": body.key_ids},
        response={"ok": True}, source_ip=ip, user_agent=ua,
    )
    return {"ok": True}


# ── group → internal MCP service authorization ───────────────────────────────


@router.get("/groups/{group_id}/mcp-services")
async def list_group_mcp_services(
    group_id: str,
    team_id: str = Depends(get_current_team_id),
) -> dict:
    from mcp_plugin_store import list_services_for_group

    if await team_users_service._owned_group(team_id, group_id) is None:
        raise HTTPException(status_code=404, detail="分组不存在")
    return {"services": await list_services_for_group(group_id)}


@router.put("/groups/{group_id}/mcp-services")
async def set_group_mcp_services(
    group_id: str,
    body: SetGroupMcpServicesReq,
    request: Request,
    user: User = Depends(get_current_user),
    team_id: str = Depends(get_current_team_id),
) -> dict:
    from mcp_plugin_store import set_group_services

    if await team_users_service._owned_group(team_id, group_id) is None:
        raise HTTPException(status_code=404, detail="分组不存在")
    await set_group_services(group_id, body.service_ids)
    ip, ua = _client_meta(request)
    await team_users_service.record_audit(
        team_id, str(user.id), "group.set_mcp_services",
        request={"group_id": group_id, "service_ids": body.service_ids},
        response={"ok": True}, source_ip=ip, user_agent=ua,
    )
    return {"ok": True}


# ── audits ────────────────────────────────────────────────────────────────────


@router.get("/skills")
async def list_team_skills(team_id: str = Depends(get_current_team_id)) -> dict:
    return {"skills": await team_users_service.list_team_skills(team_id)}


@router.get("/groups/{group_id}/skills")
async def list_group_skills(
    group_id: str,
    team_id: str = Depends(get_current_team_id),
) -> dict:
    try:
        return {"skills": await team_users_service.list_group_skills(team_id, group_id)}
    except ValueError as exc:
        raise HTTPException(status_code=404, detail="分组不存在") from exc


@router.put("/groups/{group_id}/skills")
async def set_group_skills(
    group_id: str,
    body: SetGroupSkillsReq,
    request: Request,
    user: User = Depends(get_current_user),
    team_id: str = Depends(get_current_team_id),
) -> dict:
    try:
        result = await team_users_service.set_group_skills(team_id, group_id, body.skill_ids)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail="分组不存在") from exc
    ip, ua = _client_meta(request)
    await team_users_service.record_audit(
        team_id, str(user.id), "group.set_skills",
        request={"group_id": group_id, "skill_ids": body.skill_ids},
        response=result, source_ip=ip, user_agent=ua,
    )
    return result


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
