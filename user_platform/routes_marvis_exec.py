"""marvis-exec 的 WS 端点与管理 REST（独立于旧节点/旧 agent）。

身份模型（2026-12-07 简化）：
  * 管理端「添加执行器」→ 返回 exec_id（32 位 hex），这串就是授权；
  * 节点：python -m marvis_exec --server wss://... --id <exec_id>；
  * 平台按 exec_id 查找记录 → 存在且未吊销即放行，连上即 online。

帧契约见 docs/marvis-exec-plan.md §3。
"""
from __future__ import annotations

import json
import time

from fastapi import APIRouter, Depends, HTTPException, WebSocket, WebSocketDisconnect
from loguru import logger

from .deps import get_current_user
from .marvis_exec_hub import get_hub
from .models import User
from .models_marvis_exec import MarvisExec, hash_secret, new_exec_id, new_secret

ws_router = APIRouter(tags=["marvis-exec"])
admin_router = APIRouter(prefix="/api/v1/admin/marvis-execs", tags=["marvis-exec-admin"])


async def _require_admin(user: User = Depends(get_current_user)) -> User:
    """管理动作只放平台管理员（与节点/旧 agent 管理同口径）。"""
    if user.role != "admin":
        raise HTTPException(status_code=403, detail="需要管理员权限")
    return user


@ws_router.websocket("/marvis-exec/ws")
async def marvis_exec_ws(websocket: WebSocket):
    exec_id = (websocket.query_params.get("id") or "").strip()
    secret = (websocket.query_params.get("secret") or "").strip()
    row = await MarvisExec.get_or_none(id=exec_id) if exec_id else None
    # id 与 secret 必须同时对上；老记录（无 secret_hash）一律拒绝，逼着重新创建
    if row is None or not row.secret_hash or not secret or hash_secret(secret) != row.secret_hash:
        await websocket.close(code=4401, reason="invalid exec id or secret")
        return
    if row.status == "revoked":
        await websocket.close(code=4403, reason="exec revoked")
        return

    await websocket.accept()
    hub = get_hub()
    hub.register(exec_id, websocket, platform=row.platform or "")
    await websocket.send_text(json.dumps({
        "type": "hello_ok",
        "exec_id": exec_id,
        "server_time": int(time.time()),
        "heartbeat_interval_s": 30,
        "max_concurrent_tasks": 4,
    }, ensure_ascii=False))
    hub.mark_hello_ok(exec_id)
    row.status = "online"
    row.last_heartbeat = int(time.time())
    await row.save(update_fields=["status", "last_heartbeat"])
    logger.info("[marvis-exec] %s connected", exec_id)

    try:
        while True:
            raw = await websocket.receive_text()
            try:
                msg = json.loads(raw)
            except (TypeError, ValueError):
                continue
            if not isinstance(msg, dict):
                continue
            mtype = msg.get("type")
            if mtype == "hello":
                row.version = str(msg.get("version") or row.version or "")
                row.platform = str(msg.get("platform") or row.platform or "")
                row.machine = json.dumps({
                    "hostname": msg.get("name") or "",
                    "capabilities": msg.get("capabilities") or {},
                }, ensure_ascii=False)
                await row.save(update_fields=["version", "platform", "machine"])
                continue
            if mtype == "ping":
                row.last_heartbeat = int(time.time())
                await row.save(update_fields=["last_heartbeat"])
            await hub.on_frame(exec_id, raw)
    except WebSocketDisconnect:
        pass
    except Exception as exc:  # noqa: BLE001
        logger.warning("[marvis-exec] %s loop error: %r", exec_id, exc)
    finally:
        hub.unregister(exec_id)
        try:
            fresh = await MarvisExec.get_or_none(id=row.id)
            if fresh is not None and fresh.status == "online":
                fresh.status = "offline"
                await fresh.save(update_fields=["status"])
        except Exception:  # noqa: BLE001
            pass
        logger.info("[marvis-exec] %s disconnected", exec_id)


@admin_router.post("")
async def create_exec(payload: dict | None = None, _: User = Depends(_require_admin)):
    """添加一台执行器：返回 exec_id（这串就是节点启动的授权）。"""
    payload = payload or {}
    now = int(time.time())
    secret = new_secret()
    row = await MarvisExec.create(
        id=new_exec_id(),
        secret_hash=hash_secret(secret),
        name=str(payload.get("name") or "")[:128],
        platform=str(payload.get("platform") or ""),
        created_at=now,
        updated_at=now,
    )
    return {"exec_id": row.id, "secret": secret, "name": row.name}


@admin_router.get("")
async def list_execs(_: User = Depends(_require_admin)):
    rows = await MarvisExec.all().order_by("-created_at")
    hub = get_hub()
    return {"items": [{
        "exec_id": r.id, "name": r.name, "platform": r.platform, "version": r.version,
        "status": "online" if hub.has_exec(r.id) else r.status,
        "online": hub.has_exec(r.id),
        "bound_account_id": r.bound_account_id, "last_heartbeat": r.last_heartbeat,
    } for r in rows]}


@admin_router.post("/{exec_id}/revoke")
async def revoke_exec(exec_id: str, _: User = Depends(_require_admin)):
    row = await MarvisExec.get_or_none(id=exec_id)
    if row is None:
        raise HTTPException(status_code=404, detail="执行器不存在")
    row.status = "revoked"
    await row.save(update_fields=["status"])
    return {"ok": True}

# ---------------------------------------------------------------- 安装包下载

download_router = APIRouter(prefix="/api/v1/admin/marvis-exec", tags=["marvis-exec-admin"])


def build_bundle_zip(platform: str = "") -> "object":
    """把 marvis-exec/dist 打成 zip，返回路径；platform 非空则只放该平台那一个。

    platform 形如 ``darwin-arm64`` / ``linux-amd64`` / ``windows-amd64``：
    一键安装脚本只要自己那一个二进制（5 个全打是 27MB，单平台 5MB），
    且成员名统一改成 ``marvis-exec``（Windows 为 ``marvis-exec.exe``），
    脚本据此直接写配置、装服务，不用再猜文件名。
    缓存键含 dist 指纹 + platform，二进制重建后自动失效。
    """
    import zipfile
    from pathlib import Path

    dist = Path(__file__).resolve().parent.parent / "marvis-exec" / "dist"
    if not dist.is_dir() or not any(dist.iterdir()):
        raise HTTPException(status_code=503, detail="执行器二进制未构建：先跑 script/build_marvis_exec_binaries.sh")
    platform = (platform or "").strip()
    if platform:
        wants = {"darwin-arm64": "marvis-exec-darwin-arm64",
                 "darwin-amd64": "marvis-exec-darwin-amd64",
                 "linux-arm64": "marvis-exec-linux-arm64",
                 "linux-amd64": "marvis-exec-linux-amd64",
                 "windows-amd64": "marvis-exec-windows-amd64.exe"}
        if platform not in wants:
            raise HTTPException(status_code=400, detail=f"不支持的平台：{platform}")
        if not (dist / wants[platform]).is_file():
            raise HTTPException(status_code=503, detail=f"执行器二进制缺失：{wants[platform]}")
    cache_dir = Path.home() / ".marvis-exec-cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    # 缓存名带 dist 的 mtime+大小指纹：二进制重建后自动失效
    fp = []
    for f in sorted(dist.iterdir()):
        st = f.stat()
        fp.append("%s:%d:%d" % (f.name, st.st_size, int(st.st_mtime)))
    key = str(abs(hash("|".join(fp))))
    suffix = ("-" + platform) if platform else ""
    zip_path = cache_dir / ("marvis-exec-" + key + suffix + ".zip")
    if not zip_path.is_file():
        readme = cache_dir / ("README" + suffix + ".txt")
        readme.write_text(
            "marvis-exec — Marvis 执行器\n"
            "\n"
            "一、挑对应你系统的那个文件，改名成 marvis-exec（Windows 加 .exe），放进一个目录。\n"
            "\n"
            "二、写配置（exec_id 与 secret 在平台「供应商 → Marvis 执行器」生成，只显示一次）：\n"
            "  ./marvis-exec config --server wss://<平台地址> --id <exec_id> --secret <secret>\n"
            "\n"
            "三、装成系统服务（开机自启，进程挂了系统会拉起）：\n"
            "  ./marvis-exec install\n"
            "  Windows 开机启动（管理员）：./marvis-exec install --boot\n"
            "\n"
            "四、日常：\n"
            "  ./marvis-exec status    看配置与运行状态\n"
            "  ./marvis-exec logs      看日志尾部\n"
            "  ./marvis-exec stop / start / restart\n"
            "  ./marvis-exec uninstall 移除自启动\n"
            "\n",
            encoding="utf-8",
        )
        tmp = zip_path.with_suffix(".tmp")
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as zf:
            if platform:
                member = wants[platform]
                # 成员名统一成 marvis-exec(.exe)：脚本不用猜平台后缀
                arc = "marvis-exec.exe" if member.endswith(".exe") else "marvis-exec"
                zf.write(dist / member, arc)
            else:
                for f in sorted(dist.iterdir()):
                    if f.is_file():
                        zf.write(f, f.name)
            zf.write(readme, "README.txt")
        tmp.replace(zip_path)
    return zip_path


@download_router.get("/download")
async def download_bundle(_: User = Depends(_require_admin)):
    """下发执行器安装包（zip，含各平台二进制 + README，管理页手动下载用）。

    来源是仓库里的 marvis-exec/dist（build_marvis_exec_binaries.sh 产出）；
    首次请求打成 zip 缓存到 ~/.marvis-exec-cache，后续直接读缓存。
    一键安装脚本走公开路由（routes_marvis_exec_public），单平台裁剪 + 统一文件名。
    """
    from fastapi.responses import FileResponse

    return FileResponse(build_bundle_zip(), media_type="application/zip",
                        filename="marvis-exec.zip")


@admin_router.post("/{exec_id}/regenerate-secret")
async def regenerate_secret(exec_id: str, _: User = Depends(_require_admin)):
    """重新生成 secret（旧 secret 立即失效，节点需要用新命令重新 config）。"""
    row = await MarvisExec.get_or_none(id=exec_id)
    if row is None:
        raise HTTPException(status_code=404, detail="执行器不存在")
    secret = new_secret()
    row.secret_hash = hash_secret(secret)
    await row.save(update_fields=["secret_hash"])
    return {"exec_id": row.id, "secret": secret}


async def bind_account(exec_id: str, account_id: int | None) -> None:
    """把执行器和账号绑起来（一机一号）；exec_id 为空或不存在时静默跳过。"""
    if not exec_id or not account_id:
        return
    try:
        row = await MarvisExec.get_or_none(id=exec_id)
        if row is not None and row.bound_account_id is None:
            row.bound_account_id = int(account_id)
            await row.save(update_fields=["bound_account_id"])
    except Exception:  # noqa: BLE001 - 绑定失败不影响聊天
        pass
