"""C-side memory routes（记忆管理面：预筛 + 人终审 + 作用域列表）。

前缀 ``/api/v1/users/memories``。这是**人**的入口（项目页/小队页「记忆」tab）：

* ``GET  /review``      —— 待审队列（candidate / pre_screened / pending_human）
* ``POST /{id}/screen`` —— 预筛放行（对话者预筛走这里；owner 预筛由 owner agent
  经能力面 ``memory.*`` 驱动，本路由只做人工侧）
* ``POST /{id}/verdict``—— 人终审 accept/reject（终审权只在人）
* ``GET  /scope``       —— 某作用域条目列表（管理面浏览）

agent 侧读写走能力面 ``memory.propose / memory.search``（HTTP
``/api/v1/testing/methods/memory.*`` 与 MCP 双面），不在本路由——本路由不做
agent 写入通道，防止绕过闸门直写 confirmed。
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from . import memory_service
from .deps import get_current_user
from .models import User
from .models_memory import MEMORY_SCOPES

router = APIRouter(prefix="/api/v1/users/memories", tags=["user-platform-memory"])


class ScreenReq(BaseModel):
    pass


class VerdictReq(BaseModel):
    decision: str = Field(pattern="^(accept|reject)$")
    reason: str | None = None


@router.get("/review")
async def list_review_queue(
    scope_type: str | None = Query(default=None),
    scope_id: str | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
    user: User = Depends(get_current_user),
) -> dict:
    """待审队列：candidate（预筛前）+ pre_screened/pending_human（人终审前）。"""
    if scope_type and scope_type not in MEMORY_SCOPES:
        raise HTTPException(400, f"scope_type 必须是 {MEMORY_SCOPES} 之一")
    return {"items": await memory_service.list_for_review(
        scope_type=scope_type, scope_id=scope_id, limit=limit)}


@router.get("/scope/{scope_type}/{scope_id}")
async def list_scope(
    scope_type: str,
    scope_id: str,
    status: str | None = Query(default=None),
    limit: int = Query(default=200, ge=1, le=500),
    user: User = Depends(get_current_user),
) -> dict:
    """某作用域（项目/小队）的记忆列表（管理面浏览）。"""
    if scope_type not in MEMORY_SCOPES:
        raise HTTPException(400, f"scope_type 必须是 {MEMORY_SCOPES} 之一")
    return {"items": await memory_service.list_for_scope(
        scope_type, scope_id, status=status, limit=limit)}


@router.post("/{memory_id}/screen")
async def screen_memory(
    memory_id: str,
    _body: ScreenReq | None = None,
    user: User = Depends(get_current_user),
) -> dict:
    """预筛放行 candidate → pre_screened（人工侧：对话者是人的场景）。"""
    try:
        return {"memory": await memory_service.screen(memory_id, screened_by=f"user:{user.id}")}
    except memory_service.MemoryError as exc:
        raise HTTPException(400, str(exc))


@router.post("/{memory_id}/verdict")
async def verdict_memory(
    memory_id: str,
    body: VerdictReq,
    user: User = Depends(get_current_user),
) -> dict:
    """人终审：accept → confirmed，reject → rejected。终审权只在人。"""
    try:
        return {"memory": await memory_service.verdict(
            memory_id, decision=body.decision, reviewed_by=str(user.id), reason=body.reason)}
    except memory_service.MemoryError as exc:
        raise HTTPException(400, str(exc))


@router.get("/index/{scope_type}/{scope_id}")
async def memory_index(
    scope_type: str,
    scope_id: str,
    limit: int = Query(default=200, ge=1, le=500),
    user: User = Depends(get_current_user),
) -> dict:
    """常驻索引渲染源（confirmed fact 标题行）——前端/调试用；prompt 组装走服务层。"""
    if scope_type not in MEMORY_SCOPES:
        raise HTTPException(400, f"scope_type 必须是 {MEMORY_SCOPES} 之一")
    rows = await memory_service.index_rows(scope_type, scope_id, limit=limit)
    return {"items": rows}
