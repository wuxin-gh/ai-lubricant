"""MCP market API — CRUD for MCP services registry."""
from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from agent.mcp_client import MCPManager, MCPServerConfig

router = APIRouter(prefix="/mcp", tags=["mcp"])


# ── Request/Response models ──

class CreateMCPServiceRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=100)
    display_name: str | None = None
    description: str = ""
    category: str = "custom"
    transport: str = "stdio"
    command: str | None = None
    args: list[str] = []
    env_template: dict[str, str] = {}
    url: str | None = None
    icon: str | None = None
    version: str | None = None
    author: str | None = None
    docs_url: str | None = None
    install_command: str | None = None
    source: str | None = None
    template: bool = False
    enabled: bool = True


class UpdateMCPServiceRequest(BaseModel):
    display_name: str | None = None
    description: str | None = None
    category: str | None = None
    transport: str | None = None
    command: str | None = None
    args: list[str] | None = None
    env_template: dict[str, str] | None = None
    url: str | None = None
    icon: str | None = None
    version: str | None = None
    author: str | None = None
    docs_url: str | None = None
    install_command: str | None = None
    enabled: bool | None = None


# ── CRUD endpoints ──

@router.get("/catalog")
async def list_catalog() -> list[dict]:
    from db import PostgresClient
    if not PostgresClient.pool:
        return []
    async with PostgresClient.pool.acquire() as conn:
        rows = await conn.fetch("SELECT * FROM mcp_services WHERE template=TRUE ORDER BY source NULLS LAST, category, name")
    return [_service_row_to_dict(row) for row in rows]


@router.get("/services")
async def list_services() -> list[dict]:
    """列出已安装的 MCP 服务（不包含 template=true 的市场目录项）。"""
    from db import PostgresClient
    if not PostgresClient.pool:
        return []
    async with PostgresClient.pool.acquire() as conn:
        rows = await conn.fetch("SELECT * FROM mcp_services WHERE template=FALSE ORDER BY builtin DESC, id ASC")
    return [_service_row_to_dict(row) for row in rows]


@router.get("/services/{service_id}")
async def get_service(service_id: int) -> dict:
    from db import PostgresClient
    if not PostgresClient.pool:
        raise HTTPException(503, "Database not available")
    async with PostgresClient.pool.acquire() as conn:
        row = await conn.fetchrow("SELECT * FROM mcp_services WHERE id=$1", service_id)
    if not row:
        raise HTTPException(404, f"MCP service {service_id} not found")
    return _service_row_to_dict(row)


@router.post("/services")
async def create_service(request: CreateMCPServiceRequest) -> dict:
    from db import PostgresClient
    if not PostgresClient.pool:
        raise HTTPException(503, "Database not available")
    async with PostgresClient.pool.acquire() as conn:
        try:
            row = await conn.fetchrow(
                """
                INSERT INTO mcp_services(
                    name, display_name, description, category, transport, command, args, env_template,
                    url, icon, version, author, docs_url, install_command, source, template, enabled
                ) VALUES($1,$2,$3,$4,$5,$6,$7::jsonb,$8::jsonb,$9,$10,$11,$12,$13,$14,$15,$16,$17)
                RETURNING *
                """,
                request.name,
                request.display_name or request.name,
                request.description,
                request.category,
                request.transport,
                request.command,
                json.dumps(request.args),
                json.dumps(request.env_template),
                request.url,
                request.icon,
                request.version,
                request.author,
                request.docs_url,
                request.install_command,
                request.source,
                request.template,
                request.enabled,
            )
            return _service_row_to_dict(row)
        except Exception as e:
            if "unique" in str(e).lower() or "duplicate" in str(e).lower():
                raise HTTPException(409, f"MCP service name '{request.name}' already exists")
            raise HTTPException(500, str(e))


@router.patch("/services/{service_id}")
async def update_service(service_id: int, request: UpdateMCPServiceRequest) -> dict:
    from db import PostgresClient
    if not PostgresClient.pool:
        raise HTTPException(503, "Database not available")

    updates = []
    params: list[Any] = [service_id]
    idx = 2

    field_map = {
        "display_name": str, "description": str, "category": str, "transport": str,
        "command": str, "url": str, "icon": str, "version": str,
        "author": str, "docs_url": str, "install_command": str, "enabled": bool,
    }
    for field_name, field_type in field_map.items():
        value = getattr(request, field_name, None)
        if value is not None:
            updates.append(f"{field_name}=${idx}")
            params.append(value)
            idx += 1

    if request.args is not None:
        updates.append(f"args=${idx}::jsonb")
        params.append(json.dumps(request.args))
        idx += 1

    if request.env_template is not None:
        updates.append(f"env_template=${idx}::jsonb")
        params.append(json.dumps(request.env_template))
        idx += 1

    if not updates:
        raise HTTPException(400, "No fields to update")

    updates.append("updated_at=now()")
    set_clause = ", ".join(updates)

    async with PostgresClient.pool.acquire() as conn:
        row = await conn.fetchrow(f"UPDATE mcp_services SET {set_clause} WHERE id=$1 RETURNING *", *params)
    if not row:
        raise HTTPException(404, f"MCP service {service_id} not found")
    return _service_row_to_dict(row)


@router.delete("/services/{service_id}")
async def delete_service(service_id: int) -> dict:
    from db import PostgresClient
    if not PostgresClient.pool:
        raise HTTPException(503, "Database not available")

    async with PostgresClient.pool.acquire() as conn:
        # Prevent deleting builtin services
        builtin = await conn.fetchval("SELECT builtin FROM mcp_services WHERE id=$1", service_id)
        if builtin:
            raise HTTPException(400, "Cannot delete builtin MCP service")
        result = await conn.execute("DELETE FROM mcp_services WHERE id=$1", service_id)

    if result.endswith("0"):
        raise HTTPException(404, f"MCP service {service_id} not found")
    return {"ok": True, "msg": f"MCP service {service_id} deleted"}


@router.post("/services/{service_id}/toggle")
async def toggle_service(service_id: int) -> dict:
    from db import PostgresClient
    if not PostgresClient.pool:
        raise HTTPException(503, "Database not available")
    async with PostgresClient.pool.acquire() as conn:
        row = await conn.fetchrow(
            "UPDATE mcp_services SET enabled = NOT enabled, updated_at=now() "
            "WHERE id=$1 RETURNING id, enabled",
            service_id,
        )
    if not row:
        raise HTTPException(404, f"MCP service {service_id} not found")
    return {"id": row["id"], "enabled": row["enabled"]}


@router.post("/services/{service_id}/test")
async def test_service_connection(service_id: int) -> dict:
    """Test that an MCP service config is usable."""
    from db import PostgresClient
    if not PostgresClient.pool:
        raise HTTPException(503, "Database not available")

    async with PostgresClient.pool.acquire() as conn:
        row = await conn.fetchrow("SELECT * FROM mcp_services WHERE id=$1", service_id)
    if not row:
        raise HTTPException(404, f"MCP service {service_id} not found")

    # Build MCPServerConfig from DB row
    config_dict = {
        "name": row["name"],
        "transport": row["transport"],
        "command": row["command"],
        "args": row["args"] or [],
        "env": row["env_template"] or {},
        "url": row["url"],
        "builtin": row["builtin"],
    }
    config = MCPServerConfig.from_dict(config_dict)
    mgr = MCPManager()
    result = await mgr.test_config(config)
    await mgr.close()
    return result


@router.get("/services/{service_id}/tools")
async def list_service_tools(service_id: int) -> list[dict]:
    """Discover tools from an MCP service."""
    from db import PostgresClient
    if not PostgresClient.pool:
        raise HTTPException(503, "Database not available")

    async with PostgresClient.pool.acquire() as conn:
        row = await conn.fetchrow("SELECT * FROM mcp_services WHERE id=$1", service_id)
    if not row:
        raise HTTPException(404, f"MCP service {service_id} not found")

    config_dict = {
        "name": row["name"],
        "transport": row["transport"],
        "command": row["command"],
        "args": row["args"] or [],
        "env": row["env_template"] or {},
        "url": row["url"],
        "builtin": row["builtin"],
    }
    config = MCPServerConfig.from_dict(config_dict)
    mgr = MCPManager()
    tools = await mgr.discover_tools(config)
    await mgr.close()

    # Cache tools in DB
    async with PostgresClient.pool.acquire() as conn:
        await conn.execute(
            "UPDATE mcp_services SET tools_cache=$1::jsonb, tools_cached_at=now() WHERE id=$2",
            json.dumps([t.__dict__ for t in tools], ensure_ascii=False),
            service_id,
        )

    return [
        {
            "name": t.name,
            "description": t.description,
            "input_schema": t.input_schema,
            "service_name": t.service_name,
        }
        for t in tools
    ]


def _service_row_to_dict(row) -> dict:
    d = dict(row)
    for key in ("created_at", "updated_at", "tools_cached_at"):
        if key in d and d[key] is not None:
            d[key] = d[key].isoformat()
    return d
