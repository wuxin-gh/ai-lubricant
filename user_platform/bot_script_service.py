"""Bot 无障碍脚本部署服务：部署 / 起停 / 日志 / 状态 + 对账循环。

App 侧脚本运行时是**哑执行器**（device-control 契约）：只有 pull 型命令
（``script_deploy/start/stop/status/log/remove``），不主动上报。因此本服务
同时承担持久化的 desired 状态与 60s 对账（desired↔actual），状态在设备在线
时以 ``script_status`` 为准，离线时保留上次观测。

对账节奏与节点自愈守护同口径：60s 一轮 + 每部署 120s 动作冷却，防双拉。
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from fastapi import HTTPException
from loguru import logger

from .bots.framework import load_state, open_credentials, save_state
from .models_bot import Bot
from .models_bot_script import BotScriptDeployment
from .studio_deploy import open_token, seal_token

# 微信群收发主脚本（系统脚本，源文件由平台侧维护）。
MAIN_SCRIPT_ID = "wechat_group_bot"
LINK_PATH = "/api/v1/users/bots/wechat_a11y/link"
RECONCILE_INTERVAL_S = 60
ACTION_COOLDOWN_S = 120

_SCRIPT_DIR = Path(__file__).resolve().parent / "bot_scripts"
# deployment.id → 上次动作时间（进程内；重启后清空只会让首轮多一次同步，无害）。
_last_action: dict[str, float] = {}
# start 与设备急停补发串行：急停先落库，再等在途 start 完成后补 stop。
_device_action_locks: dict[int, asyncio.Lock] = {}
_stop_tasks: set[asyncio.Task] = set()


def _device_action_lock(resource_id: int) -> asyncio.Lock:
    return _device_action_locks.setdefault(int(resource_id), asyncio.Lock())


# ==================== 系统脚本文件 ====================


def system_script_source(script_id: str) -> tuple[str, dict[str, Any]]:
    """读平台内置脚本源码 + manifest；缺失 → 503（部署端据此提示「未安装」）。

    文件由平台维护：``user_platform/bot_scripts/<script_id>.js`` 与
    ``<script_id>.manifest.json``。
    """
    script_id = str(script_id or "").strip()
    if not script_id or "/" in script_id or "\\" in script_id or script_id.startswith("."):
        raise HTTPException(status_code=400, detail="非法的脚本 ID")
    js_path = _SCRIPT_DIR / f"{script_id}.js"
    manifest_path = _SCRIPT_DIR / f"{script_id}.manifest.json"
    try:
        source = js_path.read_text(encoding="utf-8")
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise HTTPException(status_code=503, detail="系统脚本未安装") from exc
    except ValueError as exc:
        raise HTTPException(status_code=503, detail="系统脚本 manifest 解析失败") from exc
    if not isinstance(manifest, dict):
        raise HTTPException(status_code=503, detail="系统脚本 manifest 非法")
    manifest.setdefault("id", script_id)
    return source, manifest


# ==================== 设备寻址 / 命令通道 ====================


async def owned_device(resource_id: int, owner_id: str | None = None) -> dict[str, Any]:
    """取设备资源行（带 owner 隔离）；不存在/不归属 → 404。"""
    import builtin_tool_store

    try:
        rid = int(resource_id)
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=404, detail="设备不存在") from exc
    resource = await builtin_tool_store.get_resource(
        rid, owner_user_id=str(owner_id) if owner_id else None
    )
    if resource is None:
        raise HTTPException(status_code=404, detail="设备不存在或不属于当前用户")
    return resource


def device_id_of(resource: dict[str, Any]) -> str:
    device_id = str(resource.get("device_id") or "")
    if not device_id:
        raise HTTPException(status_code=409, detail="设备缺少 device_id，请重新配对")
    return device_id


def _driver():
    """device-control driver 单例（延迟导入：重依赖，且测试可打桩）。

    注意：MCP 拆分部署时本进程（main / device_sync）里 driver 恒为 None——
    状态/命令一律走 mcp_runtime_state 的跨进程入口，不要直接用它判在线/下发。
    保留本函数仅供内嵌进程与既有测试打桩。
    """
    from mcp_builtin.device_control.driver import get_driver

    return get_driver()


async def device_online(device_id: str) -> bool:
    """设备是否在线（跨进程：内嵌本地读 / 拆分 HTTP）。拿不到状态按「未知=离线」处理。"""
    if not device_id:
        return False
    try:
        from mcp_runtime_state import device_online_ids
        ids = await device_online_ids()
    except Exception:  # noqa: BLE001
        ids = None
    if ids is not None:
        return str(device_id) in {str(x) for x in ids}
    driver = _driver()
    return bool(driver and driver.is_online(device_id))


def device_online_sync(device_id: str) -> bool:
    """同步版在线判定（供 public_view 这类同步方法用）。拿不到状态按离线处理。"""
    if not device_id:
        return False
    try:
        from mcp_runtime_state import device_online_ids_sync
        ids = device_online_ids_sync()
    except Exception:  # noqa: BLE001
        ids = None
    if ids is not None:
        return str(device_id) in {str(x) for x in ids}
    return False


async def call_device(
    device_id: str, cmd: str, args: dict | None = None, timeout_ms: int = 30000
) -> Any:
    """向设备下发一条脚本命令；离线 → 409，命令失败 → 502。跨进程安全。

    MCP 拆分时 driver 只在 MCP 进程——走 mcp_runtime_state.device_call（内嵌本地
    调用 / 拆分 HTTP 打到 MCP runtime），否则脚本下发在拆分部署下 100% 失败。
    """
    from mcp_runtime_state import DeviceCommandError, device_call

    try:
        return await device_call(device_id, cmd, args, timeout_ms)
    except DeviceCommandError as exc:
        if exc.kind == "offline":
            raise HTTPException(status_code=409, detail="设备不在线，请先打开设备控制 App") from None
        if exc.kind == "unavailable":
            raise HTTPException(status_code=503, detail=exc.detail or "MCP runtime 不可达") from None
        if exc.kind == "unsupported":
            raise HTTPException(status_code=400, detail=exc.detail) from None
        raise HTTPException(status_code=502, detail=f"设备命令失败：{exc.detail or exc.kind}") from None


# ==================== 脚本下发 ====================


def _parse_manifest_text(text: str) -> dict[str, Any]:
    try:
        data = json.loads(text or "{}")
        return data if isinstance(data, dict) else {}
    except ValueError:
        return {}


def _open_args(blob: str) -> dict[str, Any]:
    """解封 args_json（整段 seal_token 封存）。"""
    if not blob:
        return {}
    try:
        raw = open_token(blob)
        data = json.loads(raw) if raw else {}
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def seal_json(value: dict[str, Any]) -> str:
    """参数 dict 整段封存（存部署行 args_json 用）。"""
    return seal_token(json.dumps(value, ensure_ascii=False))


def ws_server_url() -> str:
    """脚本连回平台的服务端 origin —— **默认由设备侧提供，这里只是可选覆盖**。

    设备（device-control App）在配对时已把全局服务端地址落进
    ``CredentialStore.serverUrl``（纯 origin），脚本运行时可直接通过
    ``dc.serverUrl()`` 拿到。因此服务端只在显式配置了下面任一来源时才下发
    ``server_url``（优先级：``AI_LUBRICANT_A11Y_SERVER_URL`` 覆盖 →
    设备认领同款 ``device_control_server_address()`` → 全站网关 origin）；
    全部为空返回 ""，调用方据此**省略该键**，让设备侧回退值生效。
    """
    raw = (os.getenv("AI_LUBRICANT_A11Y_SERVER_URL") or "").strip()
    if not raw:
        try:
            from .device_claim_core import device_control_server_address

            raw = (device_control_server_address() or "").strip()
        except Exception:  # noqa: BLE001
            raw = ""
    if not raw:
        try:
            from .config import settings

            raw = str(getattr(settings, "gateway_public_url", "") or "").strip()
        except Exception:  # noqa: BLE001
            raw = ""
    if not raw:
        return ""
    parsed = urlparse(raw if "://" in raw else "http://" + raw)
    scheme = "wss" if parsed.scheme == "https" else "ws"
    netloc = parsed.netloc or parsed.path
    return f"{scheme}://{netloc}" if netloc else ""


async def _start_args(row: BotScriptDeployment) -> dict[str, Any]:
    """启动参数：bot 主脚本带 bot token；附加脚本用自身封存参数。

    ``server_url`` 可缺省：不传时脚本运行时用设备侧全局地址
    （``dc.serverUrl()``，配对时落盘）。传空串会遮蔽该回退值，所以只有
    显式来源非空才下发。
    """
    args: dict[str, Any] = {"link_path": LINK_PATH}
    server_url = ws_server_url()
    if server_url:
        args["server_url"] = server_url
    if row.bot_id:
        bot = await Bot.get_or_none(id=str(row.bot_id))
        if bot is not None:
            creds = open_credentials(bot)
            sealed = str(creds.get("token") or "")
            args["bot_token"] = open_token(sealed) or sealed
            args["params"] = creds.get("params") or {}
    if not args.get("params"):
        args["params"] = _open_args(row.args_json)
    return args


async def deploy(row: BotScriptDeployment, *, device_id: str) -> None:
    """下发脚本代码 + manifest（系统脚本现读文件，自定义用行内 code_b64）。"""
    if str(row.source) == "system":
        source, manifest = system_script_source(row.script_id)
    else:
        if not row.code_b64:
            raise HTTPException(status_code=400, detail="自定义脚本缺少代码")
        try:
            data = base64.b64decode(row.code_b64)
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=400, detail="自定义脚本代码 base64 非法") from exc
        try:
            source = data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise HTTPException(status_code=400, detail="自定义脚本必须是 UTF-8 文本") from exc
        manifest = _parse_manifest_text(row.manifest_json)

    manifest = dict(manifest)
    manifest.setdefault("id", row.script_id)
    manifest.setdefault("name", row.name or row.script_id)
    # App 端 ScriptManifest.version 是 String（kotlinx 严格解析）；这里必须是
    # 字符串，传数字会被拒为 bad_args（2026-11-13 实测：部署卡 not_deployed）。
    manifest["version"] = str(int(row.version or 1))
    data = source.encode("utf-8")
    await call_device(
        device_id,
        "script_deploy",
        {
            "script_id": row.script_id,
            "version": int(row.version or 1),
            "manifest": manifest,
            "source_b64": base64.b64encode(data).decode("ascii"),
            "sha256": hashlib.sha256(data).hexdigest(),
        },
        timeout_ms=60000,
    )


async def start(row: BotScriptDeployment, *, device_id: str) -> None:
    args = await _start_args(row)
    payload: dict[str, Any] = {"script_id": row.script_id, "args": args}
    if row.version:
        payload["version"] = int(row.version)
    await call_device(device_id, "script_start", payload, timeout_ms=30000)


async def stop(row: BotScriptDeployment, *, device_id: str) -> None:
    await call_device(device_id, "script_stop", {"script_id": row.script_id}, timeout_ms=15000)


async def remove(row: BotScriptDeployment, *, device_id: str) -> None:
    await call_device(device_id, "script_remove", {"script_id": row.script_id}, timeout_ms=15000)


async def sync_status(row: BotScriptDeployment, *, device_id: str) -> dict[str, Any] | None:
    """拉一次 script_status 并回填 actual_state / last_error + bot.state 缓存。"""
    data = await call_device(device_id, "script_status", {"script_id": row.script_id}, 15000)
    item: dict[str, Any] | None = None
    for entry in (data or {}).get("scripts") or []:
        if isinstance(entry, dict) and str(entry.get("script_id") or "") == row.script_id:
            item = entry
            break
    if item is None:
        return None
    actual = str(item.get("status") or "")
    error = str(item.get("error") or "")
    changed = actual != row.actual_state or error != row.last_error
    row.actual_state = actual
    row.last_error = error
    if changed:
        await row.save()
    await _cache_status_for_bot(row, actual, item)
    return item


async def _cache_status_for_bot(row: BotScriptDeployment, actual: str, item: dict[str, Any]) -> None:
    """把观测到的脚本状态缓存进 bot.state（public_view 是同步方法，读缓存展示）。

    version 取 live ``running_version``，拿不到回落部署行 version。
    """
    if not row.bot_id:
        return
    try:
        bot = await Bot.get_or_none(id=str(row.bot_id))
        if bot is None:
            return
        try:
            running_version = int(item.get("running_version") or 0)
        except (TypeError, ValueError):
            running_version = 0
        version = running_version or int(row.version or 1)
        state = load_state(bot)
        changed = False
        if str(state.get("script_status") or "") != actual:
            state["script_status"] = actual
            changed = True
        if int(state.get("script_version") or 0) != version:
            state["script_version"] = version
            changed = True
        if changed:
            await save_state(bot, state)
    except Exception:  # noqa: BLE001 — 缓存失败只影响展示
        logger.debug(f"[bot-scripts] cache status for bot failed row={row.id}")


# ==================== 部署行管理 ====================


async def ensure_main_deployment(bot_id: str) -> BotScriptDeployment | None:
    """确保该 bot 的主脚本部署行存在（幂等）；设备字段随 bot 凭据校正。"""
    bot = await Bot.get_or_none(id=str(bot_id))
    if bot is None:
        return None
    creds = open_credentials(bot)
    rid = creds.get("device_resource_id")
    if not rid:
        return None
    row = await BotScriptDeployment.get_or_none(
        bot_id=bot.id, role="main", script_id=MAIN_SCRIPT_ID
    )
    if row is not None:
        if int(row.device_resource_id) != int(rid) or str(row.owner_id) != str(bot.owner_id):
            row.device_resource_id = int(rid)
            row.owner_id = bot.owner_id
            await row.save()
        await cache_script_version(bot, row)
        return row
    row = await BotScriptDeployment.create(
        owner_id=bot.owner_id,
        bot_id=bot.id,
        device_resource_id=int(rid),
        script_id=MAIN_SCRIPT_ID,
        name="微信群 Bot 主脚本",
        role="main",
        source="system",
        version=1,
        manifest_json="{}",
        code_b64="",
        args_json="",
        desired_state="running",
        actual_state="",
        last_error="",
    )
    await cache_script_version(bot, row)
    return row


async def cache_script_version(bot: Bot, row: BotScriptDeployment) -> None:
    """部署行版本缓存进 bot.state（创建/换设备/版本提升后 public_view 能展示）。"""
    try:
        state = load_state(bot)
        version = int(row.version or 1)
        if int(state.get("script_version") or 0) != version:
            state["script_version"] = version
            await save_state(bot, state)
    except Exception:  # noqa: BLE001 — 缓存失败只影响展示
        logger.debug(f"[bot-scripts] cache script version failed row={row.id}")


async def set_desired_for_bot(bot_id: str, desired: str) -> None:
    rows = await BotScriptDeployment.filter(bot_id=str(bot_id))
    for row in rows:
        if row.desired_state != desired:
            row.desired_state = desired
            await row.save()
        if desired == "stopped":
            try:
                resource = await owned_device(row.device_resource_id)
                device_id = str(resource.get("device_id") or "")
                if device_id and await device_online(device_id):
                    await stop(row, device_id=device_id)
            except Exception:  # noqa: BLE001 — 停不下来交给对账兜底
                logger.debug(f"[bot-scripts] stop row={row.id} failed")


# ==================== 设备侧急停（悬浮按钮） ====================


async def mark_stopped_for_device(resource_id: int) -> list[BotScriptDeployment]:
    """设备侧「停止控制」：该设备全部部署 desired→stopped（持久化，幂等）。

    只按服务端已认证的设备资源 id 操作，绝不接受上报方自报的其他设备号。
    返回受影响的行（调用方据此补发 stop / 更新展示缓存）。

    行上打 ``args_json`` 的 ``suspended_by_local`` 标记（不动 args 本体）：恢复
    按钮只恢复"因急停而停"的部署，网页上用户主动停止的不受影响。
    """
    rows = await BotScriptDeployment.filter(device_resource_id=int(resource_id))
    for row in rows:
        if str(row.desired_state) != "stopped":
            row.desired_state = "stopped"
            merged = _open_args(row.args_json)
            merged["suspended_by_local"] = True
            row.args_json = seal_token(json.dumps(merged, ensure_ascii=False))
            await row.save()
    return list(rows)


async def resume_after_local_stop(resource_id: int) -> list[BotScriptDeployment]:
    """设备侧「恢复」：把因急停停掉的部署 desired 恢复 running，对账随即拉起。

    只恢复带 ``suspended_by_local`` 标记的行；用户网页主动 stop 的保持 stopped。
    清掉标记（下次急停重新打）。
    """
    rows = await BotScriptDeployment.filter(device_resource_id=int(resource_id))
    resumed: list[BotScriptDeployment] = []
    for row in rows:
        merged = _open_args(row.args_json)
        if not merged.pop("suspended_by_local", False):
            continue
        row.args_json = seal_token(json.dumps(merged, ensure_ascii=False))
        if str(row.desired_state) == "stopped":
            row.desired_state = "running"
        await row.save()
        resumed.append(row)
    return resumed


async def stop_scripts_for_device(resource_id: int, rows: list[BotScriptDeployment]) -> None:
    """尽力把该设备上的脚本实例停掉（desired 已落 stopped，失败由对账兜底）。

    与对账动作共用设备级锁：在途 start 先完成，再补 stop，避免「刚停又被拉起」。
    """
    rid = int(resource_id)
    async with _device_action_lock(rid):
        try:
            resource = await owned_device(rid)
            device_id = device_id_of(resource)
            if not await device_online(device_id):
                return
            for row in rows:
                try:
                    await stop(row, device_id=device_id)
                except Exception:  # noqa: BLE001 — 单行停不下来不影响其余
                    logger.debug(f"[bot-scripts] emergency stop row={row.id} failed")
        except HTTPException:
            return
        except Exception:  # noqa: BLE001
            logger.debug("[bot-scripts] emergency stop device lookup failed")
    # 缓存展示状态，Bot 卡片立即显示「已停止」（实际以对账观测为准）
    for row in rows:
        try:
            await _cache_status_for_bot(row, "stopped", {})
        except Exception:  # noqa: BLE001
            pass


async def stop_all_for_device(resource_id: int) -> int:
    """设备侧急停的完整动作（事件处理入口用）：落 desired + 尽力停实例。

    返回受影响的部署行数。事件处理在线程里直接 await 本函数会阻塞设备读循环，
    因此调用方应先用 [mark_stopped_for_device]（快、只写库），再用
    [schedule_stop_for_device] 异步补停。
    """
    rows = await mark_stopped_for_device(resource_id)
    await stop_scripts_for_device(resource_id, rows)
    return len(rows)


def schedule_stop_for_device(resource_id: int, rows: list[BotScriptDeployment]) -> None:
    """在事件读循环里非阻塞地安排补停（不 await）。"""
    task = asyncio.create_task(stop_scripts_for_device(resource_id, rows))
    _stop_tasks.add(task)
    task.add_done_callback(_stop_tasks.discard)


async def nudge(row: BotScriptDeployment) -> None:
    """立即尝试一次部署 + 拉起（设备在线才动）。失败只记 last_error，不抛。"""
    try:
        resource = await owned_device(row.device_resource_id)
        device_id = device_id_of(resource)
        if not await device_online(device_id):
            return
        await deploy(row, device_id=device_id)
        if str(row.desired_state) == "running":
            await start(row, device_id=device_id)
            await sync_status(row, device_id=device_id)
    except HTTPException as exc:
        row.last_error = str(exc.detail)
        await row.save()
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[bot-scripts] nudge failed row={row.id}: {exc}")


def deployment_view(row: BotScriptDeployment, live: dict[str, Any] | None = None) -> dict[str, Any]:
    """部署行 → API 出参（live = 本次 script_status 条目，缺省用持久化值）。"""
    status = str((live or {}).get("status") or row.actual_state or "")
    if not status:
        status = "not_deployed" if str(row.desired_state) == "running" else "stopped"
    err = str((live or {}).get("error") or row.last_error or "")
    running_version = (live or {}).get("running_version")
    return {
        "script_id": row.script_id,
        "name": row.name,
        "role": row.role,
        "source": row.source,
        "version": int(row.version or 1),
        "desired": row.desired_state,
        "status": status,
        "running_version": int(running_version) if running_version else None,
        "error": err,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
        "manifest": _parse_manifest_text(row.manifest_json),
    }


# ==================== 对账 ====================


def decide_action(
    desired: str,
    actual: str,
    installed_version: int | None = None,
    wanted_version: int | None = None,
) -> str:
    """纯决策：desired/actual → none | wait | deploy_start | start | stop。

    installed_version/wanted_version 可选：设备上已装版本落后于部署行版本
    （系统脚本更新了源码）时，即使状态 running 也要重新 deploy+start——
    否则升级脚本只能靠人工点「重新部署」。
    """
    desired = str(desired or "stopped")
    actual = str(actual or "")
    if desired == "running":
        if actual in ("", "not_deployed"):
            return "deploy_start"
        if actual == "starting":
            return "wait"
        if (
            actual == "running"
            and installed_version is not None
            and wanted_version is not None
            and int(installed_version) < int(wanted_version)
        ):
            # 状态 running 但装的是旧版：走 deploy_start 换新（start 已在跑的
            # 进程不会重读脚本目录）。
            return "deploy_start"
        if actual == "running":
            return "none"
        # exited / crashed / timeout / hung / killed → 退避后重拉
        return "start"
    if actual in ("running", "starting"):
        return "stop"
    return "none"


async def reconcile_once() -> dict[str, int]:
    """一轮对账：逐部署同步实际状态并按 desired 落地动作。永不抛。"""
    stats = {"checked": 0, "skipped": 0, "acted": 0, "errors": 0}
    try:
        rows = await BotScriptDeployment.all()
    except Exception:  # noqa: BLE001 — 表未就绪等启动期问题
        logger.exception("[bot-scripts] reconcile: load deployments failed")
        return stats
    for row in rows:
        stats["checked"] += 1
        if row.bot_id:
            # Bot 已删除的主脚本部署：没有 token 可用了 → 落 stopped，
            # 让下面的 decide 走 stop，不在设备上留孤儿脚本。
            try:
                bot = await Bot.get_or_none(id=str(row.bot_id))
            except Exception:  # noqa: BLE001
                bot = None
            if bot is None and str(row.desired_state) != "stopped":
                row.desired_state = "stopped"
                await row.save()
        try:
            resource = await owned_device(row.device_resource_id)
            device_id = str(resource.get("device_id") or "")
        except HTTPException:
            row.last_error = "设备不存在或已删除"
            await row.save()
            stats["errors"] += 1
            continue
        except Exception:  # noqa: BLE001
            stats["errors"] += 1
            continue
        if not device_id or not await device_online(device_id):
            stats["skipped"] += 1
            continue
        key = str(row.id)
        if time.time() - _last_action.get(key, 0.0) < ACTION_COOLDOWN_S:
            stats["skipped"] += 1
            continue
        try:
            item = await sync_status(row, device_id=device_id)
            actual = str((item or {}).get("status") or row.actual_state or "")
            try:
                installed = int((item or {}).get("installed_version") or 0)
            except (TypeError, ValueError):
                installed = 0
            action = decide_action(
                str(row.desired_state),
                actual,
                installed_version=installed or None,
                wanted_version=int(row.version or 1),
            )
            if action in ("none", "wait"):
                continue
            rid = int(row.device_resource_id)
            if action in ("deploy_start", "start"):
                # 与设备急停串行：拿到设备锁后重读 desired——用户刚按了停止就绝不拉起。
                async with _device_action_lock(rid):
                    fresh = await BotScriptDeployment.get_or_none(id=str(row.id))
                    if fresh is None or str(fresh.desired_state) != "running":
                        stats["skipped"] += 1
                        continue
                    _last_action[key] = time.time()
                    if action == "deploy_start":
                        await deploy(row, device_id=device_id)
                        await start(row, device_id=device_id)
                    else:
                        await start(row, device_id=device_id)
            else:  # stop
                _last_action[key] = time.time()
                await stop(row, device_id=device_id)
            stats["acted"] += 1
            await sync_status(row, device_id=device_id)
        except HTTPException as exc:
            row.last_error = str(exc.detail)
            await row.save()
            stats["errors"] += 1
        except Exception:  # noqa: BLE001 — 单行失败不影响整轮
            logger.exception(f"[bot-scripts] reconcile row={row.id} failed")
            stats["errors"] += 1
    return stats


async def reconcile_loop() -> None:
    """常驻对账（60s 一轮）。与 adb/设备守护同形：任何一轮失败只记日志。"""
    while True:
        try:
            stats = await reconcile_once()
            if stats["acted"] or stats["errors"]:
                logger.info(
                    f"[bot-scripts] reconcile checked={stats['checked']} "
                    f"acted={stats['acted']} skipped={stats['skipped']} errors={stats['errors']}"
                )
        except Exception:  # noqa: BLE001
            logger.exception("[bot-scripts] reconcile loop failed")
        await asyncio.sleep(RECONCILE_INTERVAL_S)
