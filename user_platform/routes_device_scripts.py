"""设备脚本管理面（Android 卡片弹框）+ Bot 无障碍脚本重试。

口径（与「脚本=设备侧部署记录、Bot=业务面」的定案一致）：

- 脚本挂在设备上，设备卡片只做运维：列出 / 添加（系统模板选参数 / 自定义
  贴码）/ 起停 / 删 / tail 日志；启停只落 desired 状态，设备离线时不拦
  （对账循环在线后会补齐）。
- Bot 主脚本部署行由通道接入时自动创建（role=main），这里只允许「重试」，
  不允许手工创建 main 角色。
"""
from __future__ import annotations

import base64
import json
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from . import bot_script_service as svc
from .bots import framework as bots_framework
from .deps import get_current_user
from .models import User
from .models_bot_script import BotScriptDeployment

router = APIRouter(prefix="/api/v1/users", tags=["user-platform-device-scripts"])


class AddScriptReq(BaseModel):
    script_id: str
    source: str = "system"  # system | custom
    name: str = ""
    code_b64: str = ""
    manifest: dict[str, Any] | None = None
    args: dict[str, Any] | None = None
    role: str = "addon"


async def _owned_row(resource_id: int, script_id: str, owner_id: str) -> BotScriptDeployment:
    row = await BotScriptDeployment.get_or_none(
        device_resource_id=resource_id, script_id=script_id
    )
    if row is None or str(row.owner_id) != str(owner_id):
        raise HTTPException(status_code=404, detail="脚本部署不存在")
    return row


# ==================== Bot 侧 ====================


@router.post("/bots/{bot_id}/device/retry")
async def retry_bot_device(bot_id: str, user: User = Depends(get_current_user)) -> dict:
    """强制重新部署 + 拉起 Bot 的主脚本（版本 +1 触发 App 侧新版本目录）。"""
    bot = await bots_framework.get_owned_bot(str(user.id), bot_id)
    if bot.kind != "wechat_a11y":
        raise HTTPException(status_code=400, detail="该 Bot 不是无障碍接入")
    row = await svc.ensure_main_deployment(str(bot.id))
    if row is None:
        raise HTTPException(status_code=400, detail="该 Bot 没有绑定的设备")
    row.version = int(row.version or 1) + 1
    row.desired_state = "running"
    row.actual_state = ""
    row.last_error = ""
    await row.save()
    await svc.cache_script_version(bot, row)
    await svc.nudge(row)
    live = None
    try:
        resource = await svc.owned_device(row.device_resource_id, owner_id=str(user.id))
        device_id = str(resource.get("device_id") or "")
        if device_id and await svc.device_online(device_id):
            live = await svc.sync_status(row, device_id=device_id)
    except HTTPException:
        live = None
    return {"scripts": [svc.deployment_view(row, live)]}


# ==================== 设备卡片侧 ====================


@router.get("/devices/{resource_id}/scripts")
async def list_device_scripts(resource_id: int, user: User = Depends(get_current_user)) -> dict:
    await svc.owned_device(resource_id, owner_id=str(user.id))
    rows = await BotScriptDeployment.filter(
        device_resource_id=resource_id, owner_id=str(user.id)
    ).order_by("created_at")
    live: dict[str, dict[str, Any]] = {}
    resource = await svc.owned_device(resource_id, owner_id=str(user.id))
    device_id = str(resource.get("device_id") or "")
    online = bool(device_id and await svc.device_online(device_id))
    if online:
        try:
            data = await svc.call_device(device_id, "script_status", {}, 15000)
            for item in (data or {}).get("scripts") or []:
                if isinstance(item, dict) and item.get("script_id"):
                    live[str(item["script_id"])] = item
        except HTTPException:
            pass  # 设备刚掉线：回落持久化值
    views = [svc.deployment_view(row, live.get(row.script_id)) for row in rows]
    # 离线时对账是静默跳过的（不写 last_error），前端会看到干巴巴的「未部署」。
    # 这里只在出参上补一句人话提示（不落库）：上线后对账会在 60s 内自动部署。
    if not online:
        for view in views:
            if (
                view["desired"] == "running"
                and view["status"] in ("", "not_deployed")
                and not view["error"]
            ):
                view["error"] = "设备离线——上线后 60s 内自动部署"
    return {"scripts": views, "device_online": online}


@router.post("/devices/{resource_id}/scripts")
async def add_device_script(
    resource_id: int, body: AddScriptReq, user: User = Depends(get_current_user)
) -> dict:
    await svc.owned_device(resource_id, owner_id=str(user.id))
    if body.role == "main":
        raise HTTPException(status_code=400, detail="主脚本由 Bot 接入自动创建，请通过「添加 Bot」接入")
    source = (body.source or "system").strip()
    if source not in ("system", "custom"):
        raise HTTPException(status_code=400, detail="source 只支持 system/custom")
    script_id = (body.script_id or "").strip()
    if not script_id:
        raise HTTPException(status_code=400, detail="script_id 必填")

    manifest: dict[str, Any]
    code_b64 = ""
    if source == "system":
        src, manifest = svc.system_script_source(script_id)
        code_b64 = base64.b64encode(src.encode("utf-8")).decode("ascii")
    else:
        if not body.code_b64:
            raise HTTPException(status_code=400, detail="自定义脚本需要 code_b64")
        try:
            base64.b64decode(body.code_b64)
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=400, detail="code_b64 不是合法 base64") from exc
        manifest = dict(body.manifest or {})
        if not manifest:
            raise HTTPException(status_code=400, detail="自定义脚本需要 manifest")
        code_b64 = body.code_b64

    name = (body.name or str(manifest.get("name") or script_id))[:128]
    row = await BotScriptDeployment.get_or_none(
        device_resource_id=resource_id, script_id=script_id
    )
    if row is not None:
        if str(row.owner_id) != str(user.id):
            raise HTTPException(status_code=404, detail="脚本部署不存在")
        row.version = int(row.version or 1) + 1
        row.source = source
        row.code_b64 = code_b64
        row.manifest_json = json.dumps(manifest, ensure_ascii=False)
        row.name = name
        row.desired_state = "running"
        row.actual_state = ""
        row.last_error = ""
        await row.save()
    else:
        row = await BotScriptDeployment.create(
            owner_id=str(user.id),
            device_resource_id=resource_id,
            script_id=script_id,
            name=name,
            role="addon",
            source=source,
            version=1,
            manifest_json=json.dumps(manifest, ensure_ascii=False),
            code_b64=code_b64,
            args_json=(
                svc.seal_json(body.args) if body.args else ""
            ),
            desired_state="running",
            actual_state="",
            last_error="",
        )
    await svc.nudge(row)
    return svc.deployment_view(row)


@router.post("/devices/{resource_id}/scripts/{script_id}/start")
async def start_device_script(
    resource_id: int, script_id: str, user: User = Depends(get_current_user)
) -> dict:
    await svc.owned_device(resource_id, owner_id=str(user.id))
    row = await _owned_row(resource_id, script_id, str(user.id))
    row.desired_state = "running"
    row.last_error = ""
    await row.save()
    await svc.nudge(row)
    return svc.deployment_view(row)


@router.post("/devices/{resource_id}/scripts/{script_id}/stop")
async def stop_device_script(
    resource_id: int, script_id: str, user: User = Depends(get_current_user)
) -> dict:
    await svc.owned_device(resource_id, owner_id=str(user.id))
    row = await _owned_row(resource_id, script_id, str(user.id))
    row.desired_state = "stopped"
    await row.save()
    resource = await svc.owned_device(resource_id, owner_id=str(user.id))
    device_id = svc.device_id_of(resource)
    try:
        await svc.stop(row, device_id=device_id)
        await svc.sync_status(row, device_id=device_id)
    except HTTPException:
        pass  # 设备离线：desired 已落，对账循环在线后补停
    return svc.deployment_view(row)


@router.delete("/devices/{resource_id}/scripts/{script_id}")
async def delete_device_script(
    resource_id: int, script_id: str, user: User = Depends(get_current_user)
) -> dict:
    await svc.owned_device(resource_id, owner_id=str(user.id))
    row = await _owned_row(resource_id, script_id, str(user.id))
    if row.role == "main":
        raise HTTPException(status_code=400, detail="主脚本随 Bot 删除，请到 Bot 页删除该 Bot")
    resource = await svc.owned_device(resource_id, owner_id=str(user.id))
    device_id = str(resource.get("device_id") or "")
    if device_id and await svc.device_online(device_id):
        try:
            await svc.remove(row, device_id=device_id)
        except HTTPException:
            pass  # 设备刚掉线：本地记录照样删，App 侧残留由对账/重装兜底
    await row.delete()
    return {"ok": True}


@router.get("/devices/{resource_id}/scripts/{script_id}/log")
async def device_script_log(
    resource_id: int,
    script_id: str,
    tail_lines: int = 200,
    user: User = Depends(get_current_user),
) -> dict:
    await svc.owned_device(resource_id, owner_id=str(user.id))
    row = await _owned_row(resource_id, script_id, str(user.id))
    resource = await svc.owned_device(resource_id, owner_id=str(user.id))
    device_id = svc.device_id_of(resource)
    data = await svc.call_device(
        device_id, "script_log", {"script_id": row.script_id, "tail_lines": max(1, min(tail_lines, 2000))},
        timeout_ms=15000,
    )
    return {"log": str((data or {}).get("log") or "")}
