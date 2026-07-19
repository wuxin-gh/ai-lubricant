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

from providers.base import IncompleteStreamError, format_aiohttp_error, normalize_upstream_http_error
from usage_utils import merge_usage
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


def _normalize_github_domain(raw: str) -> str:
    """归一化 GitHub 域名（对齐 cc-switch normalize_github_domain）。

    - 剥离 https:// / http:// 协议前缀
    - 剥离尾斜杠、path、query、fragment
    - 小写化
    - 输入为空或非法时回退到 github.com
    避免用户在管理端填 `https://github.com/` 等导致拼出畸形 URL。
    """
    if not raw:
        return DEFAULT_GITHUB_DOMAIN
    s = raw.strip()
    for prefix in ("https://", "http://"):
        if s.startswith(prefix):
            s = s[len(prefix):]
            break
    # 取 host 部分（到第一个 / ? #）
    for sep in ("/", "?", "#"):
        idx = s.find(sep)
        if idx != -1:
            s = s[:idx]
    if "@" in s:  # 拒绝 userinfo
        return DEFAULT_GITHUB_DOMAIN
    s = s.lower()
    return s or DEFAULT_GITHUB_DOMAIN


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
    # github_token 换 copilot_token，过期由 _ensure_copilot_token 自动刷新。
    SUPPORTS_TOKEN_AUTO_REFRESH = True

    @classmethod
    def account_schema(cls) -> dict:
        return {
            "provider_name": cls.PROVIDER_NAME,
            "display_name": "GitHub Copilot",
            "add_methods": ["manual_form", "device_code"],
            "fields": [
                {"key": "github_domain", "label": "GitHub 域名", "type": "text", "placeholder": DEFAULT_GITHUB_DOMAIN, "help_text": "GitHub Enterprise 可填写自定义域名。", "section": "GitHub Copilot"},
                {"key": "github_token", "label": "GitHub OAuth Token", "type": "password", "secret": True, "help_text": "可手动填写，也可使用设备码授权自动获取。", "section": "GitHub Copilot"},
            ],
            "auth_start": {"enabled": True, "label": "设备码授权", "mode": "device_code", "description": "打开 GitHub 设备码页面并输入 user_code 完成授权。"},
            "add_guidance": "推荐使用设备码授权；也可以手动填写已有 GitHub OAuth Token。",
            "metadata_badges": ["github_domain", "account_id"],
        }

    def __init__(self, username: str, password: str, proxy: str = None, **kwargs):
        super().__init__(username, password, proxy, **kwargs)

        self.github_domain = kwargs.get("github_domain", DEFAULT_GITHUB_DOMAIN)
        self.github_token = kwargs.get("github_token") or ""
        self.copilot_token = ""
        self.copilot_token_expires_at = 0
        self.dynamic_api_base = ""  # 从 endpoints.api 获取

    # ────────────── OAuth Device Flow ──────────────

    async def begin_device_flow(self) -> dict:
        """启动 OAuth device flow，无副作用（不写实例状态、不 create_task）。"""
        domain = _normalize_github_domain(self.github_domain)
        self.github_domain = domain
        client_id = _github_client_id(domain)
        url = f"https://{domain}/login/device/code"
        headers = {
            "Accept": "application/json",
            "User-Agent": COPILOT_USER_AGENT,
        }
        data = {"client_id": client_id, "scope": "read:user"}
        logger.info(f"[copilot] begin_device_flow POST {url} domain={domain} proxy={self.proxy!r}")

        try:
            async with aiohttp.ClientSession() as session:
                async with session.post(url, headers=headers, data=data, proxy=self.proxy) as resp:
                    if resp.status != 200:
                        text = await resp.text()
                        logger.error(
                            f"[copilot] begin_device_flow 上游非 200: "
                            f"status={resp.status} url={url} domain={domain} "
                            f"proxy={self.proxy!r} body={text[:500]}"
                        )
                        raise normalize_upstream_http_error(
                            resp.status,
                            f"GitHub device code 请求失败: HTTP {resp.status} {text[:200]}",
                            url=url,
                            provider=self.PROVIDER_NAME,
                        )
                    result = await resp.json()
        except HTTPException:
            raise
        except aiohttp.ClientError as e:
            logger.error(f"[copilot] begin_device_flow 网络异常: {type(e).__name__}: {e} url={url} proxy={self.proxy!r}")
            raise HTTPException(status_code=502, detail=f"GitHub device code 网络异常: {type(e).__name__}: {e}")
        except asyncio.TimeoutError:
            logger.error(f"[copilot] begin_device_flow 超时 url={url} proxy={self.proxy!r}")
            raise HTTPException(status_code=504, detail="GitHub device code 请求超时")
        except Exception as e:
            logger.error(f"[copilot] begin_device_flow 异常: {type(e).__name__}: {e} url={url} proxy={self.proxy!r}")
            raise HTTPException(status_code=502, detail=f"GitHub device code 异常: {type(e).__name__}: {e}")

        device_code = result.get("device_code", "")
        user_code = result.get("user_code", "")
        verification_uri = result.get("verification_uri", f"https://{domain}/login/device")
        expires_in = result.get("expires_in", 900)
        interval = max(result.get("interval", 5), 1) + 2

        logger.info(f"[copilot] begin_device_flow ok user_code={user_code} domain={domain}")

        return {
            "task_type": "device_code",
            "auth_url": verification_uri,
            "user_code": user_code,
            "verification_uri": verification_uri,
            "expires_in": expires_in,
            "interval": interval,
            "poll_params": {
                "device_code": device_code,
                "user_code": user_code,
                "domain": domain,
                "client_id": client_id,
                "interval": interval,
            },
        }

    async def poll_device_flow(self, poll_params: dict) -> dict:
        """单步轮询 GitHub device flow。"""
        device_code = poll_params.get("device_code", "")
        domain = _normalize_github_domain(poll_params.get("domain", self.github_domain))
        client_id = poll_params.get("client_id", _github_client_id(domain))

        url = f"https://{domain}/login/oauth/access_token"
        headers = {
            "Accept": "application/json",
            "User-Agent": COPILOT_USER_AGENT,
        }

        try:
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
                    if resp.status != 200:
                        text = await resp.text()
                        logger.warning(f"[copilot] poll device flow 非 200（按 pending 处理）: HTTP {resp.status} url={url} body={text[:300]}")
                        return {"status": "pending"}
                    result = await resp.json()
        except Exception as e:
            logger.warning(f"[copilot] poll device flow error: {type(e).__name__}: {e}")
            return {"status": "pending"}

        error = result.get("error", "")
        if error in ("authorization_pending", "slow_down"):
            return {"status": "pending"}
        if error in ("expired_token", "access_denied"):
            logger.warning(f"[copilot] poll device flow failed: {error} desc={result.get('error_description', '')}")
            return {"status": "error", "error": error}

        github_token = result.get("access_token", "")
        if not github_token:
            logger.warning(f"[copilot] poll device flow 响应无 access_token，keys={list(result.keys())}")
            return {"status": "error", "error": "no access_token in response"}
        logger.info(f"[copilot] poll device flow 拿到 GitHub OAuth token，开始换取用户信息/Copilot token domain={domain}")

        # 获取用户信息
        user_info = await self._fetch_github_user(github_token, domain)
        # 换取 Copilot token。GitHub OAuth 成功不代表账号有 Copilot 权限；
        # 确定性的认证/订阅错误应结束设备码流程，而非让扫描器永久重试。
        try:
            await self._exchange_copilot_token(github_token, domain)
        except HTTPException as e:
            if e.status_code != 404:
                raise
            detail = str(e.detail or "Copilot 凭证获取失败")
            logger.warning(f"[copilot] GitHub OAuth succeeded but Copilot token exchange failed: {detail}")
            return {
                "status": "error",
                "error": f"GitHub 授权已完成，但 Copilot 凭证获取失败：{detail}",
            }
        if not self.copilot_token:
            logger.warning("[copilot] Copilot token exchange 未取得 token，等待下次重试")
            return {"status": "pending"}
        # 获取动态 API endpoint
        await self._fetch_dynamic_endpoint(github_token, domain)

        self.github_token = github_token
        login = (user_info or {}).get("login") or "copilot-user"
        account_data = {
            "github_token": github_token,
            "user_info": user_info,
            "github_domain": domain,
            "account_id": login,
            "user_email": (user_info or {}).get("email") or "",
            "copilot_token": self.copilot_token,
            "copilot_token_expires_at": self.copilot_token_expires_at,
            "dynamic_api_base": self.dynamic_api_base,
        }
        logger.info(f"[copilot] poll device flow authorized: user={login}")
        return {"status": "authorized", "account_data": account_data}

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
                        self._last_fetch_models_error = f"GitHub token 无效，无法换取 Copilot token (GET {url} → HTTP 401)"
                        logger.error("[copilot] GitHub token invalid for copilot token exchange")
                        raise normalize_upstream_http_error(resp.status, "GitHub token 无效，无法换取 Copilot token", url=url, provider=self.PROVIDER_NAME)
                    elif resp.status == 403:
                        self._last_fetch_models_error = f"无 Copilot 订阅 (GET {url} → HTTP 403)"
                        logger.error("[copilot] no Copilot subscription")
                        raise normalize_upstream_http_error(resp.status, "无 Copilot 订阅", url=url, provider=self.PROVIDER_NAME)
                    else:
                        text = await resp.text()
                        self._last_fetch_models_error = f"GET {url} → HTTP {resp.status} {text[:200]}"
                        logger.error(f"[copilot] copilot token exchange failed: HTTP {resp.status} {text[:200]}")
        except HTTPException:
            raise
        except Exception as e:
            self._last_fetch_models_error = f"Copilot token exchange 失败: {format_aiohttp_error(e, url)}"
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
                        self._last_fetch_models_error = f"获取动态 API endpoint 失败: GET {url} → HTTP {resp.status}"
                        logger.warning(f"[copilot] fetch copilot_internal/user failed: HTTP {resp.status}")
        except Exception as e:
            self._last_fetch_models_error = f"获取动态 API endpoint 失败: {format_aiohttp_error(e, url)}"
            logger.warning(f"[copilot] fetch dynamic endpoint error: {e}")

    # ────────────── Token 刷新 ──────────────

    async def _ensure_copilot_token(self):
        """确保 Copilot token 有效，过期时自动用 GitHub token 刷新。"""
        now = time.time()
        if self.copilot_token and self.copilot_token_expires_at - now > TOKEN_REFRESH_BUFFER_SECONDS:
            return
        if not self.github_token:
            raise HTTPException(status_code=404, detail="Copilot 未授权：请先完成 OAuth 授权")
        await self._exchange_copilot_token(self.github_token, self.github_domain)
        if not self.copilot_token:
            raise HTTPException(status_code=404, detail="Copilot token 刷新失败")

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

    async def refresh_account_auth(self, account: dict, cfg: dict | None = None) -> dict:
        if account.get("github_token"):
            self.github_token = account["github_token"]
        elif account.get("password"):
            self.github_token = account["password"]
        if account.get("github_domain"):
            self.github_domain = account["github_domain"]
        await self._ensure_copilot_token()
        return {
            "password": self.github_token,
            "github_token": self.github_token,
            "github_domain": self.github_domain,
            "copilot_token_expires_at": self.copilot_token_expires_at,
            "dynamic_api_base": self.dynamic_api_base,
        }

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
        try:
            await self._ensure_copilot_token()
        except HTTPException as e:
            self._last_fetch_models_error = f"Copilot token 刷新失败: {e.detail}"
            raise
        except Exception as e:
            self._last_fetch_models_error = f"Copilot token 刷新失败: {format_aiohttp_error(e)}"
            raise
        api_base = self._get_api_base()
        url = f"{api_base}/models"
        headers = self._copilot_api_headers()

        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(url, headers=headers, proxy=self.proxy) as resp:
                    if resp.status != 200:
                        text = await resp.text()
                        err = f"GET {url} → HTTP {resp.status} {text[:200]}"
                        self._last_fetch_models_error = err
                        logger.warning(f"[copilot] fetch models failed: {err} proxy={self.proxy!r}")
                        return []
                    data = await resp.json()
        except Exception as e:
            err = format_aiohttp_error(e, url)
            self._last_fetch_models_error = err
            logger.warning(f"[copilot] fetch models error: {err} proxy={self.proxy!r}")
            return []

        payload = data if isinstance(data, dict) else {"data": data}

        # 打印响应结构摘要，避免上游 payload 过大刷爆日志
        try:
            if isinstance(data, dict):
                data_len = len(data.get("data") or []) if isinstance(data.get("data"), list) else 0
                logger.info(f"[copilot] fetch models raw payload summary: keys={list(data.keys())[:10]} data_len={data_len}")
            else:
                logger.info(f"[copilot] fetch models raw payload summary: type={type(data).__name__}")
        except Exception:
            pass

        def _looks_like_model_list(value) -> bool:
            if not isinstance(value, list):
                return False
            for entry in value:
                if isinstance(entry, str):
                    return True
                if isinstance(entry, dict) and any(entry.get(k) for k in ("id", "name", "model", "model_id")):
                    return True
            return False

        raw_models = None
        for key in ("data", "models", "items", "entries"):
            value = payload.get(key)
            if isinstance(value, list):
                raw_models = value
                break
        if raw_models is None and isinstance(data, list):
            raw_models = data
        if raw_models is None and isinstance(data, dict):
            # 某些上游可能返回嵌套结构，但没有标准字段；只兜底提取“看起来像模型列表”的 list
            for value in data.values():
                if _looks_like_model_list(value):
                    raw_models = value
                    break
        models = []
        for item in raw_models or []:
            if isinstance(item, str):
                item = {"id": item, "name": item}
            if not isinstance(item, dict):
                continue
            model_id = item.get("id") or item.get("name") or item.get("model") or item.get("model_id")
            if not model_id:
                continue
            policy = item.get("policy") if isinstance(item.get("policy"), dict) else {}
            supported_endpoints = item.get("supported_endpoints")
            is_chat_default = bool(item.get("is_chat_default"))
            is_chat_fallback = bool(item.get("is_chat_fallback"))
            if isinstance(supported_endpoints, list) and supported_endpoints and "/chat/completions" not in supported_endpoints:
                continue
            # fallback-only 是 Copilot 内部兜底模型，不适合作为用户手动选择模型导入。
            if is_chat_fallback and not is_chat_default:
                continue
            if str(policy.get("state") or "").lower() == "disabled" and not is_chat_default:
                continue
            models.append({
                "id": model_id,
                "name": item.get("name") or model_id,
                "owned_by": item.get("vendor", item.get("owned_by", "copilot")),
                "created": int(time.time()),
            })
            try:
                logger.debug(
                    f"[copilot] model entry: id={model_id!r} name={item.get('name')!r} "
                    f"vendor={item.get('vendor')!r} model_picker_enabled={item.get('model_picker_enabled')!r} "
                    f"policy_state={policy.get('state')!r} is_chat_default={item.get('is_chat_default')!r} "
                    f"is_chat_fallback={item.get('is_chat_fallback')!r} "
                    f"supported_endpoints={item.get('supported_endpoints')!r} preview={item.get('preview')!r}"
                )
            except Exception:
                pass
        if not models:
            # 上游实际返回了 200 + JSON，但解析后无可导入项（例如全部 disabled）。
            # 这是“上游无可用模型”，不是“上游请求失败”：
            # 不要写 _last_fetch_models_error，否则上层 fetch_provider_upstream_models 会误判成 502。
            logger.info(
                f"[copilot] fetch models: 上游返回 200 但无可导入模型（可能全部被过滤或上游列表为空），"
                f"raw_count={len(raw_models or [])}"
            )
        else:
            self._last_fetch_models_error = ""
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

    def _chat_url(self, kwargs: dict | None = None) -> str:
        api_base = self._get_api_base()
        return f"{api_base}/chat/completions"

    def _url(self, path: str) -> str:
        if path.startswith("http://") or path.startswith("https://"):
            return path
        api_base = self._get_api_base()
        return f"{api_base}/{path.lstrip('/')}"

    # ────────────── 模型 ID 规范化 ──────────────

    def _upstream_model_id(self, model_id: str) -> str:
        # /models 返回的 ID 是 Copilot chat/completions 接口的权威上游 ID。
        # 不再做 dash→dot 等二次规范化，避免把真实可用 ID 改成 model_not_supported。
        return model_id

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
                router_request_headers_callback=kwargs.get("router_request_headers_callback"),
                router_request_path_callback=kwargs.get("router_request_path_callback"),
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
                    pending_usage = merge_usage(pending_usage, usage)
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
        await self.record_router_request_path(self._chat_url(), kwargs)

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
                    raise normalize_upstream_http_error(response.status, text, url=self._chat_url(), provider=self.PROVIDER_NAME)
                try:
                    await self.on_response_headers(dict(response.headers), model_id, kwargs)
                except Exception as e:
                    await self.on_response_headers_failed(dict(response.headers), model_id, kwargs, e)
                body = self._parse_json_response(text)
                self._raise_upstream_error_from_body(body)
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
            accounts = provider_cfg.get("accounts") or []
            # 目标账号：优先按 self.username 精确匹配；否则 OAuth 带来的 login；再兜底首账号。
            login = (user_info or {}).get("login") if user_info else None
            target_username = self.username or login or (accounts[0].get("username") if accounts else "copilot-user")
            existing = next((a for a in accounts if a.get("username") == target_username), None)
            if existing is None and self.username:
                existing = next((a for a in accounts if a.get("username") == self.username), None)
            merged = dict(existing) if existing else {"switch": True}
            merged["username"] = login or merged.get("username") or target_username
            merged["password"] = github_token
            merged["github_token"] = github_token
            # 单账号窄写 + 广播（多账号渠道不会误写其它账号）。
            await config.CONFIG_STORE.upsert_provider_account_async("copilot", merged)
            try:
                import runtime_sync
                await runtime_sync.publish(
                    runtime_sync.EVENT_ACCOUNT,
                    f"copilot:{merged['username']}",
                    extra={"provider": "copilot", "username": merged["username"]},
                )
            except Exception:
                pass

            # 热更新运行池中匹配的实例（按 username 精确命中）。
            pool = ModelClientPool.get_provider_pool("copilot")
            if pool:
                for client in pool.clients:
                    if client.username not in (merged["username"], self.username):
                        continue
                    client.provider.github_token = github_token
                    client.auth_ok = True
                    client.auth_error = ""
            return True
        except Exception as e:
            logger.error(f"[copilot] persist credentials failed: {e}")
            return False
