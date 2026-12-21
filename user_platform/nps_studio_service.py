"""NPS 创空间隧道服务：三段账本（服务端 / 创空间 / 隧道）+ 部署 + 收敛。

跑在 **tunnel runtime service**（tunnel_server）里，不进执行节点体系：容器里只有
一个 npc 客户端 + 一个 watchdog。

分层
----
* **服务端池**（NpsServer）：地址 + 端口 + vkey（可带备用一组）+ 面板信息。
  多条隧道共用一台 NPS，各用各的 vkey。
* **创空间池**（NpsStudio）：账号令牌 + 创空间名 + 心跳配置 + 运行状态。
  一个创空间只能被一条隧道占用（环境变量只有一份）。
* **隧道**（NpsTunnel）：服务端 + 主创空间（+ 可选备用创空间）。主备切换、
  保活、收敛都在这一层。

可用判据
--------
容器内 watchdog 每 N 秒 POST 心跳到平台；**心跳新鲜 = 可用**（阈值
max(3×间隔, 180s)）。NPS 面板 IsConnect 只是辅助佐证：心跳新鲜但面板说断线，
说明 npc 进程挂了（watchdog 会拉起它），仍判不可用。心跳未启用时退回
「runtime Running」旧口径。
"""
from __future__ import annotations

import datetime as _dt
import secrets as _secrets
from typing import Any

from loguru import logger

from . import nps_api, nps_studio_artifacts, studio_api, studio_deploy
from .models_nps_studio import NpsServer, NpsStudio, NpsTunnel

ROLE_PRIMARY = "primary"
ROLE_BACKUP = "backup"
ROLES = (ROLE_PRIMARY, ROLE_BACKUP)

# ModelScope 空闲后会休眠；这些状态都意味着 npc 会/已经断线，需要处置。
CLOSING_STATES = frozenset({"Sleeping", "Stopping", "Stopped", "BuildFailed", "DeployFailed"})
# 正在跑一个动作的中间态：不再叠加 deploy，等它自己出结果。
IN_FLIGHT_STATES = frozenset({"Building", "Deploying", "Duplicating", "Initialized"})
# 同一创空间两次重新部署的最小间隔：构建要几分钟，别被收敛循环连着打。
DEPLOY_INTERVAL_SECONDS = 600


class NpsStudioError(RuntimeError):
    """操作失败。message 面向用户，已脱敏。"""

    def __init__(self, message: str, *, code: str = "invalid_argument") -> None:
        super().__init__(message)
        self.code = code


# ════════════════════════════════════════════════════════════════════════════
# 凭据与脱敏
# ════════════════════════════════════════════════════════════════════════════


def seal(value: str) -> str:
    return studio_deploy.seal_token(value)


def open_secret(blob: str) -> str:
    return studio_deploy.open_token(blob)


def mask(value: str) -> str:
    return studio_deploy.mask_token(value)


def _is_masked(value: Any) -> bool:
    """前端掩码回显（如 ********abcd）/ 空值 → 保留原值，不覆盖。"""
    if not value:
        return True
    text = str(value)
    return "***" in text or text.strip() in ("", "-", "—")


def _utcnow() -> _dt.datetime:
    return _dt.datetime.utcnow()


def _dt_iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, _dt.datetime):
        return value.isoformat()
    return str(value)


# ════════════════════════════════════════════════════════════════════════════
# 序列化
# ════════════════════════════════════════════════════════════════════════════


def server_dict(row: NpsServer) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "name": row.name,
        "nps_host": row.nps_host,
        "nps_port": row.nps_port,
        "vkey": mask(open_secret(row.vkey_enc)),
        "backup_host": row.backup_host,
        "backup_port": row.backup_port,
        "backup_vkey": mask(open_secret(row.backup_vkey_enc)),
        "panel_url": row.panel_url,
        "auth_key": mask(open_secret(row.auth_key_enc)),
        "enabled": row.enabled,
        "created_at": _dt_iso(row.created_at),
        "updated_at": _dt_iso(row.updated_at),
    }


def heartbeat_stale_seconds(studio: NpsStudio) -> float:
    """心跳判超时阈值：3 个周期起，最少 180s——一次性网络抖动不该触发切换。"""
    return max(float(int(studio.heartbeat_interval_seconds or 30)) * 3.0, 180.0)


def _heartbeat_view(studio: NpsStudio, last: _dt.datetime | None) -> bool | None:
    """列表视图里的心跳可用性：None = 未启用心跳（没配心跳地址）。"""
    if not (studio.server_url or "").strip():
        return None
    if last is None:
        return False
    if last.tzinfo is not None:
        last = last.replace(tzinfo=None)
    return (_utcnow() - last).total_seconds() <= heartbeat_stale_seconds(studio)


def studio_dict(row: NpsStudio) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "name": row.name,
        "studio_name": row.studio_name,
        "studio_repo": row.studio_repo,
        "account_owner": row.account_owner,
        "account_token": mask(open_secret(row.account_token_enc)),
        "server_url": row.server_url,
        "heartbeat_interval_seconds": row.heartbeat_interval_seconds,
        "heartbeat_ok": _heartbeat_view(row, row.last_heartbeat_at),
        "last_heartbeat_at": _dt_iso(row.last_heartbeat_at),
        "secret": mask(open_secret(row.secret_enc)),
        "deploy_status": row.deploy_status,
        "runtime_status": row.runtime_status,
        "npc_online": row.npc_online,
        "last_probe_at": _dt_iso(row.last_probe_at),
        "last_deploy_at": _dt_iso(row.last_deploy_at),
        "progress": list(row.progress or []),
        "error": row.error or "",
        "created_at": _dt_iso(row.created_at),
        "updated_at": _dt_iso(row.updated_at),
    }


def tunnel_dict(row: NpsTunnel, *, server: NpsServer | None = None,
                studio: NpsStudio | None = None,
                backup_studio: NpsStudio | None = None) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "name": row.name,
        "server_id": str(row.server_id),
        "studio_id": str(row.studio_id),
        "backup_studio_id": str(row.backup_studio_id) if row.backup_studio_id else None,
        "enabled": row.enabled,
        "prefer_primary": row.prefer_primary,
        "active_role": row.active_role,
        "last_switch_at": _dt_iso(row.last_switch_at),
        "created_at": _dt_iso(row.created_at),
        "updated_at": _dt_iso(row.updated_at),
        "server": server_dict(server) if server is not None else None,
        "studio": studio_dict(studio) if studio is not None else None,
        "backup_studio": studio_dict(backup_studio) if backup_studio is not None else None,
    }


# ════════════════════════════════════════════════════════════════════════════
# 服务端池（NpsServer）
# ════════════════════════════════════════════════════════════════════════════


def _validate_host(raw: str) -> str:
    host = (raw or "").strip()
    if not host:
        raise NpsStudioError("NPS 服务端地址不能为空", code="invalid_argument")
    if "://" in host:
        raise NpsStudioError("NPS 服务端地址只填 host（或 host:port），不要带协议", code="invalid_argument")
    return host


def _validate_port(raw: Any, default: int) -> int:
    try:
        port = int(raw) if raw not in (None, "") else default
    except (TypeError, ValueError):
        raise NpsStudioError(f"NPS 服务端端口必须是整数（当前 {raw!r}）", code="invalid_argument")
    if not (1 <= port <= 65535):
        raise NpsStudioError(f"NPS 服务端端口超出范围：{port}", code="invalid_argument")
    return port


def _validate_vkey(raw: str) -> str:
    vkey = (raw or "").strip()
    if not vkey:
        raise NpsStudioError("NPS 客户端 vkey 不能为空", code="invalid_argument")
    return vkey


async def list_servers() -> list[dict[str, Any]]:
    """服务端池（不过滤 enabled：关掉只是停用，配置还要能看能改）。"""
    rows = await NpsServer.all().order_by("-created_at")
    tunnels = await NpsTunnel.all()
    used: dict[str, int] = {}
    for tunnel in tunnels:
        used[str(tunnel.server_id)] = used.get(str(tunnel.server_id), 0) + 1
    out = []
    for row in rows:
        item = server_dict(row)
        item["tunnel_count"] = used.get(str(row.id), 0)
        out.append(item)
    return out


async def get_server(server_id: Any) -> dict[str, Any] | None:
    row = await NpsServer.get_or_none(id=server_id)
    return server_dict(row) if row else None


async def create_server(user_id: Any, payload: dict[str, Any]) -> NpsServer:
    host = _validate_host(payload.get("nps_host"))
    port = _validate_port(payload.get("nps_port"), 8024)
    vkey = _validate_vkey(payload.get("vkey"))
    backup_host = str(payload.get("backup_host") or "").strip()
    backup_vkey = str(payload.get("backup_vkey") or "").strip()
    if backup_host and not backup_vkey:
        raise NpsStudioError("填了备用服务端地址就必须给备用 vkey", code="invalid_argument")
    if backup_vkey and not backup_host:
        raise NpsStudioError("给了备用 vkey 就必须填备用服务端地址", code="invalid_argument")
    return await NpsServer.create(
        user_id=user_id,
        name=(str(payload.get("name") or "").strip()) or host,
        nps_host=host,
        nps_port=port,
        vkey_enc=seal(vkey),
        backup_host=backup_host,
        backup_port=_validate_port(payload.get("backup_port"), 8024),
        backup_vkey_enc=seal(backup_vkey) if backup_vkey else "",
        panel_url=str(payload.get("panel_url") or "").strip().rstrip("/"),
        auth_key_enc=seal(str(payload.get("auth_key") or "").strip()),
        enabled=bool(payload.get("enabled", True)),
    )


async def update_server(server_id: Any, payload: dict[str, Any]) -> NpsServer | None:
    row = await NpsServer.get_or_none(id=server_id)
    if row is None:
        return None
    if payload.get("name") is not None:
        row.name = str(payload["name"]).strip() or row.name
    if payload.get("nps_host") is not None:
        row.nps_host = _validate_host(payload["nps_host"])
    if payload.get("nps_port") is not None:
        row.nps_port = _validate_port(payload["nps_port"], row.nps_port)
    if not _is_masked(payload.get("vkey")):
        row.vkey_enc = seal(_validate_vkey(payload["vkey"]))
    if payload.get("backup_host") is not None:
        row.backup_host = str(payload["backup_host"]).strip()
    if payload.get("backup_port") is not None:
        row.backup_port = _validate_port(payload["backup_port"], row.backup_port)
    if not _is_masked(payload.get("backup_vkey")):
        row.backup_vkey_enc = seal(str(payload["backup_vkey"]).strip())
    if payload.get("panel_url") is not None:
        row.panel_url = str(payload["panel_url"]).strip().rstrip("/")
    if not _is_masked(payload.get("auth_key")):
        row.auth_key_enc = seal(str(payload["auth_key"]).strip())
    if payload.get("enabled") is not None:
        row.enabled = bool(payload["enabled"])
    if bool(row.backup_host) != bool(open_secret(row.backup_vkey_enc)):
        raise NpsStudioError("备用地址与备用 vkey 必须成对配置", code="invalid_argument")
    await row.save()
    return row


async def delete_server(server_id: Any) -> bool:
    """删服务端配置。仍有隧道在用它时拒绝——否则那些隧道会静默失去接入信息。"""
    used = await NpsTunnel.filter(server_id=server_id).count()
    if used:
        raise NpsStudioError(f"还有 {used} 条隧道在用这个服务端，先改绑或删掉隧道", code="in_use")
    deleted = await NpsServer.filter(id=server_id).delete()
    return bool(deleted)


# ════════════════════════════════════════════════════════════════════════════
# 创空间池（NpsStudio）
# ════════════════════════════════════════════════════════════════════════════


def random_studio_name() -> str:
    """创空间（仓库名）随机生成：nps-<8 位 hex>。生成后固定，重部署沿用同名。"""
    return "nps-" + _secrets.token_hex(4)


def _validate_account_token(raw: str) -> str:
    token = (raw or "").strip()
    if not token:
        raise NpsStudioError("创空间账号的 ModelScope 访问令牌不能为空", code="invalid_argument")
    return token


def _validate_server_url(raw: str) -> str:
    url = (raw or "").strip().rstrip("/")
    if url and not url.startswith(("http://", "https://")):
        raise NpsStudioError("心跳地址必须是 http(s) 绝对地址", code="invalid_argument")
    return url


async def list_studios() -> list[dict[str, Any]]:
    rows = await NpsStudio.all().order_by("-created_at")
    tunnels = await NpsTunnel.all()
    bound: dict[str, list[dict[str, Any]]] = {}
    for tunnel in tunnels:
        for role, sid in (("primary", tunnel.studio_id), ("backup", tunnel.backup_studio_id)):
            if sid:
                bound.setdefault(str(sid), []).append(
                    {"tunnel_id": str(tunnel.id), "tunnel_name": tunnel.name, "role": role}
                )
    out = []
    for row in rows:
        item = studio_dict(row)
        item["bound_tunnels"] = bound.get(str(row.id), [])
        out.append(item)
    return out


async def get_studio(studio_id: Any) -> dict[str, Any] | None:
    row = await NpsStudio.get_or_none(id=studio_id)
    if row is None:
        return None
    item = studio_dict(row)
    # 隧道可能在主位置或备位置占用该创空间，两处都要查（filter 结果不能直接 union）。
    tunnels = list(await NpsTunnel.filter(studio_id=row.id)) + \
        list(await NpsTunnel.filter(backup_studio_id=row.id))
    item["bound_tunnels"] = [
        {"tunnel_id": str(t.id), "tunnel_name": t.name,
         "role": "primary" if str(t.studio_id) == str(row.id) else "backup"}
        for t in tunnels
    ]
    return item


async def create_studio(user_id: Any, payload: dict[str, Any]) -> NpsStudio:
    token = _validate_account_token(payload.get("account_token") or "")
    name = str(payload.get("name") or "").strip() or random_studio_name()
    studio_name = str(payload.get("studio_name") or "").strip() or random_studio_name()
    return await NpsStudio.create(
        user_id=user_id,
        name=name,
        studio_name=studio_name,
        account_token_enc=seal(token),
        server_url=_validate_server_url(payload.get("server_url") or ""),
        heartbeat_interval_seconds=max(10, min(int(payload.get("heartbeat_interval_seconds") or 30), 600)),
        secret_enc=seal(_secrets.token_urlsafe(32)),
        deploy_status="pending",
    )


async def update_studio(studio_id: Any, payload: dict[str, Any]) -> NpsStudio | None:
    row = await NpsStudio.get_or_none(id=studio_id)
    if row is None:
        return None
    if payload.get("name") is not None:
        row.name = str(payload["name"]).strip() or row.name
    if payload.get("server_url") is not None:
        row.server_url = _validate_server_url(payload["server_url"])
    if payload.get("heartbeat_interval_seconds") is not None:
        row.heartbeat_interval_seconds = max(
            10, min(int(payload["heartbeat_interval_seconds"]), 600)
        )
    if not _is_masked(payload.get("account_token")):
        row.account_token_enc = seal(_validate_account_token(payload["account_token"]))
        row.account_owner = ""  # 令牌变了，缓存的 owner 作废
    await row.save()
    return row


async def delete_studio(studio_id: Any) -> bool:
    """删创空间记录。仍被隧道占用时拒绝——先解绑，避免隧道指向不存在的宿主。"""
    used = await NpsTunnel.filter(studio_id=studio_id).count() + \
        await NpsTunnel.filter(backup_studio_id=studio_id).count()
    if used:
        raise NpsStudioError(f"还有 {used} 条隧道在用这个创空间，先改绑或删掉隧道", code="in_use")
    deleted = await NpsStudio.filter(id=studio_id).delete()
    return bool(deleted)


async def _resolve_owner(row: NpsStudio) -> str:
    token = open_secret(row.account_token_enc)
    if not token:
        raise NpsStudioError("该创空间未配置账号令牌，无法创建创空间", code="invalid_argument")
    if row.account_owner:
        return row.account_owner
    owner = await studio_api.resolve_owner(token=token)
    row.account_owner = owner
    await row.save(update_fields=["account_owner", "updated_at"])
    logger.info("[nps] studio {} owner resolved: {}", row.id, owner)
    return owner


# ════════════════════════════════════════════════════════════════════════════
# 隧道（NpsTunnel）
# ════════════════════════════════════════════════════════════════════════════


async def _assert_studio_free(studio_id: Any, *, tunnel_id: Any = None) -> None:
    """一个创空间只能被一条隧道占用：环境变量只有一份，复用会互相覆盖。"""
    if not studio_id:
        return
    conflicts: list[NpsTunnel] = []
    for tunnel in await NpsTunnel.all():
        if tunnel_id is not None and str(tunnel.id) == str(tunnel_id):
            continue
        if str(tunnel.studio_id) == str(studio_id) or (
            tunnel.backup_studio_id and str(tunnel.backup_studio_id) == str(studio_id)
        ):
            conflicts.append(tunnel)
    if conflicts:
        names = "、".join(sorted({t.name for t in conflicts}))
        raise NpsStudioError(
            f"该创空间已被隧道「{names}」占用（一个创空间只能跑一个 npc）", code="in_use"
        )


async def list_tunnels() -> list[dict[str, Any]]:
    rows = await NpsTunnel.all().order_by("-created_at")
    servers = {str(s.id): s for s in await NpsServer.all()}
    studios = {str(s.id): s for s in await NpsStudio.all()}
    return [
        tunnel_dict(
            row,
            server=servers.get(str(row.server_id)),
            studio=studios.get(str(row.studio_id)),
            backup_studio=studios.get(str(row.backup_studio_id)) if row.backup_studio_id else None,
        )
        for row in rows
    ]


async def get_tunnel(tunnel_id: Any) -> dict[str, Any] | None:
    row = await NpsTunnel.get_or_none(id=tunnel_id)
    if row is None:
        return None
    server = await NpsServer.get_or_none(id=row.server_id)
    studio = await NpsStudio.get_or_none(id=row.studio_id)
    backup = await NpsStudio.get_or_none(id=row.backup_studio_id) if row.backup_studio_id else None
    return tunnel_dict(row, server=server, studio=studio, backup_studio=backup)


async def create_tunnel(user_id: Any, payload: dict[str, Any]) -> NpsTunnel:
    server_id = str(payload.get("server_id") or "").strip()
    studio_id = str(payload.get("studio_id") or "").strip()
    backup_studio_id = str(payload.get("backup_studio_id") or "").strip()
    if not server_id:
        raise NpsStudioError("必须选择一个 NPS 服务端", code="invalid_argument")
    if not studio_id:
        raise NpsStudioError("必须选择一个创空间", code="invalid_argument")
    if await NpsServer.get_or_none(id=server_id) is None:
        raise NpsStudioError("NPS 服务端不存在", code="not_found")
    if await NpsStudio.get_or_none(id=studio_id) is None:
        raise NpsStudioError("创空间不存在", code="not_found")
    if backup_studio_id:
        if backup_studio_id == studio_id:
            raise NpsStudioError("备用创空间不能与主创空间相同", code="invalid_argument")
        if await NpsStudio.get_or_none(id=backup_studio_id) is None:
            raise NpsStudioError("备用创空间不存在", code="not_found")
    await _assert_studio_free(studio_id)
    if backup_studio_id:
        await _assert_studio_free(backup_studio_id)

    server = await NpsServer.get(id=server_id)
    studio = await NpsStudio.get(id=studio_id)
    name = str(payload.get("name") or "").strip() or f"{server.name} → {studio.name}"
    return await NpsTunnel.create(
        user_id=user_id,
        name=name,
        server_id=server_id,
        studio_id=studio_id,
        backup_studio_id=backup_studio_id or None,
        enabled=bool(payload.get("enabled", True)),
        prefer_primary=bool(payload.get("prefer_primary", True)),
        active_role=ROLE_PRIMARY,
    )


async def update_tunnel(tunnel_id: Any, payload: dict[str, Any]) -> NpsTunnel | None:
    row = await NpsTunnel.get_or_none(id=tunnel_id)
    if row is None:
        return None
    if payload.get("name") is not None:
        row.name = str(payload["name"]).strip() or row.name
    if payload.get("server_id") is not None:
        server_id = str(payload["server_id"]).strip()
        if await NpsServer.get_or_none(id=server_id) is None:
            raise NpsStudioError("NPS 服务端不存在", code="not_found")
        row.server_id = server_id
    if payload.get("studio_id") is not None:
        studio_id = str(payload["studio_id"]).strip()
        if await NpsStudio.get_or_none(id=studio_id) is None:
            raise NpsStudioError("创空间不存在", code="not_found")
        await _assert_studio_free(studio_id, tunnel_id=row.id)
        row.studio_id = studio_id
        row.active_role = ROLE_PRIMARY  # 换了主宿主，角色回到主
    if "backup_studio_id" in payload:
        backup = str(payload.get("backup_studio_id") or "").strip()
        if backup and backup == str(row.studio_id):
            raise NpsStudioError("备用创空间不能与主创空间相同", code="invalid_argument")
        if backup:
            if await NpsStudio.get_or_none(id=backup) is None:
                raise NpsStudioError("备用创空间不存在", code="not_found")
            await _assert_studio_free(backup, tunnel_id=row.id)
            row.backup_studio_id = backup
        else:
            row.backup_studio_id = None
            if row.active_role == ROLE_BACKUP:
                row.active_role = ROLE_PRIMARY
    if payload.get("enabled") is not None:
        row.enabled = bool(payload["enabled"])
    if payload.get("prefer_primary") is not None:
        row.prefer_primary = bool(payload["prefer_primary"])
    await row.save()
    return row


async def delete_tunnel(tunnel_id: Any) -> bool:
    """删隧道账本。**不动**创空间仓库与容器：那是用户资产，可能还要给别的隧道用。"""
    deleted = await NpsTunnel.filter(id=tunnel_id).delete()
    return bool(deleted)


# ════════════════════════════════════════════════════════════════════════════
# 创空间部署（推 npc 工件 + 写环境变量 + 上线）
# ════════════════════════════════════════════════════════════════════════════


def _server_endpoint(server: NpsServer, role: str) -> tuple[str, int]:
    if role == ROLE_BACKUP:
        return server.backup_host, int(server.backup_port or 8024)
    return server.nps_host, int(server.nps_port or 8024)


def _server_vkey(server: NpsServer, role: str) -> str:
    blob = server.backup_vkey_enc if role == ROLE_BACKUP else server.vkey_enc
    return open_secret(blob)


async def deploy_studio(tunnel_id: Any, studio_id: Any, *, start: bool = True) -> dict[str, Any]:
    """把一个创空间部署/重部署为某条隧道的 npc 客户端。

    start=False 时只做「预备」：建空间 + 推码 + 写环境变量，**不调用 deploy**，
    容器不会启动——备用创空间用这个模式先备好，等主不可用再启动，省构建配额。

    幂等：同名创空间直接覆盖推送 + 重新上线；不在同一次调用里等构建
    （ModelScope 构建是分钟级的异步动作），收敛循环靠 runtime 状态推进。
    """
    tunnel = await NpsTunnel.get_or_none(id=tunnel_id)
    if tunnel is None:
        raise NpsStudioError("隧道不存在", code="not_found")
    studio = await NpsStudio.get_or_none(id=studio_id)
    if studio is None:
        raise NpsStudioError("创空间不存在", code="not_found")
    server = await NpsServer.get_or_none(id=tunnel.server_id)
    if server is None:
        raise NpsStudioError("该隧道的 NPS 服务端已被删除", code="not_found")

    # 这条创空间在本隧道里是主还是备：决定用哪一组 server/vkey。
    if tunnel.backup_studio_id and str(tunnel.backup_studio_id) == str(studio_id):
        role = ROLE_BACKUP
    elif str(tunnel.studio_id) == str(studio_id):
        role = ROLE_PRIMARY
    else:
        raise NpsStudioError("该创空间不属于这条隧道", code="invalid_argument")

    nps_host, nps_port = _server_endpoint(server, role)
    vkey = _server_vkey(server, role)
    if not nps_host or not vkey:
        raise NpsStudioError(f"服务端「{server.name}」的 {role} 侧地址或 vkey 未配置",
                             code="invalid_argument")

    try:
        owner = await _resolve_owner(studio)
    except NpsStudioError:
        studio.deploy_status = "failed"
        studio.error = "创空间账号令牌缺失或不可用"
        await studio.save(update_fields=["deploy_status", "error", "updated_at"])
        raise

    repo_url = f"https://www.modelscope.cn/studios/{owner}/{studio.studio_name}.git"
    studio.studio_repo = repo_url
    studio.deploy_status = "pushing"
    studio.error = ""
    studio.last_deploy_at = _utcnow()
    studio.progress = [{"step": "push_code", "state": "running"}]
    await studio.save(update_fields=["studio_repo", "deploy_status", "error", "last_deploy_at",
                                     "progress", "updated_at"])

    token = open_secret(studio.account_token_enc)
    try:
        files = nps_studio_artifacts.build_artifacts(
            service_name=tunnel.name, role=role, studio_name=studio.studio_name,
        )
        # ensure_studio：已存在（重部署）时不动设置，不存在才建。
        await studio_api.ensure_studio(
            owner, studio.studio_name, token=token,
            display_name=f"{tunnel.name} ({role})",
            description="Ai Lubricant NPS 客户端创空间",
        )
        await studio_deploy.push_files(
            repo_url=repo_url, token=token, files=files,
            commit_message=f"chore(nps): 更新 {tunnel.name} ({role}) NPS 客户端工件",
        )
        studio.progress = [{"step": "push_code", "state": "done"},
                           {"step": "write_variables", "state": "running"}]
        await studio.save(update_fields=["progress", "updated_at"])
        variables = {
            "NPS_ADDR": f"{nps_host}:{nps_port}",
            "NPS_VKEY": vkey,
            "STUDIO_ID": str(studio.id),
            "STUDIO_SECRET": open_secret(studio.secret_enc),
            "NPS_HEARTBEAT_INTERVAL": str(int(studio.heartbeat_interval_seconds or 30)),
        }
        if (studio.server_url or "").strip():
            variables["SERVER_URL"] = studio.server_url.strip()
        await studio_api.set_variables(owner, studio.studio_name, variables, token=token)

        if not start:
            studio.deploy_status = "prepared"
            studio.runtime_status = ""
            studio.progress = [{"step": "push_code", "state": "done"},
                               {"step": "write_variables", "state": "done"},
                               {"step": "deploy", "state": "skipped"}]
            await studio.save(update_fields=["deploy_status", "runtime_status", "progress",
                                             "updated_at"])
            logger.info("[nps] tunnel {} studio {} prepared (not started)",
                        tunnel.id, studio.studio_name)
            return {"studio_id": str(studio.id), "role": role, "studio_name": studio.studio_name,
                    "repo_url": repo_url, "ok": True, "prepared": True,
                    "note": "已推送并写变量，未启动（备用待命）"}

        studio.progress = [{"step": "push_code", "state": "done"},
                           {"step": "write_variables", "state": "done"},
                           {"step": "deploy", "state": "running"}]
        await studio.save(update_fields=["progress", "updated_at"])
        await studio_api.deploy(owner, studio.studio_name, token=token)
        studio.deploy_status = "deploying"
        studio.runtime_status = "Deploying"
        await studio.save(update_fields=["deploy_status", "runtime_status", "progress",
                                         "updated_at"])
        logger.info("[nps] tunnel {} studio {} pushed and deployed", tunnel.id, studio.studio_name)
        return {"studio_id": str(studio.id), "role": role, "studio_name": studio.studio_name,
                "repo_url": repo_url, "ok": True,
                "note": "已推送并触发上线，构建结果由收敛循环观测"}
    except Exception as exc:  # noqa: BLE001 - 失败要落账本，不能让异常冒成 500
        studio.deploy_status = "failed"
        studio.error = str(exc)[:500]
        studio.progress = [{"step": "push_code", "state": "failed", "detail": studio.error}]
        await studio.save(update_fields=["deploy_status", "error", "progress", "updated_at"])
        logger.warning("[nps] tunnel {} studio {} deploy failed: {}",
                       tunnel.id, studio.studio_name, studio.error)
        return {"studio_id": str(studio.id), "role": role, "studio_name": studio.studio_name,
                "ok": False, "error": studio.error}


# ════════════════════════════════════════════════════════════════════════════
# 探测（心跳为主，面板为辅）
# ════════════════════════════════════════════════════════════════════════════


def _runtime_status(studio: dict[str, Any]) -> str:
    runtime = studio.get("runtime") if isinstance(studio, dict) else None
    if isinstance(runtime, dict):
        return str(runtime.get("status") or "")
    return str((studio or {}).get("status") or "")


def _panel_vkey(server: NpsServer, role: str) -> str:
    return _server_vkey(server, role)


async def probe_studio(studio: NpsStudio, server: NpsServer | None, role: str, *,
                       store: bool = True) -> dict[str, Any]:
    """探测一个创空间：心跳新鲜度（主）+ runtime 状态 + 面板 IsConnect（辅）。

    * 心跳：配了 server_url 才启用。能到 = 容器活着且出网正常；超时即不可用——
      **runtime Running 不算可用**（进程活着 != 真的连上）。
    * 面板（选配）：npc_online 只是辅判据，读不到不影响心跳判定。
    """
    result: dict[str, Any] = {"studio_id": str(studio.id), "role": role,
                              "studio_name": studio.studio_name}
    status = ""
    online: bool | None = None
    error = ""
    try:
        owner = studio.account_owner or await _resolve_owner(studio)
        payload = await studio_api.get_studio(owner, studio.studio_name,
                                              token=open_secret(studio.account_token_enc))
        status = _runtime_status(payload)
    except Exception as exc:  # noqa: BLE001
        error = f"创空间状态读取失败：{str(exc)[:200]}"
        status = ""
    result["runtime_status"] = status

    hb = _heartbeat_view(studio, studio.last_heartbeat_at)
    result["heartbeat_ok"] = hb
    result["heartbeat_age_s"] = None
    if hb is not None and studio.last_heartbeat_at is not None:
        last = studio.last_heartbeat_at
        if last.tzinfo is not None:
            last = last.replace(tzinfo=None)
        result["heartbeat_age_s"] = int((_utcnow() - last).total_seconds())
    if hb is False:
        error = error or f"心跳超时（>{int(heartbeat_stale_seconds(studio))}s 无心跳）"

    if server is not None and (server.panel_url or "").strip():
        vkey = _panel_vkey(server, role)
        if vkey:
            try:
                panel = nps_api.NpsPanel(server.panel_url, open_secret(server.auth_key_enc))
                client = nps_api.pick_client(await panel.list_clients(), vkey)
                online = nps_api.client_online(client) if client else False
                if client is None:
                    error = error or "面板里没有该 vkey 对应的客户端"
            except nps_api.NpsAuthError as exc:
                error = error or f"面板 auth_key 被拒：{exc}"
            except nps_api.NpsApiError as exc:
                error = error or f"面板不可用：{exc}"
    result["npc_online"] = online
    result["error"] = error

    if store:
        studio.runtime_status = status
        studio.npc_online = online
        studio.last_probe_at = _utcnow()
        studio.error = error[:500]
        if studio.deploy_status == "deploying" and status == "Running":
            studio.deploy_status = "ready"
        await studio.save(update_fields=["runtime_status", "npc_online", "last_probe_at",
                                        "error", "deploy_status", "updated_at"])
    return result


async def record_heartbeat(studio_id: str, secret: str, *, npc_alive: bool | None = None) -> bool:
    """心跳入口（容器内 watchdog 每 N 秒调一次）。凭据对得上才刷新时间。"""
    import hmac

    studio = await NpsStudio.get_or_none(id=studio_id)
    if studio is None:
        logger.debug("[nps] heartbeat for unknown studio {}", str(studio_id)[:8])
        return False
    if not hmac.compare_digest(open_secret(studio.secret_enc), (secret or "").strip()):
        logger.warning("[nps] heartbeat secret mismatch for studio {}", str(studio_id)[:8])
        return False
    studio.last_heartbeat_at = _utcnow()
    await studio.save(update_fields=["last_heartbeat_at", "updated_at"])
    logger.debug("[nps] heartbeat studio {} npc_alive={}", str(studio_id)[:8], npc_alive)
    return True


async def probe_tunnel(tunnel_id: Any) -> dict[str, Any]:
    tunnel = await NpsTunnel.get_or_none(id=tunnel_id)
    if tunnel is None:
        raise NpsStudioError("隧道不存在", code="not_found")
    server = await NpsServer.get_or_none(id=tunnel.server_id)
    results = []
    studio = await NpsStudio.get_or_none(id=tunnel.studio_id)
    if studio is not None:
        results.append(await probe_studio(studio, server, ROLE_PRIMARY))
    if tunnel.backup_studio_id:
        backup = await NpsStudio.get_or_none(id=tunnel.backup_studio_id)
        if backup is not None:
            results.append(await probe_studio(backup, server, ROLE_BACKUP))
    return {"tunnel_id": str(tunnel.id), "active_role": tunnel.active_role, "studios": results}


# ════════════════════════════════════════════════════════════════════════════
# 主备决策与切换
# ════════════════════════════════════════════════════════════════════════════


def _healthy(node: dict[str, Any]) -> bool:
    """可用判据：心跳是主判据，面板 IsConnect 是辅判据。

    * 心跳超时 → 不可用，无论 runtime / 面板说什么；
    * 心跳新鲜 + 面板说断线 → 不可用（npc 进程死了但 watchdog 还活着）；
    * 心跳新鲜 + 面板没配/读不到 → 可用；
    * 心跳未启用（None）→ 退回 runtime Running 旧口径。
    """
    heartbeat = node.get("heartbeat_ok")
    if heartbeat is False:
        return False
    if heartbeat is None:
        return str(node.get("runtime_status") or "") == "Running" and node.get("npc_online") is not False
    if node.get("npc_online") is False:
        return False
    return True


def _closing(node: dict[str, Any]) -> bool:
    return str(node.get("runtime_status") or "") in CLOSING_STATES


def decide_role(
    *, prefer_primary: bool, active_role: str,
    nodes: dict[str, dict[str, Any]],
) -> tuple[str, str]:
    """决定活跃角色，返回 (role, reason)。纯函数，便于单测。

    1. 活跃节点可用 → 停留；若活跃是备用、偏好主备、主也可用 → 切回主。
    2. 活跃节点不可用（心跳超时 / npc 断线 / 关闭态）→ 切到另一个可用节点。
    3. 没有可用备用 → 停留（只对活跃节点做唤醒/重部署）。
    """
    active = nodes.get(active_role)
    if active and _healthy(active):
        if (
            active_role == ROLE_BACKUP
            and prefer_primary
            and nodes.get(ROLE_PRIMARY)
            and _healthy(nodes[ROLE_PRIMARY])
        ):
            return ROLE_PRIMARY, "主创空间已恢复，切回主"
        return active_role, "活跃创空间可用"

    other_role = ROLE_BACKUP if active_role == ROLE_PRIMARY else ROLE_PRIMARY
    other = nodes.get(other_role)
    if other and not _closing(other):
        return other_role, f"活跃创空间 {active_role} 状态异常，切到 {other_role}"
    if active:
        if _closing(active):
            return active_role, f"{active_role} 处于关闭态，且无可用备用（先唤醒再判）"
        return active_role, "活跃创空间异常且备用不可用"
    return active_role, "无可用创空间"


async def role_of_studio(tunnel_id: Any, studio_id: Any) -> str:
    """该创空间在本隧道里是主还是备。不属于该隧道时报错（切错比切失败更糟）。"""
    tunnel = await NpsTunnel.get_or_none(id=tunnel_id)
    if tunnel is None:
        raise NpsStudioError("隧道不存在", code="not_found")
    if str(tunnel.studio_id) == str(studio_id):
        return ROLE_PRIMARY
    if tunnel.backup_studio_id and str(tunnel.backup_studio_id) == str(studio_id):
        return ROLE_BACKUP
    raise NpsStudioError("该创空间不属于这条隧道，无法切换", code="invalid_argument")


async def switch_active(tunnel_id: Any, role: str) -> dict[str, Any]:
    tunnel = await NpsTunnel.get_or_none(id=tunnel_id)
    if tunnel is None:
        raise NpsStudioError("隧道不存在", code="not_found")
    if role not in ROLES:
        raise NpsStudioError(f"角色必须是 {ROLES} 之一", code="invalid_argument")
    if role == ROLE_BACKUP and not tunnel.backup_studio_id:
        raise NpsStudioError("该隧道没有备用创空间，无法切换", code="invalid_argument")
    tunnel.active_role = role
    tunnel.last_switch_at = _utcnow()
    await tunnel.save(update_fields=["active_role", "last_switch_at", "updated_at"])
    logger.info("[nps] tunnel {} switched active role -> {}", tunnel_id, role)
    # 切换即启动：备用平时只「预备」不启动（省构建），切过去那一刻必须拉起来。
    started = None
    target_id = tunnel.backup_studio_id if role == ROLE_BACKUP else tunnel.studio_id
    studio = await NpsStudio.get_or_none(id=target_id)
    if studio is not None and studio.deploy_status in ("prepared", "pending", "failed"):
        try:
            started = await deploy_studio(tunnel.id, studio.id, start=True)
        except Exception as exc:  # noqa: BLE001 - 切换已生效，启动失败交给收敛循环
            logger.warning("[nps] start after switch {} -> {} failed: {}", tunnel_id, role, exc)
    return {"tunnel_id": str(tunnel.id), "active_role": role, "started": started}


# ════════════════════════════════════════════════════════════════════════════
# 收敛循环
# ════════════════════════════════════════════════════════════════════════════


def _in_flight(node: NpsStudio, probe: dict[str, Any]) -> bool:
    if str(probe.get("runtime_status") or "") in IN_FLIGHT_STATES:
        return True
    return str(node.deploy_status or "") in ("pushing", "deploying")


def _needs_start(node: NpsStudio, probe: dict[str, Any]) -> bool:
    if node.deploy_status in ("pending", "failed", "prepared"):
        return True
    return str(probe.get("runtime_status") or "") in CLOSING_STATES


async def _deploy_with_cooldown(tunnel: NpsTunnel, studio: NpsStudio,
                                summary: dict[str, Any], *, start: bool = True,
                                force: bool = False) -> None:
    """按冷却窗口部署/预备一个创空间。force=True 跳过冷却（切换那一刻必须立刻启动）。"""
    last = studio.last_deploy_at
    if last is not None and last.tzinfo is not None:
        last = last.replace(tzinfo=None)
    if not force and last is not None and \
            (_utcnow() - last).total_seconds() < DEPLOY_INTERVAL_SECONDS:
        summary.setdefault("deploy_skipped", []).append(
            {"studio": studio.studio_name, "reason": "距上次部署不足 600s"}
        )
        return
    result = await deploy_studio(tunnel.id, studio.id, start=start)
    summary["deployed"].append(result)


async def reconcile_tunnel(tunnel: NpsTunnel) -> dict[str, Any]:
    """探测 + 切换 + 唤醒/重部署一条隧道。"""
    summary: dict[str, Any] = {"tunnel_id": str(tunnel.id), "active_role": tunnel.active_role,
                               "switched": False, "deployed": []}
    server = await NpsServer.get_or_none(id=tunnel.server_id)
    if server is None:
        summary["skipped"] = "NPS 服务端已删除"
        return summary

    studios: dict[str, NpsStudio] = {}
    primary = await NpsStudio.get_or_none(id=tunnel.studio_id)
    if primary is not None:
        studios[ROLE_PRIMARY] = primary
    if tunnel.backup_studio_id:
        backup = await NpsStudio.get_or_none(id=tunnel.backup_studio_id)
        if backup is not None:
            studios[ROLE_BACKUP] = backup

    probes: dict[str, dict[str, Any]] = {}
    for role, studio in studios.items():
        try:
            probes[role] = await probe_studio(studio, server, role)
        except Exception as exc:  # noqa: BLE001 - 单节点探测失败不影响其它节点
            logger.warning("[nps] probe tunnel {} {} failed: {}", tunnel.id, role, exc)
            probes[role] = {"role": role, "runtime_status": "", "npc_online": None,
                            "heartbeat_ok": None, "error": str(exc)[:200]}

    role, reason = decide_role(
        prefer_primary=tunnel.prefer_primary, active_role=tunnel.active_role, nodes=probes,
    )
    if role not in studios:
        role = ROLE_PRIMARY
        reason = f"{reason}（该角色已不可用，回落到主）"
    if role != tunnel.active_role:
        tunnel.active_role = role
        tunnel.last_switch_at = _utcnow()
        await tunnel.save(update_fields=["active_role", "last_switch_at", "updated_at"])
        summary["switched"] = True
        summary["switch_reason"] = reason
        logger.warning("[nps] tunnel {} switch -> {}: {}", tunnel.id, role, reason)

    active_probe = probes.get(tunnel.active_role) or {}
    active_studio = studios[tunnel.active_role]

    # ① 刚切换 → 立刻启动新活跃创空间（跳过冷却：链路已断，不能等）。
    if summary["switched"] and not _healthy(active_probe) and not _in_flight(active_studio, active_probe):
        await _deploy_with_cooldown(tunnel, active_studio, summary, start=True, force=True)
    # ② 活跃创空间不可用 → 重启它。
    elif _needs_start(active_studio, active_probe) and not _in_flight(active_studio, active_probe):
        await _deploy_with_cooldown(tunnel, active_studio, summary)

    # ③ 备用「先备不启」：建空间 + 推码 + 写变量，不 deploy（不烧构建）。
    backup = studios.get(ROLE_BACKUP)
    if backup is not None and str(backup.id) != str(active_studio.id) \
            and backup.deploy_status == "pending" \
            and not _in_flight(backup, probes.get(ROLE_BACKUP) or {}):
        await _deploy_with_cooldown(tunnel, backup, summary, start=False)

    # ④ 已切到备用且希望切回 → 顺手唤醒主（否则主一直 Sleeping，永远等不到恢复）。
    if tunnel.active_role == ROLE_BACKUP and tunnel.prefer_primary:
        primary_studio = studios.get(ROLE_PRIMARY)
        primary_probe = probes.get(ROLE_PRIMARY) or {}
        if primary_studio is not None and not _healthy(primary_probe) \
                and not _in_flight(primary_studio, primary_probe):
            await _deploy_with_cooldown(tunnel, primary_studio, summary, start=True)
    return summary


async def reconcile_all() -> int:
    """所有启用隧道的收敛（单进程串行，数量少，代价可忽略）。"""
    tunnels = await NpsTunnel.filter(enabled=True)
    done = 0
    for tunnel in tunnels:
        try:
            await reconcile_tunnel(tunnel)
            done += 1
        except Exception:  # noqa: BLE001 - 一条失败不拖垮整轮
            logger.warning("[nps] reconcile tunnel {} failed", tunnel.id, exc_info=True)
    return done


# ════════════════════════════════════════════════════════════════════════════
# 代理列表（页面展示）
# ════════════════════════════════════════════════════════════════════════════


async def list_proxies(tunnel_id: Any) -> dict[str, Any]:
    """读面板里与本隧道两个创空间 vkey 对应的客户端 + 隧道。

    面板读不到时返回 ok=False + 原因，**不**伪造空列表——「连不上面板」和
    「面板里确实没有隧道」是两件事。
    """
    tunnel = await NpsTunnel.get_or_none(id=tunnel_id)
    if tunnel is None:
        raise NpsStudioError("隧道不存在", code="not_found")
    server = await NpsServer.get_or_none(id=tunnel.server_id)
    if server is None:
        return {"ok": False, "error": "该隧道的 NPS 服务端已被删除"}
    if not (server.panel_url or "").strip():
        return {"ok": False, "error": "该 NPS 服务端未配置面板地址（无法读取代理列表）"}
    panel = nps_api.NpsPanel(server.panel_url, open_secret(server.auth_key_enc))
    try:
        clients = await panel.list_clients()
    except (nps_api.NpsAuthError, nps_api.NpsApiError) as exc:
        return {"ok": False, "error": str(exc)}

    items: list[dict[str, Any]] = []
    for role in ROLES:
        vkey = _server_vkey(server, role)
        if not vkey:
            continue
        client = nps_api.pick_client(clients, vkey)
        if client is None:
            items.append({"role": role, "online": False, "client_id": None,
                          "tunnels": [], "note": "面板里没有该 vkey 对应的客户端"})
            continue
        tunnels: list[dict[str, Any]] = []
        try:
            tunnels = await panel.client_tunnels(client.get("Id") or client.get("id"))
        except (nps_api.NpsApiError, nps_api.NpsAuthError) as exc:
            logger.debug("[nps] tunnel list for {} failed: {}", role, exc)
        items.append({
            "role": role,
            "online": nps_api.client_online(client),
            "client_id": client.get("Id") or client.get("id"),
            "remark": client.get("Remark") or client.get("remark"),
            "tunnels": tunnels,
        })
    return {"ok": True, "panel_url": server.panel_url, "clients": items}
