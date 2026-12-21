"""微信 · 无障碍（a11y）通道适配器（``kind="wechat_a11y"``）。

与 iLink 微信（``kind="wechat"``）的区别：**不自己拉消息**，而是由手机上的
无障碍脚本连回平台（device-link WS），把微信界面里看到的新消息推上来；回复
由 ``send_text`` 经同一条连接推给脚本，脚本在微信 UI 里替 bot 发出。

三件事：

1. **接受消息**：device-link 的 ``inbound`` 帧 → ``framework.on_message``
   （与其它通道走同一条收消息管线：绑定校验 / 会话隔离 / 跑回合 / 回复）；
2. **发送消息**：``send_text`` → 活连接推 ``send`` 帧，等 ``ack``（20s 超时）；
3. **接入**：form 型（选一台已接入且在线的 Android 设备）→ 生成 bot token，
   脚本持 token 连 ``GET /api/v1/users/bots/wechat_a11y/link?token=...``。

**单消费者红线**：一个 bot 同时只允许一条 device-link（新连接踢旧连接，
close 4001）。对应 iLink ``get_updates`` 单游标——两个脚本同时收群消息会
重复回复。bot 身份与凭据收进 credentials（token/token_hash/device_*），
会话/绑定/通知全部复用框架。
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import secrets
import time
import uuid as _uuid
from typing import Any

from fastapi import HTTPException, WebSocket, WebSocketDisconnect
from loguru import logger

from ..base import BotChannel, BotNoPeer, BotNotReady, BotSendError
from ..framework import load_state, on_message, open_credentials, save_state
from ...models_bot import Bot

# 微信群收发主脚本（与 bot_script_service.MAIN_SCRIPT_ID 一致）。
MAIN_SCRIPT_ID = "wechat_group_bot"
LINK_CODE_INVALID_TOKEN = 4003
LINK_CODE_REPLACED = 4001
ACK_TIMEOUT_S = 20.0

_PROMPT_HINT = (
    "\n\n[WeChat Channel] The user is chatting over WeChat. Reply in short plain "
    "text: no markdown tables/code fences (they render as raw characters), keep "
    "answers concise. Long work should be summarized; the full result lives in "
    "the web conversation."
)


# ==================== device-link 连接账本 ====================


class _Link:
    """一条活的 device-link 连接（每 bot 最多一条）。"""

    def __init__(self, websocket: WebSocket) -> None:
        self.websocket = websocket
        self.send_lock = asyncio.Lock()
        # send id → Future[(ok, error)]；ack 帧回来时兑现。
        self.pending: dict[str, asyncio.Future] = {}
        self.closed = False

    async def send(self, frame: dict[str, Any]) -> None:
        # 串行化 send_text：并发下发 send 帧会交错，Starlette 不保证并发安全。
        async with self.send_lock:
            await self.websocket.send_text(json.dumps(frame, ensure_ascii=False))

    async def close(self, code: int, reason: str) -> None:
        self.closed = True
        try:
            await self.websocket.close(code=code, reason=reason)
        except Exception:  # noqa: BLE001 — 已断开的连接 close 是 no-op
            pass
        self.fail_pending(RuntimeError(reason))

    def fail_pending(self, exc: Exception) -> None:
        for fut in list(self.pending.values()):
            if not fut.done():
                fut.set_exception(exc)
        self.pending.clear()


_LINKS: dict[str, _Link] = {}


def token_hash(token: str) -> str:
    """bot token 的 sha256（链路鉴权只比 hash，明文不落 state）。"""
    return hashlib.sha256((token or "").encode("utf-8")).hexdigest()


async def _find_bot_by_token(token: str) -> Bot | None:
    if not token:
        return None
    want = token_hash(token)
    for bot in await Bot.filter(kind="wechat_a11y"):
        creds = open_credentials(bot)
        stored = str(creds.get("token_hash") or "")
        # 常量时间比对：token 是 bearer 凭据，不能按位泄漏。
        if stored and hmac.compare_digest(stored, want):
            return bot
    return None


def _status_item(data: Any, script_id: str) -> dict[str, Any] | None:
    """从 ``script_status`` 返回里挑出某个脚本的条目。"""
    try:
        for item in (data or {}).get("scripts") or []:
            if isinstance(item, dict) and str(item.get("script_id") or "") == script_id:
                return item
    except Exception:  # noqa: BLE001 — 设备返回形状异常时按「无状态」处理
        return None
    return None


def script_state(data: Any, script_id: str) -> str:
    item = _status_item(data, script_id)
    return str((item or {}).get("status") or "")


async def _cache_script_status(bot: Bot, status: str) -> None:
    state = load_state(bot)
    if str(state.get("script_status") or "") == status:
        return
    state["script_status"] = status
    await save_state(bot, state)


# ==================== 通道适配器 ====================


class WechatA11yChannel(BotChannel):
    kind = "wechat_a11y"
    label = "微信 · 无障碍"
    connect_mode = "form"
    prompt_hint = _PROMPT_HINT

    def capabilities(self, bot: Bot) -> dict[str, bool]:
        return {"receive": True, "conversations": True}

    def public_view(self, bot: Bot) -> dict[str, Any]:
        creds = open_credentials(bot)
        state = load_state(bot)
        device_online = False
        device_id = str(creds.get("device_id") or "")
        if device_id:
            try:
                # 跨进程：MCP 拆分时 driver 只在 MCP 进程，本地 get_driver() 恒 None。
                # public_view 是同步方法：用短超时的同步 HTTP 拉 MCP 状态，失败按离线。
                from user_platform.bot_script_service import device_online_sync

                device_online = bool(device_online_sync(device_id))
            except Exception:  # noqa: BLE001 — 出参绝不因驱动异常炸掉
                device_online = False
        rid = creds.get("device_resource_id")
        # 脚本状态走 bot.state 缓存（链路 status 帧 / 对账 sync_status 写入）：
        # public_view 是同步方法，不能在请求里再查部署行。
        script_status = str(state.get("script_status") or "")
        # 设备离线 = 脚本不可能在跑；前端 BotScriptInfo.status 用设备状态机枚举。
        effective_status = script_status if device_online and script_status else "not_deployed"
        # params 供前端编辑弹框预填（监听群/触发方式/群内显示名——非敏感，可出）。
        return {
            "params": creds.get("params") or {},
            "transport": "a11y",
            "device": {
                "resource_id": int(rid) if rid else None,
                "name": str(creds.get("device_name") or ""),
                "online": device_online,
            },
            "online": bool(state.get("online")),
            # 保留旧扁平字段（无害）；新前端读下面的 script 对象。
            "script_status": script_status,
            "script": {
                "script_id": MAIN_SCRIPT_ID,
                "status": effective_status,
                "version": int(state.get("script_version") or 0),
            },
        }

    # ---- ① 接受消息：脚本连上来即有流；这里只确保主脚本部署在位并拉起 ----

    def start(self, bot: Bot) -> None:
        asyncio.create_task(self._ensure_running(str(bot.id)))

    async def _ensure_running(self, bot_id: str) -> None:
        try:
            from ... import bot_script_service

            row = await bot_script_service.ensure_main_deployment(bot_id)
            if row is not None:
                await bot_script_service.nudge(row)
        except Exception:  # noqa: BLE001 — 单个 bot 起不来不拖垮启动
            logger.exception(f"[bots/a11y] ensure main deployment failed bot={bot_id}")

    def stop(self, bot_id: str) -> None:
        link = _LINKS.pop(str(bot_id), None)
        if link is not None:
            asyncio.create_task(link.close(1000, "bot stopped"))
        asyncio.create_task(self._stop_deployments(str(bot_id)))

    async def _stop_deployments(self, bot_id: str) -> None:
        try:
            from ... import bot_script_service

            await bot_script_service.set_desired_for_bot(bot_id, "stopped")
        except Exception:  # noqa: BLE001
            logger.exception(f"[bots/a11y] stop deployments failed bot={bot_id}")

    # ---- ③ 接入（form 型：选设备 → 生成 bot token）----

    async def validate_and_create(self, owner_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        rid = payload.get("device_resource_id")
        params = payload.get("params") or {}
        if not isinstance(params, dict):
            raise HTTPException(status_code=400, detail="params 必须是对象")
        try:
            rid = int(rid)
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail="请选择一台 Android 设备") from exc

        import builtin_tool_store

        resource = await builtin_tool_store.get_resource(rid, owner_user_id=str(owner_id))
        if resource is None:
            raise HTTPException(status_code=400, detail="设备不存在或不属于当前用户")
        if str(resource.get("resource_type") or "") not in ("", "device"):
            raise HTTPException(status_code=400, detail="所选资源不是设备")
        # platform 判定与列表投影同口径（routes_builtin_tools._device_projection
        # 三级推导）：裸行没有现成 platform 字段——它只在 /resources/devices 响应
        # 里现算。这里按同规则推导：device_info.platform 最权威，其次 ios 块身份，
        # 最后「非 iOS 即 Android」（裸行能到这里必是 device 资源，android 是缺省）。
        info = resource.get("device_info") if isinstance(resource.get("device_info"), dict) else {}
        ios_block = resource.get("ios") if isinstance(resource.get("ios"), dict) else {}
        platform = str(
            info.get("platform")
            or ("ios" if ios_block.get("node_id") or ios_block.get("udid") else "")
            or ("ios" if info.get("node_id") else "android")
        )
        if platform != "android":
            raise HTTPException(status_code=400, detail="无障碍接入只支持 Android 设备")
        device_id = str(resource.get("device_id") or "")
        if not device_id:
            raise HTTPException(status_code=400, detail="该设备缺少 device_id，请重新配对")

        from mcp_builtin.device_control.driver import get_driver

        driver = get_driver()
        if driver is None or not driver.is_online(device_id):
            raise HTTPException(status_code=400, detail="设备当前不在线，请先打开设备控制 App 并保持连接")

        token = secrets.token_urlsafe(32)
        name = str(payload.get("name") or resource.get("name") or "微信 Bot").strip()
        creds = {
            "token": token,
            "token_hash": token_hash(token),
            "device_resource_id": rid,
            "device_id": device_id,
            "device_name": str(resource.get("name") or ""),
            "params": params,
        }
        return {
            "name": name[:64],
            "external_id": f"device:{rid}",
            "credentials": creds,
            "status": "active",
            "status_info": "",
        }

    # ---- ② 发送消息（推给脚本，等 ack）----

    async def send_text(self, bot: Bot, text: str, *, peer: str = "") -> int:
        link = _LINKS.get(str(bot.id))
        if link is None or link.closed:
            raise BotNotReady("手机端脚本未连接，请检查脚本运行状态")
        peer = (peer or "").strip()
        if not peer:
            raise BotNoPeer("该 Bot 还没有聊过天的对端")
        text = (text or "").strip()
        if not text:
            raise BotNotReady("消息内容为空")

        send_id = _uuid.uuid4().hex
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        link.pending[send_id] = fut
        try:
            try:
                await link.send({"type": "send", "id": send_id, "peer": peer, "text": text})
            except Exception as exc:  # noqa: BLE001 — 连接在半路断掉
                raise BotNotReady("手机端脚本连接已断开") from exc
            try:
                ok, error = await asyncio.wait_for(fut, ACK_TIMEOUT_S)
            except asyncio.TimeoutError as exc:
                raise BotSendError("脚本执行发送超时") from exc
        finally:
            link.pending.pop(send_id, None)
        if not ok:
            raise BotSendError(str(error or "脚本发送失败"))
        return 1

    async def apply_edit(self, bot: Bot, patch: dict[str, Any]) -> None:
        """编辑 a11y bot：换绑定设备 / 改监听群、触发方式、群内显示名。

        params 整体替换（前端表单总是提交全量），设备变更时校验在线并更新
        credentials 的 device_* 键；参数变更后让脚本重连拿新 config（device-link
        连接即下发 config，重连即生效）并重新部署。
        """
        from ..framework import update_credentials

        params = patch.get("params")
        new_rid = patch.get("device_resource_id")
        if new_rid is not None:
            try:
                rid = int(new_rid)
            except (TypeError, ValueError) as exc:
                raise HTTPException(status_code=400, detail="请选择一台 Android 设备") from exc
            if rid != int(open_credentials(bot).get("device_resource_id") or 0):
                import builtin_tool_store

                resource = await builtin_tool_store.get_resource(rid, owner_user_id=str(bot.owner_id))
                if resource is None:
                    raise HTTPException(status_code=400, detail="设备不存在或不属于当前用户")
                info = resource.get("device_info") if isinstance(resource.get("device_info"), dict) else {}
                ios_block = resource.get("ios") if isinstance(resource.get("ios"), dict) else {}
                platform = str(
                    info.get("platform")
                    or ("ios" if ios_block.get("node_id") or ios_block.get("udid") else "")
                    or ("ios" if info.get("node_id") else "android")
                )
                if platform != "android":
                    raise HTTPException(status_code=400, detail="无障碍接入只支持 Android 设备")
                device_id = str(resource.get("device_id") or "")
                from mcp_builtin.device_control.driver import get_driver

                driver = get_driver()
                if not device_id or driver is None or not driver.is_online(device_id):
                    raise HTTPException(status_code=400, detail="设备当前不在线，请先打开设备控制 App 并保持连接")
                # 旧设备上的部署先停掉，避免留下孤儿脚本。
                old_id = str(open_credentials(bot).get("device_id") or "")
                if old_id:
                    try:
                        from ... import bot_script_service

                        await bot_script_service.set_desired_for_bot(str(bot.id), "stopped")
                        if driver.is_online(old_id):
                            await driver.call(old_id, "script_stop", {"script_id": MAIN_SCRIPT_ID}, 15000)
                    except Exception:  # noqa: BLE001 — 旧设备清理失败不阻断换绑
                        pass
                update_credentials(bot, {
                    "device_resource_id": rid,
                    "device_id": device_id,
                    "device_name": str(resource.get("name") or ""),
                })
        if isinstance(params, dict):
            update_credentials(bot, {"params": params})
        bot.status = "active"
        bot.status_info = ""

    async def revalidate(self, bot: Bot) -> None:
        creds = open_credentials(bot)
        device_id = str(creds.get("device_id") or "")
        driver = None
        try:
            from mcp_builtin.device_control.driver import get_driver

            driver = get_driver()
        except Exception:  # noqa: BLE001
            driver = None
        if not device_id or driver is None or not driver.is_online(device_id):
            bot.status = "invalid"
            bot.status_info = "绑定的设备不在线"
            return
        try:
            data = await driver.call(device_id, "script_status", {"script_id": MAIN_SCRIPT_ID}, 15000)
        except Exception as exc:  # noqa: BLE001
            bot.status = "invalid"
            bot.status_info = f"读取脚本状态失败：{exc}"
            return
        status = script_state(data, MAIN_SCRIPT_ID)
        if status == "running":
            bot.status = "active"
            bot.status_info = ""
        else:
            bot.status = "invalid"
            bot.status_info = f"脚本状态：{status or '未部署'}"


# ==================== device-link WebSocket 端点 ====================


def _resolve_ack(link: _Link, frame: dict[str, Any]) -> None:
    send_id = str(frame.get("id") or "")
    fut = link.pending.get(send_id)
    if fut is None or fut.done():
        return
    fut.set_result((bool(frame.get("ok")), str(frame.get("error") or "")))


async def handle_link_ws(websocket: WebSocket, token: str) -> None:
    """``GET /api/v1/users/bots/wechat_a11y/link?token=...``（脚本侧长连）。

    帧协议：
    - 脚本 → 服务端：``{"type":"hello"}``（可选）/ ``{"type":"inbound","peer","text"}``
      / ``{"type":"ack","id","ok","error"?}`` / ``{"type":"status","state"}``；
    - 服务端 → 脚本：``{"type":"config","params":{...}}``（连接即下发）/
      ``{"type":"send","id","peer","text"}``（发送请求）。
    """
    await websocket.accept()  # 与 device_ws 同款：先 accept 再按 spec 码 close
    bot = await _find_bot_by_token(token)
    if bot is None:
        logger.info("[bots/a11y] link auth failed")
        await websocket.close(code=LINK_CODE_INVALID_TOKEN, reason="invalid bot token")
        return

    bot_id = str(bot.id)
    link = _Link(websocket)
    old = _LINKS.get(bot_id)
    _LINKS[bot_id] = link
    if old is not None and old is not link:
        # 新连接踢旧连接（单消费者）；旧连接的收尾逻辑会自行摘账。
        asyncio.create_task(old.close(LINK_CODE_REPLACED, "replaced by new connection"))

    creds = open_credentials(bot)
    state = load_state(bot)
    state["online"] = True
    state["connected_at"] = int(time.time())
    # 链路连上 = 脚本进程活着；供 public_view 的 script.status 展示。
    state["script_status"] = "running"
    await save_state(bot, state)
    logger.info(f"[bots/a11y] link up bot={bot_id} device={creds.get('device_id')}")

    try:
        await link.send({"type": "config", "params": creds.get("params") or {}})
        while True:
            raw = await websocket.receive_text()
            try:
                frame = json.loads(raw)
            except (TypeError, ValueError):
                continue  # 坏帧忽略：不为一条坏 JSON 断整条连接
            if not isinstance(frame, dict):
                continue
            ftype = str(frame.get("type") or "")
            if ftype == "inbound":
                peer = str(frame.get("peer") or "").strip()
                text = str(frame.get("text") or "")
                if text.strip():
                    # 不阻塞读循环：跑回合很慢（LLM + 工具）。
                    asyncio.create_task(on_message(bot_id, text=text, peer=peer))
            elif ftype == "ack":
                _resolve_ack(link, frame)
            elif ftype == "status":
                st = str(frame.get("state") or "")
                if st:
                    try:
                        await _cache_script_status(bot, st)
                    except Exception:  # noqa: BLE001
                        pass
            # hello / 未知帧：忽略（前向兼容）
    except WebSocketDisconnect:
        pass
    except Exception as exc:  # noqa: BLE001 — 链路异常按断开收尾
        logger.debug(f"[bots/a11y] link error bot={bot_id}: {exc}")
    finally:
        link.closed = True
        link.fail_pending(RuntimeError("链接已断开"))
        if _LINKS.get(bot_id) is link:
            _LINKS.pop(bot_id, None)
            try:
                fresh = await Bot.get_or_none(id=bot_id)
                if fresh is not None:
                    st = load_state(fresh)
                    st["online"] = False
                    await save_state(fresh, st)
            except Exception:  # noqa: BLE001 — 收尾失败只记日志
                logger.debug(f"[bots/a11y] persist offline failed bot={bot_id}")
        logger.info(f"[bots/a11y] link down bot={bot_id}")


CHANNEL = WechatA11yChannel()
