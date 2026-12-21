"""Marvis 执行器：WS 端点 + 管理 REST。

- ``/marvis-agents/ws``：agent 主动连入（token 认证），收任务回结果。
- ``/api/v1/admin/marvis-agents/*``：管理台列表 / 生成注册码 / 吊销 / 解绑。

协议契约见 docs/marvis-agent-ws-contract.md；本模块只做「连接生命周期 + 帧转发」，
业务语义全部在 hub 与渠道 spec 里。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import secrets
import time
import uuid as _uuid

from fastapi import APIRouter, Depends, HTTPException, WebSocket, WebSocketDisconnect
from loguru import logger
from tortoise.exceptions import DoesNotExist

from .marvis_agent_version import min_agent_version, too_old

from .deps import get_current_user
from .marvis_agent_hub import get_hub
from .models import User
from .models_marvis_agent import MarvisAgent

# ---------------------------------------------------------------- WS

ws_router = APIRouter(tags=["marvis-agents"])


def _hash_token(token: str) -> str:
    return hashlib.sha256((token or "").encode("utf-8")).hexdigest()


async def _resolve_agent_by_token(token: str) -> MarvisAgent | None:
    if not token:
        return None
    try:
        return await MarvisAgent.get_or_none(token_hash=_hash_token(token))
    except Exception:  # noqa: BLE001
        return None


@ws_router.websocket("/marvis-agents/ws")
async def marvis_agent_ws(websocket: WebSocket):
    """agent 长连接入口。

    认证两种形态（契约 §1.2）：
      * ``?register_code=XXX`` —— 首次注册：校验注册码 → 换发长期 token（hello_ok 里带）
      * ``?token=YYY&agent_id=ZZZ`` —— 常规重连：校验长期 token
    """
    params = websocket.query_params
    register_code = (params.get("register_code") or "").strip()
    token = (params.get("token") or "").strip()
    agent_id = (params.get("agent_id") or "").strip()

    agent: MarvisAgent | None = None
    issued_token: str | None = None

    if register_code:
        # 首次注册：按注册码哈希找记录（单次有效、未过期）
        code_hash = _hash_token(register_code)
        agent = await MarvisAgent.get_or_none(register_code_hash=code_hash)
        if agent is None or int(agent.register_expires_at or 0) < int(time.time()):
            await websocket.close(code=4401, reason="invalid or expired register code")
            return
        # 换发长期 token
        issued_token = "mva_" + secrets.token_urlsafe(32)
        agent.token_hash = _hash_token(issued_token)
        agent.register_code_hash = ""
        agent.register_expires_at = 0
        agent.status = "online"
        agent.updated_at = int(time.time())
        await agent.save()
        agent_id = str(agent.id)
    else:
        agent = await _resolve_agent_by_token(token)
        if agent is None or str(agent.id) != agent_id:
            await websocket.close(code=4401, reason="invalid token")
            return
        if agent.status == "revoked":
            await websocket.close(code=4403, reason="agent revoked")
            return

    await websocket.accept()
    hub = get_hub()
    conn = hub.register(agent_id, websocket, platform=(agent.platform or "windows"))

    async def _apply_hello(msg: dict) -> None:
        """把 hello 里的版本 / 机器摘要 / 能力清单落到 agent 行。"""
        machine = msg.get("machine") or {}
        agent.version = str(msg.get("version") or agent.version or "")
        agent.platform = str(msg.get("platform") or agent.platform or "windows")
        agent.name = str(machine.get("hostname") or agent.name or "")
        caps = msg.get("capabilities")
        if isinstance(caps, dict):  # 1.1.0+：能力清单并进 machine 摘要，管理台可见
            try:
                merged = json.loads(agent.machine or "{}")
                if not isinstance(merged, dict):
                    merged = {}
            except (TypeError, ValueError):
                merged = {}
            merged["capabilities"] = caps
            machine = dict(machine)
            machine["capabilities"] = caps
        agent.machine = json.dumps(machine, ensure_ascii=False)
        await agent.save(update_fields=["version", "machine", "platform", "name"])

    # ── 版本闸：先读第一帧 hello（agent 连上立刻发），低于底线直接赶走。
    # 旧版能连上、能收任务，但头部口径 / 登录动作 / 出票通道都对不上，发消息必 403；
    # 让它显示「在线」比明确告诉它升级更糟。
    first_raw = ""
    try:
        first_raw = await asyncio.wait_for(websocket.receive_text(), timeout=15)
    except Exception:  # noqa: BLE001 - 超时/断线：交给下面的主循环与 finally
        logger.warning(f"[marvis-ws] agent={agent_id} 未在 15s 内发 hello")
    first_msg = None
    if first_raw:
        try:
            first_msg = json.loads(first_raw)
        except (TypeError, ValueError):
            first_msg = None
    if isinstance(first_msg, dict) and first_msg.get("type") == "hello":
        version = str(first_msg.get("version") or "")
        if too_old(version):
            agent.version = version or agent.version
            agent.status = "upgrade_required"
            await agent.save(update_fields=["version", "status"])
            await websocket.send_text(json.dumps({
                "type": "error",
                "code": "UPGRADE_REQUIRED",
                "message": (f"执行器版本 {version or '未知'} 低于平台要求 "
                            f"{min_agent_version()}：请重新部署 marvis-agent"
                            "（新版含 login_state、节点手动登录与 macOS 出票通道）"),
            }, ensure_ascii=False))
            try:
                await websocket.close(code=4400, reason="agent version too old")
            except Exception:  # noqa: BLE001
                pass
            logger.warning(f"[marvis-ws] agent={agent_id} 版本 {version or '?'} "
                           f"< {min_agent_version()}，已拒绝并标记升级")
            hub.unregister(agent_id)
            return
        await _apply_hello(first_msg)

    # hello_ok：首次注册时把长期 token 一并下发（此后 agent 落盘，不再走注册码）
    hello_ok = {
        "type": "hello_ok",
        "server_time": int(time.time()),
        "heartbeat_interval_s": 30,
        "max_concurrent_tasks": 4,
    }
    if issued_token:
        hello_ok["token"] = issued_token
        hello_ok["agent_id"] = agent_id
    await websocket.send_text(json.dumps(hello_ok, ensure_ascii=False))
    hub.mark_hello_ok(agent_id, max_concurrent=4)

    agent.status = "online"
    agent.last_heartbeat = int(time.time())
    await agent.save(update_fields=["status", "last_heartbeat"])
    logger.info(f"[marvis-ws] agent={agent_id} connected (platform={agent.platform})")

    try:
        while True:
            raw = await websocket.receive_text()
            msg = None
            try:
                msg = json.loads(raw)
            except (TypeError, ValueError):
                pass
            # hello（重连后再次上报）：同一套落库逻辑
            if isinstance(msg, dict) and msg.get("type") == "hello":
                await _apply_hello(msg)
                continue
            # ping：hub 回 pong，同时刷新心跳
            if isinstance(msg, dict) and msg.get("type") == "ping":
                agent.last_heartbeat = int(time.time())
                await agent.save(update_fields=["last_heartbeat"])
            await hub.on_frame(agent_id, raw)
    except WebSocketDisconnect:
        pass
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[marvis-ws] agent={agent_id} loop error: {exc!r}")
    finally:
        hub.unregister(agent_id)
        try:
            fresh = await MarvisAgent.get_or_none(id=agent.id)
            if fresh is not None and fresh.status == "online":
                fresh.status = "offline"
                await fresh.save(update_fields=["status"])
        except Exception:  # noqa: BLE001
            pass
        logger.info(f"[marvis-ws] agent={agent_id} disconnected")


# ---------------------------------------------------------------- 管理 REST

admin_router = APIRouter(prefix="/api/v1/admin/marvis-agents", tags=["marvis-agents-admin"])


async def _require_admin(user: User = Depends(get_current_user)) -> User:
    """管理动作只放平台管理员（与节点管理 routes_nodes._require_admin 同口径）。"""
    if user.role != "admin":
        raise HTTPException(status_code=403, detail="需要管理员权限")
    return user


def _row(a: MarvisAgent) -> dict:
    hub = get_hub()
    online = hub.has_agent(str(a.id))
    try:
        machine = json.loads(a.machine or "{}")
    except (TypeError, ValueError):
        machine = {}
    return {
        "id": str(a.id),
        "name": a.name or machine.get("hostname") or "",
        "node_id": a.node_id or "",
        "platform": a.platform or "windows",
        "version": a.version or "",
        "status": "online" if online else (a.status or "offline"),
        "bound_account_id": a.bound_account_id,
        "last_heartbeat": int(a.last_heartbeat or 0),
        "machine": machine,
        "pending_tasks": hub.pending_count(str(a.id)),
        "created_at": int(a.created_at or 0),
    }


@admin_router.get("")
async def list_agents(_: User = Depends(_require_admin)):
    rows = await MarvisAgent.all().order_by("-created_at").limit(200)
    return {"ok": True, "agents": [_row(a) for a in rows]}


@admin_router.post("")
async def create_agent(data: dict, _: User = Depends(_require_admin)):
    """创建一条待注册的 agent 记录并返回一次性注册码（10 分钟有效）。"""
    name = str(data.get("name") or "").strip()[:128]
    node_id = str(data.get("node_id") or "").strip()[:64]
    platform = str(data.get("platform") or "windows").strip()
    if platform not in ("windows", "macos"):
        raise HTTPException(status_code=400, detail="platform 仅支持 windows / macos")
    now = int(time.time())
    code = "MVA-" + secrets.token_urlsafe(12).replace("-", "").replace("_", "")[:16].upper()
    agent = await MarvisAgent.create(
        id=_uuid.uuid4(),
        name=name,
        node_id=node_id,
        platform=platform,
        register_code_hash=_hash_token(code),
        register_expires_at=now + 600,
        status="offline",
        created_at=now,
        updated_at=now,
    )
    return {
        "ok": True,
        "agent": _row(agent),
        "register_code": code,
        "expires_in_s": 600,
        "install_hint": f"marvis-agent --server-url <wss://…> --register-code {code}",
    }


@admin_router.post("/{agent_id}/revoke")
async def revoke_agent(agent_id: str, _: User = Depends(_require_admin)):
    try:
        agent = await MarvisAgent.get(id=agent_id)
    except DoesNotExist:
        raise HTTPException(status_code=404, detail="agent 不存在")
    agent.status = "revoked"
    agent.token_hash = ""
    agent.updated_at = int(time.time())
    await agent.save(update_fields=["status", "token_hash", "updated_at"])
    # 踢掉在线连接
    hub = get_hub()
    conn = hub._conns.get(agent_id)  # noqa: SLF001 - 管理动作需要直接操作连接表
    if conn is not None:
        try:
            await conn.websocket.close(code=4403, reason="revoked")
        except Exception:  # noqa: BLE001
            pass
    return {"ok": True}


@admin_router.delete("/{agent_id}")
async def delete_agent(agent_id: str, _: User = Depends(_require_admin)):
    try:
        agent = await MarvisAgent.get(id=agent_id)
    except DoesNotExist:
        raise HTTPException(status_code=404, detail="agent 不存在")
    if agent.bound_account_id:
        raise HTTPException(status_code=400, detail="该 agent 仍绑定账号，请先解绑或更换账号的执行器")
    await agent.delete()
    return {"ok": True}


@admin_router.post("/{agent_id}/unbind")
async def unbind_agent(agent_id: str, _: User = Depends(_require_admin)):
    try:
        agent = await MarvisAgent.get(id=agent_id)
    except DoesNotExist:
        raise HTTPException(status_code=404, detail="agent 不存在")
    agent.bound_account_id = None
    agent.updated_at = int(time.time())
    await agent.save(update_fields=["bound_account_id", "updated_at"])
    return {"ok": True}


@admin_router.get("/online")
async def online_agents(_: User = Depends(_require_admin)):
    """给渠道步骤授权的下拉用：在线且未绑定账号的 agent。"""
    hub = get_hub()
    ids = hub.online_agent_ids()
    out = []
    for aid in ids:
        try:
            a = await MarvisAgent.get(id=aid)
        except DoesNotExist:
            continue
        if a.bound_account_id:
            continue
        out.append(_row(a))
    return {"ok": True, "agents": out}


@admin_router.post("/install")
async def install_agent(data: dict, _: User = Depends(_require_admin)):
    """在指定节点上安装/拉起 marvis-agent（分发 agent 包 + native dll 并连 WS）。

    body: {node_id, server_url, register_code?, agent_id?}
    - 首次：先在 create 接口拿到 register_code，并在节点上部署时带上 → agent 注册换长期 token
    - server_url：agent 连的 llm WS 地址（如 wss://llm.example.com）
    """
    from .marvis_agent_deploy import deploy_marvis_agent
    node_id = str(data.get("node_id") or "").strip()
    server_url = str(data.get("server_url") or "").strip()
    if not node_id or not server_url:
        raise HTTPException(status_code=400, detail="node_id 与 server_url 必填")
    try:
        result = await deploy_marvis_agent(
            node_id,
            server_url=server_url,
            register_code=str(data.get("register_code") or "").strip(),
            agent_id=str(data.get("agent_id") or "").strip(),
        )
    except Exception as exc:  # noqa: BLE001 - NodesServiceError 等统一暴露可读原因
        raise HTTPException(status_code=502, detail=f"部署执行器失败：{exc}")
    return {"ok": result.get("connected", False), "result": result}


@admin_router.post("/{agent_id}/uninstall")
async def uninstall_agent(agent_id: str, data: dict | None = None,
                          _: User = Depends(_require_admin)):
    """卸载某节点的 marvis-agent（停进程 + 删服务目录）。body 可选 {node_id}。"""
    from .marvis_agent_deploy import uninstall_marvis_agent
    try:
        agent = await MarvisAgent.get(id=agent_id)
    except DoesNotExist:
        raise HTTPException(status_code=404, detail="agent 不存在")
    node_id = str((data or {}).get("node_id") or agent.node_id or "").strip()
    if not node_id:
        raise HTTPException(status_code=400, detail="缺少 node_id（agent 记录无 node_id 且请求未带）")
    try:
        result = await uninstall_marvis_agent(node_id)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"卸载执行器失败：{exc}")
    return {"ok": result.get("ok", False), "result": result}
