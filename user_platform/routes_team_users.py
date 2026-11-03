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

from collections import Counter
from datetime import datetime, time, timedelta, timezone
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel

from .deps import client_meta as _client_meta, get_current_team_id, get_current_user
from .models import TeamMember, User
from .models_project import Project
from .models_task import Task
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



def _as_utc(dt: Any) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _unix(dt: Any) -> int | None:
    dt = _as_utc(dt)
    if dt is None:
        return None
    return int(dt.timestamp())


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _day_start(dt: datetime) -> datetime:
    return datetime.combine(dt.date(), time.min, tzinfo=timezone.utc)


def _range_start(range_key: str, now: datetime) -> datetime:
    if range_key == "today":
        return _day_start(now)
    if range_key == "30d":
        return _day_start(now) - timedelta(days=29)
    return _day_start(now) - timedelta(days=6)


def _trend_points(rows: list[Any], start: datetime, end: datetime, attr: str = "created_at") -> list[dict]:
    counts: Counter[str] = Counter()
    for row in rows:
        dt = _as_utc(getattr(row, attr, None))
        if dt is None or dt < start or dt > end:
            continue
        counts[dt.date().isoformat()] += 1
    days = (end.date() - start.date()).days + 1
    return [
        {"date": (start.date() + timedelta(days=i)).isoformat(), "value": counts[(start.date() + timedelta(days=i)).isoformat()]}
        for i in range(max(days, 1))
    ]


async def _team_user_map(team_id: str) -> tuple[list[TeamMember], dict[str, User]]:
    members = await TeamMember.filter(team_id=team_id)
    user_ids = [m.user_id for m in members]
    users = await User.filter(id__in=user_ids, is_deleted=False) if user_ids else []
    return members, {str(u.id): u for u in users}


# ── dashboard ─────────────────────────────────────────────────────────────────


@router.get("/dashboard")
async def dashboard(
    range: str = Query(default="7d"),
    team_id: str = Depends(get_current_team_id),
) -> dict:
    """Team manager dashboard summary for ``/manager/overview``.

    The frontend expects the upstream ``TeamDashboardResp`` shape. Keep this
    endpoint storage-only: aggregate existing team/project/task/usage rows, and
    return empty arrays rather than failing when optional usage data is absent.
    """
    range_key = range if range in {"today", "7d", "30d"} else "7d"
    now = _utc_now()
    end = now
    start = _range_start(range_key, now)
    today_start = _day_start(now)
    last_7d_start = today_start - timedelta(days=6)

    members, users_by_id = await _team_user_map(team_id)
    user_ids = [m.user_id for m in members if str(m.user_id) in users_by_id]
    user_id_set = {str(uid) for uid in user_ids}

    projects = await Project.filter(user_id__in=user_ids) if user_ids else []
    tasks = await Task.filter(user_id__in=user_ids) if user_ids else []
    # Per-task token accounting (mc_task_usage_stats) is retired storage — the
    # gateway never wrote it, so the aggregate has always been empty and every
    # token-derived metric below reads 0. Real usage now lives in request_logs;
    # wiring the dashboard to it is a separate change, so keep the empty shape.
    usage_rows: list[Any] = []

    project_total = len(projects)
    task_total = len(tasks)
    project_stats = {
        "total": project_total,
        "active_today": sum(1 for p in projects if _as_utc(p.updated_at) and _as_utc(p.updated_at) >= today_start),
        "active_7d": sum(1 for p in projects if _as_utc(p.updated_at) and _as_utc(p.updated_at) >= last_7d_start),
        "daily_created": _trend_points(projects, start, end),
    }
    task_stats = {
        "total": task_total,
        "active_today": sum(1 for t in tasks if _as_utc(t.last_active_at) and _as_utc(t.last_active_at) >= today_start),
        "active_7d": sum(1 for t in tasks if _as_utc(t.last_active_at) and _as_utc(t.last_active_at) >= last_7d_start),
        "daily_created": _trend_points(tasks, start, end),
    }
    conversation_stats = {
        "total": task_total,
        "count_today": sum(1 for t in tasks if _as_utc(t.created_at) and _as_utc(t.created_at) >= today_start),
        "count_7d": sum(1 for t in tasks if _as_utc(t.created_at) and _as_utc(t.created_at) >= last_7d_start),
        "daily_created": _trend_points(tasks, start, end),
    }

    total_tokens = sum(int(u.total_tokens or 0) for u in usage_rows)
    input_tokens = sum(int(u.input_tokens or 0) for u in usage_rows)
    output_tokens = sum(int(u.output_tokens or 0) for u in usage_rows)
    running_tasks = [t for t in tasks if t.status in {"pending", "processing"}]
    finished_tasks = [t for t in tasks if t.status == "finished"]
    durations = [
        (_as_utc(t.completed_at) - _as_utc(t.created_at)).total_seconds()
        for t in finished_tasks
        if _as_utc(t.completed_at) is not None and _as_utc(t.created_at) is not None and _as_utc(t.completed_at) >= _as_utc(t.created_at)
    ]
    active_members = sum(1 for m in members if _as_utc(m.last_active_at) is not None and _as_utc(m.last_active_at) >= last_7d_start)
    total_members = len(user_id_set)

    task_count_by_user: Counter[str] = Counter(str(t.user_id) for t in tasks)
    token_by_user: Counter[str] = Counter()
    requests_by_user: Counter[str] = Counter()
    for row in usage_rows:
        uid = str(row.user_id)
        token_by_user[uid] += int(row.total_tokens or 0)
        requests_by_user[uid] += 1

    active_member_rows = sorted(
        (
            {
                "user_id": uid,
                "name": users_by_id[uid].name,
                "email": users_by_id[uid].email,
                # 分组概念已退役（2026-11），字段保留为空以兼容前端表格列。
                "group_name": None,
                "task_count": task_count_by_user[uid],
                "last_active_at": _unix(next((m.last_active_at for m in members if str(m.user_id) == uid), None)),
            }
            for uid in user_id_set
        ),
        key=lambda item: (item["task_count"], item["last_active_at"] or 0),
        reverse=True,
    )[:5]

    high_consumption = [
        {
            "id": uid,
            "name": users_by_id[uid].name or users_by_id[uid].email or uid,
            "type": "member",
            "total_tokens": tokens,
            "llm_requests": requests_by_user[uid],
            "percent": round(tokens / total_tokens * 100, 2) if total_tokens > 0 else 0,
        }
        for uid, tokens in token_by_user.most_common(5)
        if uid in users_by_id and tokens > 0
    ]
    long_running_tasks = sorted(
        (
            {
                "task_id": str(t.id),
                "title": t.title or t.content,
                "status": t.status,
                "creator": (users_by_id.get(str(t.user_id)).name if users_by_id.get(str(t.user_id)) else None),
                "host_name": None,
                "created_at": _unix(t.created_at),
                "duration": int(((_as_utc(t.completed_at) or now) - _as_utc(t.created_at)).total_seconds()) if _as_utc(t.created_at) else 0,
            }
            for t in tasks
            if t.created_at is not None and t.status in {"pending", "processing"}
        ),
        key=lambda item: item["duration"],
        reverse=True,
    )[:5]

    return {
        "range": range_key,
        "start_at": int(start.timestamp()),
        "end_at": int(end.timestamp()),
        "metrics": {
            "total_members": total_members,
            "active_members": active_members,
            "active_rate": round(active_members / total_members * 100, 2) if total_members else 0,
            "task_count": task_total,
            "running_task_count": len(running_tasks),
            "finished_task_count": len(finished_tasks),
            "average_duration": int(sum(durations) / len(durations)) if durations else 0,
            "llm_requests": len(usage_rows),
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "total_tokens": total_tokens,
            "cached_tokens": 0,
            "cache_hit_rate": 0,
        },
        "project_stats": project_stats,
        "task_stats": task_stats,
        "conversation_stats": conversation_stats,
        "trends": {
            "task_counts": task_stats["daily_created"],
            "token_usage": _trend_points(usage_rows, start, end),
            "active_members": [],
        },
        "insights": {
            "active_members": active_member_rows,
            "high_consumption": high_consumption,
            "long_running_tasks": long_running_tasks,
        },
    }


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
