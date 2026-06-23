"""GitHub Copilot provider with OAuth Device Flow authentication.

Auth flow (参照 cc-switch/copilot_auth.rs):
  1. POST github.com/login/device/code  → device_code + user_code
  2. User enters user_code at github.com/login/device
  3. Poll POST github.com/login/oauth/access_token → GitHub OAuth token
  4. GET api.github.com/user → user info
  5. GET api.github.com/copilot_internal/v2/token → Copilot JWT token
  6. GET api.github.com/copilot_internal/user → dynamic API endpoint
"""

import asyncio
import base64
import json
import re
import time
import uuid
from typing import AsyncGenerator

import aiohttp
from fastapi import HTTPException
from loguru import logger

from providers.base import IncompleteStreamError
from providers.custom import CustomProvider

# ──────────────────────────── 常量 ────────────────────────────
GITHUB_CLIENT_ID = "Iv1.b507a08c87ecfe98"

COPILOT_EDITOR_VERSION = "vscode/1.110.1"
COPILOT_PLUGIN_VERSION = "copilot-chat/0.38.2"
COPILOT_USER_AGENT = "GitHubCopilotChat/0.38.2"
COPILOT_API_VERSION = "2025-10-01"
COPILOT_INTEGRATION_ID = "vscode-chat"

DEFAULT_GITHUB_DOMAIN = "github.com"
DEFAULT_COPILOT_API_BASE = "https://api.githubcopilot.com"
TOKEN_REFRESH_BUFFER_SECONDS = 60

# 模型 ID 规范化正则
_RE_TRAILING_DATE = re.compile(r"-\d{8}$")
_RE_1M_SUFFIX = re.compile(r"(\[1m\]|-1m)$", re.IGNORECASE)


def _github_client_id(domain: str) -> str:
    if domain == DEFAULT_GITHUB_DOMAIN:
        return GITHUB_CLIENT_ID
    return GITHUB_CLIENT_ID  # GHES 暂时也用同一个


def _github_api_base(domain: str) -> str:
    if domain == DEFAULT_GITHUB_DOMAIN:
        return "https://api.github.com"
    return f"https://{domain}/api/v3"


def normalize_copilot_model_id(model_id: str) -> str | None:
    """Claude 模型 ID dash→dot 规范化。

    claude-sonnet-4-6 → claude-sonnet-4.6
    claude-sonnet-4-6[1m] → claude-sonnet-4.6-1m
    claude-haiku-4-5-20251001 → claude-haiku-4.5
    非 Claude 或已规范化的模型返回 None。
    """
    if not model_id or len(model_id) < 8:
        return None
    if not model_id.lower().startswith("claude-"):
        return None

    result = model_id
    has_1m = False

    # 去掉 [1m] / -1m 后缀
    m = _RE_1M_SUFFIX.search(result)
    if m:
        has_1m = True
        result = result[: m.start()]

    # 去掉尾部 8 位日期
    m_date = _RE_TRAILING_DATE.search(result)
    if m_date:
        result = result[: m_date.start()]

    # 如果已经含 '.' 且无需 1m 后缀，认为已规范化
    if "." in result and not has_1m:
        return None

    # 把最后两个 dash 分隔的纯数字段转为 dot：4-6 → 4.6
    parts = result.split("-")
    if len(parts) >= 2:
        try:
            minor = parts[-1]
            major = parts[-2]
            if minor.isdigit() and major.isdigit():
                parts[-2] = f"{major}.{minor}"
                parts.pop(-1)
                result = "-".join(parts)
        except (IndexError, ValueError):
            pass

    if has_1m:
        result += "-1m"

    if result == model_id:
        return None
    return result


# ──────────────────────────── 默认配置 ────────────────────────────
def default_copilot_config() -> dict:
    return {
        "enabled": True,
        "type": "builtin",
        "remark": "GitHub Copilot",
        "protocol": "openai",
        "base_url": DEFAULT_COPILOT_API_BASE,
        "chat_path": "/chat/completions",
        "models_path": "/models",
        "supports_stream": True,
        "auto_update_models": True,
        "timeout": 120,
        "client_preset": "none",
        "rate_limit": {
            "rpm_per_account": 30,
            "tpm_per_account": 0,
            "tpm_per_model": 0,
            "concurrent_per_account": 0,
        },
        "accounts": [],
    }


# ──────────────────────────── Provider ────────────────────────────
class CopilotProvider(CustomProvider):
    PROVIDER_NAME = "copilot"
    SUPPORTS_MULTI_MESSAGES = True

    def __init__(self, username: str, password: str, proxy: str = None, **kwargs):
        kwargs.setdefault("protocol", "openai")
        kwargs.setdefault("base_url", DEFAULT_COPILOT_API_BASE)
        kwargs.setdefault("models_path", "/models")
        kwargs.setdefault("chat_path", "/chat/completions")
        super().__init__(username, password, proxy, **kwargs)

        self.github_domain = kwargs.get("github_domain", DEFAULT_GITHUB_DOMAIN)
        self.github_token = kwargs.get("github_token") or ""
        self.copilot_token = ""
        self.copilot_token_expires_at = 0
        self.dynamic_api_base = ""  # 从 endpoints.api 获取

        # OAuth device flow 进行中的状态（类级别共享）
        if not hasattr(CopilotProvider, "_pending_device_auth"):
            CopilotProvider._pending_device_auth: dict = {}
        if not hasattr(CopilotProvider, "_device_auth_lock"):
            CopilotProvider._device_auth_lock = asyncio.Lock()

    def is_init(self) -> bool:
        return bool(self.github_token)

    # ────────────── OAuth Device Flow ──────────────

    async def start_device_flow(self) -> dict:
        """启动 OAuth device flow，返回 {device_code, user_code, verification_uri, expires_in}。"""
        async with self._device_auth_lock:
            if self._pending_device_auth.get("status") == "pending":
                # 已有进行中的流程
                return self._pending_device_auth

            domain = self.github_domain
            client_id = _github_client_id(domain)
            url = f"https://{domain}/login/device/code"
            headers = {
                "Accept": "application/json",
                "User-Agent": COPILOT_USER_AGENT,
            }
            data = {"client_id": client_id, "scope": "read:user"}

            async with aiohttp.ClientSession() as session:
                async with session.post(url, headers=headers, data=data, proxy=self.proxy) as resp:
                    if resp.status != 200:
                        text = await resp.text()
                        raise HTTPException(status_code=502, detail=f"GitHub device code 请求失败: HTTP {resp.status} {text[:200]}")
                    result = await resp.json()

            device_code = result.get("device_code", "")
            user_code = result.get("user_code", "")
            verification_uri = result.get("verification_uri", f"https://{domain}/login/device")
            expires_in = result.get("expires_in", 900)
            interval = max(result.get("interval", 5), 1) + 2

            self._pending_device_auth = {
                "status": "pending",
                "device_code": device_code,
                "user_code": user_code,
                "verification_uri": verification_uri,
                "expires_in": expires_in,
                "interval": interval,
                "started_at": time.time(),
                "domain": domain,
                "client_id": client_id,
            }

            # 后台轮询
            asyncio.create_task(self._poll_device_flow(device_code, user_code, domain, client_id, interval, expires_in))

            return {
                "device_code": device_code,
                "user_code": user_code,
                "verification_uri": verification_uri,
                "expires_in": expires_in,
            }

    async def _poll_device_flow(self, device_code: str, user_code: str, domain: str, client_id: str, interval: int, expires_in: int):
        """后台轮询 device flow，获取 GitHub OAuth token 后自动换取 Copilot token。"""
        url = f"https://{domain}/login/oauth/access_token"
        headers = {
            "Accept": "application/json",
            "User-Agent": COPILOT_USER_AGENT,
        }
        deadline = time.time() + expires_in

        try:
            while time.time() < deadline:
                await asyncio.sleep(interval)
                async with aiohttp.ClientSession() as session:
                    async with session.post(
                        url,
                        headers=headers,
                        data={
                            "client_id": client_id,
                            "device_code": device_code,
                            "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                        },
                        proxy=self.proxy,
                    ) as resp:
                        result = await resp.json()

                error = result.get("error", "")
                if error in ("authorization_pending", "slow_down"):
                    continue
                if error in ("expired_token", "access_denied"):
                    self._pending_device_auth["status"] = "error"
                    self._pending_device_auth["error"] = error
                    logger.warning(f"[copilot] device flow failed: {error}")
                    return

                # 成功获取 GitHub token
                github_token = result.get("access_token", "")
                if not github_token:
                    self._pending_device_auth["status"] = "error"
                    self._pending_device_auth["error"] = "no access_token in response"
                    return

                # 获取用户信息
                user_info = await self._fetch_github_user(github_token, domain)
                # 换取 Copilot token
                await self._exchange_copilot_token(github_token, domain)
                # 获取动态 API endpoint
                await self._fetch_dynamic_endpoint(github_token, domain)

                self.github_token = github_token
                self._pending_device_auth["status"] = "authorized"
                self._pending_device_auth["github_token"] = github_token
                self._pending_device_auth["user_info"] = user_info

                logger.info(f"[copilot] device flow authorized: user={user_info.get('login', '?')}")
                return

            # 超时
            self._pending_device_auth["status"] = "expired"
            logger.warning("[copilot] device flow expired (timeout)")
        except Exception as e:
            self._pending_device_auth["status"] = "error"
            self._pending_device_auth["error"] = str(e)
            logger.error(f"[copilot] device flow polling error: {e}")

    async def _fetch_github_user(self, github_token: str, domain: str) -> dict:
        """获取 GitHub 用户信息。"""
        api_base = _github_api_base(domain)
        url = f"{api_base}/user"
        headers = {
            "Authorization": f"token {github_token}",
            "User-Agent": COPILOT_USER_AGENT,
            "Editor-Version": COPILOT_EDITOR_VERSION,
            "Editor-Plugin-Version": COPILOT_PLUGIN_VERSION,
        }
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(url, headers=headers, proxy=self.proxy) as resp:
                    if resp.status == 200:
                        return await resp.json()
                    logger.warning(f"[copilot] fetch user failed: HTTP {resp.status}")
                    return {}
        except Exception as e:
            logger.warning(f"[copilot] fetch user error: {e}")
            return {}

    async def _exchange_copilot_token(self, github_token: str, domain: str):
        """用 GitHub token 换取 Copilot JWT token。"""
        api_base = _github_api_base(domain)
        url = f"{api_base}/copilot_internal/v2/token"
        headers = {
            "Authorization": f"token {github_token}",
            "User-Agent": COPILOT_USER_AGENT,
            "Editor-Version": COPILOT_EDITOR_VERSION,
            "Editor-Plugin-Version": COPILOT_PLUGIN_VERSION,
        }
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(url, headers=headers, proxy=self.proxy) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        self.copilot_token = data.get("token", "")
                        self.copilot_token_expires_at = int(data.get("expires_at", 0))
                        logger.info(f"[copilot] copilot token acquired, expires_at={self.copilot_token_expires_at}")
                    elif resp.status == 401:
                        logger.error("[copilot] GitHub token invalid for copilot token exchange")
                    elif resp.status == 403:
                        logger.error("[copilot] no Copilot subscription")
                    else:
                        text = await resp.text()
                        logger.error(f"[copilot] copilot token exchange failed: HTTP {resp.status} {text[:200]}")
        except Exception as e:
            logger.error(f"[copilot] copilot token exchange error: {e}")

    async def _fetch_dynamic_endpoint(self, github_token: str, domain: str):
        """从 copilot_internal/user 获取动态 API base URL。"""
        api_base = _github_api_base(domain)
        url = f"{api_base}/copilot_internal/user"
        headers = {
            "Authorization": f"token {github_token}",
            "User-Agent": COPILOT_USER_AGENT,
            "Editor-Version": COPILOT_EDITOR_VERSION,
            "Editor-Plugin-Version": COPILOT_PLUGIN_VERSION,
        }
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(url, headers=headers, proxy=self.proxy) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        endpoints = data.get("endpoints", {})
                        api_endpoint = endpoints.get("api", "")
                        if api_endpoint:
                            self.dynamic_api_base = api_endpoint.rstrip("/")
                            logger.info(f"[copilot] dynamic API endpoint: {self.dynamic_api_base}")
                    else:
                        logger.warning(f"[copilot] fetch copilot_internal/user failed: HTTP {resp.status}")
        except Exception as e:
            logger.warning(f"[copilot] fetch dynamic endpoint error: {e}")

    # ────────────── Token 刷新 ──────────────

    async def _ensure_copilot_token(self):
        """确保 Copilot token 有效，过期时自动用 GitHub token 刷新。"""
        now = time.time()
        if self.copilot_token and self.copilot_token_expires_at - now > TOKEN_REFRESH_BUFFER_SECONDS:
            return
        if not self.github_token:
            raise HTTPException(status_code=401, detail="Copilot 未授权：请先完成 OAuth 授权")
        await self._exchange_copilot_token(self.github_token, self.github_domain)
        if not self.copilot_token:
            raise HTTPException(status_code=401, detail="Copilot token 刷新失败")

    def _get_api_base(self) -> str:
        return self.dynamic_api_base or self.base_url or DEFAULT_COPILOT_API_BASE

    # ────────────── 认证 ──────────────

    async def init_auth(self, is_check: bool = False) -> bool:
        if not self.github_token:
            return False
        try:
            await self._ensure_copilot_token()
            return bool(self.copilot_token)
        except Exception as e:
            logger.error(f"[copilot] init_auth failed: {e}")
            return False

    async def check_auth(self) -> bool:
        if not self.github_token:
            return False
        try:
            await self._ensure_copilot_token()
            return bool(self.copilot_token)
        except Exception:
            return False

    # ────────────── 模型列表 ──────────────

    async def fetch_upstream_model_list(self) -> list[dict]:
        await self._ensure_copilot_token()
        api_base = self._get_api_base()
        url = f"{api_base}/models"
        headers = self._copilot_api_headers()

        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(url, headers=headers, proxy=self.proxy) as resp:
                    if resp.status != 200:
                        text = await resp.text()
                        logger.warning(f"[copilot] fetch models failed: HTTP {resp.status} {text[:200]}")
                        return []
                    data = await resp.json()
        except Exception as e:
            logger.warning(f"[copilot] fetch models error: {e}")
            return []

        raw_models = data.get("data") if isinstance(data, dict) else data
        models = []
        for item in raw_models or []:
            if not isinstance(item, dict):
                continue
            model_id = item.get("id") or item.get("name")
            if not model_id:
                continue
            if item.get("model_picker_enabled") is False:
                continue
            models.append({
                "id": model_id,
                "name": item.get("name") or model_id,
                "owned_by": item.get("vendor", "copilot"),
                "created": int(time.time()),
            })
        return models

    # ────────────── 请求头 ──────────────

    def _copilot_api_headers(self) -> dict:
        return {
            "Authorization": f"Bearer {self.copilot_token}",
            "Content-Type": "application/json",
            "Editor-Version": COPILOT_EDITOR_VERSION,
            "Editor-Plugin-Version": COPILOT_PLUGIN_VERSION,
            "User-Agent": COPILOT_USER_AGENT,
            "copilot-integration-id": COPILOT_INTEGRATION_ID,
            "x-github-api-version": COPILOT_API_VERSION,
            "openai-intent": "conversation-agent",
        }

    def _headers(self, endpoint=None, apply_preset=True, kwargs=None):
        """覆写 _headers，注入 Copilot 专属请求头。"""
        base = super()._headers(endpoint, apply_preset=False, kwargs=kwargs)
        base.update(self._copilot_api_headers())
        return base

    def _chat_url(self) -> str:
        api_base = self._get_api_base()
        return f"{api_base}/chat/completions"

    def _url(self, path: str) -> str:
        if path.startswith("http://") or path.startswith("https://"):
            return path
        api_base = self._get_api_base()
        return f"{api_base}/{path.lstrip('/')}"

    # ────────────── 模型 ID 规范化 ──────────────

    def _upstream_model_id(self, model_id: str) -> str:
        normalized = normalize_copilot_model_id(model_id)
        return normalized if normalized else model_id

    # ────────────── 流式聊天 ──────────────

    async def _do_stream_chat(self, model_id: str, messages: list[dict], **kwargs) -> AsyncGenerator[dict, None]:
        await self._ensure_copilot_token()
        normalized_model = self._upstream_model_id(model_id)

        data = self._build_openai_payload(normalized_model, messages, True, **kwargs)
        self._validate_final_payload_context(normalized_model, data, kwargs)
        await self.record_router_request_body(data, kwargs)
        completed = False
        has_output = False
        pending_usage = None
        finish_reason = None

        def _completion_tokens(usage):
            if not isinstance(usage, dict):
                return 0
            for key in ("completion_tokens", "output_tokens"):
                value = usage.get(key)
                if value is not None:
                    try:
                        return int(value or 0)
                    except (TypeError, ValueError):
                        return 0
            return 0

        def _extract_finish_reason(event_str: str):
            nonlocal finish_reason
            try:
                for line in event_str.strip().split("\n"):
                    if not line.startswith("data:"):
                        continue
                    line_data = line[5:].strip()
                    if not line_data or line_data == "[DONE]":
                        continue
                    obj = json.loads(line_data)
                    for choice in obj.get("choices", []) or []:
                        reason = choice.get("finish_reason")
                        if reason:
                            finish_reason = str(reason)
            except (AttributeError, json.JSONDecodeError, ValueError):
                pass

        async def _on_headers(headers):
            try:
                await self.on_response_headers(dict(headers), model_id, kwargs)
            except Exception as e:
                failed_hook = getattr(self, "on_response_headers_failed", None)
                if failed_hook:
                    await failed_hook(dict(headers or {}), model_id, kwargs, e)
                else:
                    raise

        try:
            async for event in self.send_sse_request(
                "POST", self._chat_url(), self._headers(kwargs=kwargs), json=data,
                on_headers=_on_headers,
                response_headers_callback=kwargs.get("response_headers_callback"),
                router_response_body_callback=kwargs.get("router_response_body_callback"),
            ):
                if self.is_sse_comment_only(event):
                    continue
                self._check_openai_sse_error(event)
                _extract_finish_reason(event)
                if self.openai_sse_completed(event):
                    completed = True
                content, thinking, tool_calls = self.parse_sse_data(event)
                if content or thinking or tool_calls:
                    has_output = True
                    yield {"content": content, "thinking": thinking, "tool_calls": tool_calls}
                usage = self.parse_sse_usage(event)
                if usage:
                    pending_usage = usage
        except HTTPException:
            raise

        if kwargs.get("stream_incomplete_error_enabled", True):
            if not completed:
                raise IncompleteStreamError("upstream stream ended before [DONE] or finish_reason")
            if not has_output and finish_reason == "stop" and _completion_tokens(pending_usage) <= 0:
                raise IncompleteStreamError("upstream stream completed with empty output and zero completion tokens")
        if pending_usage:
            yield {"content": "", "thinking": "", "tool_calls": [], "usage": pending_usage}

    # ────────────── 非流式聊天 ──────────────

    async def _do_non_stream_chat(self, model_id: str, messages: list[dict], **kwargs) -> dict:
        await self._ensure_copilot_token()
        normalized_model = self._upstream_model_id(model_id)

        data = self._build_openai_payload(normalized_model, messages, False, **kwargs)
        self._validate_final_payload_context(normalized_model, data, kwargs)
        await self.record_router_request_body(data, kwargs)

        async with self._make_session() as session:
            async with session.post(
                self._chat_url(), headers=self._headers(kwargs=kwargs), json=data, proxy=self.proxy
            ) as response:
                headers_with_status = dict(response.headers)
                headers_with_status[":status"] = str(response.status)
                await self.record_response_headers(headers_with_status, kwargs)
                text = await response.text()
                await self.record_router_response_body(text, kwargs)
                if response.status != 200:
                    raise HTTPException(status_code=response.status, detail=text)
                try:
                    await self.on_response_headers(dict(response.headers), model_id, kwargs)
                except Exception as e:
                    await self.on_response_headers_failed(dict(response.headers), model_id, kwargs, e)
                body = self._parse_json_response(text)
                if isinstance(body, dict) and body.get("error"):
                    self._raise_upstream_error(body["error"])
                return body

    # ────────────── 保存授权凭据到配置 ──────────────

    async def persist_credentials(self, github_token: str, user_info: dict = None) -> bool:
        """将 GitHub token 持久化到数据库配置。"""
        try:
            import config
            from rate_limiter import ModelClientPool

            provider_cfg = await config.CONFIG_STORE.read_provider_async("copilot")
            if not provider_cfg:
                provider_cfg = default_copilot_config()
            accounts = provider_cfg.setdefault("accounts", [])
            # 更新第一个账号（或创建）
            if accounts:
                accounts[0]["password"] = github_token
                accounts[0]["github_token"] = github_token
                if user_info:
                    accounts[0]["username"] = user_info.get("login", accounts[0].get("username", ""))
            else:
                accounts.append({
                    "username": user_info.get("login", "copilot-user") if user_info else "copilot-user",
                    "password": github_token,
                    "github_token": github_token,
                    "switch": True,
                })
            await config.CONFIG_STORE.write_provider_async("copilot", provider_cfg)
            await config.Config.reload_async()

            # 热更新运行池中的所有实例
            pool = ModelClientPool.get_provider_pool("copilot")
            if pool:
                for client in pool.clients:
                    client.provider.github_token = github_token
                    client.auth_ok = True
                    client.auth_error = ""
            return True
        except Exception as e:
            logger.error(f"[copilot] persist credentials failed: {e}")
            return False
