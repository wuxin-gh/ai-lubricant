"""MCP market API — CRUD for MCP services registry."""
from __future__ import annotations

import json
import os
from typing import Any

import aiohttp
from fastapi import APIRouter, HTTPException, Header
from pydantic import BaseModel, Field

import mcp_plugin_store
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


class MCPEnvVar(BaseModel):
    key: str = Field(..., min_length=1, max_length=100)
    value: str = ""
    secret: bool = False
    description: str = ""


class UpdateMCPEnvVarsRequest(BaseModel):
    items: list[MCPEnvVar] = []


# ── CRUD endpoints ──

@router.get("/catalog")
async def list_catalog() -> list[dict]:
    from db import PostgresClient
    if not PostgresClient.pool:
        return []
    async with PostgresClient.pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT * FROM mcp_services
            WHERE template=TRUE OR (builtin=TRUE AND source='system')
            ORDER BY source NULLS LAST, category, name
            """
        )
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


@router.get("/services/{service_id}/env-vars")
async def list_service_env_vars(service_id: int) -> list[dict]:
    if not await mcp_plugin_store.get_service(service_id):
        raise HTTPException(404, f"MCP service {service_id} not found")
    return await mcp_plugin_store.list_service_env_vars(service_id, mask_secret=True)


@router.put("/services/{service_id}/env-vars")
async def update_service_env_vars(service_id: int, request: UpdateMCPEnvVarsRequest) -> list[dict]:
    if not await mcp_plugin_store.get_service(service_id):
        raise HTTPException(404, f"MCP service {service_id} not found")
    return await mcp_plugin_store.replace_service_env_vars(
        service_id,
        [item.model_dump() for item in request.items],
    )


@router.delete("/services/{service_id}/env-vars/{key}")
async def delete_service_env_var(service_id: int, key: str) -> dict:
    if not await mcp_plugin_store.get_service(service_id):
        raise HTTPException(404, f"MCP service {service_id} not found")
    deleted = await mcp_plugin_store.delete_service_env_var(service_id, key)
    if not deleted:
        raise HTTPException(404, f"MCP env var '{key}' not found")
    return {"ok": True}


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
    return mcp_plugin_store.service_row_to_dict(row)


# ── MCP Runtime: 插件版本管理 + 安全审查 + 热加载 ──
# 这些端点代理到 MCP Runtime 进程（默认 8003）。Runtime 负责实际加载与 AI 审查，
# 主服务只做转发并复用 admin session 鉴权。Runtime 不可达时返回 503。


async def _require_admin(authorization: str | None) -> None:
    from admin import _require_admin as _ra
    await _ra(authorization)


def _runtime_base() -> str:
    host = os.environ.get("MCP_RUNTIME_HOST", "127.0.0.1")
    port = int(os.environ.get("MCP_RUNTIME_PORT", "8003"))
    return f"http://{host}:{port}"


def _runtime_public_base() -> str:
    """Base URL shown to third-party MCP clients.

    MCP_RUNTIME_PUBLIC_URL can be set when clients connect from outside the
    server host; otherwise we expose the local runtime URL.
    """
    return os.environ.get("MCP_RUNTIME_PUBLIC_URL", _runtime_base()).rstrip("/")


async def _runtime_proxy(method: str, path: str, authorization: str | None, *, json_body: Any = None) -> Any:
    """转发请求到 MCP Runtime，透传 admin token 与错误状态码。"""
    url = f"{_runtime_base()}{path}"
    headers = {"Authorization": authorization or ""}
    try:
        async with aiohttp.ClientSession() as session:
            async with session.request(method, url, headers=headers, json=json_body, timeout=aiohttp.ClientTimeout(total=120)) as resp:
                text = await resp.text()
                try:
                    data = json.loads(text) if text else None
                except Exception:
                    data = text
                if resp.status >= 400:
                    raise HTTPException(resp.status, data if isinstance(data, str) else (data or {}).get("detail", text))
                return data
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(503, f"MCP Runtime 不可达: {e}")


@router.get("/runtime/services")
async def runtime_list_services(authorization: str | None = Header(None)):
    await _require_admin(authorization)
    return await _runtime_proxy("GET", "/mcp/admin/services", authorization)


@router.get("/runtime/services/{service_id}/versions")
async def runtime_list_versions(service_id: int, authorization: str | None = Header(None)):
    await _require_admin(authorization)
    return await _runtime_proxy("GET", f"/mcp/admin/services/{service_id}/versions", authorization)


class CreateVersionPayload(BaseModel):
    code: str = ""
    config_json: dict = {}
    author: str = ""
    source: str = "manual"


@router.post("/runtime/services/{service_id}/versions")
async def runtime_create_version(service_id: int, payload: CreateVersionPayload, authorization: str | None = Header(None)):
    await _require_admin(authorization)
    return await _runtime_proxy("POST", f"/mcp/admin/services/{service_id}/versions", authorization, json_body=payload.model_dump())


@router.post("/runtime/versions/{version_id}/security-check")
async def runtime_security_check(version_id: int, authorization: str | None = Header(None)):
    await _require_admin(authorization)
    return await _runtime_proxy("POST", f"/mcp/admin/versions/{version_id}/security-check", authorization)


@router.post("/runtime/versions/{version_id}/activate")
async def runtime_activate(version_id: int, authorization: str | None = Header(None)):
    await _require_admin(authorization)
    return await _runtime_proxy("POST", f"/mcp/admin/versions/{version_id}/activate", authorization)


@router.post("/runtime/services/{service_id}/deactivate")
async def runtime_deactivate(service_id: int, authorization: str | None = Header(None)):
    await _require_admin(authorization)
    return await _runtime_proxy("POST", f"/mcp/admin/services/{service_id}/deactivate", authorization)


@router.post("/runtime/services/{service_id}/start")
async def runtime_start_service(service_id: int, authorization: str | None = Header(None)):
    """启动 MCP 服务：builtin 走 adapter，custom 走 active version 热加载。"""
    await _require_admin(authorization)
    return await _runtime_proxy("POST", f"/mcp/admin/services/{service_id}/start", authorization)


@router.post("/services/{service_id}/start")
async def start_service(service_id: int, authorization: str | None = Header(None)):
    """启动 MCP 服务（管理页使用的短路径）。"""
    return await runtime_start_service(service_id, authorization)


@router.post("/runtime/services/{service_id}/stop")
async def runtime_stop_service(service_id: int, authorization: str | None = Header(None)):
    """停止 MCP 服务：从 runtime 卸载。"""
    await _require_admin(authorization)
    return await _runtime_proxy("POST", f"/mcp/admin/services/{service_id}/stop", authorization)


@router.post("/services/{service_id}/stop")
async def stop_service(service_id: int, authorization: str | None = Header(None)):
    """停止 MCP 服务（管理页使用的短路径）。"""
    return await runtime_stop_service(service_id, authorization)


@router.get("/runtime/services/{service_id}/client-config")
async def runtime_client_config(service_id: int, authorization: str | None = Header(None)):
    """返回第三方客户端连接本 MCP 服务的 SSE 配置片段。"""
    await _require_admin(authorization)
    service = await mcp_plugin_store.get_service(service_id)
    if not service:
        raise HTTPException(404, f"MCP service {service_id} not found")
    name = service["name"]
    base = _runtime_public_base()
    sse_url = f"{base}/mcp/{name}/sse"
    # Claude Desktop 风格的 SSE 配置；其它 MCP 客户端字段名略有差异但结构一致。
    claude_desktop = {
        "mcpServers": {
            name: {"url": sse_url, "transport": "sse"}
        }
    }
    cursor = {
        "mcpServers": {
            name: {"url": sse_url, "transport": "sse"}
        }
    }
    generic = {
        "transport": "sse",
        "url": sse_url,
        "messages_endpoint": f"{base}/mcp/{name}/messages",
        "note": "SSE 连接后，endpoint 事件会返回带 session_id 的 messages 地址。",
    }
    return {
        "service_id": service_id,
        "service_name": name,
        "transport": "sse",
        "sse_url": sse_url,
        "runtime_status": service.get("runtime_status"),
        "enabled": service.get("enabled"),
        "configs": {
            "claude_desktop": claude_desktop,
            "cursor": cursor,
            "generic": generic,
        },
    }


@router.get("/services/{service_id}/client-config")
async def client_config(service_id: int, authorization: str | None = Header(None)):
    """返回第三方客户端连接配置（管理页使用的短路径）。"""
    return await runtime_client_config(service_id, authorization)
