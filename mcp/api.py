"""MCP market API — CRUD for MCP services registry."""
from __future__ import annotations

import io
import json
import os
import zipfile
from pathlib import Path
from typing import Any
import aiohttp
from fastapi import APIRouter, HTTPException, Header, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

import mcp_plugin_store
from mcp.configuration import (
    ConfigurationConflict, ConfigurationError, ResourceContext, configuration_contract,
    get_resource_adapter, validate_resource_value,
)
from agent.mcp_client import MCPManager, MCPServerConfig

router = APIRouter(prefix="/mcp", tags=["mcp"])


# ── Manifest 加载：内置 MCP 从代码目录读 manifest.json；自定义服务套默认 manifest ──

_REPO_ROOT = Path(__file__).resolve().parent.parent
_BUILTIN_MANIFEST_DIRS = {
    "cdp-bridge": _REPO_ROOT / "mcp_builtin" / "cdp_bridge",
    "mail": _REPO_ROOT / "mcp_builtin" / "mail",
}


_DEFAULT_MANIFEST_ACTIONS = [
    {"id": "info", "label": "基础信息", "panel": "info"},
    {"id": "env", "label": "环境变量", "panel": "env"},
    {"id": "config", "label": "连接配置", "panel": "config"},
    {"id": "tools", "label": "工具列表", "panel": "tools"},
]


def _default_manifest(service: dict) -> dict:
    """自定义 MCP 没有自带 manifest 时套用的默认 manifest。"""
    return {
        "schema": 1,
        "name": service.get("name"),
        "display_name": service.get("display_name") or service.get("name"),
        "description": service.get("description") or "",
        "icon": None,
        "category": service.get("category") or "custom",
        "builtin_rules": {
            "default_installed": False,
            "removable": True,
            "editable_fields": [
                "display_name", "description", "enabled", "command",
                "args", "transport", "url", "env_template",
            ],
        },
        "home_actions": _DEFAULT_MANIFEST_ACTIONS,
        "panels": {
            "info": {"kind": "info", "read_only": False},
            "env": {"kind": "env", "read_only": False},
            "config": {
                "kind": "config",
                "read_only": True,
                "storage": {
                    "type": "api",
                    "get": "/mcp/runtime/services/{service_id}/client-config",
                },
                "copyable": True,
            },
            "tools": {"kind": "tools", "read_only": True},
        },
    }


def _load_builtin_manifest(name: str) -> dict | None:
    """从代码目录读 manifest.json；缺失返回 None。"""
    base = _BUILTIN_MANIFEST_DIRS.get(name)
    if not base:
        return None
    manifest_path = base / "manifest.json"
    if not manifest_path.exists():
        return None
    try:
        return json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception as e:
        return {"_error": f"manifest.json 解析失败: {e}", "name": name}


def _manifest_for_service(service: dict) -> dict:
    """取服务的 manifest：内置优先读文件，没有则默认；自定义走默认。"""
    name = service.get("name")
    if name and service.get("builtin"):
        m = _load_builtin_manifest(name)
        if m and "_error" not in m:
            return m
        if m and "_error" in m:
            return m
    return _default_manifest(service)


def _service_manifest_dir(name: str) -> Path | None:
    """返回内置 MCP 的 manifest 所在目录（用于附件下载相对路径解析）。"""
    return _BUILTIN_MANIFEST_DIRS.get(name)


def _mask_token(t: str) -> str:
    if not t:
        return ""
    tail = t[-4:] if len(t) > 4 else ""
    return f"****{tail}"


# ── 部署形态推导 ──
#
# MCP 生态里混着两类东西，区分它们是「这个进程在哪里跑」的客观事实，不是策略选择：
#
#   进程型（stdio）：npx -y @playwright/mcp、filesystem、git MCP。价值就在于操作本地
#     环境（读工作区、控本机浏览器、跑本地 git）。放服务端则操作的是服务端文件系统，
#     功能直接失效 —— 所以它天生属于节点，由编辑器 CLI 自己拉起（deploy_scope=session）。
#   服务型（remote http/sse）：无状态、无本地依赖，放哪都一样。因此服务端统一接一次，
#     agent 与所有编辑器共用一份配置/token/审计（deploy_scope=server）。
#
# 因此不给使用者「部署到哪」的选择题：stdio 选服务端会操作错机器，remote 选会话是
# 重复连同一端点，两个错误组合都没有正当用途。想让 stdio 全局可用，走 node_hosted
# （节点上托管 + 经节点隧道代理成 remote），而不是在服务端造 stdio 沙箱。

DEPLOY_SCOPE_SERVER = "server"
DEPLOY_SCOPE_SESSION = "session"
DEPLOY_SCOPE_NODE_HOSTED = "node_hosted"

_REMOTE_TRANSPORTS = {"sse", "streamable-http", "http", "websocket", "ws"}


def derive_deploy_scope(transport: str | None, url: str | None = None) -> str:
    """按 transport 客观推导部署形态。remote 类 → server；stdio 类 → session。

    url 只作兜底：有 url 却没写明 transport 的，按远程处理（历史数据里存在这种行）。
    """
    t = (transport or "").strip().lower()
    if t in _REMOTE_TRANSPORTS:
        return DEPLOY_SCOPE_SERVER
    if t == "stdio":
        return DEPLOY_SCOPE_SESSION
    return DEPLOY_SCOPE_SERVER if (url or "").strip() else DEPLOY_SCOPE_SESSION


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
    market_id: str | None = None
    market_version: str = ""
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


class MCPUserRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=100)
    token: str | None = None
    enabled: bool = True
    chat_enabled: bool = False
    description: str = ""


class UpdateMCPUserRequest(BaseModel):
    name: str | None = None
    token: str | None = None
    enabled: bool | None = None
    chat_enabled: bool | None = None
    description: str | None = None


class UpdateMCPServiceUsersRequest(BaseModel):
    user_ids: list[int] = []


class UpdateMCPUserServicesRequest(BaseModel):
    service_ids: list[int] = []


class UpdateMCPServiceAuthRequest(BaseModel):
    auth_enabled: bool = True


class MCPRuntimeSettingsRequest(BaseModel):
    port: int = Field(8003, ge=1, le=65535)
    display_host: str = Field("127.0.0.1", min_length=1, max_length=255)


class McpSopFile(BaseModel):
    name: str
    content: str


class McpSopRequest(BaseModel):
    files: list[McpSopFile] = []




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


@router.get("/services/manifests")
async def list_service_manifests() -> list[dict]:
    """返回所有已安装服务的 manifest + DB runtime 状态。"""
    services = await mcp_plugin_store.list_services()
    out: list[dict] = []
    for service in services:
        manifest = _manifest_for_service(service)
        # 附件下载 URL 由后端补齐，前端只渲染即可。
        assets = []
        for asset in manifest.get("assets") or []:
            a = dict(asset)
            a["download_url"] = f"/mcp/services/{service['name']}/assets/{asset.get('id')}/download"
            assets.append(a)
        if assets:
            manifest = dict(manifest)
            manifest["assets"] = assets
        out.append({"service": service, "manifest": manifest})
    return out


@router.get("/services/{service_name}/assets")
async def list_service_assets(service_name: str) -> dict:
    service = await mcp_plugin_store.get_service_by_name(service_name)
    if not service:
        raise HTTPException(404, f"MCP service '{service_name}' not found")
    manifest = _manifest_for_service(service)
    assets = []
    for asset in manifest.get("assets") or []:
        a = dict(asset)
        a["download_url"] = f"/mcp/services/{service_name}/assets/{asset.get('id')}/download"
        assets.append(a)
    return {"service_name": service_name, "assets": assets}


def _resolve_asset_path(service_name: str, source: str) -> Path:
    base = _service_manifest_dir(service_name)
    if not base:
        raise HTTPException(404, f"No manifest directory for service '{service_name}'")
    target = (base / source).resolve()
    base_resolved = base.resolve()
    if not str(target).startswith(str(base_resolved)):
        raise HTTPException(400, "Invalid asset path")
    if not target.exists():
        raise HTTPException(404, f"Asset source not found: {source}")
    return target


@router.get("/services/{service_name}/assets/{asset_id}/download")
async def download_service_asset(service_name: str, asset_id: str):
    service = await mcp_plugin_store.get_service_by_name(service_name)
    if not service:
        raise HTTPException(404, f"MCP service '{service_name}' not found")
    manifest = _manifest_for_service(service)
    asset = next((a for a in (manifest.get("assets") or []) if a.get("id") == asset_id), None)
    if not asset:
        raise HTTPException(404, f"Asset '{asset_id}' not found")
    source = asset.get("source") or ""
    target = _resolve_asset_path(service_name, source)
    file_name = asset.get("file_name") or target.name
    mime = asset.get("mime") or "application/octet-stream"
    kind = asset.get("kind") or "file"

    if kind == "directory_zip":
        if not target.is_dir():
            raise HTTPException(400, "Asset source is not a directory")
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            for path in target.rglob("*"):
                if path.is_file():
                    zf.write(path, path.relative_to(target.parent).as_posix())
        buf.seek(0)
        headers = {"Content-Disposition": f'attachment; filename="{file_name}"'}
        return StreamingResponse(buf, media_type=mime, headers=headers)

    if kind == "file":
        if not target.is_file():
            raise HTTPException(400, "Asset source is not a file")
        data = target.read_bytes()
        headers = {"Content-Disposition": f'attachment; filename="{file_name}"'}
        return StreamingResponse(io.BytesIO(data), media_type=mime, headers=headers)

    raise HTTPException(400, f"Unsupported asset kind: {kind}")


# ── SOP：内置服务的 SOP markdown 在线读写（写回源 .md 文件） ──

def _service_sop_dir(service_name: str) -> Path | None:
    """内置服务的 sop 目录（与 manifest 同级）。"""
    base = _service_manifest_dir(service_name)
    if not base:
        return None
    return base / "sop"


@router.get("/services/{service_name}/sop")
async def get_service_sop(service_name: str, authorization: str | None = Header(None)) -> dict:
    """读取内置服务 sop/*.md 文件内容。自定义服务返回空列表。"""
    await _require_admin(authorization)
    service = await mcp_plugin_store.get_service_by_name(service_name)
    if not service:
        raise HTTPException(404, f"MCP service '{service_name}' not found")
    sop_dir = _service_sop_dir(service_name)
    files: list[dict] = []
    if sop_dir and sop_dir.is_dir():
        for p in sorted(sop_dir.glob("*.md")):
            files.append({"name": p.name, "content": p.read_text(encoding="utf-8")})
    return {"service_name": service_name, "files": files}


@router.put("/services/{service_name}/sop")
async def update_service_sop(service_name: str, payload: McpSopRequest, authorization: str | None = Header(None)) -> dict:
    """写回 sop/*.md。仅允许覆盖已存在的文件，禁止新建/删除/路径穿越。"""
    await _require_admin(authorization)
    service = await mcp_plugin_store.get_service_by_name(service_name)
    if not service:
        raise HTTPException(404, f"MCP service '{service_name}' not found")
    sop_dir = _service_sop_dir(service_name)
    if not sop_dir or not sop_dir.is_dir():
        raise HTTPException(400, f"Service '{service_name}' has no SOP directory")
    updated: list[dict] = []
    for f in payload.files:
        name = (f.name or "").strip()
        # 仅允许文件名：无路径分隔符、无 .. 。
        if not name or "/" in name or "\\" in name or ".." in name:
            raise HTTPException(400, f"Invalid SOP file name: {f.name!r}")
        if not name.endswith(".md"):
            raise HTTPException(400, f"SOP file must be .md: {name}")
        target = (sop_dir / name).resolve()
        sop_dir_resolved = sop_dir.resolve()
        if not str(target).startswith(str(sop_dir_resolved)):
            raise HTTPException(400, "Invalid SOP path")
        if not target.is_file():
            # 不允许新建文件，避免在仓库里凭空生成 .md。
            raise HTTPException(404, f"SOP file not found: {name}")
        target.write_text(f.content, encoding="utf-8")
        updated.append({"name": name, "bytes": len(f.content.encode("utf-8"))})
    return {"service_name": service_name, "updated": updated}


class ResourceMutationRequest(BaseModel):
    value: dict[str, Any]
    expected_revision: int | None = None


async def _configuration_context(service_id: int, resource_key: str | None = None):
    service = await mcp_plugin_store.get_service(service_id)
    if not service:
        raise HTTPException(404, f"MCP service {service_id} not found")
    manifest = _manifest_for_service(service)
    if int(manifest.get("schema") or 1) < 2:
        raise HTTPException(409, "该服务尚未声明 schema v2 配置契约")
    if resource_key is None:
        return service, manifest
    try:
        definition, adapter = get_resource_adapter(manifest, resource_key)
    except ConfigurationError as exc:
        raise HTTPException(400, str(exc)) from exc
    return ResourceContext(service, definition), adapter


async def _apply_resource_change(service_id: int, definition: dict, authorization: str | None) -> dict | None:
    if "runtime-apply" not in (definition.get("capabilities") or []):
        return None
    # 方向翻转：cdp_client / mail_account 实例携带「可操作用户」，保存后按各实例
    # user_ids 并集回写服务级 mcp_service_users，使连接鉴权 allowed_tokens 立即对齐。
    config_type = str((definition.get("storage") or {}).get("configType") or "")
    if config_type in ("cdp_client", "mail_account"):
        try:
            await mcp_plugin_store.recompute_service_users_from_instances(service_id)
        except Exception as exc:  # noqa: BLE001 — 重算失败不应回滚已保存的实例
            return {"ok": False, "state": "failed", "error": f"授权用户重算失败: {exc}"}
    try:
        result = await _reload_service(service_id, authorization)
    except HTTPException as exc:
        return {"ok": False, "state": "failed", "error": str(exc.detail)}
    if result.get("ok"):
        return {**result, "state": "applied"}
    return {**result, "state": "pending"}


def _resource_capabilities(ctx: ResourceContext, adapter: Any) -> set[str]:
    """Capabilities are allowed only when both manifest and adapter declare them."""
    return set(ctx.definition.get("capabilities") or []) & set(adapter.capabilities)


def _require_resource_capability(ctx: ResourceContext, adapter: Any, capability: str) -> None:
    if capability not in _resource_capabilities(ctx, adapter):
        raise HTTPException(405, f"该资源不支持{capability}")


@router.get("/services/{service_id}/configuration")
async def get_service_configuration(service_id: int, authorization: str | None = Header(None)) -> dict:
    await _require_admin(authorization)
    service, manifest = await _configuration_context(service_id)
    try:
        contract = configuration_contract(manifest)
    except ConfigurationError as exc:
        raise HTTPException(500, str(exc)) from exc
    contract["service_id"] = service_id
    contract["runtime_status"] = service.get("runtime_status")
    # 方向翻转：可操作用户由实例的 user_ids 决定，因此选项给出所有 enabled 用户，
    # 不再按「已授权该服务」预筛（否则会出现先有鸡还是先有蛋）。
    users = await mcp_plugin_store.list_mcp_users(mask_token=True)
    agents = await mcp_plugin_store.list_all_agents_brief()
    contract["reference_options"] = {
        "mcp_users": [
            {"value": user["id"], "label": user["name"]}
            for user in users if user.get("enabled")
        ],
        "agents": [
            {"value": agent["id"], "label": agent.get("display_name") or agent["name"]}
            for agent in agents
        ],
    }
    return contract


@router.get("/services/{service_id}/resources/{resource_key}")
async def list_configuration_resource(
    service_id: int, resource_key: str, parent_id: int | None = None,
    authorization: str | None = Header(None),
) -> dict:
    await _require_admin(authorization)
    ctx, adapter = await _configuration_context(service_id, resource_key)
    try:
        capabilities = sorted(_resource_capabilities(ctx, adapter))
        if ctx.definition.get("cardinality") == "singleton":
            _require_resource_capability(ctx, adapter, "read")
            return {"data": await adapter.get(ctx), "meta": {"capabilities": capabilities}}
        _require_resource_capability(ctx, adapter, "list")
        data = await adapter.list(ctx, {"parent_id": parent_id})
        return {"data": data, "meta": {"capabilities": capabilities, "count": len(data)}}
    except ConfigurationError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.put("/services/{service_id}/resources/{resource_key}")
async def replace_configuration_resource(
    service_id: int, resource_key: str, payload: ResourceMutationRequest,
    authorization: str | None = Header(None),
) -> dict:
    await _require_admin(authorization)
    ctx, adapter = await _configuration_context(service_id, resource_key)
    replace = getattr(adapter, "replace", None)
    _require_resource_capability(ctx, adapter, "replace")
    if not callable(replace):
        raise HTTPException(405, "该资源不支持全量替换")
    values = payload.value.get("items")
    if not isinstance(values, list):
        raise HTTPException(400, "items 必须是数组")
    if payload.expected_revision is None:
        raise HTTPException(400, "全量替换必须提供 expected_revision")
    try:
        for value in values:
            validate_resource_value(ctx.definition, value, partial=False)
        data = await replace(ctx, values)
    except ConfigurationError as exc:
        raise HTTPException(400, str(exc)) from exc
    apply = await _apply_resource_change(service_id, ctx.definition, authorization)
    return {"data": data, "meta": {"apply": apply}}


@router.post("/services/{service_id}/resources/{resource_key}")
async def create_configuration_resource(
    service_id: int, resource_key: str, payload: ResourceMutationRequest,
    parent_id: int | None = None, authorization: str | None = Header(None),
) -> dict:
    await _require_admin(authorization)
    ctx, adapter = await _configuration_context(service_id, resource_key)
    _require_resource_capability(ctx, adapter, "create")
    value = dict(payload.value)
    if parent_id is not None:
        value["parent_id"] = parent_id
    try:
        validate_resource_value(ctx.definition, value, partial=False)
        data = await adapter.create(ctx, value)
    except ConfigurationError as exc:
        raise HTTPException(400, str(exc)) from exc
    apply = await _apply_resource_change(service_id, ctx.definition, authorization)
    meta = {"apply": apply}
    if ctx.definition.get("storage", {}).get("configType") == "cdp_client":
        meta["token_once"] = True
    return {"data": data, "meta": meta}


@router.patch("/services/{service_id}/resources/{resource_key}/{item_id}")
async def update_configuration_resource(
    service_id: int, resource_key: str, item_id: str, payload: ResourceMutationRequest,
    parent_id: int | None = None, authorization: str | None = Header(None),
) -> dict:
    await _require_admin(authorization)
    ctx, adapter = await _configuration_context(service_id, resource_key)
    _require_resource_capability(ctx, adapter, "update")
    patch = dict(payload.value)
    if parent_id is not None:
        patch["parent_id"] = parent_id
    normalized_id: Any = int(item_id) if item_id.isdigit() else item_id
    try:
        validate_resource_value(ctx.definition, patch, partial=True)
        patch["expected_revision"] = payload.expected_revision
        data = await adapter.update(ctx, normalized_id, patch)
    except ConfigurationConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    except ConfigurationError as exc:
        raise HTTPException(400, str(exc)) from exc
    if data is None:
        raise HTTPException(404, "资源记录不存在")
    apply = await _apply_resource_change(service_id, ctx.definition, authorization)
    return {"data": data, "meta": {"apply": apply}}


@router.delete("/services/{service_id}/resources/{resource_key}/{item_id}")
async def delete_configuration_resource(
    service_id: int, resource_key: str, item_id: str, parent_id: int | None = None,
    expected_revision: int | None = None, authorization: str | None = Header(None),
) -> dict:
    await _require_admin(authorization)
    ctx, adapter = await _configuration_context(service_id, resource_key)
    _require_resource_capability(ctx, adapter, "delete")
    normalized_id: Any = int(item_id) if item_id.isdigit() else item_id
    try:
        delete_with_query = getattr(adapter, "delete_with_query", None)
        deleted = await delete_with_query(ctx, normalized_id, {"parent_id": parent_id}, expected_revision) if callable(delete_with_query) else await adapter.delete(ctx, normalized_id, expected_revision)
    except ConfigurationConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    except ConfigurationError as exc:
        raise HTTPException(400, str(exc)) from exc
    if not deleted:
        raise HTTPException(404, "资源记录不存在")
    apply = await _apply_resource_change(service_id, ctx.definition, authorization)
    return {"data": {"ok": True}, "meta": {"apply": apply}}


class ResourceActionRequest(BaseModel):
    expected_revision: int | None = None


@router.post("/services/{service_id}/resources/{resource_key}/{item_id}/rotate-token")
async def rotate_configuration_resource_token(
    service_id: int, resource_key: str, item_id: str, response: Response,
    payload: ResourceActionRequest = ResourceActionRequest(), authorization: str | None = Header(None),
) -> dict:
    await _require_admin(authorization)
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
    response.headers["Pragma"] = "no-cache"
    ctx, adapter = await _configuration_context(service_id, resource_key)
    rotate = getattr(adapter, "rotate_token", None)
    if not callable(rotate):
        raise HTTPException(405, "该资源不支持 token 轮换")
    normalized_id: Any = int(item_id) if item_id.isdigit() else item_id
    try:
        data = await rotate(ctx, normalized_id, payload.expected_revision)
    except ConfigurationConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    except ConfigurationError as exc:
        raise HTTPException(400, str(exc)) from exc
    if data is None:
        raise HTTPException(404, "资源记录不存在")
    apply = await _apply_resource_change(service_id, ctx.definition, authorization)
    return {"data": data, "meta": {"apply": apply, "token_once": True}}


@router.post("/services/{service_id}/resources/{resource_key}/{item_id}/revoke")
async def revoke_configuration_resource_token(
    service_id: int, resource_key: str, item_id: str, payload: ResourceActionRequest = ResourceActionRequest(),
    authorization: str | None = Header(None),
) -> dict:
    await _require_admin(authorization)
    ctx, adapter = await _configuration_context(service_id, resource_key)
    revoke = getattr(adapter, "revoke_token", None)
    if not callable(revoke):
        raise HTTPException(405, "该资源不支持 token 撤销")
    normalized_id: Any = int(item_id) if item_id.isdigit() else item_id
    try:
        data = await revoke(ctx, normalized_id, payload.expected_revision)
    except ConfigurationConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    except ConfigurationError as exc:
        raise HTTPException(400, str(exc)) from exc
    if data is None:
        raise HTTPException(404, "资源记录不存在")
    apply = await _apply_resource_change(service_id, ctx.definition, authorization)
    return {"data": data, "meta": {"apply": apply}}


@router.post("/services/{service_id}/actions/{action_key}")
async def execute_configuration_action(
    service_id: int, action_key: str, payload: ResourceMutationRequest, response: Response,
    authorization: str | None = Header(None),
) -> dict:
    await _require_admin(authorization)
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
    response.headers["Pragma"] = "no-cache"
    service, manifest = await _configuration_context(service_id)
    action = ((manifest.get("config") or {}).get("actions") or {}).get(action_key)
    if not isinstance(action, dict):
        raise HTTPException(404, f"未知配置动作: {action_key}")
    action_schema = action.get("inputSchema") or {"type": "object", "properties": {}}
    try:
        validate_resource_value({"schema": action_schema}, payload.value, partial=False)
    except ConfigurationError as exc:
        raise HTTPException(400, str(exc)) from exc
    if action.get("resource") and action.get("operation") in {"rotate-token", "revoke"}:
        resource_key = str(action["resource"])
        ctx, adapter = await _configuration_context(service_id, resource_key)
        item_id = payload.value.get("id", payload.value.get("client_id"))
        if item_id in (None, ""):
            raise HTTPException(400, "id 或 client_id 为必填项")
        method_name = "rotate_token" if action["operation"] == "rotate-token" else "revoke_token"
        method = getattr(adapter, method_name, None)
        if not callable(method):
            raise HTTPException(405, "该资源不支持此动作")
        normalized_id: Any = int(item_id) if str(item_id).isdigit() else str(item_id)
        try:
            data = await method(ctx, normalized_id, payload.value.get("expected_revision"))
        except ConfigurationError as exc:
            raise HTTPException(400, str(exc)) from exc
        if data is None:
            raise HTTPException(404, "资源记录不存在")
        apply = await _apply_resource_change(service_id, ctx.definition, authorization)
        return {"data": data, "meta": {"apply": apply, "token_once": action["operation"] == "rotate-token"}}
    binding = str(action.get("binding") or "")
    if not binding:
        raise HTTPException(500, f"配置动作 binding 无效: {action_key}")
    return await _runtime_proxy(
        "POST", f"/mcp/admin/services/{service_id}/actions/{action_key}", authorization,
        json_body=payload.value,
    )


@router.get("/services/{service_id}/views/{view_key}")
async def query_configuration_view(
    service_id: int, view_key: str, request: Request, authorization: str | None = Header(None),
) -> dict:
    await _require_admin(authorization)
    _service, manifest = await _configuration_context(service_id)
    view = ((manifest.get("config") or {}).get("views") or {}).get(view_key)
    if not isinstance(view, dict) or not str(view.get("binding") or ""):
        raise HTTPException(404, f"未知配置视图: {view_key}")
    arguments = dict(request.query_params)
    schema = view.get("querySchema") or {"type": "object", "properties": {}}
    if schema.get("properties"):
        try:
            arguments = validate_resource_value({"schema": schema}, arguments, partial=False)
        except ConfigurationError as exc:
            raise HTTPException(400, str(exc)) from exc
    return await _runtime_proxy(
        "GET", f"/mcp/admin/services/{service_id}/views/{view_key}", authorization,
        query=arguments,
    )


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
async def list_service_env_vars(service_id: int, authorization: str | None = Header(None)) -> list[dict]:
    await _require_admin(authorization)
    if not await mcp_plugin_store.get_service(service_id):
        raise HTTPException(404, f"MCP service {service_id} not found")
    return await mcp_plugin_store.list_service_env_vars(service_id, mask_secret=True)


@router.put("/services/{service_id}/env-vars")
async def update_service_env_vars(service_id: int, request: UpdateMCPEnvVarsRequest, authorization: str | None = Header(None)) -> list[dict]:
    await _require_admin(authorization)
    if not await mcp_plugin_store.get_service(service_id):
        raise HTTPException(404, f"MCP service {service_id} not found")
    saved = await mcp_plugin_store.replace_service_env_vars(
        service_id,
        [item.model_dump() for item in request.items],
    )
    await _reload_service(service_id, authorization)
    return saved


@router.delete("/services/{service_id}/env-vars/{key}")
async def delete_service_env_var(service_id: int, key: str, authorization: str | None = Header(None)) -> dict:
    await _require_admin(authorization)
    if not await mcp_plugin_store.get_service(service_id):
        raise HTTPException(404, f"MCP service {service_id} not found")
    deleted = await mcp_plugin_store.delete_service_env_var(service_id, key)
    if not deleted:
        raise HTTPException(404, f"MCP env var '{key}' not found")
    return {"ok": True}


@router.get("/runtime-settings")
async def get_runtime_settings(authorization: str | None = Header(None)) -> dict:
    """读取 MCP Runtime 端口与连接配置显示地址。"""
    await _require_admin(authorization)
    settings = _runtime_settings()
    settings["connection_base"] = _runtime_public_base()
    return settings


@router.put("/runtime-settings")
async def update_runtime_settings(payload: MCPRuntimeSettingsRequest, authorization: str | None = Header(None)) -> dict:
    """保存 MCP 对外连接显示设置（端口 + IP）。

    MCP Runtime 已合并进主程序，这两项不再控制内部监听端口/进程，仅用于拼接连接
    配置里展示给外部 MCP 客户端的 SSE / WebSocket 地址（外部经反向代理接入时的对外
    端口与 IP，可与主服务内部监听端口不同）。保存即用于后续生成连接串，无需重启。
    """
    await _require_admin(authorization)
    display_host = payload.display_host.strip().rstrip("/")
    if not display_host:
        raise HTTPException(400, "连接显示 IP 不能为空")
    if "://" in display_host or "/" in display_host or ":" in display_host or any(ch.isspace() for ch in display_host):
        raise HTTPException(400, "连接显示 IP 只填写 IP 或域名，不要包含协议、端口或路径")
    import config
    main_config = await config.CONFIG_STORE.read_main_async()
    updated = dict(main_config)
    updated["mcp_runtime"] = {"port": payload.port, "display_host": display_host}
    await config.CONFIG_STORE.write_main_async(updated)
    return {
        "port": payload.port,
        "display_host": display_host,
        "connection_base": _runtime_public_base(),
    }


@router.get("/market-settings")
async def get_market_settings(authorization: str | None = Header(None)) -> dict:
    await _require_admin(authorization)
    users = await mcp_plugin_store.list_mcp_users(mask_token=True)
    services = await mcp_plugin_store.list_services()
    service_rows = []
    for service in services:
        auth = await mcp_plugin_store.get_service_auth(service["id"])
        service_rows.append({
            "id": service["id"], "name": service["name"],
            "display_name": service.get("display_name") or service["name"],
            "enabled": bool(service.get("enabled")), "auth_enabled": auth["auth_enabled"],
        })
    for user in users:
        user["service_ids"] = await mcp_plugin_store.list_services_for_mcp_user(user["id"])
    return {"users": users, "services": service_rows}


@router.put("/market-settings/users/{user_id}/services")
async def set_market_user_services(
    user_id: int,
    payload: UpdateMCPUserServicesRequest,
    authorization: str | None = Header(None),
) -> dict:
    await _require_admin(authorization)
    if not await mcp_plugin_store.get_mcp_user(user_id):
        raise HTTPException(404, f"MCP user {user_id} not found")
    try:
        before, after = await mcp_plugin_store.set_services_for_mcp_user(user_id, payload.service_ids)
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc
    await _reload_services(set(before) | set(after), authorization)
    return {"user_id": user_id, "service_ids": after}


# ── MCP 用户体系：全局共享，服务间用授权区分 ──

@router.get("/users")
async def list_users(authorization: str | None = Header(None)) -> list[dict]:
    await _require_admin(authorization)
    return await mcp_plugin_store.list_mcp_users(mask_token=True)


@router.post("/users")
async def create_user(payload: MCPUserRequest, authorization: str | None = Header(None)) -> dict:
    """创建 MCP 用户；token 不传则系统生成。创建响应返回真实 token（仅此一次可见）。"""
    await _require_admin(authorization)
    return await mcp_plugin_store.create_mcp_user(
        payload.name,
        token=payload.token,
        description=payload.description,
        enabled=payload.enabled,
        chat_enabled=payload.chat_enabled,
    )


@router.patch("/users/{user_id}")
async def update_user(user_id: int, payload: UpdateMCPUserRequest, authorization: str | None = Header(None)) -> dict:
    await _require_admin(authorization)
    assigned_services = await mcp_plugin_store.list_services_for_mcp_user(user_id)
    result = await mcp_plugin_store.update_mcp_user(
        user_id,
        name=payload.name,
        token=payload.token,
        description=payload.description,
        enabled=payload.enabled,
        chat_enabled=payload.chat_enabled,
    )
    if not result:
        raise HTTPException(404, f"MCP user {user_id} not found")
    if payload.enabled is not None or payload.token:
        await _reload_services(set(assigned_services), authorization)
    return result


@router.delete("/users/{user_id}")
async def delete_user(user_id: int, authorization: str | None = Header(None)) -> dict:
    await _require_admin(authorization)
    assigned_services = await mcp_plugin_store.list_services_for_mcp_user(user_id)
    if not await mcp_plugin_store.delete_mcp_user(user_id):
        raise HTTPException(404, f"MCP user {user_id} not found")
    await _reload_services(set(assigned_services), authorization)
    return {"ok": True}


@router.post("/users/{user_id}/rotate-token")
async def rotate_user_token(user_id: int, authorization: str | None = Header(None)) -> dict:
    """重新生成 token；返回完整新 token。"""
    await _require_admin(authorization)
    assigned_services = await mcp_plugin_store.list_services_for_mcp_user(user_id)
    result = await mcp_plugin_store.rotate_mcp_user_token(user_id)
    if not result:
        raise HTTPException(404, f"MCP user {user_id} not found")
    await _reload_services(set(assigned_services), authorization)
    return result


# ── 服务 ↔ 用户 授权关系 ──

@router.get("/services/{service_id}/users")
async def list_service_users(service_id: int, authorization: str | None = Header(None)) -> dict:
    await _require_admin(authorization)
    if not await mcp_plugin_store.get_service(service_id):
        raise HTTPException(404, f"MCP service {service_id} not found")
    user_ids = await mcp_plugin_store.list_service_users(service_id)
    auth = await mcp_plugin_store.get_service_auth(service_id)
    return {
        "service_id": service_id,
        "user_ids": user_ids,
        "auth_enabled": auth["auth_enabled"],
    }


@router.put("/services/{service_id}/users")
async def set_service_users(service_id: int, payload: UpdateMCPServiceUsersRequest, authorization: str | None = Header(None)) -> dict:
    """全量替换授权用户列表。保存后自动重新加载服务配置（无需重启）。"""
    await _require_admin(authorization)
    if not await mcp_plugin_store.get_service(service_id):
        raise HTTPException(404, f"MCP service {service_id} not found")
    user_ids = await mcp_plugin_store.set_service_users(service_id, payload.user_ids)
    await _reload_service(service_id, authorization)
    return {"service_id": service_id, "user_ids": user_ids}


@router.put("/services/{service_id}/auth")
async def set_service_auth(service_id: int, payload: UpdateMCPServiceAuthRequest, authorization: str | None = Header(None)) -> dict:
    """开关访问控制。保存后自动重新加载服务配置（无需重启）。"""
    await _require_admin(authorization)
    service = await mcp_plugin_store.get_service(service_id)
    if not service:
        raise HTTPException(404, f"MCP service {service_id} not found")
    if service.get("name") == "cdp-bridge" and not payload.auth_enabled:
        raise HTTPException(409, "CDP Bridge 必须开启 MCP 用户身份鉴权")
    result = await mcp_plugin_store.set_service_auth_enabled(service_id, payload.auth_enabled)
    if not result:
        raise HTTPException(404, f"MCP service {service_id} not found")
    await _reload_service(service_id, authorization)
    return {"service_id": service_id, "auth_enabled": result["auth_enabled"]}


@router.post("/services")
async def create_service(request: CreateMCPServiceRequest, authorization: str | None = Header(None)) -> dict:
    await _require_admin(authorization)
    from db import PostgresClient
    if not PostgresClient.pool:
        raise HTTPException(503, "Database not available")
    scope = derive_deploy_scope(request.transport, request.url)
    # session 形态（stdio）没有「安装」动作：它只是让使用者的 MCP 选项里多一个可选项，
    # 进程由编辑器 CLI 在节点上自己拉起。所以直接以 ready 落库，避免前端显示一个永远
    # 不会推进的假进度条。install_state 随 INSERT 一起写，不能在持有本连接时再去
    # mark_install_state——那会二次 acquire，池大小为 1 时自锁。
    session_ready = scope == DEPLOY_SCOPE_SESSION and not request.template
    install_state = "ready" if session_ready else "created"
    install_step = "随会话在节点启动" if session_ready else ""
    async with PostgresClient.pool.acquire() as conn:
        try:
            row = await conn.fetchrow(
                """
                INSERT INTO mcp_services(
                    name, display_name, description, category, transport, command, args, env_template,
                    url, icon, version, author, docs_url, install_command, source, market_id, market_version, template, enabled,
                    deploy_scope, install_state, install_step
                ) VALUES($1,$2,$3,$4,$5,$6,$7::jsonb,$8::jsonb,$9,$10,$11,$12,$13,$14,$15,$16,$17,$18,$19,$20,$21,$22)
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
                request.market_id,
                request.market_version,
                request.template,
                request.enabled,
                scope,
                install_state,
                install_step,
            )
            service = _service_row_to_dict(row)
        except Exception as e:
            if "unique" in str(e).lower() or "duplicate" in str(e).lower():
                raise HTTPException(409, f"MCP service name '{request.name}' already exists")
            raise HTTPException(500, str(e))

    # 连接已归还后再拉起编排：installer 自己要取连接写状态。
    if scope == DEPLOY_SCOPE_SERVER and not request.template:
        # 全局远程形态：后台拉起安装编排（configuring->starting->testing->ready）。
        # 不阻塞 create 请求；前端轮询 install/status。
        from mcp_runtime.installer import kick_off_install
        kick_off_install(service["id"])
    return service


@router.patch("/services/{service_id}")
async def update_service(service_id: int, request: UpdateMCPServiceRequest, authorization: str | None = Header(None)) -> dict:
    await _require_admin(authorization)
    from db import PostgresClient
    if not PostgresClient.pool:
        raise HTTPException(503, "Database not available")

    # 先取服务行，按 manifest 的 editable_fields 收紧可改字段（内置服务不能改启动命令等）。
    async with PostgresClient.pool.acquire() as conn:
        row = await conn.fetchrow("SELECT * FROM mcp_services WHERE id=$1", service_id)
    if not row:
        raise HTTPException(404, f"MCP service {service_id} not found")
    service = _service_row_to_dict(row)
    manifest = _manifest_for_service(service)
    rules = manifest.get("builtin_rules") or {}
    allowed = set(rules.get("editable_fields") or [])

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
            if allowed and field_name not in allowed:
                raise HTTPException(403, f"字段 '{field_name}' 不允许修改（当前服务 manifest 限制可编辑字段：{sorted(allowed)}）")
            updates.append(f"{field_name}=${idx}")
            params.append(value)
            idx += 1

    if request.args is not None:
        if allowed and "args" not in allowed:
            raise HTTPException(403, "字段 'args' 不允许修改")
        updates.append(f"args=${idx}::jsonb")
        params.append(json.dumps(request.args))
        idx += 1

    if request.env_template is not None:
        if allowed and "env_template" not in allowed:
            raise HTTPException(403, "字段 'env_template' 不允许修改")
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
    updated_service = _service_row_to_dict(row)
    if request.enabled is not None:
        await _reload_service(service_id, authorization)
    return updated_service


@router.delete("/services/{service_id}")
async def delete_service(service_id: int, authorization: str | None = Header(None)) -> dict:
    await _require_admin(authorization)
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
async def toggle_service(service_id: int, authorization: str | None = Header(None)) -> dict:
    await _require_admin(authorization)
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
    apply = await _reload_service(service_id, authorization)
    return {"id": row["id"], "enabled": row["enabled"], "apply": {**apply, "state": "applied" if apply.get("ok") else "pending"}}


@router.post("/services/{service_id}/install/retry")
async def retry_install(service_id: int, authorization: str | None = Header(None)) -> dict:
    """重跑安装编排（从当前失败步推进）。session 形态无安装流程，直接返回 ready。"""
    await _require_admin(authorization)
    from db import PostgresClient
    if not PostgresClient.pool:
        raise HTTPException(503, "Database not available")
    async with PostgresClient.pool.acquire() as conn:
        row = await conn.fetchrow("SELECT deploy_scope FROM mcp_services WHERE id=$1", service_id)
    if not row:
        raise HTTPException(404, f"MCP service {service_id} not found")
    if (row.get("deploy_scope") or "server") == DEPLOY_SCOPE_SESSION:
        await mcp_plugin_store.mark_install_state(service_id, "ready", step="随会话在节点启动")
        return {"service_id": service_id, "install_state": "ready"}
    from mcp_runtime.installer import kick_off_install
    kick_off_install(service_id)
    return {"service_id": service_id, "install_state": "starting"}


class DeployToNodeRequest(BaseModel):
    node_id: str = Field(..., min_length=1, max_length=100)


@router.post("/services/{service_id}/deploy-to-node")
async def deploy_service_to_node(
    service_id: int, req: DeployToNodeRequest, authorization: str | None = Header(None)
) -> dict:
    """形态 C：把一个 stdio MCP 部署到执行节点上常驻，并代理成全局可用的 remote。

    部署成功后 deploy_scope 变为 node_hosted，随即走形态 A 的安装状态机
    （starting->testing->ready）——testing 会经隧道真列一次工具，顺带验证隧道通。
    """
    await _require_admin(authorization)
    from mcp_runtime.node_hosted import NodeHostedError, deploy_to_node

    try:
        result = await deploy_to_node(service_id, req.node_id.strip())
    except NodeHostedError as e:
        raise HTTPException(400, str(e))
    from mcp_runtime.installer import kick_off_install
    kick_off_install(service_id)
    # 裸 dict，与同级 install/status、start、stop 等路由一致（这些走 request.get/post
    # 直取 data，不是 monkeycode 的 {code,message,data} 信封链路）
    return result


@router.post("/services/{service_id}/undeploy-from-node")
async def undeploy_service_from_node(
    service_id: int, authorization: str | None = Header(None)
) -> dict:
    """杀掉节点上的托管进程并把服务打回 session 形态。"""
    await _require_admin(authorization)
    from mcp_runtime.node_hosted import stop_on_node

    stopped = await stop_on_node(service_id)
    from db import PostgresClient
    if PostgresClient.pool:
        async with PostgresClient.pool.acquire() as conn:
            await conn.execute(
                "UPDATE mcp_services SET deploy_scope=$2, install_state='ready', "
                "install_step='随会话在节点启动', updated_at=now() WHERE id=$1",
                service_id, DEPLOY_SCOPE_SESSION,
            )
    return {"stopped": stopped}


@router.get("/services/{service_id}/install/status")
async def get_install_status(service_id: int, authorization: str | None = Header(None)) -> dict:
    """前端轮询安装进度用。"""
    await _require_admin(authorization)
    state = await mcp_plugin_store.get_install_state(service_id)
    if not state:
        raise HTTPException(404, f"MCP service {service_id} not found")
    return state


@router.post("/services/{service_id}/test")
async def test_service_connection(service_id: int, authorization: str | None = Header(None)) -> dict:
    """Test that an MCP service config is usable."""
    await _require_admin(authorization)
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
async def list_service_tools(service_id: int, refresh: bool = False) -> list[dict]:
    """Return cached tools, or force a runtime rediscovery with ``refresh=true``."""
    service = await mcp_plugin_store.get_service(service_id)
    if not service:
        raise HTTPException(404, f"MCP service {service_id} not found")

    cached = service.get("tools_cache")
    if cached and not refresh:
        out = []
        for t in cached:
            if not isinstance(t, dict):
                continue
            out.append({
                "name": t.get("name") or "",
                "description": t.get("description") or "",
                "input_schema": t.get("input_schema") or t.get("inputSchema") or {"type": "object", "properties": {}},
                "service_name": t.get("service_name") or service["name"],
            })
        if out:
            return out

    config = MCPServerConfig.from_dict({
        "name": service["name"], "transport": service.get("transport"),
        "command": service.get("command"), "args": service.get("args") or [],
        "env": service.get("env_template") or {}, "url": service.get("url"),
        "builtin": service.get("builtin"),
    })
    mgr = MCPManager()
    try:
        tools = await mgr.discover_tools(config)
    except Exception as exc:
        if refresh:
            raise HTTPException(503, f"无法从 MCP Runtime 刷新工具: {exc}") from exc
        raise
    finally:
        await mgr.close()

    normalized = [
        {"name": t.name, "description": t.description, "input_schema": t.input_schema, "service_name": t.service_name}
        for t in tools
    ]
    from db import PostgresClient
    if PostgresClient.pool:
        async with PostgresClient.pool.acquire() as conn:
            await conn.execute(
                "UPDATE mcp_services SET tools_cache=$1::jsonb, tools_cached_at=now() WHERE id=$2",
                json.dumps(normalized, ensure_ascii=False), service_id,
            )
    return normalized


def _service_row_to_dict(row) -> dict:
    return mcp_plugin_store.service_row_to_dict(row)


def _infer_type(value: Any) -> str:
    """按默认值推断字段类型；None/未知一律 string。"""
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    return "string"


def _agent_config_schema(service: dict, version: dict | None = None) -> dict:
    """聚合服务的 per-agent 可配置参数 schema。

    来源：
      1. manifest.agent_config.fields（内置/市场声明，优先级最高）
      2. active version config_json.agent_config.fields 或 config_schema 中 scope='agent' 的字段

    注意：env_template 是服务运行配置（端口、token、secret 等），不自动暴露为 Agent 配置；
    需要出现在 Agent 编辑器里的字段必须显式声明为 agent_config。

    同 key 去重：manifest > config_json。返回 {service_name, fields}。
    version 由路由层异步取好后传入；纯函数，便于单测。
    """
    name = service.get("name") or ""
    fields: list[dict] = []
    seen: set[str] = set()

    def add_field(f: dict, source: str) -> None:
        if not isinstance(f, dict):
            return
        key = f.get("key")
        if not key or key in seen:
            return
        seen.add(key)
        fields.append({
            "key": key,
            "label": f.get("label") or key,
            "type": f.get("type") or _infer_type(f.get("default")),
            "default": f.get("default"),
            "description": f.get("description") or "",
            "required": bool(f.get("required")),
            "enum": f.get("enum"),
            "secret": bool(f.get("secret")),
            "source": source,
        })

    # 1) manifest.agent_config.fields —— 优先级最高，先放进去
    manifest = _manifest_for_service(service) or {}
    for f in (manifest.get("agent_config") or {}).get("fields", []) or []:
        add_field(f, "manifest")

    # 2) active version config_json —— 仅接收显式声明为 Agent 侧配置的字段
    if version:
        cfg_json = version.get("config_json") or {}
        if isinstance(cfg_json, dict):
            agent_fields = (cfg_json.get("agent_config") or {}).get("fields")
            if isinstance(agent_fields, list):
                entries = [f for f in agent_fields if isinstance(f, dict)]
            else:
                declared = cfg_json.get("config_schema")
                entries = [
                    f for f in declared
                    if isinstance(f, dict) and f.get("scope") == "agent"
                ] if isinstance(declared, list) else []
            for f in entries:
                add_field(f, "config_json")

    return {"service_name": name, "fields": fields}


@router.get("/services/{service_id}/agent-config-schema")
async def get_service_agent_config_schema(service_id: int, authorization: str | None = Header(None)) -> dict:
    """返回 MCP 服务在 Agent 编辑器里可配置的参数 schema（显式 agent_config 声明）。"""
    await _require_admin(authorization)
    from db import PostgresClient
    if not PostgresClient.pool:
        raise HTTPException(503, "Database not available")
    service = await mcp_plugin_store.get_service(service_id)
    if not service:
        raise HTTPException(404, f"MCP service {service_id} not found")
    version = await mcp_plugin_store.get_active_version(service_id)
    return _agent_config_schema(service, version)


# ── MCP Runtime: 插件版本管理 + 安全审查 + 热加载 ──
# 这些端点代理到 MCP Runtime 进程（默认 8003）。Runtime 负责实际加载与 AI 审查，
# 主服务只做转发并复用 admin session 鉴权。Runtime 不可达时返回 503。


async def _require_admin(authorization: str | None) -> None:
    from admin import _require_admin as _ra
    await _ra(authorization)


def _runtime_settings() -> dict:
    """读取 MCP 连接展示设置（对外拼接 SSE / CDP WS 地址用）。

    MCP Runtime 已合并进主程序：SSE 网关与 CDP WS 会话（/mcp/cdp-bridge/session）都
    挂在**主服务端口**上，退役的独立进程端口 8003 已无人监听。故默认端口跟随主服务
    端口（env.ini [server] port），不再写死 8003——否则前端接入教程/扩展默认地址会
    指向一个连不上的端口。admin 可另存 mcp_runtime.port/display_host 覆盖，用于外部
    经反向代理接入时展示与内部监听不同的对外端口 / IP。
    """
    try:
        import config
        main_config = config.CONFIG_STORE.read_main()
    except Exception:
        main_config = {}
    saved = main_config.get("mcp_runtime") or {}
    server_port = int((main_config.get("server") or {}).get("port") or 8001)
    default_port = int(os.environ.get("MCP_RUNTIME_PORT") or server_port)
    default_host = "127.0.0.1"
    port = int(saved.get("port") or default_port)
    display_host = str(saved.get("display_host") or default_host).strip() or default_host
    return {"port": port, "display_host": display_host}


def _runtime_public_base() -> str:
    """返回第三方客户端连接配置中显示的地址。"""
    settings = _runtime_settings()
    host = settings["display_host"]
    return f"http://{host}:{settings['port']}"


async def _runtime_proxy(method: str, path: str, authorization: str | None, *, json_body: Any = None, query: dict[str, Any] | None = None) -> Any:
    """进程内调用 MCP Runtime 的 /mcp/admin/* 路由（合并后，零网络）。

    MCP Runtime 已合并进主程序：admin_api 的 router 直接挂在主 app 上。这里用
    httpx 的 ASGITransport 打主 app 自身，透传 admin token、query 与错误状态码，
    保持原有 (method, path) 调用点与鉴权语义完全不变（admin_api 各 handler 自带
    _require_admin，透传 authorization 即可）。
    """
    import httpx
    from main import app as _main_app

    headers = {"Authorization": authorization or ""}
    transport = httpx.ASGITransport(app=_main_app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://mcp-runtime-inproc", timeout=120) as client:
            resp = await client.request(method, path, headers=headers, json=json_body, params=query)
            text = resp.text
            try:
                data = json.loads(text) if text else None
            except Exception:
                data = text
            if resp.status_code >= 400:
                raise HTTPException(resp.status_code, data if isinstance(data, str) else (data or {}).get("detail", text))
            return data
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(503, f"MCP Runtime 调用失败: {e}")


async def _reload_service(service_id: int, authorization: str | None) -> Any:
    """重新读取 DB/env/auth/manifest 并热更新 runtime 内存状态。"""
    try:
        return await _runtime_proxy("POST", f"/mcp/admin/services/{service_id}/reload", authorization)
    except HTTPException as e:
        # 保存配置不应因 Runtime 临时不可达而回滚 DB，但要把 reload 失败告诉前端。
        if e.status_code == 503:
            return {"ok": False, "status": "reload_skipped", "error": str(e.detail)}
        raise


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


@router.post("/runtime/services/{service_id}/reload")
async def runtime_reload_service(service_id: int, authorization: str | None = Header(None)):
    """热重载 MCP 服务配置（env/auth/manifest），无需停止服务。"""
    await _require_admin(authorization)
    return await _runtime_proxy("POST", f"/mcp/admin/services/{service_id}/reload", authorization)


@router.post("/services/{service_id}/reload")
async def reload_service(service_id: int, authorization: str | None = Header(None)):
    """热重载 MCP 服务配置（管理页使用的短路径）。"""
    return await runtime_reload_service(service_id, authorization)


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
    messages_endpoint = f"{base}/mcp/{name}/messages"
    # cdp-bridge 扩展的 WebSocket 接入地址（内置于 runtime，http(s)→ws(s)）。
    ws_session_url = ""
    if name == "cdp-bridge":
        ws_base = base.replace("https://", "wss://", 1).replace("http://", "ws://", 1)
        ws_session_url = f"{ws_base}/mcp/{name}/session"
    auth = await mcp_plugin_store.get_service_auth(service_id)
    note_suffix = (
        " 鉴权已开启：连接时必须带 ?token=<MCP用户token> 或 Authorization: Bearer <token>，"
        "未授权 token 会被拒绝。"
        if auth["auth_enabled"]
        else " 该服务未开启鉴权，任何人可连接。"
    )

    def _configs_for(url: str) -> dict:
        # Claude Desktop 风格的 SSE 配置；其它 MCP 客户端字段名略有差异但结构一致。
        return {
            "claude_desktop": {"mcpServers": {name: {"url": url, "transport": "sse"}}},
            "cursor": {"mcpServers": {name: {"url": url, "transport": "sse"}}},
            "generic": {
                "transport": "sse",
                "url": url,
                "messages_endpoint": messages_endpoint,
                "note": "SSE 连接后，endpoint 事件会返回带 session_id 的 messages 地址。" + note_suffix,
            },
        }

    # 鉴权开启时只返回占位模板。管理 API 不得把完整 MCP token 拼入
    # URL/config，也不返回授权 token 集合；users 仅保留非敏感身份元数据。
    token_template = f"{sse_url}?token=<TOKEN>" if auth["auth_enabled"] else sse_url
    user_configs: list[dict] = []
    if auth["auth_enabled"]:
        all_users = await mcp_plugin_store.list_mcp_users(mask_token=True)
        user_configs = [
            {"user_id": u["id"], "name": u["name"]}
            for u in all_users
            if u.get("enabled") and u.get("id") in auth.get("allowed_user_ids", set())
        ]

    return {
        "service_id": service_id,
        "service_name": name,
        "transport": "sse",
        "sse_url": sse_url,
        "ws_session_url": ws_session_url,
        "token_template": token_template,
        "auth_enabled": auth["auth_enabled"],
        "users": user_configs,
        "runtime_status": service.get("runtime_status"),
        "enabled": service.get("enabled"),
        "configs": _configs_for(token_template),
    }


@router.get("/services/{service_id}/client-config")
async def client_config(service_id: int, authorization: str | None = Header(None)):
    """返回第三方客户端连接配置（管理页使用的短路径）。"""
    return await runtime_client_config(service_id, authorization)


@router.get("/builtin-tools/instances")
async def list_builtin_tool_instances(authorization: str | None = Header(None)):
    """管理端内置工具总览：实例 + 安全配置 + token 摘要 + CDP 实时状态。

    内置工具不是 MCP 服务；本端点只为管理端“工具”Tab提供跨 owner 运维视图。
    secret_data、token_hash、完整 token 永不返回。
    """
    await _require_admin(authorization)
    import builtin_tool_store

    instances = await builtin_tool_store.list_instances()
    all_tokens = await builtin_tool_store.list_all_tokens()
    tokens_by_instance: dict[int, list[dict]] = {}
    for token in all_tokens:
        instance_id = token.get("instance_id")
        if instance_id is not None:
            tokens_by_instance.setdefault(int(instance_id), []).append(token)

    # CDP runtime 是 best-effort：driver 未初始化时只返回空 contexts，不让管理页报错。
    try:
        from mcp_builtin.cdp_bridge import server as cdp_server

        all_contexts = cdp_server.driver.snapshot_contexts() if cdp_server.driver else []
    except Exception:
        all_contexts = []

    rows: list[dict] = []
    for instance in instances:
        instance_id = int(instance["id"])
        details = await builtin_tool_store.list_details(instance_id)
        safe_details: list[dict] = []
        for detail in details:
            item = dict(detail)
            item.pop("token_hash", None)
            item.pop("secret_data", None)
            safe_details.append(item)

        tokens = tokens_by_instance.get(instance_id, [])
        token_summary = {
            "total": len(tokens),
            "active": sum(t.get("status") == "active" for t in tokens),
            "disabled": sum(t.get("status") == "disabled" for t in tokens),
            "external": sum(t.get("target_type") == "external" for t in tokens),
        }
        row = {
            **instance,
            "details": safe_details,
            "tokens": tokens,
            "token_summary": token_summary,
        }

        if instance.get("tool_kind") == "cdp":
            clients = [d for d in safe_details if d.get("detail_type") == "cdp_client"]
            client_ids = {str(c["id"]) for c in clients}
            contexts = []
            for context in all_contexts or []:
                context_clients = [
                    c for c in (context.get("clients") or [])
                    if str(c.get("client_id")) in client_ids
                ]
                if str(context.get("context_id")) in client_ids or context_clients:
                    contexts.append({**context, "clients": context_clients})
            connected_ids = {
                str(c.get("client_id"))
                for context in contexts
                for c in (context.get("clients") or [])
                if c.get("connected")
            }
            row["cdp"] = {
                "clients_total": len(clients),
                "clients_enabled": sum(c.get("enabled", True) for c in clients),
                "clients_connected": len(connected_ids),
                "active_pages": sum(
                    int(c.get("active_count") or 0)
                    for ctx in contexts
                    for c in (ctx.get("clients") or [])
                ),
                "contexts": contexts,
            }
        elif instance.get("tool_kind") == "mail":
            accounts = [d for d in safe_details if d.get("detail_type") == "mail_account"]
            addresses = [d for d in safe_details if d.get("detail_type") == "mail_address"]
            account = accounts[0] if accounts else None
            row["mail"] = {
                "account_configured": account is not None,
                "account_enabled": bool(account and account.get("enabled", True)),
                "mailbox_type": account.get("mailbox_type") if account else None,
                "addresses_total": len(addresses),
            }
        rows.append(row)
    return {"instances": rows}


@router.get("/builtin-tools/tokens")
async def list_builtin_tool_tokens(authorization: str | None = Header(None)):
    """管理端全量 token 视图：用户建的 external + 服务自动建的 agent/node/user。

    用户侧（``/api/v1/users/builtin-tools``）只显示 external；服务自动签发的
    agent/node/user 只在这里可见。只读 + 名称快照，不含明文（明文只在签发时一次性
    返回，只留 hint）。
    """
    await _require_admin(authorization)
    import builtin_tool_store

    tokens = await builtin_tool_store.list_all_tokens()
    return {"tokens": tokens}


class BuiltinTokenStatusPayload(BaseModel):
    status: str  # 'active' | 'disabled'


@router.put("/builtin-tools/tokens/{token_id}/status")
async def set_builtin_tool_token_status(
    token_id: int, payload: BuiltinTokenStatusPayload, authorization: str | None = Header(None)
):
    """管理端启用 / 禁用任意 token（含服务自动签发的 agent/node/user）。"""
    await _require_admin(authorization)
    if payload.status not in ("active", "disabled"):
        raise HTTPException(400, "不支持的 token 状态")
    import builtin_tool_store

    row = await builtin_tool_store.set_token_status(token_id, payload.status)
    if row is None:
        raise HTTPException(404, "token 不存在")
    return row


@router.delete("/builtin-tools/tokens/{token_id}")
async def delete_builtin_tool_token(token_id: int, authorization: str | None = Header(None)):
    """管理端删除任意 token。"""
    await _require_admin(authorization)
    import builtin_tool_store

    deleted = await builtin_tool_store.delete_token(token_id)
    return {"deleted": deleted}


# ── 用户侧 MCP 服务（my-services）：个人 kind=sse MCP CRUD ──────────────────
# 个人 MCP 上游：user_id=自己、kind=sse；headers 支持 Bearer token 便捷入口和自定义请求头。
# 管理端/内置服务对用户只读，不在此处改动。

class CreateMyMcpServiceRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=100)
    display_name: str | None = None
    description: str = ""
    url: str = Field(..., min_length=1)
    token: str = ""  # 明文 token，组装为 Authorization: Bearer 存储
    headers: dict[str, str] | None = None
    enabled: bool = True


class UpdateMyMcpServiceRequest(BaseModel):
    display_name: str | None = None
    description: str | None = None
    url: str | None = None
    token: str | None = None  # 字段缺省时不改；空串清除 Bearer token
    headers: dict[str, str] | None = None
    enabled: bool | None = None


def _bearer_headers(token: str | None) -> dict[str, str]:
    """统一鉴权头组装：token → {"Authorization": "Bearer <token>"}。空 token → 空头。"""
    token = (token or "").strip()
    return {"Authorization": f"Bearer {token}"} if token else {}


def _is_sensitive_header(name: str) -> bool:
    normalized = name.lower().replace("-", "_")
    return normalized in {"authorization", "cookie", "set_cookie"} or any(
        marker in normalized for marker in ("token", "api_key", "apikey", "secret", "password")
    )


def _merge_service_headers(
    token: str | None,
    custom_headers: dict[str, str] | None,
    *,
    existing_headers: dict[str, str] | None = None,
    token_provided: bool = True,
) -> dict[str, str]:
    """合并 Bearer 与自定义头。

    - 自定义含 ``Authorization`` 时以自定义为准（token 让位）。
    - 敏感头：提交值为空、或等于旧值的脱敏串（``_mask_token(old)``）时保留旧密文，
      避免编辑表单回填的遮蔽串覆盖真实凭据。
    - 编辑时 ``Authorization`` 不在脱敏视图里回显，故未显式覆盖时保留已存储的 bearer。
    """
    existing = {
        str(key).strip(): str(value)
        for key, value in (existing_headers or {}).items()
        if str(key).strip()
    }

    def _find_existing(name: str) -> str | None:
        for key, value in existing.items():
            if key.lower() == name.lower():
                return value
        return None

    def _dedupe(name: str, target: dict) -> None:
        for key in list(target):
            if key.lower() == name.lower():
                del target[key]

    if custom_headers is None:
        merged = dict(existing)
    else:
        merged: dict[str, str] = {}
        # Authorization 不在脱敏视图里回显；编辑其他头时保留已存储的 bearer，
        # 除非本次显式覆盖。
        for key, value in existing.items():
            if key.lower() == "authorization":
                merged[key] = value
        for raw_key, raw_value in custom_headers.items():
            key = str(raw_key).strip()
            if not key:
                continue
            value = str(raw_value)
            old = _find_existing(key)
            _dedupe(key, merged)
            if _is_sensitive_header(key):
                if not value.strip() or (old is not None and value == _mask_token(old)):
                    if old is not None:
                        merged[next(k for k in existing if k.lower() == key.lower())] = old
                else:
                    merged[key] = value
            elif value.strip():
                merged[key] = value

    custom_has_auth = bool(custom_headers) and any(
        str(k).strip().lower() == "authorization" for k in custom_headers
    )
    if token_provided and not custom_has_auth:
        _dedupe("authorization", merged)
        merged.update(_bearer_headers(token))

    return merged


async def _async_user_id() -> str | None:
    """复用 /agent 的 C 端用户解析（session cookie）。"""
    from agent.api import _resolve_user_from_session
    return await _resolve_user_from_session()


async def _require_my_service_owner(service_id: int, user_id: str) -> dict:
    """取服务行并校验归属；非 owner 或不存在 → 404/403。"""
    service = await mcp_plugin_store.get_service(service_id)
    if not service:
        raise HTTPException(404, f"MCP service {service_id} not found")
    if service.get("user_id") != user_id:
        # 不泄露他人服务存在性
        raise HTTPException(404, f"MCP service {service_id} not found")
    return service


async def _my_service_to_dict(service: dict, *, mask_token: bool = True) -> dict:
    """对外脱敏视图：headers 拆出 token 字段便于前端展示，可选脱敏。"""
    headers = service.get("headers") or {}
    auth_header = headers.get("Authorization") or headers.get("authorization") or ""
    token = ""
    if auth_header.lower().startswith("bearer "):
        token = auth_header[7:].strip()
    shown = token
    if mask_token and token:
        shown = _mask_token(token)
    visible_headers = {
        key: (_mask_token(value) if _is_sensitive_header(key) else value)
        for key, value in headers.items()
        if key.lower() != "authorization"
    }
    tools_cache = service.get("tools_cache") or []
    return {
        "id": service["id"],
        "name": service.get("name"),
        "display_name": service.get("display_name") or service.get("name"),
        "description": service.get("description") or "",
        "kind": service.get("kind") or "sse",
        "url": service.get("url"),
        "token": shown,
        "has_token": bool(token),
        "headers": visible_headers,
        "enabled": bool(service.get("enabled")),
        "runtime_status": service.get("runtime_status"),
        "runtime_last_error": service.get("runtime_last_error"),
        "tool_count": len(tools_cache) if isinstance(tools_cache, list) else 0,
        "tools": [
            {"name": t.get("name"), "description": t.get("description") or ""}
            for t in tools_cache if isinstance(t, dict)
        ] if isinstance(tools_cache, list) else [],
    }


def _resolve_my_caller(authorization: str | None) -> str:
    """已弃用：保留为同步包装以防外部引用；新代码用 _async_user_id。"""
    raise HTTPException(401, "未登录")


@router.get("/my-services")
async def list_my_services(authorization: str | None = Header(None)) -> list[dict]:
    """列出当前用户的个人 MCP 服务（kind=sse, user_id=自己）。"""
    user_id = await _async_user_id()
    if not user_id:
        raise HTTPException(401, "未登录")
    services = await mcp_plugin_store.list_services_by_user(user_id)
    return [await _my_service_to_dict(s) for s in services]


@router.post("/my-services")
async def create_my_service(payload: CreateMyMcpServiceRequest, authorization: str | None = Header(None)) -> dict:
    user_id = await _async_user_id()
    if not user_id:
        raise HTTPException(401, "未登录")
    from db import PostgresClient
    if not PostgresClient.pool:
        raise HTTPException(503, "Database not available")
    headers = _merge_service_headers(payload.token, payload.headers)
    async with PostgresClient.pool.acquire() as conn:
        try:
            row = await conn.fetchrow(
                """
                INSERT INTO mcp_services(
                    name, display_name, description, category, transport, url,
                    headers, kind, scope, user_id, source, enabled
                ) VALUES($1,$2,$3,$4,$5,$6,$7::jsonb,$8,$9,$10,$11,$12)
                RETURNING *
                """,
                payload.name,
                payload.display_name or payload.name,
                payload.description,
                "custom",
                "streamable-http",
                payload.url,
                json.dumps(headers, ensure_ascii=False),
                "sse",
                "user",
                user_id,
                "user",
                payload.enabled,
            )
        except Exception as e:
            if "unique" in str(e).lower() or "duplicate" in str(e).lower():
                raise HTTPException(409, f"MCP 服务名 '{payload.name}' 已存在")
            raise HTTPException(500, str(e))
    service = mcp_plugin_store.service_row_to_dict(row)
    # 建好后立刻试拉工具缓存，失败不阻断创建（返回里 runtime_status 自会反映）。
    await _sync_my_service_tools(service["id"], user_id)
    fresh = await mcp_plugin_store.get_service(service["id"])
    return await _my_service_to_dict(fresh or service)


@router.patch("/my-services/{service_id}")
async def update_my_service(
    service_id: int,
    payload: UpdateMyMcpServiceRequest,
    authorization: str | None = Header(None),
) -> dict:
    user_id = await _async_user_id()
    if not user_id:
        raise HTTPException(401, "未登录")
    service = await _require_my_service_owner(service_id, user_id)
    from db import PostgresClient
    if not PostgresClient.pool:
        raise HTTPException(503, "Database not available")
    updates: list[str] = []
    params: list[Any] = [service_id]
    idx = 2
    if payload.display_name is not None:
        updates.append(f"display_name=${idx}"); params.append(payload.display_name); idx += 1
    if payload.description is not None:
        updates.append(f"description=${idx}"); params.append(payload.description); idx += 1
    if payload.url is not None:
        updates.append(f"url=${idx}"); params.append(payload.url); idx += 1
    if payload.enabled is not None:
        updates.append(f"enabled=${idx}"); params.append(payload.enabled); idx += 1
    if payload.token is not None or payload.headers is not None:
        new_headers = _merge_service_headers(
            payload.token,
            payload.headers,
            existing_headers=service.get("headers"),
            token_provided=payload.token is not None,
        )
        updates.append(f"headers=${idx}::jsonb"); params.append(json.dumps(new_headers, ensure_ascii=False)); idx += 1
    if not updates:
        return await _my_service_to_dict(service)
    updates.append("updated_at=now()")
    set_clause = ", ".join(updates)
    async with PostgresClient.pool.acquire() as conn:
        row = await conn.fetchrow(f"UPDATE mcp_services SET {set_clause} WHERE id=$1 RETURNING *", *params)
    if not row:
        raise HTTPException(404, f"MCP service {service_id} not found")
    # 鉴权/URL 变了需要 runtime 重注册；token/url 改动触发一次工具再发现。
    if payload.token is not None or payload.headers is not None or payload.url is not None or payload.enabled is not None:
        await _sync_my_service_tools(service_id, user_id)
    fresh = await mcp_plugin_store.get_service(service_id)
    return await _my_service_to_dict(fresh or mcp_plugin_store.service_row_to_dict(row))


@router.delete("/my-services/{service_id}")
async def delete_my_service(service_id: int, authorization: str | None = Header(None)) -> dict:
    user_id = await _async_user_id()
    if not user_id:
        raise HTTPException(401, "未登录")
    service = await _require_my_service_owner(service_id, user_id)
    # 先从 runtime 卸载，避免删表后 registry 里留死引用。
    try:
        from mcp_runtime.registry import registry
        name = service.get("name")
        if name and registry.get(name) is not None:
            await registry.deactivate(name)
    except Exception as exc:  # noqa: BLE001
        import logging
        logging.getLogger(__name__).warning("[mcp] my-service delete deactivate failed: %s", exc)
    from db import PostgresClient
    if not PostgresClient.pool:
        raise HTTPException(503, "Database not available")
    async with PostgresClient.pool.acquire() as conn:
        result = await conn.execute("DELETE FROM mcp_services WHERE id=$1 AND user_id=$2", service_id, user_id)
    if result.endswith("0"):
        raise HTTPException(404, f"MCP service {service_id} not found")
    return {"ok": True, "msg": f"MCP service {service_id} deleted"}


@router.post("/my-services/{service_id}/sync")
async def sync_my_service(service_id: int, authorization: str | None = Header(None)) -> dict:
    """触发外部 SSE tools/list 刷新 tools_cache。"""
    user_id = await _async_user_id()
    if not user_id:
        raise HTTPException(401, "未登录")
    # 先按 owner 取出实际服务行用来查 name/放入过滤条件
    service = await mcp_plugin_store.get_service(service_id)
    if not service or service.get("user_id") != user_id:
        raise HTTPException(404, f"MCP service {service_id} not found")
    return await _sync_my_service_tools(service_id, user_id)


async def _sync_my_service_tools(service_id: int, user_id: str) -> dict:
    """通过 SSE 直连客户端拉取外部工具列表并写回 tools_cache/runtime_status。"""
    service = await mcp_plugin_store.get_service(service_id)
    if not service or service.get("user_id") != user_id:
        raise HTTPException(404, f"MCP service {service_id} not found")
    url = service.get("url")
    if not url:
        raise HTTPException(400, "sse 服务缺少 url")
    headers = service.get("headers") or {}
    from mcp_runtime.sse_client import SSEClient, SSEClientError
    client = SSEClient(url, headers)
    try:
        tools = await client.list_tools()
    except SSEClientError as exc:
        await mcp_plugin_store.mark_runtime_error(service_id, str(exc))
        return {"ok": False, "error": str(exc), "tool_count": 0}
    normalized = [
        {
            "name": t.get("name") or "",
            "description": t.get("description") or "",
            "input_schema": t.get("inputSchema") or t.get("input_schema") or {"type": "object", "properties": {}},
            "service_name": service.get("name"),
        }
        for t in tools if isinstance(t, dict) and t.get("name")
    ]
    await mcp_plugin_store.mark_runtime_status(service_id, "loaded", tools_cache=normalized)
    # 服务已在 runtime registry 注册过的话，原地重激活刷新工具集
    try:
        from mcp_runtime.registry import registry
        name = service.get("name")
        if name and registry.get(name) is not None:
            auth = await mcp_plugin_store.get_service_auth(service_id)
            await registry.activate_sse(
                name, url, headers=headers,
                auth_enabled=auth["auth_enabled"], allowed_tokens=auth["allowed_tokens"],
            )
    except Exception as exc:  # noqa: BLE001 — 同步失败不影响缓存写入，前端能看到 tool_count
        import logging
        logging.getLogger(__name__).warning("[mcp] my-service sync re-activate failed: %s", exc)
    return {"ok": True, "tool_count": len(normalized), "tools": [{"name": t["name"], "description": t["description"]} for t in normalized]}
