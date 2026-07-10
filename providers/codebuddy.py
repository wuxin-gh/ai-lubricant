"""Tencent CodeBuddy provider (OpenAI 协议 + Bearer/X-User-Id 鉴权).

CodeBuddy Code（`@tencent-ai/codebuddy-code`）是腾讯的 AI 编码 CLI，本质是 Claude Code
的二次封装。其云端聊天走 OpenAI 兼容 `/v2/chat/completions`（SSE 流式）。

鉴权（对齐 CLI bundle ExternalLinkAuthenticationProvider，prefixPath=/plugin，v2 API 走 /v2/plugin/...）：
  - 业务请求带 `Authorization: Bearer <access_token>` + `X-User-Id: <urlencoded 用户名>`。
  - access_token 通过 refresh_token 刷新：
      POST {BASE}/v2/plugin/auth/token/refresh
      headers: X-Refresh-Token: <refresh_token>, X-Auth-Refresh-Source: plugin
      → { data: { data: { accessToken, refreshToken?, expiresIn, ... } } }
  - 账号列表：GET {BASE}/v2/plugin/accounts（Bearer）。

登录（网页登录 + state 轮询，非 RFC8628 设备码；接口形态对齐 atomcode device_code）：
  1. POST {BASE}/v2/plugin/auth/state?platform=<platform>
     headers: X-No-Authorization / X-No-User-Id / X-No-Enterprise-Id / X-No-Department-Info = true
     → { data: { data: { state, authUrl } } }
  2. 前端打开 authUrl，用户完成腾讯 SSO。
  3. 轮询 GET {BASE}/v2/plugin/auth/token?state=<state>（同 X-No-* 头）
     未完成：{ code: 11217, msg: "login ing..." }（无 data）；完成：{ data:{ data:{ accessToken, refreshToken, expiresIn, ... } } }
  4. （可选）GET {BASE}/v2/plugin/login/account?state=<state>（Bearer）拿账号详情。
"""

import json
import time
from typing import AsyncGenerator
from urllib.parse import quote

import aiohttp
from fastapi import HTTPException
from loguru import logger

from providers.base import format_aiohttp_error
from providers.custom import CustomProvider

# ──────────────────────────── 常量 ────────────────────────────
CODEBUDDY_CN_BASE_URL = "https://www.codebuddy.cn"
CODEBUDDY_INTL_BASE_URL = "https://www.codebuddy.ai"
CODEBUDDY_BASE_URL = CODEBUDDY_CN_BASE_URL
CODEBUDDY_CHAT_PATH = "/v2/chat/completions"
CODEBUDDY_MODELS_PATH = "/plugin/v1/models"
# 云端产品配置（含模型目录），个人版/企业版共用，对齐 CLI CloudProductProvider。
CODEBUDDY_CONFIG_MODELS_PATH = "/v3/config"
CODEBUDDY_MODELS_FALLBACK_PATHS = ("/v2/plugin/models", "/v2/models", "/plugin/models", "/v1/models")
# 鉴权端点（prefixPath=/plugin，v2 API 走 /v2/plugin/...）。
CODEBUDDY_AUTH_STATE_URL = f"{CODEBUDDY_BASE_URL}/v2/plugin/auth/state"
CODEBUDDY_AUTH_TOKEN_URL = f"{CODEBUDDY_BASE_URL}/v2/plugin/auth/token"
CODEBUDDY_LOGIN_ACCOUNT_URL = f"{CODEBUDDY_BASE_URL}/v2/plugin/login/account"
CODEBUDDY_AUTH_REFRESH_URL = f"{CODEBUDDY_BASE_URL}/v2/plugin/auth/token/refresh"
CODEBUDDY_ACCOUNTS_URL = f"{CODEBUDDY_BASE_URL}/v2/plugin/accounts"
CODEBUDDY_USER_AGENT = "CLI/2.116.0 WorkBuddy/2.116.0"
# product.json 里 authentication.attributes.platform，决定 SSO 登录渠道。
CODEBUDDY_AUTH_PLATFORM = "codebuddy"

TOKEN_REFRESH_BUFFER_MS = 60000  # 60 秒
DEFAULT_EXPIRES_IN = 3600  # 1 小时

# 渠道模型列表不内置兜底表：模型来源 = 上游 /console/enterprises/{eid}/config/models。
# 无 enterprise_id 或上游不可达时返回空列表并写 _last_fetch_models_error，由管理端
# “拉取上游模型列表”展示原因，不再用一份过时的硬编码表把渠道“伪装”成支持一堆模型。


# ──────────────────────────── 默认配置 ────────────────────────────
def default_codebuddy_config() -> dict:
    return {
        "enabled": True,
        "type": "builtin",
        "builtin_type": "codebuddy",
        "remark": "CodeBuddy (Tencent)",
        "protocol": "openai",
        "base_url": CODEBUDDY_BASE_URL,
        "region": "cn",
        "chat_path": CODEBUDDY_CHAT_PATH,
        "models_path": CODEBUDDY_MODELS_PATH,
        "supports_stream": True,
        "auto_update_models": True,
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


# ──────────────────────────── Provider ────────────────────────────
class CodeBuddyProvider(CustomProvider):
    PROVIDER_NAME = "codebuddy"
    SUPPORTS_MULTI_MESSAGES = True

    @classmethod
    def account_schema(cls) -> dict:
        return {
            "provider_name": cls.PROVIDER_NAME,
            "display_name": "CodeBuddy (Tencent)",
            "add_methods": ["manual_form", "device_code"],
            "fields": [
                {"key": "region", "label": "区域", "type": "select", "section": "CodeBuddy", "options": [{"label": "国内 (codebuddy.cn)", "value": "cn"}, {"label": "国际 (codebuddy.ai)", "value": "intl"}], "default_value": "cn", "help_text": "国内默认使用 https://www.codebuddy.cn；国际使用 https://www.codebuddy.ai。"},
                {"key": "refresh_token", "label": "refresh_token", "type": "password", "secret": True, "required": True, "help_text": "从已登录的 CodeBuddy CLI（~/.codebuddy/）获取，或使用网页登录自动回填。", "section": "CodeBuddy"},
                {"key": "access_token", "label": "access_token", "type": "password", "secret": True, "section": "CodeBuddy"},
                {"key": "user_login", "label": "用户名 (X-User-Id)", "type": "text", "help_text": "作为 X-User-Id 请求头，URL 编码后发送。", "section": "CodeBuddy"},
                {"key": "account_id", "label": "account_id", "type": "text", "section": "CodeBuddy"},
                {"key": "enterprise_id", "label": "enterprise_id", "type": "text", "help_text": "拉取模型列表用（/console/enterprises/{id}/config/models）。网页登录会自动回填。", "section": "CodeBuddy"},
                {"key": "user_email", "label": "user_email", "type": "text", "section": "CodeBuddy"},
                {"key": "user_name", "label": "user_name", "type": "text", "section": "CodeBuddy"},
            ],
            "auth_start": {"enabled": True, "label": "网页登录", "mode": "device_code", "description": "打开腾讯 CodeBuddy 登录页完成授权后自动回填。"},
            "add_guidance": "推荐网页登录；也可手动粘贴从 CodeBuddy CLI 登录后获取的 refresh_token。",
            "metadata_badges": ["user_login", "account_id", "user_email"],
        }

    def __init__(self, username: str, password: str, proxy: str = None, **kwargs):
        super().__init__(username, password, proxy, **kwargs)

        self.region = str(self._channel.get("region", "cn") if self._channel else kwargs.get("region") or "cn").lower()
        base_url = self.base_url.rstrip("/")
        # 鉴权端点随 base_url 走（prefixPath=/plugin，v2 API 走 /v2/plugin/...）。
        self.auth_state_url = f"{base_url}/v2/plugin/auth/state"
        self.auth_token_url = f"{base_url}/v2/plugin/auth/token"
        self.login_account_url = f"{base_url}/v2/plugin/login/account"
        self.auth_refresh_url = f"{base_url}/v2/plugin/auth/token/refresh"
        self.accounts_url = f"{base_url}/v2/plugin/accounts"

        self.access_token = kwargs.get("access_token") or ""
        self.refresh_token = kwargs.get("refresh_token") or password or ""
        self.access_token_expires_at_ms = int(kwargs.get("access_token_expires_at_ms") or 0)
        self.account_id = kwargs.get("account_id") or ""
        self.enterprise_id = kwargs.get("enterprise_id") or kwargs.get("enterpriseId") or ""
        self.user_email = kwargs.get("user_email") or ""
        self.user_name = kwargs.get("user_name") or ""
        # 登录名，作为 X-User-Id 发送；缺省回退到 username / account_id。
        self.user_login = kwargs.get("user_login") or kwargs.get("username") or username or ""
        self.user_agent = kwargs.get("user_agent") or CODEBUDDY_USER_AGENT
        self.auth_platform = kwargs.get("auth_platform") or CODEBUDDY_AUTH_PLATFORM

    def is_init(self) -> bool:
        return bool(self.refresh_token or self.access_token)

    # ────────────── 网页登录 + state 轮询 ──────────────
    # 结构对齐 CodexProvider / AtomcodeProvider 的 device_code 接口，前端 UI 通用。

    def _no_auth_headers(self) -> dict:
        """鉴权前请求头：声明不带 Authorization/User-Id/企业/部门信息（CLI bundle 同款）。"""
        return {
            "Content-Type": "application/json",
            "User-Agent": self.user_agent,
            "X-No-Authorization": "true",
            "X-No-User-Id": "true",
            "X-No-Enterprise-Id": "true",
            "X-No-Department-Info": "true",
        }

    @staticmethod
    def _unwrap(result) -> dict:
        """CodeBuddy 信封：{code,msg,data:{data:{...}}}。返回最内层 data dict（或 {}）。"""
        data = result if isinstance(result, dict) else {}
        inner = data.get("data")
        if isinstance(inner, dict) and isinstance(inner.get("data"), dict):
            inner = inner["data"]
        return inner if isinstance(inner, dict) else (data if isinstance(data, dict) else {})

    async def begin_device_flow(self) -> dict:
        """启动网页登录，返回登录页 URL + 轮询 state。无副作用。

        POST /v2/plugin/auth/state?platform=<platform> → {data:{data:{state, authUrl}}}
        """
        headers = self._no_auth_headers()
        params = {"platform": self.auth_platform}

        async with aiohttp.ClientSession() as session:
            async with session.post(self.auth_state_url, headers=headers, params=params, proxy=self.proxy) as resp:
                if resp.status != 200:
                    text = await resp.text()
                    raise HTTPException(status_code=502, detail=f"CodeBuddy 登录请求失败: HTTP {resp.status} {text[:200]}")
                result = await resp.json()

        data = self._unwrap(result)
        state = data.get("state") or ""
        auth_url = data.get("authUrl") or data.get("auth_url") or ""
        if not state or not auth_url:
            raise HTTPException(status_code=502, detail=f"CodeBuddy /v2/plugin/auth/state 未返回 state/authUrl: {str(result)[:200]}")

        logger.info(f"[codebuddy] begin_device_flow ok state={state} auth_url={auth_url[:80]}")
        return {
            "task_type": "device_code",
            "auth_url": auth_url,
            "user_code": "",
            "verification_uri": auth_url,
            "expires_in": 900,
            "interval": 2,
            "poll_params": {"state": state},
        }

    async def poll_device_flow(self, poll_params: dict) -> dict:
        """单步轮询授权状态。

        GET /v2/plugin/auth/token?state=<state>（X-No-* 头）
        - 未完成：HTTP 200 但 {code:11217,...}（"login ing..."），无 data → pending
        - 完成：{data:{data:{accessToken, refreshToken, expiresIn, ...}}} → authorized
        """
        state = poll_params.get("state", "")
        headers = self._no_auth_headers()
        params = {"state": state}

        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(self.auth_token_url, headers=headers, params=params, proxy=self.proxy) as resp:
                    if resp.status == 410:
                        return {"status": "expired"}
                    if resp.status != 200:
                        return {"status": "pending"}
                    result = await resp.json()
        except Exception as e:
            logger.warning(f"[codebuddy] poll auth token error: {e}")
            return {"status": "pending"}

        data = self._unwrap(result)
        access_token = data.get("accessToken") or data.get("access_token") or ""
        refresh_token = data.get("refreshToken") or data.get("refresh_token") or ""
        if not access_token:
            # code=11217 表示用户尚未在浏览器完成授权，继续轮询。
            return {"status": "pending"}

        expires_in = int(data.get("expiresIn") or data.get("expires_in") or DEFAULT_EXPIRES_IN)
        self.access_token = access_token
        if refresh_token:
            self.refresh_token = refresh_token
        self.access_token_expires_at_ms = int((time.time() + expires_in) * 1000)

        # 拉一次账号详情补全 user_login/account_id（带 accessToken）。
        await self._fetch_login_account(state)

        account_data = {
            "username": self.user_login or self.user_name or self.account_id,
            "refresh_token": self.refresh_token,
            "access_token": self.access_token,
            "access_token_expires_at_ms": self.access_token_expires_at_ms,
            "account_id": self.account_id,
            "enterprise_id": self.enterprise_id,
            "user_login": self.user_login,
            "user_email": self.user_email,
            "user_name": self.user_name,
        }
        logger.info(f"[codebuddy] poll authorized state={state} account_id={self.account_id} user_login={self.user_login}")
        return {"status": "authorized", "account_data": account_data}

    async def _fetch_login_account(self, state: str):
        """GET /v2/plugin/login/account?state=<state>（Bearer accessToken）补全账号信息。失败不阻塞。"""
        if not self.access_token or not state:
            return
        headers = {
            "Content-Type": "application/json",
            "User-Agent": self.user_agent,
            "Authorization": f"Bearer {self.access_token}",
            "X-No-User-Id": "true",
            "X-No-Enterprise-Id": "true",
            "X-No-Department-Info": "true",
        }
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(self.login_account_url, headers=headers, params={"state": state}, proxy=self.proxy, ssl=False) as resp:
                    if resp.status != 200:
                        return
                    result = await resp.json()
        except Exception as e:
            logger.debug(f"[codebuddy] fetch login/account error: {e}")
            return

        data = self._unwrap(result)
        # 兼容多种字段名：account.nickname/uid/username、或顶层 user 对象；
        # 也兼容账号信息嵌在 account/user 子对象里的情况（CLI 取 account.enterpriseId）。
        nested = data.get("account") if isinstance(data.get("account"), dict) else None
        user = data.get("user") if isinstance(data.get("user"), dict) else None
        src = data
        self.account_id = str(src.get("uid") or src.get("id") or src.get("accountId") or (nested and (nested.get("uid") or nested.get("id"))) or self.account_id or "")
        self.enterprise_id = str(src.get("enterpriseId") or src.get("enterprise_id") or src.get("eid") or (nested and (nested.get("enterpriseId") or nested.get("enterprise_id") or nested.get("eid"))) or (user and (user.get("enterpriseId") or user.get("enterprise_id") or user.get("eid"))) or self.enterprise_id or "")
        if not self.enterprise_id:
            logger.warning(f"[codebuddy] login/account 响应未含 enterprise_id，模型列表接口将不可用: {str(result)[:200]}")
        self.user_email = str(src.get("email") or src.get("mail") or (user and user.get("email")) or self.user_email or "")
        self.user_name = str(src.get("nickname") or src.get("name") or (user and (user.get("nickname") or user.get("name"))) or self.user_name or "")
        self.user_login = str(src.get("username") or src.get("login") or src.get("nickname") or (nested and nested.get("username")) or (user and user.get("username")) or self.user_login or "")


    # ────────────── Token 刷新 ──────────────

    async def _refresh_access_token(self):
        if not self.refresh_token:
            raise HTTPException(status_code=401, detail="CodeBuddy 未授权：请先完成登录")

        headers = {
            "Content-Type": "application/json",
            "User-Agent": self.user_agent,
            "X-Refresh-Token": self.refresh_token,
            "X-Auth-Refresh-Source": "plugin",
        }

        async with aiohttp.ClientSession() as session:
            async with session.post(self.auth_refresh_url, headers=headers, json={}, proxy=self.proxy) as resp:
                if resp.status in (401, 403):
                    raise HTTPException(status_code=401, detail="CodeBuddy refresh token 已失效，请重新登录")
                if resp.status != 200:
                    text = await resp.text()
                    raise HTTPException(status_code=502, detail=f"CodeBuddy token 刷新失败: HTTP {resp.status} {text[:200]}")
                result = await resp.json()

        data = self._unwrap(result)
        access_token = data.get("accessToken") or data.get("access_token") or ""
        new_refresh_token = data.get("refreshToken") or data.get("refresh_token") or ""
        expires_in = int(data.get("expiresIn") or data.get("expires_in") or DEFAULT_EXPIRES_IN)
        if not access_token:
            raise HTTPException(status_code=502, detail=f"CodeBuddy token 刷新：响应中无 accessToken: {str(result)[:200]}")

        self.access_token = access_token
        self.access_token_expires_at_ms = int((time.time() + expires_in) * 1000)
        if new_refresh_token and new_refresh_token != self.refresh_token:
            self.refresh_token = new_refresh_token
            await self._persist_refresh_token()

        user = data.get("user") or data.get("account") or {}
        if isinstance(user, dict) and user:
            self.account_id = str(user.get("uid") or user.get("id") or self.account_id or "")
            self.enterprise_id = str(user.get("enterpriseId") or user.get("enterprise_id") or user.get("eid") or self.enterprise_id or "")
            self.user_email = str(user.get("email") or self.user_email or "")
            self.user_name = str(user.get("nickname") or user.get("name") or self.user_name or "")
            self.user_login = str(user.get("username") or user.get("login") or user.get("nickname") or self.user_login or "")

    async def _ensure_access_token(self):
        now_ms = int(time.time() * 1000)
        if self.access_token and self.access_token_expires_at_ms - now_ms > TOKEN_REFRESH_BUFFER_MS:
            return
        await self._refresh_access_token()

    async def refresh_account_auth(self, account: dict, cfg: dict | None = None) -> dict:
        if account.get("refresh_token"):
            self.refresh_token = account["refresh_token"]
        if account.get("access_token"):
            self.access_token = account["access_token"]
        if account.get("account_id"):
            self.account_id = account["account_id"]
        if account.get("enterprise_id"):
            self.enterprise_id = account["enterprise_id"]
        if account.get("user_login"):
            self.user_login = account["user_login"]
        await self._refresh_access_token()
        return {
            "password": self.refresh_token,
            "refresh_token": self.refresh_token,
            "access_token": self.access_token,
            "access_token_expires_at_ms": self.access_token_expires_at_ms,
            "account_id": self.account_id,
            "enterprise_id": self.enterprise_id,
            "user_login": self.user_login,
            "user_email": self.user_email,
            "user_name": self.user_name,
        }

    async def _persist_refresh_token(self):
        """运行时 token 刷新轮换时把新 token 写回配置。

        授权完成时的落库由 admin /auth/status 统一处理（用真实渠道名），
        这里只在运行时自动刷新 token 的兜底场景使用。
        """
        provider_name = self.PROVIDER_NAME or "codebuddy"
        try:
            import config
            from rate_limiter import ModelClientPool

            provider_cfg = await config.CONFIG_STORE.read_provider_async(provider_name)
            if not provider_cfg:
                return  # 配置不存在说明渠道未正式创建，不强制写入
            accounts = provider_cfg.setdefault("accounts", [])
            target = None
            for acc in accounts:
                if acc.get("username") == self.username or (accounts and acc is accounts[0]):
                    target = acc
                    break
            if target is None and accounts:
                target = accounts[0]
            if target is not None:
                target["password"] = self.refresh_token
                target["refresh_token"] = self.refresh_token
                target["access_token"] = self.access_token
                target["access_token_expires_at_ms"] = self.access_token_expires_at_ms
                target["account_id"] = self.account_id
                target["enterprise_id"] = self.enterprise_id
                target["user_login"] = self.user_login
                target["user_email"] = self.user_email
                target["user_name"] = self.user_name
                await config.CONFIG_STORE.write_provider_async(provider_name, provider_cfg)
                await config.Config.reload_async()

            pool = ModelClientPool.get_provider_pool(provider_name)
            if pool:
                for client in pool.clients:
                    p = client.provider
                    if isinstance(p, CodeBuddyProvider):
                        p.refresh_token = self.refresh_token
                        p.access_token = self.access_token
                        p.account_id = self.account_id
                        p.enterprise_id = self.enterprise_id
                        p.user_login = self.user_login
                        p.user_email = self.user_email
                        p.user_name = self.user_name
                        p.access_token_expires_at_ms = self.access_token_expires_at_ms
                    client.auth_ok = True
                    client.auth_error = ""
        except Exception as e:
            logger.error(f"[codebuddy] persist refresh_token failed: {e}")

    # ────────────── 认证 ──────────────

    async def init_auth(self, is_check: bool = False) -> bool:
        if not self.refresh_token and not self.access_token:
            return False
        try:
            await self._ensure_access_token()
            return bool(self.access_token)
        except Exception as e:
            logger.error(f"[codebuddy] init_auth failed: {e}")
            return False

    async def check_auth(self) -> bool:
        """轻量探测登录态：用现有 access_token 调 GET /v2/accounts，只看 HTTP 状态。

        与 init_auth（允许刷新）严格分离，绝不触发 /v2/auth/token/refresh。
        """
        if not self.access_token:
            return False
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(
                    self.accounts_url,
                    headers=self._headers(kwargs=None),
                    proxy=self.proxy,
                    ssl=False,
                    timeout=aiohttp.ClientTimeout(total=10),
                ) as resp:
                    return resp.status == 200
        except Exception as e:
            logger.debug(f"[codebuddy] check_auth probe error: {e}")
            return False

    # ────────────── 请求头 ──────────────

    def _headers(self, endpoint=None, apply_preset=True, kwargs=None):
        """在父类 openai 头基础上，用 access_token 覆盖 Authorization 并补 X-User-Id。"""
        base = super()._headers(endpoint, apply_preset=apply_preset, kwargs=kwargs)
        if self.access_token:
            base["Authorization"] = f"Bearer {self.access_token}"
        user_id = self.user_login or self.account_id
        if user_id:
            base["X-User-Id"] = quote(str(user_id), safe="")
        base["User-Agent"] = self.user_agent
        if str(self.user_agent).startswith("CLI/"):
            # 对齐 CLI 的 UserAgentHttpInterceptor / ClientInfoProvider。
            # /v3/config 会校验 UA 里的 CodeBuddy/Coding Copilot 版本。
            base.setdefault("X-IDE-Type", "CLI")
            base.setdefault("X-IDE-Name", "CLI")
            base.setdefault("X-IDE-Version", "2.116.0")
            base.setdefault("X-Product", "WorkBuddy")
            base.setdefault("X-Product-Version", "2.116.0")
        return base

    def _chat_url(self, kwargs: dict | None = None) -> str:
        if self.chat_path:
            return self._url(self.chat_path)
        return f"{self.base_url.rstrip('/')}{CODEBUDDY_CHAT_PATH}"

    # ────────────── 模型列表 ──────────────

    def _map_upstream_model(self, item: dict) -> dict | None:
        """把 CodeBuddy /config/models 的模型项映射成内部模型格式。"""
        if not isinstance(item, dict):
            return None
        model_id = item.get("id") or item.get("model") or item.get("name")
        if not model_id:
            return None
        tags = item.get("tags") or []
        model = {
            "id": model_id,
            "name": item.get("name") or model_id,
            "object": "model",
            "owned_by": "codebuddy",
            "created": int(time.time()),
            "supports_images": bool(item.get("supportsImages")),
            "supports_tool_call": bool(item.get("supportsToolCall")),
            "supports_reasoning": bool(item.get("supportsReasoning")),
        }
        if item.get("maxInputTokens"):
            model["max_input_tokens"] = item["maxInputTokens"]
        if item.get("maxOutputTokens"):
            model["max_output_tokens"] = item["maxOutputTokens"]
        # 图片/视频生成模型标签透传，供上层按 output_modalities 判定类型。
        media_tags = [t for t in tags if isinstance(t, str) and ("image" in t or "video" in t)]
        if media_tags:
            model["tags"] = media_tags
        return model

    async def _fetch_models_json(self, url: str) -> dict | None:
        headers = self._headers()
        # Authorization / X-User-Id 含 token，只报长度；其余头原样打出便于排查。
        safe_header_summary = {
            k: (f"<len={len(v)}>" if k.lower() in ("authorization", "x-user-id", "x-refresh-token") else v)
            for k, v in headers.items()
        }
        logger.info(f"[codebuddy] fetch_models GET {url} headers={safe_header_summary} proxy={self.proxy!r}")
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(url, headers=headers, proxy=self.proxy, ssl=False,
                                       timeout=aiohttp.ClientTimeout(total=15)) as resp:
                    text = await resp.text()
                    logger.info(f"[codebuddy] fetch_models {url} → HTTP {resp.status} body={text!r}")
                    if resp.status != 200:
                        self._last_fetch_models_error = f"GET {url} → HTTP {resp.status} {text}"
                        return None
                    return json.loads(text)
        except Exception as e:
            self._last_fetch_models_error = format_aiohttp_error(e, url)
            logger.warning(f"[codebuddy] fetch_models {self._last_fetch_models_error}")
            return None

    @staticmethod
    def _extract_config_models(result) -> list:
        """提取 /v3/config 返回的 product config models[]。"""
        if not isinstance(result, dict):
            return []
        raw = result.get("data")
        if isinstance(raw, dict) and isinstance(raw.get("data"), dict):
            raw = raw["data"]
        if isinstance(raw, dict):
            models = raw.get("models")
            return models if isinstance(models, list) else []
        return []

    @staticmethod
    def _extract_enterprise_models(result) -> list:
        """提取 /console/enterprises/{eid}/config/models 返回的模型数组。"""
        raw = result.get("data") if isinstance(result, dict) else None
        if isinstance(raw, dict):
            raw = raw.get("data")
        return raw if isinstance(raw, list) else []

    async def fetch_upstream_model_list(self) -> list[dict]:
        """从 CodeBuddy 云端配置动态拉取模型列表。

        对齐 CLI：
        1. 基础目录走 GET /v3/config，个人版和企业版都使用这里的 models[]。
        2. 若账号带 enterprise_id，再走 GET /console/enterprises/{id}/config/models
           取企业覆盖项，按模型 id 合并。
        不再使用硬编码兜底表；接口失败则返回空列表并写 _last_fetch_models_error。
        """
        try:
            await self._ensure_access_token()
        except Exception as e:
            self._last_fetch_models_error = f"access_token 刷新失败: {e}"
            logger.warning(f"[codebuddy] fetch_models: {self._last_fetch_models_error}")
            return []

        base_url = self.base_url.rstrip("/")
        logger.info(f"[codebuddy] fetch_models start base_url={base_url} enterprise_id={'<set>' if self.enterprise_id else '<none>'} user_login={'<set>' if self.user_login else '<none>'}")
        models_by_id: dict[str, dict] = {}
        errors: list[str] = []

        config_url = f"{base_url}/v3/config"
        config_result = await self._fetch_models_json(config_url)
        if config_result is not None:
            for item in self._extract_config_models(config_result):
                model = self._map_upstream_model(item)
                if model:
                    models_by_id[model["id"]] = model
        if not models_by_id and self._last_fetch_models_error:
            errors.append(self._last_fetch_models_error)

        if self.enterprise_id:
            enterprise_url = f"{base_url}/console/enterprises/{quote(str(self.enterprise_id), safe='')}/config/models"
            enterprise_result = await self._fetch_models_json(enterprise_url)
            if enterprise_result is not None:
                enterprise_models = 0
                for item in self._extract_enterprise_models(enterprise_result):
                    model = self._map_upstream_model(item)
                    if model:
                        enterprise_models += 1
                        models_by_id[model["id"]] = {**models_by_id.get(model["id"], {}), **model}
                logger.info(f"[codebuddy] fetch enterprise models: {enterprise_models} models from {enterprise_url}")
            elif self._last_fetch_models_error:
                errors.append(self._last_fetch_models_error)

        models = list(models_by_id.values())
        if not models:
            self._last_fetch_models_error = "; ".join(errors) or "CodeBuddy 云端配置未返回可识别模型列表"
            logger.warning(f"[codebuddy] fetch_models empty: {self._last_fetch_models_error}")
            return []

        self._last_fetch_models_error = ""
        logger.info(f"[codebuddy] fetch_models ok: {len(models)} models from {config_url}")
        return models

    # ────────────── 聊天（复用父类 openai 分支 + token 刷新/401 重试） ──────────────

    async def _do_stream_chat(self, model_id: str, messages: list[dict], **kwargs) -> AsyncGenerator[dict, None]:
        await self._ensure_access_token()
        retried = False
        while True:
            started = False
            try:
                async for chunk in super()._do_stream_chat(model_id, messages, **kwargs):
                    started = True
                    yield chunk
                return
            except HTTPException as e:
                # 401/403 = access_token 被上游拒收；流开始前可安全刷新重试一次。
                if e.status_code in (401, 403) and not retried and not started:
                    retried = True
                    logger.info(f"[codebuddy] stream {e.status_code}, refreshing token and retrying model={model_id}")
                    await self._refresh_access_token()
                    continue
                raise

    async def _do_non_stream_chat(self, model_id: str, messages: list[dict], **kwargs) -> dict:
        await self._ensure_access_token()
        retried = False
        while True:
            try:
                return await super()._do_non_stream_chat(model_id, messages, **kwargs)
            except HTTPException as e:
                if e.status_code in (401, 403) and not retried:
                    retried = True
                    logger.info(f"[codebuddy] non-stream {e.status_code}, refreshing token and retrying model={model_id}")
                    await self._refresh_access_token()
                    continue
                raise
