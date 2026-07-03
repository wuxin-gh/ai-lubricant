"""Atomcode provider with OAuth browser login and Anthropic protocol.

授权流程对齐 atomcode CLI（crates/atomcode-core/src/auth/oauth.rs）：
1. GET {platform}/auth/login?provider=atomgit → { login_url, state }
2. 前端打开 login_url，用户在浏览器完成 AtomGit 授权
3. 后台轮询 GET {platform}/auth/check?state=<state> → { valid: bool }
4. valid=true 后 GET {platform}/auth/token?state=<state> → access_token / refresh_token / user
5. 刷新 POST {platform}/oauth/refresh body { refresh_token }

Platform 域名默认 https://acs.atomgit.com，可用环境变量 ATOMCODE_PLATFORM_SERVER 覆盖。
"""

import asyncio
import json
import os
import time
from typing import AsyncGenerator

import aiohttp
from fastapi import HTTPException
from loguru import logger

from providers.custom import CustomProvider
from providers.base import format_aiohttp_error
from message_utils import generate_completion_id, normalize_anthropic_sse_event


def _platform_base() -> str:
    raw = os.environ.get("ATOMCODE_PLATFORM_SERVER", "https://acs.atomgit.com").strip()
    return raw.rstrip("/")


ATOMCODE_PLATFORM_BASE = _platform_base()
ATOMCODE_GATEWAY_BASE = "https://coding.atomgit.com"
ATOMCODE_LLM_BASE = os.environ.get(
    "ATOMCODE_CODINGPLAN_LLM_BASE_URL", "https://llm-api.atomgit.com/v1"
).strip().rstrip("/")
ATOMCODE_AUTH_LOGIN_URL = f"{ATOMCODE_PLATFORM_BASE}/auth/login"
ATOMCODE_AUTH_CHECK_URL = f"{ATOMCODE_PLATFORM_BASE}/auth/check"
ATOMCODE_AUTH_TOKEN_URL = f"{ATOMCODE_PLATFORM_BASE}/auth/token"
ATOMCODE_AUTH_REFRESH_URL = f"{ATOMCODE_PLATFORM_BASE}/oauth/refresh"
# 模型列表走 CodingPlan REST 接口（对齐 atomcode CLI
# crates/atomcode-core/src/coding_plan/client.rs）：
#   1. GET {API_BASE}/coding-plan/status-v2  → 取当前套餐 plan_name
#   2. GET {API_BASE}/coding-plan/models-v2?plan_type=<Max|Pro|Lite> → 模型列表
# 不是 gateway 的 /v1/models（那个路径上游不存在，会 502）。
ATOMCODE_CODINGPLAN_API_BASE = os.environ.get(
    "ATOMCODE_CODINGPLAN_API_BASE", "https://api.gitcode.com/api/v5"
).strip().rstrip("/")
ATOMCODE_STATUS_PATH = "/coding-plan/status-v2"
ATOMCODE_MODELS_PATH = "/coding-plan/models-v2"
ATOMCODE_USER_AGENT = "atomcode"
TOKEN_REFRESH_BUFFER_MS = 60000
DEFAULT_EXPIRES_IN = 3600


def default_atomcode_config() -> dict:
    return {
        "enabled": True,
        "type": "builtin",
        "remark": "Atomcode (AtomGit)",
        "protocol": "openai",
        "base_url": ATOMCODE_LLM_BASE,
        "chat_path": "/chat/completions",
        "models_path": ATOMCODE_MODELS_PATH,
        "supports_stream": True,
        "auto_update_models": False,
        "timeout": 600,
        "client_preset": "none",
        "rate_limit": {
            "rpm_per_account": 20,
            "tpm_per_account": 0,
            "tpm_per_model": 0,
            "concurrent_per_account": 0,
        },
        "accounts": [],
    }


class AtomcodeProvider(CustomProvider):
    PROVIDER_NAME = "atomcode"
    SUPPORTS_MULTI_MESSAGES = True

    @classmethod
    def account_schema(cls) -> dict:
        return {
            "provider_name": cls.PROVIDER_NAME,
            "display_name": "Atomcode",
            "add_methods": ["manual_form", "device_code"],
            "fields": [
                {"key": "refresh_token", "label": "refresh_token", "type": "password", "secret": True, "help_text": "设备码/OAuth 完成后保存的 refresh_token。", "section": "Atomcode"},
                {"key": "access_token", "label": "access_token", "type": "password", "secret": True, "section": "Atomcode"},
                {"key": "account_id", "label": "account_id", "type": "text", "section": "Atomcode"},
                {"key": "user_email", "label": "user_email", "type": "text", "section": "Atomcode"},
                {"key": "user_name", "label": "user_name", "type": "text", "section": "Atomcode"},
            ],
            "auth_start": {"enabled": True, "label": "设备码授权", "mode": "device_code", "description": "打开 AtomGit 登录页并完成授权后自动回填。"},
            "add_guidance": "推荐使用设备码授权；授权完成后系统会保存 refresh_token 并刷新 access_token。",
            "metadata_badges": ["account_id", "user_email", "user_name"],
        }

    def __init__(self, username: str, password: str = None, proxy: str = None, **kwargs):
        # 兼容已保存的旧配置：早期 atomcode 渠道误配置为 Anthropic
        # https://coding.atomgit.com/v1/messages。运行时强制迁移到
        # atomcode CLI 实际使用的 OpenAI-compatible CodingPlan 网关。
        legacy_base = str(kwargs.get("base_url") or "").rstrip("/")
        legacy_chat_path = str(kwargs.get("chat_path") or "")
        if kwargs.get("protocol") in (None, "anthropic"):
            kwargs["protocol"] = "openai"
        if not legacy_base or legacy_base == ATOMCODE_GATEWAY_BASE:
            kwargs["base_url"] = ATOMCODE_LLM_BASE
        if legacy_chat_path in ("", "/v1/messages", "v1/messages"):
            kwargs["chat_path"] = "/chat/completions"
        if str(kwargs.get("models_path") or "") in ("", "/v1/models", "v1/models"):
            kwargs["models_path"] = ATOMCODE_MODELS_PATH
        kwargs.setdefault("upstream_stream", True)
        kwargs.setdefault("auto_update_models", True)
        kwargs.setdefault("timeout", 600)
        kwargs.setdefault("client_preset", "none")
        super().__init__(username, password, proxy, **kwargs)

        self.platform_base = kwargs.get("platform_base") or ATOMCODE_PLATFORM_BASE
        self.access_token = kwargs.get("access_token") or ""
        self.refresh_token = kwargs.get("refresh_token") or password or ""
        self.access_token_expires_at_ms = int(kwargs.get("access_token_expires_at_ms") or 0)
        self.account_id = kwargs.get("account_id") or ""
        self.user_email = kwargs.get("user_email") or ""
        self.user_name = kwargs.get("user_name") or ""
        # AtomGit 登录名（user.username），与 account_id(user.id) 区分，
        # 作为账号展示名落库到 username 字段。
        self.user_login = kwargs.get("user_login") or kwargs.get("username") or ""
        self.user_agent = kwargs.get("user_agent") or ATOMCODE_USER_AGENT
        self.provider_name = kwargs.get("provider_name") or self.PROVIDER_NAME

    def is_init(self) -> bool:
        return bool(self.refresh_token or self.access_token)

    # ────────────── Device Flow (new unified interface) ──────────────

    async def begin_device_flow(self) -> dict:
        """启动 device flow，无副作用（不写实例状态、不 create_task）。

        返回：
        {
            "task_type": "device_code",
            "auth_url": "...",
            "user_code": "",
            "verification_uri": "...",
            "expires_in": 900,
            "interval": 2,
            "poll_params": {"state": "..."}
        }
        """
        headers = {"User-Agent": self.user_agent}
        params = {"provider": "atomgit"}

        async with aiohttp.ClientSession() as session:
            async with session.get(ATOMCODE_AUTH_LOGIN_URL, headers=headers, params=params, proxy=self.proxy) as resp:
                if resp.status != 200:
                    text = await resp.text()
                    raise HTTPException(status_code=502, detail=f"Atomcode login 请求失败: HTTP {resp.status} {text[:200]}")
                result = await resp.json()

        state = result.get("state", "")
        login_page = result.get("login_url", "") or result.get("url", "")
        if not state or not login_page:
            raise HTTPException(status_code=502, detail="Atomcode /auth/login 未返回 state 或 login_url")

        # 去掉 broker 强制重登参数，让已登录用户免再次确认
        login_page = (login_page.replace("&force_login=true", "")
                               .replace("?force_login=true&", "?")
                               .replace("?force_login=true", ""))

        logger.info(f"[atomcode] begin_device_flow ok state={state} login_url={login_page[:80]}")

        return {
            "task_type": "device_code",
            "auth_url": login_page,
            "user_code": "",
            "verification_uri": login_page,
            "expires_in": 900,
            "interval": 2,
            "poll_params": {"state": state},
        }

    async def poll_device_flow(self, poll_params: dict) -> dict:
        """
        单步轮询：GET /auth/check?state=<state> → { valid: bool }。
        返回：
            {"status": "pending"}                              # 继续等
            {"status": "authorized", "account_data": {...}}    # 完成
            {"status": "expired"}                              # 上游过期
            {"status": "error", "error": "..."}                # 异常
        """
        state = poll_params.get("state", "")
        headers = {"User-Agent": self.user_agent}
        params = {"state": state}

        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(ATOMCODE_AUTH_CHECK_URL, headers=headers, params=params, proxy=self.proxy) as resp:
                    if resp.status != 200:
                        text = await resp.text()
                        logger.warning(f"[atomcode] poll auth check failed: HTTP {resp.status} {text[:200]}")
                        return {"status": "pending"}
                    result = await resp.json()
        except Exception as e:
            logger.warning(f"[atomcode] poll auth check error: {e}")
            return {"status": "pending"}

        valid = result.get("valid")
        logger.info(f"[atomcode] poll auth check state={state} valid={valid}")
        if not valid:
            return {"status": "pending"}

        # 授权完成 → 用 state 换 token
        logger.info(f"[atomcode] poll authorized detected, exchanging token state={state}")
        token_result = await self._exchange_token(state)
        if token_result:
            account_data = {
                # 用 AtomGit 登录名作为账号展示名；admin 落库时优先取 username。
                "username": self.user_login or self.user_name or self.account_id,
                "refresh_token": self.refresh_token,
                "access_token": self.access_token,
                "access_token_expires_at_ms": self.access_token_expires_at_ms,
                "account_id": self.account_id,
                "user_login": self.user_login,
                "user_email": self.user_email,
                "user_name": self.user_name,
            }
            logger.info(f"[atomcode] poll authorized state={state} account_id={self.account_id}")
            return {"status": "authorized", "account_data": account_data}

        logger.error(f"[atomcode] poll token exchange failed state={state}")
        return {"status": "error", "error": "token exchange failed"}

    # ────────────── OAuth token exchange (legacy, used by poll) ──────────────

    async def _exchange_token(self, state: str) -> dict | None:
        """GET /auth/token?state=<state> → access_token / refresh_token / user。"""
        headers = {"User-Agent": self.user_agent}
        params = {"state": state}

        async with aiohttp.ClientSession() as session:
            async with session.get(ATOMCODE_AUTH_TOKEN_URL, headers=headers, params=params, proxy=self.proxy) as resp:
                if resp.status != 200:
                    text = await resp.text()
                    logger.error(f"[atomcode] token exchange failed: HTTP {resp.status} {text[:200]}")
                    return None
                result = await resp.json()

        access_token = result.get("access_token", "")
        refresh_token = result.get("refresh_token", "") or self.refresh_token
        expires_in = int(result.get("expires_in") or DEFAULT_EXPIRES_IN)
        user = result.get("user") or {}

        if not access_token:
            logger.error("[atomcode] token exchange: no access_token in response")
            return None

        self.access_token = access_token
        self.access_token_expires_at_ms = int((time.time() + expires_in) * 1000)
        if refresh_token:
            self.refresh_token = refresh_token
        self.account_id = str(user.get("id") or self.account_id or "")
        self.user_email = str(user.get("email") or self.user_email or "")
        self.user_name = str(user.get("name") or self.user_name or "")
        self.user_login = str(user.get("username") or self.user_login or "")
        # 授权完成时不自行落库：由 admin /auth/status 统一写配置，
        # 避免并发写同一配置文件导致数据丢失/异常。
        return {"email": self.user_email, "name": self.user_name}

    async def _refresh_access_token(self):
        if not self.refresh_token:
            raise HTTPException(status_code=401, detail="Atomcode 未授权：请先完成 OAuth 授权")

        headers = {
            "Content-Type": "application/json",
            "User-Agent": self.user_agent,
        }
        body = {"refresh_token": self.refresh_token}

        async with aiohttp.ClientSession() as session:
            async with session.post(ATOMCODE_AUTH_REFRESH_URL, headers=headers, json=body, proxy=self.proxy) as resp:
                if resp.status in (400, 401, 403):
                    text = await resp.text()
                    raise HTTPException(
                        status_code=401,
                        detail=f"Atomcode refresh token 已失效或已过期，请重新授权。上游返回: HTTP {resp.status} {text[:200]}",
                    )
                if resp.status != 200:
                    text = await resp.text()
                    raise HTTPException(status_code=502, detail=f"Atomcode token 刷新失败: HTTP {resp.status} {text[:200]}")
                result = await resp.json()

        access_token = result.get("access_token", "")
        new_refresh_token = result.get("refresh_token", "")
        expires_in = int(result.get("expires_in") or DEFAULT_EXPIRES_IN)
        if not access_token:
            raise HTTPException(status_code=502, detail="Atomcode token 刷新：响应中无 access_token")

        self.access_token = access_token
        self.access_token_expires_at_ms = int((time.time() + expires_in) * 1000)
        if new_refresh_token and new_refresh_token != self.refresh_token:
            self.refresh_token = new_refresh_token
            await self._persist_refresh_token()

        # broker 刷新响应可能带 user 信息，按 CLI 实现更新（无 id_token）
        user = result.get("user") or {}
        if user:
            self.account_id = str(user.get("id") or self.account_id or "")
            self.user_email = str(user.get("email") or self.user_email or "")
            self.user_name = str(user.get("name") or self.user_name or "")
            if user.get("username"):
                self.user_login = str(user.get("username"))

    async def _ensure_access_token(self):
        now_ms = int(time.time() * 1000)
        if self.access_token and self.access_token_expires_at_ms - now_ms > TOKEN_REFRESH_BUFFER_MS:
            return
        await self._refresh_access_token()

    async def _probe_auth(self) -> bool:
        """轻量登录态探测：用现有 access_token 调 GET /v1/models，只看 HTTP 状态。

        与 token 刷新严格分离——本方法绝不调用 /oauth/refresh。
        - 无 access_token → 直接 False（不发请求、不刷新）
        - 200 → 登录态有效
        - 401/403/其它/网络异常 → False

        对齐 jiekou.check_auth 用 /v1/user/info 探测的思路；atomcode 无独立
        user/me 接口（/api/v5/user 实测 404），故复用 gateway 的 /v1/models。
        """
        if not self.access_token:
            return False
        headers = self._anthropic_api_headers()
        url = self._url(self.models_path or "/v1/models")
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(
                    url,
                    headers=headers,
                    proxy=self.proxy,
                    ssl=False,
                    timeout=aiohttp.ClientTimeout(total=10),
                ) as resp:
                    return resp.status == 200
        except Exception as e:
            logger.debug(f"[atomcode] _probe_auth error: {e}")
            return False

    async def refresh_account_auth(self, account: dict, cfg: dict | None = None) -> dict:
        if account.get("refresh_token"):
            self.refresh_token = account["refresh_token"]
        if account.get("access_token"):
            self.access_token = account["access_token"]
        if account.get("account_id"):
            self.account_id = account["account_id"]
        await self._refresh_access_token()
        return {
            "password": self.refresh_token,
            "refresh_token": self.refresh_token,
            "access_token": self.access_token,
            "access_token_expires_at_ms": self.access_token_expires_at_ms,
            "account_id": self.account_id,
            "user_login": self.user_login,
            "user_email": self.user_email,
            "user_name": self.user_name,
        }

    async def _persist_refresh_token(self):
        """运行时 token 刷新轮换时，把新 token 写回配置。

        注意：授权完成时的落库由 admin /auth/status 统一处理（用真实渠道名），
        这里只在运行时自动刷新 token 的兜底场景使用，渠道名取 self.PROVIDER_NAME。
        """
        provider_name = self.provider_name or self.PROVIDER_NAME or "atomcode"
        try:
            import config
            from rate_limiter import ModelClientPool

            provider_cfg = await config.CONFIG_STORE.read_provider_async(provider_name)
            if not provider_cfg:
                return  # 配置不存在说明渠道未正式创建，不强制写入
            accounts = provider_cfg.setdefault("accounts", [])
            updated = False
            for acc in accounts:
                if acc.get("username") == self.username or (accounts and acc is accounts[0]):
                    acc["password"] = self.refresh_token
                    acc["refresh_token"] = self.refresh_token
                    acc["access_token"] = self.access_token
                    acc["account_id"] = self.account_id
                    acc["user_login"] = self.user_login
                    acc["user_email"] = self.user_email
                    acc["user_name"] = self.user_name
                    updated = True
                    break
            if not updated and accounts:
                accounts[0].update({
                    "password": self.refresh_token,
                    "refresh_token": self.refresh_token,
                    "access_token": self.access_token,
                    "account_id": self.account_id,
                    "user_login": self.user_login,
                    "user_email": self.user_email,
                    "user_name": self.user_name,
                })
            if updated or accounts:
                await config.CONFIG_STORE.write_provider_async(provider_name, provider_cfg)
                await config.Config.reload_async()

            pool = ModelClientPool.get_provider_pool(provider_name)
            if pool:
                for client in pool.clients:
                    p = client.provider
                    if isinstance(p, AtomcodeProvider):
                        p.refresh_token = self.refresh_token
                        p.access_token = self.access_token
                        p.account_id = self.account_id
                        p.user_login = self.user_login
                        p.user_email = self.user_email
                        p.user_name = self.user_name
                        p.access_token_expires_at_ms = self.access_token_expires_at_ms
                    client.auth_ok = True
                    client.auth_error = ""
        except Exception as e:
            logger.error(f"[atomcode] persist refresh_token failed: {e}")

    async def init_auth(self, is_check: bool = False) -> bool:
        """准备账号认证：允许刷新 token，确保有可用 access_token。

        池初始化（init_all）和请求前准备都走这里——首次拉起时若本地 token
        过期/缺失，允许调一次 /oauth/refresh 拿新 token。
        is_check 参数保留以兼容基类签名，行为不变（都允许刷新）。
        """
        if not self.refresh_token and not self.access_token:
            return False
        try:
            await self._ensure_access_token()
            return bool(self.access_token)
        except Exception as e:
            logger.error(f"[atomcode] init_auth failed: {e}")
            return False

    async def check_auth(self) -> bool:
        """检查登录态：只看本地凭据，不触发网络刷新。

        Atomcode CLI 没有可用的 user/me 检查接口：`/api/v5/user` 实测 404；
        gateway `/v1/models` 又依赖 coding.atomgit.com 的网络/DNS，可用性不等同于登录态。
        因此这里把"是否已授权"定义为：账号本地仍持有 refresh_token，或持有
        尚未过期的 access_token。真正刷新在请求时 401/403 或每日定时任务里做。
        """
        if self.refresh_token:
            return True
        if not self.access_token:
            return False
        if not self.access_token_expires_at_ms:
            return True
        return self.access_token_expires_at_ms > int(time.time() * 1000)

    def _atomcode_api_headers(self) -> dict:
        return {
            "Authorization": f"Bearer {self.access_token}",
            "Content-Type": "application/json",
            "User-Agent": self.user_agent,
        }

    def _headers(self, endpoint=None, apply_preset=True, kwargs=None):
        # Atomcode CodingPlan 的 LLM 网关是 OpenAI-compatible，鉴权用 OAuth access_token。
        # 不使用 super()._headers() 里的 self.api_key，因为账号 password 保存的是 refresh_token。
        return self._atomcode_api_headers()

    def _chat_url(self) -> str:
        if self.chat_path:
            return self._url(self.chat_path)
        return f"{self.base_url.rstrip('/')}/chat/completions"

    async def fetch_upstream_model_list(self) -> list[dict]:
        """拉取 atomcode 的上游模型列表。

        对齐 atomcode CLI（crates/atomcode-core/src/coding_plan/client.rs）：
          1. GET {API_BASE}/coding-plan/status-v2  → 取当前套餐 plan_name
          2. GET {API_BASE}/coding-plan/models-v2?plan_type=<Max|Pro|Lite>
        两步每次现查，不做缓存。plan_name 经 from_plan_name 映射成 tier，
        匹配不到（如 "CodingPlan Free"）时兜底用 Max（服务端会按真实套餐
        标 plan_available）。

        返回统一结构 [{id, name, object, owned_by, created}]，并把
        plan_available=False 的模型也带出来（locked=True）供管理端展示。
        401/403 时刷新一次 access_token 后整体重试。
        网络/DNS/解析等异常写入 self._last_fetch_models_error，由调用方
        （fetch_provider_upstream_models）转成 502 返回，而不是 500 堆栈。
        """
        await self._ensure_access_token()

        async def _fetch_all() -> list[dict]:
            headers = self._atomcode_api_headers()
            # 第一步：查当前 plan_type（不缓存）
            plan_type = await self._resolve_plan_type(headers)
            logger.info(f"[atomcode] resolved plan_type={plan_type}")

            # 第二步：按 plan_type 查模型列表
            url = f"{ATOMCODE_CODINGPLAN_API_BASE}{ATOMCODE_MODELS_PATH}"
            params = {"plan_type": plan_type}
            try:
                async with self._make_session() as session:
                    async with session.get(url, headers=headers, params=params, proxy=self.proxy) as response:
                        text = await response.text()
                        if response.status != 200:
                            self._last_fetch_models_error = f"models-v2 HTTP {response.status}: {text[:200]}"
                            raise HTTPException(status_code=response.status, detail=text)
                        raw_models = self._parse_json_response(text)
            except HTTPException:
                raise
            except Exception as e:
                msg = format_aiohttp_error(e, url)
                self._last_fetch_models_error = msg
                logger.warning(f"[atomcode] fetch upstream models error: {msg}")
                return []

            if not isinstance(raw_models, list):
                self._last_fetch_models_error = f"models-v2 响应非数组: {str(raw_models)[:200]}"
                return []

            models: list[dict] = []
            for item in raw_models:
                if not isinstance(item, dict):
                    continue
                # CLI 只注册 plan_available=true 的模型；locked 模型如果也导入，发送会被
                # 上游拒绝：model is not enabled for codingplan '<tier>'。
                if not bool(item.get("plan_available", False)):
                    continue
                model_id = item.get("display_model_name") or item.get("id") or item.get("name") or item.get("model")
                if not model_id:
                    continue
                models.append({
                    "id": model_id,
                    "name": model_id,
                    "object": "model",
                    "owned_by": "atomcode",
                    "created": int(time.time()),
                    "context_window": item.get("context_window"),
                    "type": item.get("type"),
                    "base_url": item.get("base_url"),
                    "raw": item,
                })
            return models

        try:
            return await _fetch_all()
        except HTTPException as e:
            if e.status_code in (401, 403):
                logger.info("[atomcode] upstream models 401, refreshing token and retrying")
                await self._refresh_access_token()
                return await _fetch_all()
            raise

    async def _resolve_plan_type(self, headers: dict) -> str:
        """GET /coding-plan/status-v2 → 当前套餐 tier。

        plan_name（如 "CodingPlan Lite"）经 from_plan_name 映射；
        匹配不到时兜底 Max。status 拿不到/出错时也兜底 Max，不阻断模型列表。
        对齐 atomcode CLI coding_plan/types.rs:62 PlanType::from_plan_name。
        """
        url = f"{ATOMCODE_CODINGPLAN_API_BASE}{ATOMCODE_STATUS_PATH}"
        try:
            async with self._make_session() as session:
                async with session.get(url, headers=headers, proxy=self.proxy) as response:
                    if response.status != 200:
                        text = await response.text()
                        logger.warning(f"[atomcode] status-v2 HTTP {response.status}: {text[:200]}, fallback plan_type=Max")
                        return "Max"
                    resp = self._parse_json_response(await response.text())
        except Exception as e:
            logger.warning(f"[atomcode] status-v2 error: {e}, fallback plan_type=Max")
            return "Max"

        plan_name = ""
        if isinstance(resp, dict):
            plan_info = resp.get("codingplan_free")
            if isinstance(plan_info, dict):
                plan_name = str(plan_info.get("plan_name") or "")
        tier = self._plan_type_from_name(plan_name)
        if tier:
            return tier
        logger.info(f"[atomcode] plan_name={plan_name!r} 未匹配 tier, fallback=Max")
        return "Max"

    @staticmethod
    def _plan_type_from_name(plan_name: str) -> str | None:
        """对齐 PlanType::from_plan_name：按子串匹配 max/pro/lite。"""
        lower = plan_name.lower()
        if "max" in lower:
            return "Max"
        if "pro" in lower:
            return "Pro"
        if "lite" in lower:
            return "Lite"
        return None

    @staticmethod
    def _is_model_not_enabled_error(e: HTTPException) -> bool:
        detail = str(getattr(e, "detail", "") or "").lower()
        return "model is not enabled" in detail or ("codingplan" in detail and "model" in detail)

    @classmethod
    def _normalize_send_error(cls, e: HTTPException, model_id: str) -> HTTPException:
        if cls._is_model_not_enabled_error(e):
            return HTTPException(
                status_code=400,
                detail=f"Atomcode 当前套餐不可用模型 {model_id}，请先在渠道管理中重新获取上游模型并只导入可用模型。上游返回: {getattr(e, 'detail', '')}",
            )
        return e

    @classmethod
    def _is_auth_refreshable_error(cls, e: HTTPException) -> bool:
        if cls._is_model_not_enabled_error(e):
            return False
        return e.status_code in (401, 403)

    async def _do_stream_chat(self, model_id: str, messages: list[dict], **kwargs):
        await self._ensure_access_token()
        retried = False
        while True:
            try:
                async for chunk in super()._do_stream_chat(model_id, messages, **kwargs):
                    yield chunk
                break
            except HTTPException as e:
                if self._is_auth_refreshable_error(e) and not retried:
                    retried = True
                    logger.info(f"[atomcode] openai-compatible stream 401/403, refreshing token and retrying model={model_id}")
                    await self._refresh_access_token()
                    continue
                raise self._normalize_send_error(e, model_id)

    async def _do_non_stream_chat(self, model_id: str, messages: list[dict], **kwargs) -> dict:
        await self._ensure_access_token()
        retried = False
        while True:
            try:
                return await super()._do_non_stream_chat(model_id, messages, **kwargs)
            except HTTPException as e:
                if self._is_auth_refreshable_error(e) and not retried:
                    retried = True
                    logger.info(f"[atomcode] openai-compatible non-stream 401/403, refreshing token and retrying model={model_id}")
                    await self._refresh_access_token()
                    continue
                raise self._normalize_send_error(e, model_id)
