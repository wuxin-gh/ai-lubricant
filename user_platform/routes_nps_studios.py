"""NPS 创空间路由：三段——服务端池 / 创空间池 / 隧道。

管理端 /api/v1/admin/nps-*（仅管理员，凭据掩码）+ 容器内心跳
POST /api/v1/nps-studios/heartbeat（节点凭据认证，不走登录态——创空间容器
没有平台会话）。

页面结构：设置 → 网络 → NPS 创空间，内含三张列表，建隧道时选服务端 + 创空间。
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from .deps import get_current_user
from .models import User
from . import nps_studio_service
from .nps_studio_service import NpsStudioError

admin_router = APIRouter(prefix="/api/v1/admin/nps-studios", tags=["user-platform-nps"])
heartbeat_router = APIRouter(prefix="/api/v1/nps-studios", tags=["nps-heartbeat"])


async def _require_admin(user: User = Depends(get_current_user)) -> User:
    if user.role != "admin":
        raise HTTPException(status_code=403, detail="需要管理员权限")
    return user


def _to_http(exc: NpsStudioError) -> HTTPException:
    code = {"not_found": 404, "invalid_argument": 400, "in_use": 409}.get(exc.code, 400)
    return HTTPException(status_code=code, detail=str(exc))


# ── 服务端池 ────────────────────────────────────────────────────────────────


class ServerReq(BaseModel):
    name: str = ""
    nps_host: str
    nps_port: int = 8024
    vkey: str
    backup_host: str = ""
    backup_port: int = 8024
    backup_vkey: str = ""
    panel_url: str = ""
    auth_key: str = ""
    enabled: bool = True


class ServerUpdate(BaseModel):
    name: str | None = None
    nps_host: str | None = None
    nps_port: int | None = None
    vkey: str | None = None
    backup_host: str | None = None
    backup_port: int | None = None
    backup_vkey: str | None = None
    panel_url: str | None = None
    auth_key: str | None = None
    enabled: bool | None = None


@admin_router.get("/servers")
async def list_servers(_: User = Depends(_require_admin)) -> dict:
    """NPS 服务端池（凭据掩码，附被多少条隧道使用）。"""
    return {"servers": await nps_studio_service.list_servers()}


@admin_router.post("/servers")
async def create_server(body: ServerReq, user: User = Depends(_require_admin)) -> dict:
    try:
        row = await nps_studio_service.create_server(user.id, body.model_dump())
    except NpsStudioError as exc:
        raise _to_http(exc)
    return await nps_studio_service.get_server(row.id) or {}


@admin_router.put("/servers/{server_id}")
async def update_server(
    server_id: str, body: ServerUpdate, _: User = Depends(_require_admin)
) -> dict:
    try:
        row = await nps_studio_service.update_server(server_id, body.model_dump(exclude_none=True))
    except NpsStudioError as exc:
        raise _to_http(exc)
    if row is None:
        raise HTTPException(status_code=404, detail="NPS 服务端不存在")
    return await nps_studio_service.get_server(row.id) or {}


@admin_router.delete("/servers/{server_id}")
async def delete_server(server_id: str, _: User = Depends(_require_admin)) -> dict:
    try:
        ok = await nps_studio_service.delete_server(server_id)
    except NpsStudioError as exc:
        raise _to_http(exc)
    if not ok:
        raise HTTPException(status_code=404, detail="NPS 服务端不存在")
    return {"ok": True, "note": "已删除服务端配置（被隧道使用的会拒绝）"}


# ── 创空间池 ────────────────────────────────────────────────────────────────


class StudioReq(BaseModel):
    name: str = ""
    studio_name: str = ""
    account_token: str
    server_url: str = ""
    heartbeat_interval_seconds: int = 30


class StudioUpdate(BaseModel):
    name: str | None = None
    studio_name: str | None = None
    account_token: str | None = None
    server_url: str | None = None
    heartbeat_interval_seconds: int | None = None


@admin_router.get("/studios")
async def list_studios(_: User = Depends(_require_admin)) -> dict:
    """创空间池（凭据掩码，附被哪些隧道占用）。"""
    return {"studios": await nps_studio_service.list_studios()}


@admin_router.post("/studios")
async def create_studio(body: StudioReq, user: User = Depends(_require_admin)) -> dict:
    try:
        row = await nps_studio_service.create_studio(user.id, body.model_dump())
    except NpsStudioError as exc:
        raise _to_http(exc)
    return await nps_studio_service.get_studio(row.id) or {}


@admin_router.put("/studios/{studio_id}")
async def update_studio(
    studio_id: str, body: StudioUpdate, _: User = Depends(_require_admin)
) -> dict:
    try:
        row = await nps_studio_service.update_studio(studio_id, body.model_dump(exclude_none=True))
    except NpsStudioError as exc:
        raise _to_http(exc)
    if row is None:
        raise HTTPException(status_code=404, detail="创空间不存在")
    return await nps_studio_service.get_studio(row.id) or {}


@admin_router.delete("/studios/{studio_id}")
async def delete_studio(studio_id: str, _: User = Depends(_require_admin)) -> dict:
    try:
        ok = await nps_studio_service.delete_studio(studio_id)
    except NpsStudioError as exc:
        raise _to_http(exc)
    if not ok:
        raise HTTPException(status_code=404, detail="创空间不存在")
    return {"ok": True, "note": "已删除创空间记录（被隧道占用的会拒绝；创空间仓库与容器未改动）"}


# ── 隧道 ────────────────────────────────────────────────────────────────────


class TunnelReq(BaseModel):
    name: str = ""
    server_id: str
    studio_id: str
    backup_studio_id: str = ""
    enabled: bool = True
    prefer_primary: bool = True


class TunnelUpdate(BaseModel):
    name: str | None = None
    server_id: str | None = None
    studio_id: str | None = None
    backup_studio_id: str | None = None
    enabled: bool | None = None
    prefer_primary: bool | None = None


class StudioTarget(BaseModel):
    studio_id: str


@admin_router.get("/tunnels")
async def list_tunnels(_: User = Depends(_require_admin)) -> dict:
    """隧道列表（带服务端 / 主备创空间状态）。"""
    return {"tunnels": await nps_studio_service.list_tunnels()}


@admin_router.get("/tunnels/{tunnel_id}")
async def get_tunnel(tunnel_id: str, _: User = Depends(_require_admin)) -> dict:
    item = await nps_studio_service.get_tunnel(tunnel_id)
    if item is None:
        raise HTTPException(status_code=404, detail="隧道不存在")
    return item


@admin_router.post("/tunnels")
async def create_tunnel(body: TunnelReq, user: User = Depends(_require_admin)) -> dict:
    try:
        row = await nps_studio_service.create_tunnel(user.id, body.model_dump())
    except NpsStudioError as exc:
        raise _to_http(exc)
    return await nps_studio_service.get_tunnel(row.id) or {}


@admin_router.put("/tunnels/{tunnel_id}")
async def update_tunnel(
    tunnel_id: str, body: TunnelUpdate, _: User = Depends(_require_admin)
) -> dict:
    try:
        row = await nps_studio_service.update_tunnel(
            tunnel_id, body.model_dump(exclude_none=True)
        )
    except NpsStudioError as exc:
        raise _to_http(exc)
    if row is None:
        raise HTTPException(status_code=404, detail="隧道不存在")
    return await nps_studio_service.get_tunnel(row.id) or {}


@admin_router.delete("/tunnels/{tunnel_id}")
async def delete_tunnel(tunnel_id: str, _: User = Depends(_require_admin)) -> dict:
    ok = await nps_studio_service.delete_tunnel(tunnel_id)
    if not ok:
        raise HTTPException(status_code=404, detail="隧道不存在")
    return {"ok": True, "note": "已删除隧道账本；创空间仓库与容器未改动"}


@admin_router.post("/tunnels/{tunnel_id}/deploy")
async def deploy_tunnel_studio(
    tunnel_id: str, body: StudioTarget, _: User = Depends(_require_admin)
) -> dict:
    """部署/启动该隧道的某个创空间。"""
    try:
        return await nps_studio_service.deploy_studio(tunnel_id, body.studio_id, start=True)
    except NpsStudioError as exc:
        raise _to_http(exc)


@admin_router.post("/tunnels/{tunnel_id}/prepare")
async def prepare_tunnel_studio(
    tunnel_id: str, body: StudioTarget, _: User = Depends(_require_admin)
) -> dict:
    """预备一个创空间：推码 + 写变量，不上线（备用待命，省构建配额）。"""
    try:
        return await nps_studio_service.deploy_studio(tunnel_id, body.studio_id, start=False)
    except NpsStudioError as exc:
        raise _to_http(exc)


@admin_router.post("/tunnels/{tunnel_id}/switch")
async def switch_tunnel(
    tunnel_id: str, body: StudioTarget, _: User = Depends(_require_admin)
) -> dict:
    """把该隧道的活跃创空间切到指定的一个（必须是它的主或备）。"""
    try:
        role = await nps_studio_service.role_of_studio(tunnel_id, body.studio_id)
        return await nps_studio_service.switch_active(tunnel_id, role)
    except NpsStudioError as exc:
        raise _to_http(exc)


@admin_router.post("/tunnels/{tunnel_id}/probe")
async def probe_tunnel(tunnel_id: str, _: User = Depends(_require_admin)) -> dict:
    try:
        return await nps_studio_service.probe_tunnel(tunnel_id)
    except NpsStudioError as exc:
        raise _to_http(exc)


@admin_router.get("/tunnels/{tunnel_id}/proxies")
async def list_proxies(tunnel_id: str, _: User = Depends(_require_admin)) -> dict:
    """该隧道两个创空间 vkey 对应的客户端 + 隧道（面板读不到时 ok=false + 原因）。"""
    try:
        return await nps_studio_service.list_proxies(tunnel_id)
    except NpsStudioError as exc:
        raise _to_http(exc)


# ── 容器内 watchdog 心跳（不走登录态）────────────────────────────────────────
# 创空间容器没有平台会话，只能用创空间自己的凭据（STUDIO_ID + STUDIO_SECRET）认证。
# 这是「可用性」的主判据：心跳到 = 容器活着且出网正常；超时 = 不可用 → 切备用。


@heartbeat_router.post("/heartbeat")
async def nps_heartbeat(request: Request) -> dict:
    """watchdog 每 N 秒调一次。日志只记 studio_id 前 8 位，不记 secret。"""
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001 - 非法 JSON 一律 400
        raise HTTPException(status_code=400, detail="心跳请求体不是合法 JSON")
    studio_id = str((body or {}).get("studio_id") or "").strip()
    if not studio_id:
        raise HTTPException(status_code=400, detail="缺少 studio_id")
    auth = request.headers.get("authorization", "")
    secret = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
    if not secret:
        secret = str((body or {}).get("secret") or "").strip()
    npc_alive = body.get("npc_alive")
    ok = await nps_studio_service.record_heartbeat(
        studio_id, secret,
        npc_alive=None if npc_alive is None else str(npc_alive) == "alive",
    )
    if not ok:
        raise HTTPException(status_code=401, detail="心跳凭据无效")
    return {"ok": True}
