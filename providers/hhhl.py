"""hhhl社区 OpenAI-compatible provider with dynamic public key refresh."""
import asyncio
import base64
import binascii
import json
import re
import time
from datetime import datetime
from typing import Any, AsyncGenerator

from fastapi import HTTPException
from loguru import logger

from providers.base import EmptyNonStreamResponseError, IncompleteStreamError
from usage_utils import merge_usage
from providers.custom import CustomProvider


DEFAULT_BASE_URL = "https://ai2.hhhl.cc"
DEFAULT_NOTES_URL = "https://dc.hhhl.cc/api/users/notes"
DEFAULT_NOTES_BEARER = "Snuw20Q0RAJ7UHee"
DEFAULT_NOTES_USER_ID = "amkmz9pb9u"
DEFAULT_INVALID_ROOM_MARKER = "/chat/room/amlc1bekzi"
DEFAULT_USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/149.0.0.0 Safari/537.36"
KEY_PATTERN = re.compile(r"sk-[A-Za-z0-9_-]{20,}")


def default_hhhl_config() -> dict:
    return {
        "enabled": True,
        "type": "builtin",
        "remark": "hhhl社区",
        "protocol": "openai",
        "base_url": DEFAULT_BASE_URL,
        "chat_path": "",
        "models_path": "/v1/models",
        "supports_stream": True,
        "auto_update_models": True,
        "timeout": 600,
        "account_priority": 0,
        "account_weight": 1,
        "health_check": {"enabled": True, "interval_minutes": 5, "test_model": ""},
        "balance": {"enabled": False, "url": "", "method": "GET", "response_path": "balance", "min_balance": 0, "check_interval_minutes": 30},
        "client_preset": "none",
        "rate_limit": {"status_codes": [401, 429], "cooldown_seconds": 86400, "exception_cooldown_seconds": 86400, "rpm_per_account": 0, "tpm_per_account": 0, "tpm_per_model": 0, "concurrent_per_account": 0},
        "hhhl_key_refresh": {
            "notes_url": DEFAULT_NOTES_URL,
            "notes_bearer": DEFAULT_NOTES_BEARER,
            "notes_user_id": DEFAULT_NOTES_USER_ID,
            "notes_limit": 10,
            "invalid_room_marker": DEFAULT_INVALID_ROOM_MARKER,
            "key_freeze_seconds": 86400,
        },
        "accounts": [],
    }


class HhhlProvider(CustomProvider):
    PROVIDER_NAME = "hhhl"
    SUPPORTS_MULTI_MESSAGES = True

    _refresh_lock = asyncio.Lock()
    _last_refresh_at: float = 0.0
    _last_refresh_key: str | None = None
    _last_refresh_found: bool = False
    _min_refresh_interval_seconds = 60

    def __init__(self, username: str, password: str, proxy: str = None, **kwargs):
        kwargs.setdefault("protocol", "openai")
        kwargs.setdefault("base_url", DEFAULT_BASE_URL)
        kwargs.setdefault("models_path", "/v1/models")
        kwargs.setdefault("supports_stream", True)
        super().__init__(username, password, proxy, **kwargs)
        self.PROVIDER_NAME = "hhhl"
        self._key_invalid = False
        self.update_key_refresh_config(kwargs.get("hhhl_key_refresh") or {})

    def update_key_refresh_config(self, refresh_cfg: dict | None) -> None:
        cfg = refresh_cfg or {}
        self.hhhl_key_refresh = dict(cfg)
        self.notes_url = (cfg.get("notes_url") or DEFAULT_NOTES_URL).strip()
        self.notes_bearer = (cfg.get("notes_bearer") or DEFAULT_NOTES_BEARER).strip()
        self.notes_user_id = (cfg.get("notes_user_id") or DEFAULT_NOTES_USER_ID).strip()
        try:
            self.notes_limit = max(1, int(cfg.get("notes_limit") or 10))
        except (TypeError, ValueError):
            self.notes_limit = 10
        self.invalid_room_marker = (cfg.get("invalid_room_marker") or DEFAULT_INVALID_ROOM_MARKER).strip()
        try:
            self.key_freeze_seconds = max(60, int(cfg.get("key_freeze_seconds") or 86400))
        except (TypeError, ValueError):
            self.key_freeze_seconds = 86400

    async def check_auth(self) -> bool:
        force = self._key_invalid or not bool(self.api_key)
        try:
            await self.refresh_api_key(force=force)
        except Exception as e:
            logger.warning(f"[hhhl] refresh key during check_auth failed: {type(e).__name__}: {e}")
        return self.is_init() and not self._key_invalid

    async def refresh_api_key(self, force: bool = False) -> str | None:
        async with self._refresh_lock:
            now = time.time()
            if not force and now - self.__class__._last_refresh_at < self._min_refresh_interval_seconds:
                if self.__class__._last_refresh_found and self.__class__._last_refresh_key:
                    await self._save_new_key(self.__class__._last_refresh_key)
                    return self.__class__._last_refresh_key
                return None

            key = await self._fetch_latest_key()
            self.__class__._last_refresh_at = now
            self.__class__._last_refresh_found = bool(key)
            self.__class__._last_refresh_key = key
            if not key:
                return None
            await self._save_new_key(key)
            return key

    async def _fetch_latest_key(self) -> str | None:
        if not self.notes_url:
            return None
        payload = {
            "userId": self.notes_user_id,
            "withRenotes": False,
            "withReplies": False,
            "withChannelNotes": False,
            "withFiles": False,
            "limit": self.notes_limit,
            "allowPartial": True,
        }
        headers = {
            "Authorization": f"Bearer {self.notes_bearer}",
            "User-Agent": DEFAULT_USER_AGENT,
            "Referer": "https://dc.hhhl.cc/",
            "Content-Type": "application/json",
        }
        async with self._make_session() as session:
            async with session.post(self.notes_url, headers=headers, json=payload, proxy=self.proxy) as response:
                text = await response.text()
                if response.status != 200:
                    logger.warning(f"[hhhl] fetch notes failed: HTTP {response.status}, body_len={len(text)}")
                    return None
                try:
                    data = json.loads(text)
                except (json.JSONDecodeError, ValueError):
                    logger.warning(f"[hhhl] fetch notes returned non JSON: body_len={len(text)}")
                    return None
        key = self._extract_latest_key(data)
        if key:
            logger.info(f"[hhhl] fetched latest api key: {self._mask_key(key)}")
        return key

    @classmethod
    def _extract_latest_key(cls, notes_payload: Any) -> str | None:
        notes = cls._normalize_notes(notes_payload)
        notes = sorted(notes, key=cls._note_timestamp, reverse=True)
        seen: set[str] = set()
        for note in notes:
            text = cls._note_text(note)
            for key in KEY_PATTERN.findall(text):
                if key in seen:
                    continue
                seen.add(key)
                return key
        return None

    @staticmethod
    def _normalize_notes(notes_payload: Any) -> list:
        if isinstance(notes_payload, list):
            return notes_payload
        if isinstance(notes_payload, dict):
            for key in ("data", "notes", "items"):
                value = notes_payload.get(key)
                if isinstance(value, list):
                    return value
        return []

    @staticmethod
    def _note_timestamp(note: Any) -> float:
        if not isinstance(note, dict):
            return 0.0
        raw = note.get("createdAt") or note.get("created_at") or note.get("created") or ""
        if isinstance(raw, (int, float)):
            return float(raw)
        if isinstance(raw, str) and raw:
            try:
                return datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()
            except ValueError:
                return 0.0
        return 0.0

    @classmethod
    def _note_text(cls, note: Any) -> str:
        if not isinstance(note, dict):
            return str(note or "")
        parts = []
        for key in ("text", "content", "cw"):
            value = note.get(key)
            if value:
                parts.append(str(value))
        renote = note.get("renote")
        if isinstance(renote, dict):
            renote_text = cls._note_text(renote)
            if renote_text:
                parts.append(renote_text)
        for decoded in cls._decoded_base64_fragments(parts):
            parts.append(decoded)
        return "\n".join(parts)

    @staticmethod
    def _decoded_base64_fragments(parts: list[str]) -> list[str]:
        decoded_parts = []
        for text in parts:
            for fragment in re.findall(r"[A-Za-z0-9+/=]{20,}", str(text or "")):
                try:
                    decoded = base64.b64decode(fragment, validate=True).decode("utf-8", errors="ignore")
                except (binascii.Error, ValueError, UnicodeError):
                    continue
                if decoded:
                    decoded_parts.append(decoded)
        return decoded_parts

    async def _save_new_key(self, new_key: str) -> bool:
        if not new_key:
            return False
        changed = new_key != self.api_key
        if not changed:
            return False

        try:
            import config
            from rate_limiter import ModelClientPool

            try:
                provider_cfg = await config.CONFIG_STORE.read_provider_async("hhhl")
            except Exception:
                provider_cfg = default_hhhl_config()
            accounts = provider_cfg.setdefault("accounts", [])
            provider_cfg["api_key"] = new_key
            provider_cfg["key"] = new_key
            for acc in accounts:
                if not isinstance(acc, dict):
                    continue
                acc["password"] = new_key
                acc["api_key"] = new_key
            await config.CONFIG_STORE.write_provider_async("hhhl", provider_cfg)
            await config.Config.reload_async()

            pool = ModelClientPool.get_provider_pool("hhhl")
            if pool:
                for client in pool.clients:
                    client.provider.api_key = new_key
                    client.provider.password = new_key
                    if hasattr(client.provider, "_key_invalid"):
                        client.provider._key_invalid = False
                    client.auth_ok = True
                    client.auth_error = ""
                    pool.clear_account_cooldown(client.username)
            self.api_key = new_key
            self.password = new_key
            self._key_invalid = False
            logger.info(f"[hhhl] api key updated for all accounts: {self._mask_key(new_key)}")
            return True
        except Exception as e:
            logger.warning(f"[hhhl] save refreshed api key failed: {type(e).__name__}: {e}")
            return False

    @staticmethod
    def _mask_key(value: str) -> str:
        text = str(value or "")
        if len(text) <= 10:
            return "*" * len(text)
        return f"{text[:5]}...{text[-4:]}"

    def _is_invalid_key_response(self, status: int | None, text: str) -> bool:
        body = str(text or "")
        if self.invalid_room_marker and self.invalid_room_marker in body:
            return True
        lower = body.lower()
        status_is_auth = status is None or int(status or 0) == 401
        if status_is_auth and "invalid_api_key" in lower:
            return True
        try:
            data = json.loads(body)
        except (json.JSONDecodeError, ValueError, TypeError):
            return False
        if not status_is_auth:
            return False
        error = data.get("error") if isinstance(data, dict) else None
        candidates = [data] if isinstance(data, dict) else []
        if isinstance(error, dict):
            candidates.append(error)
        for item in candidates:
            joined = " ".join(str(item.get(k) or "") for k in ("message", "type", "code", "limit_type")).lower()
            if "invalid_api_key" in joined or "invalid api key" in joined:
                return True
        return False

    async def _handle_invalid_key(self, reason: str) -> None:
        self._key_invalid = True
        self._freeze_all_accounts(reason)
        await self.refresh_api_key(force=True)

    def _freeze_all_accounts(self, reason: str) -> None:
        try:
            from rate_limiter import ModelClientPool
            pool = ModelClientPool.get_provider_pool("hhhl")
            if not pool:
                return
            for client in pool.clients:
                if hasattr(client.provider, "_key_invalid"):
                    client.provider._key_invalid = True
                client.auth_ok = False
                client.auth_error = reason
                pool.mark_account_cooldown(client.username, self.key_freeze_seconds, reason)
        except Exception as e:
            logger.warning(f"[hhhl] freeze accounts failed: {type(e).__name__}: {e}")

    async def _do_non_stream_chat(self, model_id: str, messages: list[dict], **kwargs) -> dict:
        if self.protocol != "openai":
            return await super()._do_non_stream_chat(model_id, messages, **kwargs)

        data = self._build_openai_payload(model_id, messages, False, **kwargs)
        self._validate_final_payload_context(model_id, data, kwargs)
        await self.record_router_request_body(data, kwargs)
        async with self._make_session() as session:
            async with session.post(self._chat_url(), headers=self._headers(), json=data, proxy=self.proxy) as response:
                headers_with_status = dict(response.headers)
                headers_with_status[":status"] = str(response.status)
                await self.record_response_headers(headers_with_status, kwargs)
                text = await response.text()
                await self.record_router_response_body(text, kwargs)
                if self._is_invalid_key_response(response.status, text):
                    await self._handle_invalid_key("hhhl invalid api key")
                    raise HTTPException(status_code=401, detail="hhhl invalid api key")
                if response.status != 200:
                    raise HTTPException(status_code=response.status, detail=text)
                try:
                    await self.on_response_headers(dict(response.headers), model_id, kwargs)
                except Exception as e:
                    await self.on_response_headers_failed(dict(response.headers), model_id, kwargs, e)
                body = self._parse_json_response(text)
                if isinstance(body, dict) and body.get("error"):
                    error_text = json.dumps(body.get("error"), ensure_ascii=False)
                    if self._is_invalid_key_response(response.status, error_text):
                        await self._handle_invalid_key("hhhl invalid api key")
                        raise HTTPException(status_code=401, detail="hhhl invalid api key")
                    self._raise_upstream_error(body["error"])
                if self._is_empty_non_stream_response(body):
                    raise EmptyNonStreamResponseError("upstream returned stop response with empty output")
                return body

    async def _do_stream_chat(self, model_id: str, messages: list[dict], **kwargs) -> AsyncGenerator[dict, None]:
        if self.protocol != "openai":
            async for chunk in super()._do_stream_chat(model_id, messages, **kwargs):
                yield chunk
            return

        if not self.supports_stream:
            result = await self._do_non_stream_chat(model_id, messages, **kwargs)
            message = (result.get("choices") or [{}])[0].get("message", {})
            yield {"content": message.get("content", ""), "thinking": message.get("reasoning_content", ""), "tool_calls": message.get("tool_calls", [])}
            return

        data = self._build_openai_payload(model_id, messages, True, **kwargs)
        self._validate_final_payload_context(model_id, data, kwargs)
        await self.record_router_request_body(data, kwargs)
        completed = False
        has_output = False
        pending_usage = None
        finish_reason = None

        def _completion_tokens(usage: dict | None) -> int:
            if not isinstance(usage, dict):
                return 0
            for key in ("completion_tokens", "output_tokens"):
                value = usage.get(key)
                if value is None:
                    continue
                try:
                    return int(value or 0)
                except (TypeError, ValueError):
                    return 0
            return 0

        def _finish_reason(event_str: str) -> str | None:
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
                            return str(reason)
            except (AttributeError, json.JSONDecodeError, ValueError):
                return None
            return None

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
                "POST", self._chat_url(), self._headers(), json=data,
                on_headers=_on_headers,
                response_headers_callback=kwargs.get("response_headers_callback"),
                router_request_headers_callback=kwargs.get("router_request_headers_callback"),
                router_response_body_callback=kwargs.get("router_response_body_callback"),
            ):
                if self.is_sse_comment_only(event):
                    continue
                if self._is_invalid_key_response(None, event):
                    await self._handle_invalid_key("hhhl invalid api key")
                    raise HTTPException(status_code=401, detail="hhhl invalid api key")
                self._check_openai_sse_error(event)
                reason = _finish_reason(event)
                if reason:
                    finish_reason = reason
                if self.openai_sse_completed(event):
                    completed = True
                content, thinking, tool_calls = self.parse_sse_data(event)
                if content or thinking or tool_calls:
                    has_output = True
                    yield {"content": content, "thinking": thinking, "tool_calls": tool_calls}
                usage = self.parse_sse_usage(event)
                if usage:
                    pending_usage = merge_usage(pending_usage, usage)
        except HTTPException as e:
            if self._is_invalid_key_response(e.status_code, str(e.detail)):
                await self._handle_invalid_key("hhhl invalid api key")
                raise HTTPException(status_code=401, detail="hhhl invalid api key") from e
            raise

        if kwargs.get("stream_incomplete_error_enabled", True):
            if not completed:
                raise IncompleteStreamError("upstream stream ended before [DONE] or finish_reason")
            if not has_output and finish_reason == "stop" and _completion_tokens(pending_usage) <= 0:
                raise IncompleteStreamError("upstream stream completed with empty output and zero completion tokens")
        if pending_usage:
            yield {"content": "", "thinking": "", "tool_calls": [], "usage": pending_usage}
