"""OpenAI Codex provider with OAuth Device Flow authentication.

Auth flow (参照 cc-switch/codex_oauth_auth.rs):
  1. POST auth.openai.com/api/accounts/deviceauth/usercode → device_auth_id + user_code
  2. User enters user_code at auth.openai.com/codex/device
  3. Poll POST auth.openai.com/api/accounts/deviceauth/token → authorization_code + code_verifier
  4. POST auth.openai.com/oauth/token (form-urlencoded) → access_token + refresh_token
  5. Refresh: POST auth.openai.com/oauth/token (grant_type=refresh_token)
"""

import asyncio
import base64
import json
import time
from typing import AsyncGenerator

import aiohttp
from fastapi import HTTPException
from loguru import logger

from providers.base import IncompleteStreamError
from providers.custom import CustomProvider

# ──────────────────────────── 常量 ────────────────────────────
CODEX_CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"
DEVICE_AUTH_USERCODE_URL = "https://auth.openai.com/api/accounts/deviceauth/usercode"
DEVICE_AUTH_TOKEN_URL = "https://auth.openai.com/api/accounts/deviceauth/token"
OAUTH_TOKEN_URL = "https://auth.openai.com/oauth/token"
DEVICE_VERIFICATION_URL = "https://auth.openai.com/codex/device"
DEVICE_REDIRECT_URI = "https://auth.openai.com/deviceauth/callback"

CODEX_BASE_URL = "https://chatgpt.com/backend-api/codex"
CODEX_USER_AGENT = "cc-switch-codex-oauth"

TOKEN_REFRESH_BUFFER_MS = 60000  # 60 秒
DEFAULT_EXPIRES_IN = 3600  # 1 小时


def _decode_jwt_claims(token: str) -> dict:
    """从 JWT 中提取 claims（不做签名验证）。"""
    try:
        parts = token.split(".")
        if len(parts) < 2:
            return {}
        payload = parts[1]
        # 补齐 base64 padding
        padding = 4 - len(payload) % 4
        if padding != 4:
            payload += "=" * padding
        decoded = base64.urlsafe_b64decode(payload)
        return json.loads(decoded)
    except Exception:
        return {}


def _extract_account_id(claims: dict) -> str:
    """从 JWT claims 中提取 chatgpt_account_id。"""
    # 直接在顶层
    account_id = claims.get("chatgpt_account_id")
    if account_id:
        return str(account_id)
    # 在 https://api.openai.com/auth 命名空间下
    auth_ns = claims.get("https://api.openai.com/auth", {})
    if isinstance(auth_ns, dict):
        account_id = auth_ns.get("chatgpt_account_id")
        if account_id:
            return str(account_id)
    # 在 organizations 数组中
    orgs = claims.get("organizations")
    if isinstance(orgs, list) and orgs:
        org_id = (orgs[0] or {}).get("id")
        if org_id:
            return str(org_id)
    return ""


# ──────────────────────────── 默认配置 ────────────────────────────
def default_codex_config() -> dict:
    return {
        "enabled": True,
        "type": "builtin",
        "remark": "OpenAI Codex (ChatGPT)",
        "protocol": "responses",
        "base_url": CODEX_BASE_URL,
        "chat_path": "/responses",
        "supports_stream": True,
        "auto_update_models": False,
        "timeout": 300,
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
class CodexProvider(CustomProvider):
    PROVIDER_NAME = "codex"
    SUPPORTS_MULTI_MESSAGES = True

    def __init__(self, username: str, password: str, proxy: str = None, **kwargs):
        kwargs.setdefault("protocol", "responses")
        kwargs.setdefault("base_url", CODEX_BASE_URL)
        kwargs.setdefault("chat_path", "/responses")
        super().__init__(username, password, proxy, **kwargs)

        # OAuth tokens
        self.refresh_token = kwargs.get("refresh_token") or ""
        self.access_token = ""
        self.access_token_expires_at_ms = 0
        self.account_id = kwargs.get("account_id") or ""

        # 从 password 中恢复 refresh_token（如果配置里没单独存）
        if not self.refresh_token and password:
            self.refresh_token = password

        # OAuth device flow 进行中的状态（类级别共享）
        if not hasattr(CodexProvider, "_pending_device_auth"):
            CodexProvider._pending_device_auth: dict = {}
        if not hasattr(CodexProvider, "_device_auth_lock"):
            CodexProvider._device_auth_lock = asyncio.Lock()

    def is_init(self) -> bool:
        return bool(self.refresh_token)

    # ────────────── OAuth Device Flow ──────────────

    async def start_device_flow(self) -> dict:
        """启动 OAuth device flow，返回 {device_auth_id, user_code, verification_uri, expires_in}。"""
        async with self._device_auth_lock:
            if self._pending_device_auth.get("status") == "pending":
                return self._pending_device_auth

            headers = {
                "Content-Type": "application/json",
                "User-Agent": CODEX_USER_AGENT,
            }
            body = {"client_id": CODEX_CLIENT_ID}

            async with aiohttp.ClientSession() as session:
                async with session.post(DEVICE_AUTH_USERCODE_URL, headers=headers, json=body, proxy=self.proxy) as resp:
                    if resp.status != 200:
                        text = await resp.text()
                        raise HTTPException(status_code=502, detail=f"OpenAI device code 请求失败: HTTP {resp.status} {text[:200]}")
                    result = await resp.json()

            device_auth_id = result.get("device_auth_id", "")
            user_code = result.get("user_code", "")
            interval_raw = result.get("interval", 5)
            try:
                interval = max(int(interval_raw), 1) + 3  # 加安全边距
            except (TypeError, ValueError):
                interval = 8
            expires_in = result.get("expires_in") or 900

            self._pending_device_auth = {
                "status": "pending",
                "device_auth_id": device_auth_id,
                "user_code": user_code,
                "verification_uri": DEVICE_VERIFICATION_URL,
                "expires_in": expires_in,
                "interval": interval,
                "started_at": time.time(),
            }

            # 后台轮询
            asyncio.create_task(self._poll_device_flow(device_auth_id, user_code, interval, expires_in))

            return {
                "device_auth_id": device_auth_id,
                "user_code": user_code,
                "verification_uri": DEVICE_VERIFICATION_URL,
                "expires_in": expires_in,
            }

    async def _poll_device_flow(self, device_auth_id: str, user_code: str, interval: int, expires_in: int):
        """后台轮询 device flow。"""
        deadline = time.time() + expires_in

        try:
            while time.time() < deadline:
                await asyncio.sleep(interval)
                headers = {
                    "Content-Type": "application/json",
                    "User-Agent": CODEX_USER_AGENT,
                }
                body = {"device_auth_id": device_auth_id, "user_code": user_code}

                async with aiohttp.ClientSession() as session:
                    async with session.post(DEVICE_AUTH_TOKEN_URL, headers=headers, json=body, proxy=self.proxy) as resp:
                        if resp.status == 403 or resp.status == 404:
                            # 等待用户授权
                            continue
                        if resp.status == 410:
                            # 过期
                            self._pending_device_auth["status"] = "expired"
                            logger.warning("[codex] device flow expired (410 Gone)")
                            return
                        if resp.status != 200:
                            text = await resp.text()
                            logger.warning(f"[codex] device flow poll failed: HTTP {resp.status} {text[:200]}")
                            continue
                        result = await resp.json()

                authorization_code = result.get("authorization_code", "")
                code_verifier = result.get("code_verifier", "")
                if not authorization_code or not code_verifier:
                    continue

                # 用 authorization_code 换取 tokens
                token_result = await self._exchange_token(authorization_code, code_verifier)
                if token_result:
                    self._pending_device_auth["status"] = "authorized"
                    self._pending_device_auth["account_id"] = self.account_id
                    self._pending_device_auth["email"] = token_result.get("email", "")
                    logger.info(f"[codex] device flow authorized: account_id={self.account_id}")
                else:
                    self._pending_device_auth["status"] = "error"
                    self._pending_device_auth["error"] = "token exchange failed"
                return

            # 超时
            self._pending_device_auth["status"] = "expired"
            logger.warning("[codex] device flow expired (timeout)")
        except Exception as e:
            self._pending_device_auth["status"] = "error"
            self._pending_device_auth["error"] = str(e)
            logger.error(f"[codex] device flow polling error: {e}")

    async def _exchange_token(self, authorization_code: str, code_verifier: str) -> dict | None:
        """用 authorization_code + code_verifier 换取 access_token + refresh_token。"""
        headers = {
            "Content-Type": "application/x-www-form-urlencoded",
            "User-Agent": CODEX_USER_AGENT,
        }
        data = {
            "grant_type": "authorization_code",
            "code": authorization_code,
            "redirect_uri": DEVICE_REDIRECT_URI,
            "client_id": CODEX_CLIENT_ID,
            "code_verifier": code_verifier,
        }

        try:
            async with aiohttp.ClientSession() as session:
                async with session.post(OAUTH_TOKEN_URL, headers=headers, data=data, proxy=self.proxy) as resp:
                    if resp.status != 200:
                        text = await resp.text()
                        logger.error(f"[codex] token exchange failed: HTTP {resp.status} {text[:200]}")
                        return None
                    result = await resp.json()

            access_token = result.get("access_token", "")
            refresh_token = result.get("refresh_token", "")
            id_token = result.get("id_token", "")
            expires_in = result.get("expires_in") or DEFAULT_EXPIRES_IN

            if not access_token:
                logger.error("[codex] token exchange: no access_token in response")
                return None

            self.access_token = access_token
            self.access_token_expires_at_ms = int((time.time() + expires_in) * 1000)

            if refresh_token:
                self.refresh_token = refresh_token

            # 从 JWT 提取 account_id
            email = ""
            claims = _decode_jwt_claims(id_token) if id_token else {}
            if not claims:
                claims = _decode_jwt_claims(access_token)
            if claims:
                self.account_id = _extract_account_id(claims)
                email = claims.get("email", "")

            # 持久化 refresh_token
            await self._persist_refresh_token()

            return {"email": email}
        except Exception as e:
            logger.error(f"[codex] token exchange error: {e}")
            return None

    async def _refresh_access_token(self):
        """用 refresh_token 刷新 access_token。"""
        if not self.refresh_token:
            raise HTTPException(status_code=401, detail="Codex 未授权：请先完成 OAuth 授权")

        headers = {
            "Content-Type": "application/x-www-form-urlencoded",
            "User-Agent": CODEX_USER_AGENT,
        }
        data = {
            "grant_type": "refresh_token",
            "refresh_token": self.refresh_token,
            "client_id": CODEX_CLIENT_ID,
            "scope": "openid profile email",
        }

        try:
            async with aiohttp.ClientSession() as session:
                async with session.post(OAUTH_TOKEN_URL, headers=headers, data=data, proxy=self.proxy) as resp:
                    if resp.status in (401, 403):
                        logger.error("[codex] refresh token invalid")
                        raise HTTPException(status_code=401, detail="Codex refresh token 已失效，请重新授权")
                    if resp.status != 200:
                        text = await resp.text()
                        logger.error(f"[codex] refresh failed: HTTP {resp.status} {text[:200]}")
                        raise HTTPException(status_code=502, detail=f"Codex token 刷新失败: HTTP {resp.status}")
                    result = await resp.json()

            access_token = result.get("access_token", "")
            new_refresh_token = result.get("refresh_token", "")
            id_token = result.get("id_token", "")
            expires_in = result.get("expires_in") or DEFAULT_EXPIRES_IN

            if not access_token:
                raise HTTPException(status_code=502, detail="Codex token 刷新：响应中无 access_token")

            self.access_token = access_token
            self.access_token_expires_at_ms = int((time.time() + expires_in) * 1000)

            # refresh token rotation
            if new_refresh_token and new_refresh_token != self.refresh_token:
                self.refresh_token = new_refresh_token
                await self._persist_refresh_token()

            # 更新 account_id
            if id_token:
                claims = _decode_jwt_claims(id_token)
                if claims:
                    new_account_id = _extract_account_id(claims)
                    if new_account_id:
                        self.account_id = new_account_id

            logger.debug("[codex] access_token refreshed")
        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"[codex] refresh error: {e}")
            raise HTTPException(status_code=502, detail=f"Codex token 刷新异常: {e}")

    async def _ensure_access_token(self):
        """确保 access_token 有效。"""
        now_ms = time.time() * 1000
        if self.access_token and self.access_token_expires_at_ms - now_ms > TOKEN_REFRESH_BUFFER_MS:
            return
        await self._refresh_access_token()

    async def _persist_refresh_token(self):
        """将 refresh_token 持久化到数据库配置。"""
        try:
            import config
            from rate_limiter import ModelClientPool

            provider_cfg = await config.CONFIG_STORE.read_provider_async("codex")
            if not provider_cfg:
                provider_cfg = default_codex_config()
            accounts = provider_cfg.setdefault("accounts", [])
            if accounts:
                accounts[0]["password"] = self.refresh_token
                accounts[0]["refresh_token"] = self.refresh_token
                accounts[0]["account_id"] = self.account_id
            else:
                accounts.append({
                    "username": self.account_id or "codex-user",
                    "password": self.refresh_token,
                    "refresh_token": self.refresh_token,
                    "account_id": self.account_id,
                    "switch": True,
                })
            await config.CONFIG_STORE.write_provider_async("codex", provider_cfg)
            await config.Config.reload_async()

            # 热更新运行池
            pool = ModelClientPool.get_provider_pool("codex")
            if pool:
                for client in pool.clients:
                    provider = client.provider
                    if isinstance(provider, CodexProvider):
                        provider.refresh_token = self.refresh_token
                        provider.account_id = self.account_id
                    client.auth_ok = True
                    client.auth_error = ""
        except Exception as e:
            logger.error(f"[codex] persist refresh_token failed: {e}")

    # ────────────── 认证 ──────────────

    async def init_auth(self, is_check: bool = False) -> bool:
        if not self.refresh_token:
            return False
        try:
            await self._ensure_access_token()
            return bool(self.access_token)
        except Exception as e:
            logger.error(f"[codex] init_auth failed: {e}")
            return False

    async def check_auth(self) -> bool:
        if not self.refresh_token:
            return False
        try:
            await self._ensure_access_token()
            return bool(self.access_token)
        except Exception:
            return False

    # ────────────── 请求头 ──────────────

    def _codex_api_headers(self) -> dict:
        headers = {
            "Authorization": f"Bearer {self.access_token}",
            "Content-Type": "application/json",
            "originator": "Codex Desktop",
            "User-Agent": "Codex Desktop/0.137.0-alpha.4 (Windows 10.0.26200; x86_64) unknown (Codex Desktop; 26.602.40724)",
        }
        if self.account_id:
            headers["ChatGPT-Account-Id"] = self.account_id
        return headers

    def _headers(self, endpoint=None, apply_preset=True, kwargs=None):
        """覆写 _headers，注入 Codex 专属请求头。"""
        base = super()._headers(endpoint, apply_preset=False, kwargs=kwargs)
        base.update(self._codex_api_headers())
        return base

    def _chat_url(self) -> str:
        if self.chat_path:
            return self._url(self.chat_path)
        return f"{CODEX_BASE_URL}/responses"

    # ────────────── 模型列表 ──────────────

    async def fetch_upstream_model_list(self) -> list[dict]:
        """Codex 不支持外部模型列表拉取。"""
        return []

    # ────────────── 流式聊天 ──────────────

    async def _do_stream_chat(self, model_id: str, messages: list[dict], **kwargs) -> AsyncGenerator[dict, None]:
        await self._ensure_access_token()

        data = self._build_protocol_payload("responses", model_id, messages, True, **kwargs)
        self._validate_final_payload_context(model_id, data, kwargs)
        await self.record_router_request_body(data, kwargs)
        completed = False
        has_output = False
        pending_usage = None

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
                self._check_responses_sse_error(event)
                if self.responses_sse_completed(event):
                    completed = True
                content, thinking, tool_calls = self._parse_responses_sse(event)
                if content or thinking or tool_calls:
                    has_output = True
                    yield {"content": content, "thinking": thinking, "tool_calls": tool_calls}
                usage = self._parse_responses_usage(event)
                if usage:
                    pending_usage = usage
        except HTTPException:
            raise

        if kwargs.get("stream_incomplete_error_enabled", True):
            if not completed and not has_output:
                raise IncompleteStreamError("upstream stream ended without completion signal")
        if pending_usage:
            yield {"content": "", "thinking": "", "tool_calls": [], "usage": pending_usage}

    # ────────────── 非流式聊天 ──────────────

    async def _do_non_stream_chat(self, model_id: str, messages: list[dict], **kwargs) -> dict:
        await self._ensure_access_token()

        data = self._build_protocol_payload("responses", model_id, messages, False, **kwargs)
        self._validate_final_payload_context(model_id, data, kwargs)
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

    # ────────────── Responses SSE 解析辅助 ──────────────

    @staticmethod
    def _check_responses_sse_error(event_str: str) -> None:
        """检查 Responses API SSE 中的错误。"""
        for line in event_str.strip().split("\n"):
            if not line.startswith("data:"):
                continue
            line_data = line[5:].strip()
            if not line_data or line_data == "[DONE]":
                continue
            try:
                obj = json.loads(line_data)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict) and obj.get("type") == "error":
                error = obj.get("error", {})
                raise HTTPException(
                    status_code=error.get("code", 502),
                    detail=json.dumps(error, ensure_ascii=False) if isinstance(error, dict) else str(error),
                )

    @staticmethod
    def responses_sse_completed(event_str: str) -> bool:
        """检查 Responses API 流是否完成。"""
        for line in event_str.strip().split("\n"):
            if not line.startswith("data:"):
                continue
            line_data = line[5:].strip()
            if not line_data:
                continue
            if line_data == "[DONE]":
                return True
            try:
                obj = json.loads(line_data)
                if isinstance(obj, dict) and obj.get("type") == "response.completed":
                    return True
            except json.JSONDecodeError:
                continue
        return False

    def _parse_responses_sse(self, event_str: str) -> tuple[str, str, list]:
        """解析 Responses API SSE 事件，返回 (content, thinking, tool_calls)。"""
        content = ""
        thinking = ""
        tool_calls = []

        for line in event_str.strip().split("\n"):
            if not line.startswith("data:"):
                continue
            line_data = line[5:].strip()
            if not line_data or line_data == "[DONE]":
                continue
            try:
                obj = json.loads(line_data)
            except json.JSONDecodeError:
                continue
            if not isinstance(obj, dict):
                continue

            event_type = obj.get("type", "")

            # text delta
            if event_type == "response.output_text.delta":
                content += obj.get("delta", "")
            # reasoning summary delta
            elif event_type == "response.reasoning_summary_text.delta":
                thinking += obj.get("delta", "")
            # reasoning text delta
            elif event_type == "response.reasoning_text.delta":
                thinking += obj.get("delta", "")
            # function call
            elif event_type == "response.output_item.done":
                item = obj.get("item", {})
                if item.get("type") == "function_call":
                    tool_calls.append({
                        "id": item.get("call_id", ""),
                        "type": "function",
                        "function": {
                            "name": item.get("name", ""),
                            "arguments": item.get("arguments", ""),
                        },
                    })

        return content, thinking, tool_calls

    @staticmethod
    def _parse_responses_usage(event_str: str) -> dict | None:
        """从 Responses API SSE 事件中提取 usage。"""
        for line in event_str.strip().split("\n"):
            if not line.startswith("data:"):
                continue
            line_data = line[5:].strip()
            if not line_data or line_data == "[DONE]":
                continue
            try:
                obj = json.loads(line_data)
            except json.JSONDecodeError:
                continue
            if not isinstance(obj, dict):
                continue
            if obj.get("type") == "response.completed":
                response = obj.get("response", {})
                usage = response.get("usage")
                if usage:
                    # 转为 OpenAI 格式 usage
                    input_tokens = usage.get("input_tokens", 0)
                    output_tokens = usage.get("output_tokens", 0)
                    return {
                        "prompt_tokens": input_tokens,
                        "completion_tokens": output_tokens,
                        "total_tokens": input_tokens + output_tokens,
                        "input_tokens": input_tokens,
                        "output_tokens": output_tokens,
                    }
        return None
