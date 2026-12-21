"""Squad 路由（``/api/v1/users/squads``）—— 接 service 层。

挂载：``user_platform/__init__.py`` 的 include_router 段（与 task_router / squad
/ work_task 同处，2026-10-27 框架批次已挂载）。Pydantic 入参模型校验在路由层，
业务校验（leader 在 members 内等）在 ``service_squad``。
"""
from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from .deps import get_current_user
from .models import User
from .models_squad import SQUAD_MEMBER_TYPES
from . import service_squad

router = APIRouter(prefix="/api/v1/users/squads", tags=["user-platform-squads"])


# --------------------------------------------------------------------------
# 请求体
# --------------------------------------------------------------------------


class MemberRef(BaseModel):
    type: str
    id: str
    role: str | None = None


class SquadCreateReq(BaseModel):
    name: str = Field(min_length=1)
    project_id: str | None = None
    leader_agent_id: int
    description: str = ""
    instructions: str = ""
    members: list[MemberRef] | None = None
    owner_user_id: str | None = None
    icon: str | None = None


class SquadUpdateReq(BaseModel):
    name: str | None = None
    description: str | None = None
    instructions: str | None = None
    leader_agent_id: int | None = None
    owner_user_id: str | None = None
    enabled: bool | None = None
    icon: str | None = None


class AddMemberReq(BaseModel):
    member_type: str
    member_id: str
    role: str | None = None


class MemberRoleReq(BaseModel):
    member_type: str
    member_id: str
    role: str = ""


class AssignReq(BaseModel):
    task_id: str
    # task_brief 已删（对齐 multica：队长自己读任务，平台只给 id）；
    # Pydantic 默认忽略额外字段，旧客户端 body 里带了也不报错。


def _bad(e: service_squad.SquadError) -> HTTPException:
    # 不存在 / 无项目访问权：统一 404（不泄露小队存在性）。
    # 有读权限但角色不够写：403（对方已能看见这个项目）。
    msg = str(e)
    if "not found" in msg or "access denied" in msg:
        return HTTPException(status_code=404, detail="squad not found")
    if "insufficient project role" in msg:
        return HTTPException(status_code=403, detail="仅项目管理员可以修改小队")
    return HTTPException(status_code=400, detail=msg)


# --------------------------------------------------------------------------
# 端点
# --------------------------------------------------------------------------


@router.post("")
async def create_squad(payload: SquadCreateReq, user: User = Depends(get_current_user)) -> dict:
    """新建小队（调用者须对该项目有写权限）。"""
    # 必须先有项目：以前缺省时把 user.id 当 project_id 落库，产生了一批脏行。
    if not payload.project_id:
        raise HTTPException(status_code=400, detail="project_id 必填")
    try:
        squad = await service_squad.create(
            project_id=uuid.UUID(str(payload.project_id)),
            name=payload.name,
            leader_agent_id=payload.leader_agent_id,
            created_by=user.id,
            description=payload.description,
            instructions=payload.instructions,
            members=[m.model_dump() for m in payload.members] if payload.members else None,
            owner_user_id=uuid.UUID(str(payload.owner_user_id)) if payload.owner_user_id else None,
            icon=payload.icon,
            actor=str(user.id),
        )
    except service_squad.SquadError as e:
        raise _bad(e)
    return service_squad.to_dict(squad)


@router.get("")
async def list_squads(
    project_id: str | None = None,
    enabled_only: bool = True,
    user: User = Depends(get_current_user),
) -> dict:
    """列出当前项目下的小队。"""
    if not project_id:
        raise HTTPException(status_code=400, detail="project_id 必填")
    try:
        rows = await service_squad.list_squads(
        project_id=uuid.UUID(str(project_id)), enabled_only=enabled_only, actor=str(user.id),
    )
    except service_squad.SquadError as e:
        raise _bad(e)
    return {"items": [service_squad.to_dict(r) for r in rows], "total": len(rows)}


@router.get("/meta")
async def squad_meta() -> dict:
    """取值域（前端表单下拉用）。"""
    return {
        "member_types": list(SQUAD_MEMBER_TYPES),
    }


@router.get("/{squad_id}")
async def get_squad(squad_id: uuid.UUID, user: User = Depends(get_current_user)) -> dict:
    """取单个小队（项目内任一角色可读；无权与不存在同为 404）。"""
    try:
        squad = await service_squad.get_squad_for_actor(squad_id, str(user.id))
    except service_squad.SquadError as e:
        raise _bad(e)
    if not squad:
        raise HTTPException(status_code=404, detail="squad not found")
    return service_squad.to_dict(squad)


@router.put("/{squad_id}")
async def update_squad(squad_id: uuid.UUID, payload: SquadUpdateReq, user: User = Depends(get_current_user)) -> dict:
    """改小队属性。"""
    try:
        squad = await service_squad.update(
            squad_id,
            name=payload.name,
            description=payload.description,
            instructions=payload.instructions,
            leader_agent_id=payload.leader_agent_id,
            owner_user_id=uuid.UUID(str(payload.owner_user_id)) if payload.owner_user_id else None,
            enabled=payload.enabled,
            icon=payload.icon,
            actor=str(user.id),
        )
    except service_squad.SquadError as e:
        raise _bad(e)
    return service_squad.to_dict(squad)


@router.post("/{squad_id}/members")
async def add_member(squad_id: uuid.UUID, payload: AddMemberReq, user: User = Depends(get_current_user)) -> dict:
    """加成员。``role`` 三态：缺省不碰既有角色描述；空串清空；非空写入。"""
    if payload.member_type not in SQUAD_MEMBER_TYPES:
        raise HTTPException(status_code=400, detail=f"member_type 必须是 {SQUAD_MEMBER_TYPES}")
    try:
        squad = await service_squad.add_member(
            squad_id, member_type=payload.member_type, member_id=payload.member_id, role=payload.role,
            actor=str(user.id),
        )
    except service_squad.SquadError as e:
        raise _bad(e)
    return service_squad.to_dict(squad)


@router.put("/{squad_id}/members/role")
async def set_member_role(squad_id: uuid.UUID, payload: MemberRoleReq, user: User = Depends(get_current_user)) -> dict:
    """改一个成员的职责描述（给队长名册看）；空串 = 清空回退到指令首行。"""
    if payload.member_type not in SQUAD_MEMBER_TYPES:
        raise HTTPException(status_code=400, detail=f"member_type 必须是 {SQUAD_MEMBER_TYPES}")
    try:
        squad = await service_squad.set_member_role(
            squad_id, member_type=payload.member_type, member_id=payload.member_id, role=payload.role,
            actor=str(user.id),
        )
    except service_squad.SquadError as e:
        raise _bad(e)
    return service_squad.to_dict(squad)


@router.delete("/{squad_id}/members/{member_id}")
async def remove_member(
    squad_id: uuid.UUID,
    member_id: str,
    member_type: str = Query(...),
    user: User = Depends(get_current_user),
) -> dict:
    """移除成员（不许移除 leader 本身）。member_type 走 query。"""
    if member_type not in SQUAD_MEMBER_TYPES:
        raise HTTPException(status_code=400, detail=f"member_type 必须是 {SQUAD_MEMBER_TYPES}")
    try:
        squad = await service_squad.remove_member(
            squad_id, member_type=member_type, member_id=member_id, actor=str(user.id),
        )
    except service_squad.SquadError as e:
        raise _bad(e)
    return service_squad.to_dict(squad)


@router.post("/{squad_id}/assign")
async def assign_squad(squad_id: uuid.UUID, payload: AssignReq, user: User = Depends(get_current_user)) -> dict:
    """把任务派给小队（leader 路由）。"""
    try:
        return await service_squad.assign_to_squad(
            squad_id=squad_id,
            task_id=payload.task_id,
            requester_id=user.id,
            actor=str(user.id),
        )
    except service_squad.SquadError as e:
        raise _bad(e)
