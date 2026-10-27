"""Squad 路由（骨架，``/api/v1/users/squads``）。

框架批次（2026-10-27）：路由形状先定下来，**未挂载到主 app**。

TODO(挂载点)：在 ``user_platform/__init__.py``（或 ``main.py``）的
include_router 处加：
    from .routes_squad import router as squad_router
    app.include_router(squad_router)
挂载前，所有端点可达但不生效（service 层全 NotImplementedError）。挂载前请先
确认 service 层已接真业务，否则调用即 500。
"""
from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, HTTPException

from .deps import get_current_user
from .models import User
from . import service_squad

router = APIRouter(prefix="/api/v1/users/squads", tags=["user-platform-squads"])

#: 成员类型取值域（与 models_squad 同口径，路由层做入参校验）。
_MEMBER_TYPES = {"member", "agent"}


@router.post("")
async def create_squad(payload: dict, user: User = Depends(get_current_user)) -> dict:
    """新建小队。TODO：解析 payload → service_squad.create。"""
    raise HTTPException(status_code=501, detail="squads: 框架未接线")


@router.get("")
async def list_squads(
    project_id: str | None = None,
    user: User = Depends(get_current_user),
) -> dict:
    """列出小队。TODO：service_squad.list_squads。"""
    raise HTTPException(status_code=501, detail="squads: 框架未接线")


@router.get("/{squad_id}")
async def get_squad(squad_id: uuid.UUID, user: User = Depends(get_current_user)) -> dict:
    """取单个小队。TODO：service_squad.get，None → 404。"""
    raise HTTPException(status_code=501, detail="squads: 框架未接线")


@router.put("/{squad_id}")
async def update_squad(squad_id: uuid.UUID, payload: dict, user: User = Depends(get_current_user)) -> dict:
    """改小队属性。TODO：service_squad.update。"""
    raise HTTPException(status_code=501, detail="squads: 框架未接线")


@router.post("/{squad_id}/members")
async def add_member(squad_id: uuid.UUID, payload: dict, user: User = Depends(get_current_user)) -> dict:
    """加成员。TODO：校验 type∈{member,agent} → service_squad.add_member。"""
    raise HTTPException(status_code=501, detail="squads: 框架未接线")


@router.delete("/{squad_id}/members/{member_id}")
async def remove_member(
    squad_id: uuid.UUID,
    member_id: str,
    member_type: str = "agent",
    user: User = Depends(get_current_user),
) -> dict:
    """移除成员。TODO：service_squad.remove_member（不许移除 leader）。"""
    raise HTTPException(status_code=501, detail="squads: 框架未接线")


@router.post("/{squad_id}/assign")
async def assign_squad(squad_id: uuid.UUID, payload: dict, user: User = Depends(get_current_user)) -> dict:
    """把任务派给小队（leader 路由）。TODO：service_squad.assign_to_squad。"""
    raise HTTPException(status_code=501, detail="squads: 框架未接线")