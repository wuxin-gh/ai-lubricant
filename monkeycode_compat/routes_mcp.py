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

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from .deps import get_current_user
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


@router.get("/upstreams")
async def list_upstreams(user: User = Depends(get_current_user)) -> list[dict]:
    return await mcphub_service.list_upstreams(str(user.id), role=user.role)


@router.post("/upstreams")
async def create_upstream(body: CreateUpstreamReq, user: User = Depends(get_current_user)) -> dict:
    try:
        return await mcphub_service.create_upstream(str(user.id), body.model_dump(exclude_none=True))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="创建上游 MCP 失败") from exc


@router.put("/upstreams/{upstream_id}")
async def update_upstream(
    upstream_id: str, body: UpdateUpstreamReq, user: User = Depends(get_current_user)
) -> dict:
    ok = await mcphub_service.update_upstream(
        str(user.id), upstream_id, body.model_dump(exclude_none=True), role=user.role
    )
    if not ok:
        raise HTTPException(status_code=404, detail="上游 MCP 不存在或无权访问")
    return {"ok": True}


@router.delete("/upstreams/{upstream_id}")
async def delete_upstream(upstream_id: str, user: User = Depends(get_current_user)) -> dict:
    ok = await mcphub_service.delete_upstream(str(user.id), upstream_id, role=user.role)
    if not ok:
        raise HTTPException(status_code=404, detail="上游 MCP 不存在或无权访问")
    return {"deleted": True}


@router.post("/upstreams/{upstream_id}/sync")
async def sync_upstream(upstream_id: str, user: User = Depends(get_current_user)) -> dict:
    # Live tool sync requires the external runtime. When disabled, report clearly
    # rather than failing silently.
    from .agent_compose_client import get_agent_compose_client

    client = get_agent_compose_client()
    if not client.enabled:
        raise HTTPException(
            status_code=503,
            detail="MCP 同步依赖 agent-compose 运行时，当前未启用",
        )
    ok = await mcphub_service.mark_sync_pending(str(user.id), upstream_id, role=user.role)
    if not ok:
        raise HTTPException(status_code=404, detail="上游 MCP 不存在或无权访问")
    return {"ok": True, "sync_status": "pending"}


@router.get("/upstreams/{upstream_id}/tools")
async def list_tools(upstream_id: str, user: User = Depends(get_current_user)) -> list[dict]:
    rows = await mcphub_service.list_tools(str(user.id), upstream_id, role=user.role)
    if rows is None:
        raise HTTPException(status_code=404, detail="上游 MCP 不存在或无权访问")
    return rows


@router.put("/tools/{tool_id}")
async def update_tool_setting(
    tool_id: str, body: UpdateToolSettingReq, user: User = Depends(get_current_user)
) -> dict:
    result = await mcphub_service.set_tool_enabled(str(user.id), tool_id, body.enabled)
    if result is None:
        raise HTTPException(status_code=404, detail="工具不存在")
    return result
