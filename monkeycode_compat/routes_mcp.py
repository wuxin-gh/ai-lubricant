"""C-side mcphub domain routes (``/api/v1/users/mcp``).

Mirrors the MonkeyCode setting/mcp handler contract: user-scoped upstream MCP
servers + their tools + per-user tool settings. Access control lives in
``mcphub_service``. Storage only — never touches the model request pipeline.

This is the MonkeyCode "mcphub" surface (user-level upstream MCP config). It is
entirely separate from this repo's built-in ``mcp/``/``mcp_runtime`` plugin
runtime; the ``mc_`` tables keep them isolated.

The ``/upstreams/{id}/sync`` action triggers a live tool sync against the
upstream, which depends on the external runtime. It degrades to a clear
"not enabled" response when agent-compose orchestration is disabled.
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from .deps import audit_user_action, get_current_user
from .mcp_service import mcphub_service
from .models import User

router = APIRouter(prefix="/api/v1/users/mcp", tags=["monkeycode-mcphub"])


class CreateUpstreamReq(BaseModel):
    name: str
    slug: str | None = None
    url: str
    type: str | None = "server"
    headers: dict | None = None
    description: str | None = None
    enabled: bool | None = True


class UpdateUpstreamReq(BaseModel):
    name: str | None = None
    url: str | None = None
    headers: dict | None = None
    description: str | None = None
    enabled: bool | None = None


class UpdateToolSettingReq(BaseModel):
    enabled: bool


def _resp(data: Any = None) -> dict:
    """MonkeyCode ``web.Resp`` 信封：前端 ``Api.ts``（原生 fetch，不经 endpointMap）
    直接读响应体的 ``{code, message, data}``，``code===0`` 才算成功。routes.py 已是
    这个约定；本域此前返回裸数组/裸 dict，导致前端 ``resp.data.code`` 为 undefined
    误判「加载失败」。统一在此包信封。"""
    return {"code": 0, "message": "", "data": data}


@router.get("/upstreams")
async def list_upstreams(user: User = Depends(get_current_user)) -> dict:
    rows = await mcphub_service.list_upstreams(str(user.id), role=user.role)
    # 前端读 data.items（ListUserMCPUpstreamsResp）。
    return _resp({"items": rows})


@router.post("/upstreams")
async def create_upstream(
    body: CreateUpstreamReq, request: Request, user: User = Depends(get_current_user)
) -> dict:
    try:
        row = await mcphub_service.create_upstream(str(user.id), body.model_dump(exclude_none=True))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="创建上游 MCP 失败") from exc
    await audit_user_action(
        request, user, "mcp.create",
        request_body=body.model_dump(exclude_none=True), response=row,
    )
    return _resp(row)


@router.put("/upstreams/{upstream_id}")
async def update_upstream(
    upstream_id: str, body: UpdateUpstreamReq, request: Request, user: User = Depends(get_current_user)
) -> dict:
    ok = await mcphub_service.update_upstream(
        str(user.id), upstream_id, body.model_dump(exclude_none=True), role=user.role
    )
    if not ok:
        raise HTTPException(status_code=404, detail="上游 MCP 不存在或无权访问")
    await audit_user_action(
        request, user, "mcp.update",
        request_body={"upstream_id": upstream_id, **body.model_dump(exclude_none=True)},
        response={"ok": True},
    )
    return _resp({"ok": True})


@router.delete("/upstreams/{upstream_id}")
async def delete_upstream(
    upstream_id: str, request: Request, user: User = Depends(get_current_user)
) -> dict:
    ok = await mcphub_service.delete_upstream(str(user.id), upstream_id, role=user.role)
    if not ok:
        raise HTTPException(status_code=404, detail="上游 MCP 不存在或无权访问")
    await audit_user_action(
        request, user, "mcp.delete",
        request_body={"upstream_id": upstream_id}, response={"deleted": True},
    )
    return _resp({"deleted": True})


@router.post("/upstreams/{upstream_id}/sync")
async def sync_upstream(
    upstream_id: str, request: Request, user: User = Depends(get_current_user)
) -> dict:
    # Marking an upstream for re-sync is a storage-side operation (the live
    # push to a node's runtime happens later, driven by the in-process node
    # server), so it no longer depends on an external runtime being configured.
    ok = await mcphub_service.mark_sync_pending(str(user.id), upstream_id, role=user.role)
    if not ok:
        raise HTTPException(status_code=404, detail="上游 MCP 不存在或无权访问")
    await audit_user_action(
        request, user, "mcp.sync",
        request_body={"upstream_id": upstream_id}, response={"sync_status": "pending"},
    )
    return _resp({"sync_status": "pending"})


@router.get("/upstreams/{upstream_id}/tools")
async def list_tools(upstream_id: str, user: User = Depends(get_current_user)) -> dict:
    rows = await mcphub_service.list_tools(str(user.id), upstream_id, role=user.role)
    if rows is None:
        raise HTTPException(status_code=404, detail="上游 MCP 不存在或无权访问")
    return _resp({"items": rows})


@router.put("/tools/{tool_id}")
async def update_tool_setting(
    tool_id: str, body: UpdateToolSettingReq, request: Request, user: User = Depends(get_current_user)
) -> dict:
    result = await mcphub_service.set_tool_enabled(str(user.id), tool_id, body.enabled)
    if result is None:
        raise HTTPException(status_code=404, detail="工具不存在")
    await audit_user_action(
        request, user, "mcp.update_tool",
        request_body={"tool_id": tool_id, "enabled": body.enabled}, response=result,
    )
    return _resp(result)
