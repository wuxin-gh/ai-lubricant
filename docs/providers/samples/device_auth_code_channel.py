"""设备码授权代码渠道样例 —— 演示「纯代码声明一个 OAuth 设备码渠道」。

这是一个**可运行的骨架**（上游端点换成你自己的），证明代码渠道能表达现有内置渠道
（Copilot / Atomcode / CodeBuddy）的完整授权能力面：

1. `account_schema()` 声明前端字段 + 授权入口 → 管理端账号表单自动渲染，出现「设备码授权」按钮。
2. `begin_device_flow(p)` 启动设备码流 → 返回 user_code / verification_uri / poll_params。
3. `poll_device_flow(p, poll_params)` 单步轮询 → 中央扫描器每秒调，authorized 时落号。
4. `refresh_auth(p, account, cfg)` 刷新令牌；配合 `SCHEDULED_REFRESH = True` 纳入每日 10:00 主动刷新。
5. 聊天不写任何钩子 → 完全走「自定义渠道」配置驱动（base_url / 协议行 / 路径读渠道配置），
   只用 `headers` 后处理把拿到的 access_token 塞进 Authorization。

用法：管理端「添加渠道」→「代码渠道」→ 源码 Tab 粘贴本文件 → 保存 → 渠道基础配置里填
base_url / 协议行 → 账号页点「设备码授权」。
"""
import time

from fastapi import HTTPException
from loguru import logger

# 换成你的 OAuth 端点与 client_id
DEVICE_CODE_URL = "https://example.com/login/device/code"
TOKEN_URL = "https://example.com/login/oauth/access_token"
VERIFICATION_URI = "https://example.com/login/device"
CLIENT_ID = "your-client-id"


class DeviceAuthChannel:
    """设备码授权渠道骨架：授权全靠钩子声明，聊天走配置驱动。"""

    # access_token 会过期，由 refresh_auth 刷新。
    SUPPORTS_TOKEN_AUTO_REFRESH = True
    # 纳入 admin 每日 10:00 主动刷新（需同时提供 refresh_auth 钩子）。
    SCHEDULED_REFRESH = True

    # ==================== 前端字段声明 ====================
    @staticmethod
    def account_schema() -> dict:
        """声明账号表单字段与授权入口；管理端按此自动渲染，无需改前端。"""
        return {
            "display_name": "Device Auth Demo",
            "add_methods": ["manual_form", "device_code"],
            "fields": [
                {"key": "access_token", "label": "Access Token", "type": "password",
                 "secret": True, "help_text": "设备码授权完成后自动回填。", "section": "凭据"},
                {"key": "refresh_token", "label": "Refresh Token", "type": "password",
                 "secret": True, "section": "凭据"},
                {"key": "account_id", "label": "账号标识", "type": "text", "section": "凭据"},
            ],
            "auth_start": {
                "enabled": True,
                "label": "设备码授权",
                "mode": "device_code",
                "description": "点击后打开授权页面并输入 user_code 完成授权，完成后自动回填。",
            },
            "add_guidance": "推荐使用设备码授权；也可手动填写已有 access_token。",
            "metadata_badges": ["account_id"],
        }

    # ==================== 设备码授权 ====================
    @staticmethod
    async def begin_device_flow(p) -> dict:
        """启动设备码流。必须无副作用（不写实例状态、不 create_task）。

        返回契约（admin 依赖这些字段建授权任务）：
          task_type 固定 "device_code"；auth_url / user_code 给前端展示；
          interval / expires_in 控制扫描器轮询节奏；poll_params 原样传回 poll_device_flow。
        """
        async with p._make_session() as session:
            async with session.post(
                DEVICE_CODE_URL,
                headers={"Accept": "application/json"},
                data={"client_id": CLIENT_ID, "scope": "read:user"},
                proxy=p.proxy,
            ) as resp:
                if resp.status != 200:
                    text = await resp.text()
                    raise HTTPException(status_code=502,
                                        detail=f"设备码请求失败: HTTP {resp.status} {text[:200]}")
                result = await resp.json()

        interval = max(int(result.get("interval") or 5), 1) + 2
        return {
            "task_type": "device_code",
            "auth_url": result.get("verification_uri") or VERIFICATION_URI,
            "user_code": result.get("user_code", ""),
            "verification_uri": result.get("verification_uri") or VERIFICATION_URI,
            "expires_in": int(result.get("expires_in") or 900),
            "interval": interval,
            "poll_params": {
                "device_code": result.get("device_code", ""),
                "interval": interval,
            },
        }

    @staticmethod
    async def poll_device_flow(p, poll_params: dict) -> dict:
        """单步轮询。中央扫描器按 interval 反复调用，直到 authorized / error / 过期。

        返回 {"status": "pending"} 继续等；{"status": "authorized", "account_data": {...}}
        落号（account_data 的键要和 account_schema 声明的字段对齐）；
        {"status": "error", "error": "..."} 终止。
        """
        try:
            async with p._make_session() as session:
                async with session.post(
                    TOKEN_URL,
                    headers={"Accept": "application/json"},
                    data={
                        "client_id": CLIENT_ID,
                        "device_code": poll_params.get("device_code", ""),
                        "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                    },
                    proxy=p.proxy,
                ) as resp:
                    if resp.status != 200:
                        return {"status": "pending"}
                    result = await resp.json()
        except Exception as exc:  # noqa: BLE001 - 网络抖动按 pending 处理，交扫描器重试
            logger.warning(f"[device-auth-demo] poll error: {type(exc).__name__}: {exc}")
            return {"status": "pending"}

        error = result.get("error", "")
        if error in ("authorization_pending", "slow_down"):
            return {"status": "pending"}
        if error:
            return {"status": "error", "error": error}

        access_token = result.get("access_token", "")
        if not access_token:
            return {"status": "error", "error": "响应无 access_token"}

        return {
            "status": "authorized",
            "account_data": {
                "access_token": access_token,
                "refresh_token": result.get("refresh_token", ""),
                "account_id": result.get("account_id") or "device-user",
                "access_token_expires_at_ms": int((time.time() + int(result.get("expires_in") or 3600)) * 1000),
            },
        }

    # ==================== 令牌刷新 ====================
    @staticmethod
    async def refresh_auth(p, account: dict, cfg: dict | None = None) -> dict:
        """用 refresh_token 换新 access_token；返回要合并回账号配置的字段。

        账号页「刷新授权」按钮与每日 10:00 定时刷新都走这里。
        """
        refresh_token = account.get("refresh_token") or ""
        if not refresh_token:
            raise HTTPException(status_code=400, detail="缺少 refresh_token，请重新授权")
        async with p._make_session() as session:
            async with session.post(
                TOKEN_URL,
                headers={"Accept": "application/json"},
                data={"client_id": CLIENT_ID, "grant_type": "refresh_token",
                      "refresh_token": refresh_token},
                proxy=p.proxy,
            ) as resp:
                if resp.status != 200:
                    text = await resp.text()
                    raise HTTPException(status_code=502,
                                        detail=f"刷新失败: HTTP {resp.status} {text[:200]}")
                result = await resp.json()
        access_token = result.get("access_token", "")
        if not access_token:
            raise HTTPException(status_code=502, detail="刷新响应无 access_token")
        return {
            "access_token": access_token,
            "refresh_token": result.get("refresh_token") or refresh_token,
            "access_token_expires_at_ms": int((time.time() + int(result.get("expires_in") or 3600)) * 1000),
        }

    # ==================== 认证判定 ====================
    @staticmethod
    async def init_auth(p, is_check: bool = False) -> bool:
        """有 access_token 即视为可用。真实渠道可在此探测 /user 之类的轻端点。"""
        return bool(getattr(p, "access_token", "") or p.password)

    # ==================== 请求塑形：只加一个认证头 ====================
    @staticmethod
    def headers(p, base: dict, kwargs: dict) -> dict:
        """后处理：拿到框架按协议算好的头，只覆盖 Authorization。

        聊天 URL / payload / SSE 解析全部不写 → 走「自定义渠道」配置驱动实现，
        base_url、协议行、路径、超时都读渠道配置。
        """
        token = getattr(p, "access_token", "") or p.password
        if token:
            base["Authorization"] = f"Bearer {token}"
        return base
