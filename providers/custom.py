"""Custom OpenAI / Anthropic-compatible provider."""
import json
import time
import uuid
from datetime import datetime, timezone
from copy import deepcopy
from typing import AsyncGenerator
from urllib.parse import urljoin

import aiohttp
from fastapi import HTTPException
from loguru import logger

from message_utils import (
    generate_completion_id,
    openai_messages_to_anthropic_messages,
    openai_messages_to_responses_payload,
    normalize_responses_tools,
    normalize_responses_input,
    responses_to_openai_response,
    responses_usage_to_openai_usage,
    iter_sse_payloads,
    _merge_tool_calls,
    sanitize_anthropic_request_body,
    normalize_anthropic_sse_event,
    coerce_anthropic_system,
)
from providers.base import BaseProvider, make_insecure_connector, format_aiohttp_error, IncompleteStreamError, EmptyNonStreamResponseError, is_degraded_function_error, normalize_upstream_error_message
from usage_utils import estimate_usage, merge_usage
from providers.gemini_proto import (
    gemini_stream_url,
    gemini_nonstream_url,
    gemini_models_url,
    build_gemini_payload,
    parse_gemini_chunk,
    gemini_response_to_openai,
    normalize_gemini_models,
)
from config import Config
from channel import Channel, normalize_chat_protocols


def _resolve_header_template_sync(template_id: str) -> dict | None:
    """同步读 header 模板缓存。模板库由 admin 写入 app_config 后失效缓存。

    ModelClientPool 维护内存缓存（_header_templates），这里直接读同步视图，
    避免在 _headers() 这种同步方法里跑事件循环。缓存若未加载则返回 None（不覆盖）。
    """
    try:
        from rate_limiter import ModelClientPool
    except Exception:
        return None
    cache = getattr(ModelClientPool, "_header_templates", None)
    if not isinstance(cache, dict):
        return None
    return dict(cache.get(template_id) or {}) or None


def _render_header_template_value(value: object, kwargs: dict | None = None) -> str:
    text = "" if value is None else str(value)
    kwargs = kwargs or {}
    now = time.time()
    variables = {
        "uuid": str(uuid.uuid4()),
        "time": datetime.fromtimestamp(now, timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "timestamp": str(int(now)),
        "timestamp_ms": str(int(now * 1000)),
        "client_session_id": str(kwargs.get("client_session_id") or ""),
        "client_request_id": str(kwargs.get("client_request_id") or ""),
    }
    for name, rendered in variables.items():
        text = text.replace("{{" + name + "}}", rendered)
    return text


class CustomProvider(BaseProvider):
    """User-defined compatible provider."""

    PROVIDER_NAME = "custom"
    SUPPORTS_MULTI_MESSAGES = True
    is_custom_providers = True

    CLIENT_PRESETS: dict[str, dict[str, str]] = {
        "none": {},
        "claude-code": {
            "x-app": "cli",
            "User-Agent": "claude-cli/2.1.168 (external, cli)",
            "anthropic-beta": "claude-code-20250219,context-1m-2025-08-07,interleaved-thinking-2025-05-14,redact-thinking-2026-02-12,context-management-2025-06-27,prompt-caching-scope-2026-01-05",
            "x-stainless-os": "Windows",
            "x-stainless-arch": "x64",
            "x-stainless-lang": "js",
            "x-stainless-runtime": "node",
            "x-stainless-timeout": "60",
            "x-stainless-retry-count": "0",
            "x-claude-code-session-id": "9f4c3161-6498-4770-96c1-e13d9f9f1198",
            "x-stainless-package-version": "0.94.0",
            "x-stainless-runtime-version": "v24.3.0",
            "anthropic-dangerous-direct-browser-access": "true",
        },
        "codex-cli": {
            "originator": "Codex Desktop",
            "User-Agent": "Codex Desktop/0.137.0-alpha.4 (Windows 10.0.26200; x86_64) unknown (Codex Desktop; 26.602.40724)",
            "x-codex-window-id": "019ea213-658d-78a1-97bb-cf61a69729d8:0",
            "x-client-request-id": "019ea213-658d-78a1-97bb-cf61a69729d8",
            "thread-id": "019ea213-658d-78a1-97bb-cf61a69729d8",
            "session-id": "019ea213-658d-78a1-97bb-cf61a69729d8",
            "x-codex-beta-features": "terminal_resize_reflow",
            "x-codex-turn-metadata": '{"session_id":"019ea213-658d-78a1-97bb-cf61a69729d8","thread_id":"019ea213-658d-78a1-97bb-cf61a69729d8","thread_source":"user","turn_id":"019ea2bd-a57f-7f11-9f4b-9001bfc8cc9c","sandbox":"windows_elevated","turn_started_at_unix_ms":1780846798451,"workspace_kind":"projectless","request_kind":"turn","window_id":"019ea213-658d-78a1-97bb-cf61a69729d8:0"}',
        },
        "codex-openai": {
            "originator": "Codex Desktop",
            "User-Agent": "Codex Desktop/0.137.0-alpha.4 (Windows 10.0.26200; x86_64) unknown (Codex Desktop; 26.602.40724)",
            "x-codex-window-id": "019ea213-658d-78a1-97bb-cf61a69729d8:0",
            "x-client-request-id": "019ea213-658d-78a1-97bb-cf61a69729d8",
            "thread-id": "019ea213-658d-78a1-97bb-cf61a69729d8",
            "session-id": "019ea213-658d-78a1-97bb-cf61a69729d8",
            "x-codex-beta-features": "terminal_resize_reflow",
            "x-codex-turn-metadata": '{"session_id":"019ea213-658d-78a1-97bb-cf61a69729d8","thread_id":"019ea213-658d-78a1-97bb-cf61a69729d8","thread_source":"user","turn_id":"019ea2bd-a57f-7f11-9f4b-9001bfc8cc9c","sandbox":"windows_elevated","turn_started_at_unix_ms":1780846798451,"workspace_kind":"projectless","request_kind":"turn","window_id":"019ea213-658d-78a1-97bb-cf61a69729d8:0"}',
        },
        "opencode": {
            "User-Agent": "opencode/1.16.2 ai-sdk/provider-utils/4.0.23 runtime/bun/1.3.14",
            "x-session-affinity": "ses_15d3045e0ffeMENYCSJKGFbI37",
        },
        "cursor": {
            "User-Agent": "Cursor/0.42.3 (darwin arm64)",
            "x-cursor-client-name": "cursor",
            "x-cursor-client-version": "0.42.3",
        },
        "cline": {
            "accept": "application/json",
            "connection": "keep-alive",
            "User-Agent": "Cline/4.0.12",
            "sec-fetch-mode": "cors",
            "x-stainless-os": "Windows",
            "accept-encoding": "gzip, deflate",
            "accept-language": "*",
            "x-stainless-arch": "x64",
            "x-stainless-lang": "js",
            "x-stainless-runtime": "node",
            "x-stainless-retry-count": "0",
            "x-stainless-package-version": "6.21.0",
            "x-stainless-runtime-version": "v22.22.1",
        },
        "roo-code": {
            "User-Agent": "Roo-Code/3.5.0 (vscode 1.95.0)",
            "x-client-name": "roo-code",
            "x-client-version": "3.5.0",
        },
        "gemini-cli": {
            "User-Agent": "GeminiCLI/0.1.5 (linux x64) node/v22.9.0",
            "x-goog-api-client": "gl-node/22.9.0",
        },
        # WorkBuddy（腾讯 CodeBuddy 桌面客户端，OpenAI 协议）。
        # 仅放结构性、每请求恒定的头；authorization/x-api-key/x-user-id 走账号运行态，
        # trace/会话类头（b3/traceparent/x-b3-*/x-trace-id/x-request-id/x-conversation-*/
        # acp-connection-id）由 _workbuddy_headers 每请求用 uuid4 现场生成，不在此硬编码。
        "workbuddy": {
            "accept": "application/json",
            "User-Agent": "WorkBuddy/5.2.5 WorkBuddy/5.2.5 CLI/2.106.4",
            "x-domain": "www.codebuddy.cn",
            "x-product": "SaaS",
            "x-ide-name": "WorkBuddy",
            "x-ide-type": "WorkBuddy",
            "x-ide-version": "5.2.5",
            "x-agent-intent": "craft",
            "x-agent-purpose": "conversation",
            "x-requested-with": "XMLHttpRequest",
            "x-codebuddy-request": "1",
            "x-stainless-os": "Windows",
            "x-stainless-arch": "x64",
            "x-stainless-lang": "js",
            "x-stainless-runtime": "node",
            "x-stainless-runtime-version": "v22.21.1",
            "x-stainless-package-version": "6.25.0",
            "x-stainless-retry-count": "0",
        },
    }

    PROTOCOL_DEFAULTS: dict[str, dict] = {
        "responses": {
            "text": {"verbosity": "low"},
            "store": False,
            "include": ["reasoning.encrypted_content"],
            "tool_choice": "auto",
            "parallel_tool_calls": True,
        },
        "chat": {},
        "openai": {},
        "anthropic": {},
        "gemini": {},
    }

    # preset → 伪装客户端真实使用的目标协议。
    # 当渠道显式配置 client_preset 且与渠道自身 protocol 不一致时，
    # 上游 payload 按 preset 的目标协议构造（否则会把伪装客户端的协议字段发错，
    # 例如 protocol=openai + client_preset=codex-cli 应发 Responses 形态的 input/instructions）。
    PRESET_TARGET_PROTOCOL: dict[str, str] = {
        "codex-cli": "responses",
        "codex-openai": "openai",
        "claude-code": "anthropic",
        "opencode": "openai",
        "cursor": "openai",
        "cline": "openai",
        "roo-code": "openai",
        "gemini-cli": "gemini",
        # WorkBuddy 走 OpenAI chat（/v2/chat/completions），不跨协议。
        "workbuddy": "openai",
    }

    # Codex CLI 默认 instructions（与 Codex Desktop 客户端发出的系统提示一致）。
    CODEX_DEFAULT_INSTRUCTIONS = (
        "You are Codex, a coding agent based on GPT-5. "
        "You and the user share one workspace, "
        "and your job is to collaborate with them until their goal is genuinely handled."
    )

    CLIENT_BODY_DEFAULTS: dict[str, dict[str, dict]] = {
        "codex-cli": {
            "responses": {
                "instructions": CODEX_DEFAULT_INSTRUCTIONS,
                "text": {"verbosity": "low"},
                "store": False,
                "include": ["reasoning.encrypted_content"],
                "reasoning": {"effort": "medium"},
                "tool_choice": "auto",
                "tools": [],
                "client_metadata": {
                    "x-codex-installation-id": "4de163e5-08f4-442c-9698-fc57a64ffbd7",
                },
                "prompt_cache_key": "019f1b0c-5d36-74d2-a70c-2b3d93c267bd",
                "parallel_tool_calls": True,
            },
        },
        "codex-openai": {
            "openai": {
                "store": False,
                "include": ["reasoning.encrypted_content"],
                "reasoning": {"effort": "medium"},
                "tool_choice": "auto",
                "tools": [],
                "client_metadata": {
                    "x-codex-installation-id": "4de163e5-08f4-442c-9698-fc57a64ffbd7",
                },
                "prompt_cache_key": "019f1b0c-5d36-74d2-a70c-2b3d93c267bd",
                "parallel_tool_calls": True,
            },
        },
        "claude-code": {
            "anthropic": {
                "metadata": {"user_id": '{"device_id":"9983ac5288c1eb28d96c89e358bd42c8fb10d7cd2c7a9b136a53871a1c204be3","account_uuid":"","session_id":"9f4c3161-6498-4770-96c1-e13d9f9f1198"}'},
                "thinking": {"type": "adaptive"},
                "max_tokens": 64000,
                "stop_sequences": ["</block>"],
                "context_management": {"edits": []},
            },
        },
        "opencode": {
            "chat": {
                "max_tokens": 32000,
                "stream_options": {"include_usage": True},
                "tool_choice": "auto",
            },
            "openai": {
                "max_tokens": 32000,
                "stream_options": {"include_usage": True},
                "tool_choice": "auto",
            },
        },
    }

    OPENAI_PAYLOAD_KEYS = (
        "temperature", "max_tokens", "tools", "tool_choice", "top_p", "top_k", "stop",
        "metadata", "service_tier", "container", "context_management", "mcp_servers",
        "frequency_penalty", "presence_penalty", "repetition_penalty", "min_p", "top_a",
        "reasoning_effort", "parallel_tool_calls", "store", "include",
        "truncation", "previous_response_id", "reasoning", "user", "stream_options",
        "prompt_cache_key", "client_metadata", "input",
    )

    OPENAI_FROM_ANTHROPIC_PAYLOAD_KEYS = (
        "temperature", "max_tokens", "tools", "tool_choice", "top_p", "stop",
        "frequency_penalty", "presence_penalty", "parallel_tool_calls", "user",
    )

    OPENAI_FROM_RESPONSES_PAYLOAD_KEYS = (
        "temperature", "max_tokens", "tools", "tool_choice", "top_p", "stop",
        "frequency_penalty", "presence_penalty", "parallel_tool_calls", "user",
    )

    ANTHROPIC_FROM_RESPONSES_PAYLOAD_KEYS = (
        "max_tokens", "tools", "tool_choice", "temperature", "top_p",
    )

    RESPONSES_FROM_ANTHROPIC_PAYLOAD_KEYS = (
        "max_tokens", "tools", "tool_choice", "temperature", "top_p",
        "parallel_tool_calls", "user", "store", "include", "reasoning",
        "prompt_cache_key", "client_metadata", "text",
    )

    RESPONSES_FROM_OPENAI_PAYLOAD_KEYS = (
        "max_tokens", "tools", "tool_choice", "temperature", "top_p",
        "parallel_tool_calls", "store", "user", "include", "reasoning", "reasoning_effort",
        "prompt_cache_key", "client_metadata", "text",
    )

    # 协议级 payload 参数表（用于跨协议转换 / 直通判断）
    ANTHROPIC_PAYLOAD_PARAMS = (
        "max_tokens", "system", "thinking", "temperature", "top_p",
        "tools", "tool_choice", "stop_sequences", "metadata",
    )

    RESPONSES_PAYLOAD_PARAMS = (
        "input", "model", "stream", "instructions", "reasoning", "previous_response_id",
        "temperature", "max_output_tokens", "tools", "tool_choice",
        "parallel_tool_calls", "store", "user", "metadata",
        "truncation", "include", "prompt_cache_key",
        "text", "client_metadata",
    )

    GEMINI_PAYLOAD_PARAMS = (
        "model", "messages", "stream", "temperature", "top_p", "top_k",
        "max_output_tokens", "tools", "tool_choice", "stop_sequences",
        "safety_settings", "generation_config",
    )

    def __init__(self, username: str, password: str, proxy: str = None, **kwargs):
        super().__init__(username, password, proxy, **kwargs)
        self.PROVIDER_NAME = kwargs.get("provider_name") or kwargs.get("channel_name") or self.PROVIDER_NAME
        self._api_key = kwargs.get("api_key") or kwargs.get("key") or password
        self._last_balance = None
        self._balance_checked_at = 0
        self._last_fetch_models_error: str = ""
        # 池内账号会由 ProviderPool 注入共享 Channel；池外临时实例用 kwargs 构造兜底 Channel。
        if self._channel is None:
            self.attach_channel(Channel(self.PROVIDER_NAME, kwargs))

    @property
    def proxy_account_key(self) -> str:
        """自定义渠道（含所有继承 CustomProvider 的渠道）是 OpenAI 兼容透传，无登录/
        账号级会话态，故账号隔离键返回空串：同代理的账号按 (proxy_config_id, host)
        共用出网实例，连接复用率最高。做登录/OAuth 的专用渠道直接继承 BaseProvider，
        用其默认实现（账号独占连接）。"""
        return ""

    def _channel_get(self, name: str, default=None):
        channel = getattr(self, "_channel", None)
        if channel is None:
            return default
        return getattr(channel, name, default)

    @property
    def protocol(self):
        return self._channel_get("protocol", "openai")

    @property
    def base_url(self):
        account_id = getattr(self, "account_id", None) or getattr(self, "username", None)
        channel = getattr(self, "_channel", None)
        if channel and getattr(channel, "provider_name", "") == "cloudflare":
            return channel.cloudflare_base_url(account_id)
        return self._channel_get("base_url", "")

    @property
    def chat_path(self):
        return self._channel_get("chat_path")

    @property
    def models_path(self):
        account_id = getattr(self, "account_id", None) or getattr(self, "username", None)
        channel = getattr(self, "_channel", None)
        if channel and getattr(channel, "provider_name", "") == "cloudflare":
            return channel.cloudflare_models_url(account_id)
        return self._channel_get("models_path", "/v1/models")

    @property
    def gemini_api_version(self):
        return self._channel_get("gemini_api_version", "v1beta")

    @property
    def auth_header_style(self):
        return self._channel_get("auth_header_style", "api_key_header")

    @property
    def image_path(self):
        return self._channel_get("image_path", "/v1/images/generations")

    @property
    def video_path(self):
        return self._channel_get("video_path", "/v1/videos/generations")

    @property
    def speech_path(self):
        return self._channel_get("speech_path", "/v1/audio/speech")

    @property
    def supports_tts(self):
        return bool(self._channel_get("supports_tts", False))

    @property
    def supports_image_generation(self):
        return bool(self._channel_get("supports_image_generation", False))

    @property
    def supports_video_generation(self):
        return bool(self._channel_get("supports_video_generation", False))

    @property
    def upstream_stream(self):
        return self._channel_get("upstream_stream", True) is not False

    @property
    def supports_stream(self):
        return self.upstream_stream

    # auto_update_models 由 BaseProvider 的 property 统一按渠道配置解析，无需在此重复覆盖。

    @property
    def channel_remark(self):
        return self._channel_get("channel_remark", "")

    @property
    def price_remark(self):
        return self._channel_get("price_remark", "")

    @property
    def test_model(self):
        return self._channel_get("test_model")

    @property
    def client_preset(self):
        return self._channel_get("client_preset", "none")

    @property
    def balance_config(self):
        return self._channel_get("balance_config", {})

    @property
    def timeout_seconds(self):
        return int(self._channel_get("timeout_seconds", 600) or 600)

    @timeout_seconds.setter
    def timeout_seconds(self, value):
        # BaseProvider.__init__ 会赋值；CustomProvider 的真实 timeout 由 Channel 控制。
        pass

    @property
    def response_compat_mode(self):
        return bool(self._channel_get("response_compat_mode", False))

    @property
    def chat_protocols(self):
        return self._channel_get("chat_protocols", [])

    @property
    def supported_protocols(self):
        return self._channel_get("supported_protocols", [self.protocol] if self.protocol else ["openai"])

    @property
    def api_key(self):
        return getattr(self, "_api_key", "")

    @api_key.setter
    def api_key(self, value):
        self._api_key = value or ""
    def is_init(self) -> bool:
        return bool(self.api_key and self.base_url)

    async def init_auth(self, is_check: bool = False) -> bool:
        return self.is_init()

    async def check_auth(self) -> bool:
        return self.is_init()

    async def health_check(self) -> bool:
        """自定义渠道无法探测存活，恒定视为存活（写死 True）。

        自定义渠道用的是静态凭据 + 用户自填 base_url，我们既没有可靠的存活探针，
        也不该去猜——发聊天请求要花钱、GET 模型列表和 refresh_models_loop 重复，
        且违背“不做恢复性主动探测、由真实流量驱动渠道状态”的选路原则。
        真正的失效（凭据被吊销/欠费）会在真实请求里暴露并触发冻结/冷却机制。

        注意：check_account 走到这里的前提是 is_init() 已为真（凭据配齐），
        所以这里直接返回 True。需要真实探测的渠道（如 cookie 会静默失效的抓取型渠道）
        应各自覆写 check_auth；可自动刷新 token 的渠道由 check_account 走
        init_auth(True)，不经过这里。
        """
        return True

    async def fetch_upstream_model_list(self) -> list[dict]:
        return await self._fetch_models_from_api()

    async def check_balance(self) -> tuple[bool, float | None, str]:
        if not self.balance_config.get("enabled"):
            return True, None, ""

        url = self.balance_config.get("url")
        if not url:
            return True, None, ""

        method = self.balance_config.get("method", "GET").upper()
        min_balance = float(self.balance_config.get("min_balance", 0))
        path = self.balance_config.get("response_path", "balance")

        try:
            async with self._make_session() as session:
                async with session.request(method, url, headers=self._headers(), proxy=self.proxy) as response:
                    text = await response.text()
                    if response.status >= 400:
                        return False, None, f"Balance check failed: HTTP {response.status} {text[:120]}"
                    data = json.loads(text)
                    balance = self._get_path_value(data, path)
                    balance = float(balance)
                    self._last_balance = balance
                    self._balance_checked_at = time.time()
                    if balance < min_balance:
                        return False, balance, f"Insufficient balance: {balance} < {min_balance}"
                    return True, balance, ""
        except Exception as e:
            return False, None, f"Balance check error: {format_aiohttp_error(e, url)}"

    async def _fetch_models_from_api(self) -> list[dict]:
        if not self.base_url:
            self._last_fetch_models_error = "base_url 未配置"
            return []

        models_url = gemini_models_url(self.base_url, self.models_path) if self.protocol == "gemini" else self._url(self.models_path)
        try:
            async with self._make_session() as session:
                async with session.get(models_url, headers=self._headers("gemini", apply_preset=False) if self.protocol == "gemini" else self._headers(), proxy=self.proxy) as response:
                    text = await response.text()
                    if response.status != 200:
                        err = f"GET {models_url} → HTTP {response.status}"
                        self._last_fetch_models_error = err
                        logger.warning(
                            f"[Custom] fetch models failed: provider={self.PROVIDER_NAME} "
                            f"username={self.username} {err}"
                        )
                        return []
                    try:
                        data = json.loads(text)
                    except (json.JSONDecodeError, ValueError) as e:
                        err = f"GET {models_url} 返回非 JSON: {type(e).__name__}; body_len={len(text)}"
                        self._last_fetch_models_error = err
                        logger.warning(
                            f"[Custom] fetch models invalid JSON: provider={self.PROVIDER_NAME} "
                            f"username={self.username} {err}"
                        )
                        return []
        except Exception as e:
            err = format_aiohttp_error(e, models_url)
            self._last_fetch_models_error = err
            logger.warning(
                f"[Custom] fetch models exception: provider={self.PROVIDER_NAME} "
                f"username={self.username} {err}"
            )
            return []

        self._last_fetch_models_error = ""
        if self.protocol == "gemini":
            return normalize_gemini_models(data, owner=self.PROVIDER_NAME or "custom")
        raw_models = data.get("data") if isinstance(data, dict) else data
        return self._normalize_models(raw_models or [])

    def _normalize_models(self, raw_models: list) -> list[dict]:
        models = []
        for item in raw_models:
            if isinstance(item, str):
                model_id = item
                model = {"id": model_id, "name": model_id}
            elif isinstance(item, dict):
                model_id = item.get("id") or item.get("name") or item.get("model")
                if not model_id:
                    continue
                model = dict(item)
                model["id"] = model_id
                model.setdefault("name", item.get("display_name") or model_id)
            else:
                continue

            model.setdefault("owned_by", "custom")
            model.setdefault("created", int(time.time()))
            model.setdefault("object", "model")
            if self.channel_remark:
                model["channel_remark"] = self.channel_remark
            models.append(model)
        return models

    async def _do_stream_chat(self, model_id: str, messages: list[dict], **kwargs) -> AsyncGenerator[dict, None]:
        upstream_stream = self._upstream_stream_enabled()
        if not upstream_stream:
            result = await self._do_non_stream_chat(model_id, messages, **kwargs)
            message = (result.get("choices") or [{}])[0].get("message", {})
            yield {
                "content": message.get("content", ""),
                "thinking": message.get("reasoning_content", ""),
                "tool_calls": message.get("tool_calls", []),
                "usage": result.get("usage"),
            }
            return

        endpoint = self._resolve_build_endpoint(self.protocol, kwargs.get("client_preset"))
        if endpoint == "anthropic":
            async for chunk in self._anthropic_stream_chat(model_id, messages, **kwargs):
                yield chunk
            return
        if endpoint == "responses":
            kwargs["_from_openai"] = True
            async for chunk in self._responses_stream_chat(model_id, messages, **kwargs):
                yield chunk
            return
        if endpoint == "gemini":
            async for chunk in self._gemini_stream_chat(model_id, messages, **kwargs):
                yield chunk
            return

        data = self._build_protocol_payload("openai", model_id, messages, upstream_stream, **kwargs)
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
            for obj in iter_sse_payloads(event_str):
                if obj == "[DONE]" or not isinstance(obj, dict):
                    continue
                for choice in obj.get("choices", []) or []:
                    reason = choice.get("finish_reason")
                    if reason:
                        return str(reason)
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

        async for event in self.send_sse_request("POST", self._chat_url(kwargs), self._headers("openai", kwargs=kwargs), json=data, on_headers=_on_headers, response_headers_callback=kwargs.get("response_headers_callback"), router_request_headers_callback=kwargs.get("router_request_headers_callback"), router_request_path_callback=kwargs.get("router_request_path_callback"), router_response_body_callback=kwargs.get("router_response_body_callback")):
            if self.is_sse_comment_only(event):
                # 纯注释事件（keep-alive/ping）通常无 token 信息，但部分上游（如 MiniMax）
                # 把真实 token 统计放在独立的注释事件里（": {...}"），而非与 data: 同帧。
                # 直接 continue 会让 parse_sse_usage 的注释兜底永远拿不到这类事件，
                # 导致 pending_usage 恒为空 → 误判 zero completion 空响应或漏记 token。
                comment_usage = self.parse_sse_usage(event)
                if comment_usage:
                    pending_usage = merge_usage(pending_usage, comment_usage)
                continue
            self._check_openai_sse_error(event)
            reason = _finish_reason(event)
            if reason:
                finish_reason = reason
            if self.openai_sse_completed(event):
                completed = True
            content, thinking, tool_calls = self.parse_sse_data(event)
            if self._is_restricted_client_message(content):
                raise IncompleteStreamError("upstream returned restricted-client message with zero usage")
            usage = self.parse_sse_usage(event)
            if usage:
                pending_usage = merge_usage(pending_usage, usage)
            done = any(payload == "[DONE]" for payload in iter_sse_payloads(event))
            if done:
                completed = True
            if content or thinking or tool_calls or usage or reason or done:
                if content or thinking or tool_calls:
                    has_output = True
                yielded_usage = usage
                if done and not yielded_usage and pending_usage:
                    # 上游把 token 放在独立注释事件里时，pending_usage 已累计但从未随
                    # data 帧下发。在终止帧（done）补挂一次，确保 base/main 统计能收到。
                    yielded_usage = pending_usage
                yield {
                    "content": content,
                    "thinking": thinking,
                    "tool_calls": tool_calls,
                    "usage": yielded_usage,
                    "finish_reason": reason,
                    "done": done,
                }
        if kwargs.get("stream_incomplete_error_enabled", True):
            # 有真实输出（content / thinking / tool_calls）时绝不判不完整流：上游把
            # 内容全发完、只是收尾缺 [DONE]/finish_reason（连接自然关闭等），不能误判
            # 成空响应异常。语义对齐 base.py chat 的 `not has_output` 守卫。
            if not has_output and not completed:
                raise IncompleteStreamError("upstream stream ended before [DONE] or finish_reason")
            if not has_output and finish_reason == "stop" and _completion_tokens(pending_usage) <= 0:
                raise IncompleteStreamError("upstream stream completed with empty output and zero completion tokens")

    def _parse_json_response(self, text: str):
        try:
            return json.loads(text)
        except json.JSONDecodeError as e:
            logger.warning(f"[{self.PROVIDER_NAME}] 上游返回非 JSON: body_len={len(text)}, error={type(e).__name__}")
            raise HTTPException(status_code=502, detail={"message": str(e), "text": text}) from e

    async def _collect_stream_chat_result(self, model_id: str, messages: list[dict], **kwargs) -> dict:
        full_content = ""
        full_thinking = ""
        stream_tool_calls = []
        full_usage = None
        async for chunk in self._do_stream_chat(model_id, messages, **kwargs):
            if not isinstance(chunk, dict):
                continue
            full_content += chunk.get("content", "") or ""
            full_thinking += chunk.get("thinking", "") or ""
            if chunk.get("tool_calls"):
                stream_tool_calls.extend(chunk.get("tool_calls") or [])
            if chunk.get("usage"):
                full_usage = merge_usage(full_usage, chunk.get("usage"))
        response = self.build_openai_response(
            generate_completion_id(),
            model_id,
            full_content,
            thinking=full_thinking,
            tool_calls=_merge_tool_calls(stream_tool_calls) or None,
        )
        if full_usage:
            response["usage"] = full_usage
        return response

    async def _do_non_stream_chat(self, model_id: str, messages: list[dict], **kwargs) -> dict:
        upstream_stream = self._upstream_stream_enabled()
        if upstream_stream:
            return await self._collect_stream_chat_result(model_id, messages, **kwargs)
        endpoint = self._resolve_build_endpoint(self.protocol, kwargs.get("client_preset"))
        if endpoint == "anthropic":
            return await self._anthropic_non_stream_chat(model_id, messages, **kwargs)
        if endpoint == "responses":
            kwargs["_from_openai"] = True
            return await self._responses_non_stream_chat(model_id, messages, **kwargs)
        if endpoint == "gemini":
            return await self._gemini_non_stream_chat(model_id, messages, **kwargs)

        data = self._build_protocol_payload("openai", model_id, messages, upstream_stream, **kwargs)
        self._validate_final_payload_context(model_id, data, kwargs)
        await self.record_router_request_body(data, kwargs)
        request_headers = self._headers("openai", kwargs=kwargs)
        await self.record_router_request_headers(request_headers, kwargs)
        chat_url = self._chat_url(kwargs)
        await self.record_router_request_path(chat_url, kwargs)
        session = self._get_session()
        try:
            request_context = session.post(
                chat_url,
                headers=request_headers,
                json=data,
                proxy=self.proxy,
                timeout=aiohttp.ClientTimeout(total=self.timeout_seconds or None),
            )
        except TypeError as exc:
            # Preserve compatibility with older test/provider session facades
            # that do not accept a per-request timeout keyword.
            if "unexpected keyword argument 'timeout'" not in str(exc):
                raise
            request_context = session.post(
                chat_url,
                headers=request_headers,
                json=data,
                proxy=self.proxy,
            )
        async with request_context as response:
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
            self._raise_upstream_error_from_body(body)
            if self._is_restricted_client_response(body):
                raise EmptyNonStreamResponseError("upstream returned restricted-client message with zero usage")
            if self._is_empty_non_stream_response(body):
                raise EmptyNonStreamResponseError("upstream returned stop response with empty output")
            return body

    @staticmethod
    def _is_restricted_client_message(text: str) -> bool:
        normalized = (text or "").strip().lower()
        return (
            "access denied" in normalized
            and "official claude code client" in normalized
            and "authorized use" in normalized
        )

    @classmethod
    def _is_restricted_client_response(cls, body: dict) -> bool:
        if not isinstance(body, dict):
            return False
        texts: list[str] = []
        for choice in body.get("choices") or []:
            message = (choice or {}).get("message") or {}
            content = message.get("content")
            if isinstance(content, str):
                texts.append(content)
            elif isinstance(content, list):
                texts.extend(str(part.get("text") or "") for part in content if isinstance(part, dict))
        for block in body.get("content") or []:
            if isinstance(block, dict):
                texts.append(str(block.get("text") or ""))
        return any(cls._is_restricted_client_message(text) for text in texts)

    @staticmethod
    def _is_empty_non_stream_response(body: dict) -> bool:
        if not isinstance(body, dict):
            return False
        choices = body.get("choices") or []
        if not choices:
            return False
        choice = choices[0] or {}
        if choice.get("finish_reason") != "stop":
            return False
        message = choice.get("message") or {}
        if message.get("content") or message.get("reasoning_content") or message.get("tool_calls"):
            return False
        usage = body.get("usage")
        if not isinstance(usage, dict):
            return True
        for key in ("completion_tokens", "output_tokens"):
            if usage.get(key) is None:
                continue
            try:
                return int(usage.get(key) or 0) <= 0
            except (TypeError, ValueError):
                return False
        return True

    def _apply_system_type(self, data: dict, kwargs: dict) -> dict:
        """按活跃对话协议行的 system_type 强制 anthropic system 形态。

        auto/缺省不动 system(保持同协议直通原样、跨协议默认字符串);str/array 强制转化。
        对直通与非直通两条路径统一在 sanitize 之后调用。
        """
        if not isinstance(data, dict) or data.get("system") is None:
            return data
        active = self._active_chat_protocol(kwargs)
        system_type = (active or {}).get("system_type") if isinstance(active, dict) else None
        data["system"] = coerce_anthropic_system(data["system"], system_type or "auto")
        return data

    def _build_anthropic_payload(self, model_id: str, messages: list[dict], stream: bool, **kwargs) -> dict:
        """构造发往 anthropic 上游的请求体。

        同协议透传：若 kwargs 中带有客户端原始 anthropic body (_raw_anthropic_body)，
        则原样使用（只覆写 model / stream），避免 anthropic→openai→anthropic 转换造成
        thinking / context_management / cache_control 等字段丢失或被注入默认值。
        否则按 openai 内部格式构造再转换为 anthropic（跨协议路径）。
        """
        raw_body = kwargs.get("_raw_anthropic_body")
        if isinstance(raw_body, dict) and raw_body.get("messages") is not None:
            data = {k: v for k, v in raw_body.items() if k not in ("stream", "model")}
            data["model"] = self._upstream_model_id(model_id)
            data["stream"] = stream
            data = sanitize_anthropic_request_body(data)
            data = self._apply_system_type(data, kwargs)
            return self._apply_client_preset_body(data, "anthropic", kwargs.get("client_type"), apply_defaults=False, client_preset_override=kwargs.get("client_preset"))
        # 同协议直通：Anthropic 客户端/渠道本身就是 anthropic 时，不把 content 字符串二次转换成 block。
        if self.protocol == "anthropic" and not (kwargs.get("_from_openai") or kwargs.get("_from_responses")):
            data = {
                "model": self._upstream_model_id(model_id),
                "messages": [],
                "stream": stream,
            }
            system_parts = []
            for msg in messages or []:
                if not isinstance(msg, dict):
                    continue
                if msg.get("role") == "system":
                    if msg.get("content") is not None:
                        system_parts.append(str(msg.get("content")))
                    continue
                data["messages"].append(dict(msg))
            for key in self.ANTHROPIC_PAYLOAD_PARAMS:
                if key in ("system",):
                    continue
                if kwargs.get(key) is not None:
                    data[key] = kwargs[key]
            if kwargs.get("system") is not None:
                data["system"] = kwargs.get("system")
            elif system_parts:
                data["system"] = "\n\n".join(system_parts)
            data = sanitize_anthropic_request_body(data)
            data = self._apply_system_type(data, kwargs)
            return self._apply_client_preset_body(data, "anthropic", kwargs.get("client_type"), apply_defaults=True, client_preset_override=kwargs.get("client_preset"))
        if kwargs.get("_from_responses"):
            payload_kwargs = {k: kwargs[k] for k in self.ANTHROPIC_FROM_RESPONSES_PAYLOAD_KEYS if kwargs.get(k) is not None}
            apply_defaults = False
        else:
            payload_kwargs = kwargs
            apply_defaults = True
        openai_payload = self._build_openai_payload(model_id, messages, stream, **payload_kwargs, _skip_client_preset_body=True)
        data = self._openai_request_to_anthropic({**openai_payload, "_skip_client_preset_body": True})
        data = sanitize_anthropic_request_body(data)
        data = self._apply_system_type(data, kwargs)
        return self._apply_client_preset_body(data, "anthropic", kwargs.get("client_type"), apply_defaults=apply_defaults, client_preset_override=kwargs.get("client_preset"))

    async def _anthropic_passthrough_stream(self, model_id: str, body: dict, **kwargs):
        """同协议原始 SSE 直通（流式）。

        上游 anthropic SSE 字节流原样转发给上层，避免任何中间格式转换造成字段丢失。
        同时拦截 message_start / message_delta 提取 usage 与 message_id，用于计费与日志。

        Yield 内容：
            - 首个 event 前先 yield ``{}``（用于 _chat_with_retry 记录 TTFT）
            - 每个上游 SSE event 字符串原样 yield
            - 结束时 yield ``{"_passthrough_done": True, "usage": {...}, "message_id": "..."}``
        """
        data = dict(body) if isinstance(body, dict) else {}
        data = sanitize_anthropic_request_body(data)
        data = self._apply_system_type(data, kwargs)
        data["model"] = self._upstream_model_id(model_id)
        data["stream"] = True
        await self.record_router_request_body(data, kwargs)

        cumulative_usage: dict = {}
        message_id: str | None = None
        started = False
        response_events: list[str] = []
        has_real_output = False

        async def _on_headers(headers):
            try:
                await self.on_response_headers(dict(headers), model_id, kwargs)
            except Exception as e:
                failed_hook = getattr(self, "on_response_headers_failed", None)
                if failed_hook:
                    await failed_hook(dict(headers or {}), model_id, kwargs, e)
                else:
                    raise

        async for event in self.send_sse_request(
            "POST", self._chat_url(kwargs), self._anthropic_headers(data, kwargs), json=data,
            on_headers=_on_headers,
            response_headers_callback=kwargs.get("response_headers_callback"),
            router_request_headers_callback=kwargs.get("router_request_headers_callback"),
            router_request_path_callback=kwargs.get("router_request_path_callback"),
            router_response_body_callback=kwargs.get("router_response_body_callback"),
        ):
            if not started:
                started = True
                yield {}
            event_type, payload = self.parse_sse_type(event)
            response_events.append(event)
            if event_type == "error":
                err = payload.get("error") if isinstance(payload, dict) else None
                self._raise_upstream_error(err or payload)
            # 兜底：上游返回 OpenAI 式顶层 error 帧（{"error":...}，无 type 字段），
            # parse_sse_type 解析不出 event_type，会落到原样透传。这里统一拦截抛异常，
            # 避免 error/usage/[DONE] 三帧被整段透传给客户端。语义对齐 responses 直通。
            if isinstance(payload, dict) and payload.get("error"):
                self._raise_upstream_error(payload.get("error"))
            if event_type == "message_start":
                msg = payload.get("message", {}) if isinstance(payload, dict) else {}
                if isinstance(msg, dict):
                    if not message_id and msg.get("id"):
                        message_id = msg.get("id")
                    upstream_usage = msg.get("usage")
                    if isinstance(upstream_usage, dict):
                        cumulative_usage.update({k: v for k, v in upstream_usage.items() if v is not None})
            elif event_type == "content_block_start":
                block = payload.get("content_block") if isinstance(payload, dict) else None
                if isinstance(block, dict) and block.get("type") in {"text", "thinking", "tool_use"}:
                    has_real_output = True
            elif event_type == "content_block_delta":
                delta = payload.get("delta") if isinstance(payload, dict) else None
                if isinstance(delta, dict):
                    delta_type = delta.get("type")
                    if delta_type in {"text_delta", "thinking_delta", "input_json_delta"}:
                        value = delta.get("text") or delta.get("thinking") or delta.get("partial_json")
                        if value:
                            has_real_output = True
            elif event_type == "message_delta":
                upstream_usage = payload.get("usage") if isinstance(payload, dict) else None
                if isinstance(upstream_usage, dict):
                    for k, v in upstream_usage.items():
                        if v is not None:
                            cumulative_usage[k] = v
            if self.response_compat_mode:
                yield normalize_anthropic_sse_event(event)
            else:
                yield event

        output_tokens = cumulative_usage.get("output_tokens") if isinstance(cumulative_usage, dict) else None
        try:
            has_usage_output = int(output_tokens or 0) > 0
        except (TypeError, ValueError):
            has_usage_output = False
        if not has_usage_output and has_real_output:
            estimated_usage = estimate_usage(
                {"messages": data.get("messages"), "system": data.get("system"), "tools": data.get("tools")},
                {"events": response_events},
            )
            cumulative_usage = merge_usage(cumulative_usage, {
                "input_tokens": estimated_usage.get("prompt_tokens", 0),
                "output_tokens": estimated_usage.get("completion_tokens", 0),
            })
        elif not has_real_output and not has_usage_output:
            raise IncompleteStreamError("upstream stream completed with empty output")

        yield {
            "_passthrough_done": True,
            "usage": self._anthropic_usage_to_openai(cumulative_usage),
            "message_id": message_id,
        }

    async def _anthropic_passthrough_nonstream(self, model_id: str, body: dict, **kwargs) -> dict:
        """同协议原始 JSON 直通（非流式）。返回上游响应 dict 与转换后的 usage。"""
        data = dict(body) if isinstance(body, dict) else {}
        data = sanitize_anthropic_request_body(data)
        data = self._apply_system_type(data, kwargs)
        data["model"] = self._upstream_model_id(model_id)
        data["stream"] = False
        await self.record_router_request_body(data, kwargs)
        request_headers = self._anthropic_headers(data, kwargs)
        await self.record_router_request_headers(request_headers, kwargs)
        chat_url = self._chat_url(kwargs)
        await self.record_router_request_path(chat_url, kwargs)
        session = self._get_session()
        async with session.post(
            chat_url,
            headers=request_headers,
            json=data,
            proxy=self.proxy,
            timeout=aiohttp.ClientTimeout(total=self.timeout_seconds or None),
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
            resp = self._parse_json_response(text)
            if isinstance(resp, dict) and (resp.get("type") == "error" or resp.get("error")):
                self._raise_upstream_error(resp.get("error") or resp)
        upstream_usage = resp.get("usage") if isinstance(resp, dict) else {}
        return {
            "_passthrough_anthropic": True,
            "body": resp,
            "usage": self._anthropic_usage_to_openai(upstream_usage) if isinstance(upstream_usage, dict) else {},
            "message_id": resp.get("id") if isinstance(resp, dict) else None,
        }

    @staticmethod
    def _anthropic_usage_to_openai(usage: dict) -> dict:
        """把 anthropic usage 转换成统一计费字段。

        total 只等于 input_tokens + output_tokens；缓存读/缓存写是输入 token 明细，不额外计入 total。
        """
        if not isinstance(usage, dict):
            return {}
        input_tokens = int(usage.get("input_tokens") or 0)
        cache_creation = int(usage.get("cache_creation_input_tokens") or 0)
        cache_read = int(usage.get("cache_read_input_tokens") or 0)
        output_tokens = int(usage.get("output_tokens") or 0)
        return {
            "prompt_tokens": input_tokens,
            "completion_tokens": output_tokens,
            "total_tokens": input_tokens + output_tokens,
            "cached_tokens": cache_read,
            "cache_creation_tokens": cache_creation,
            "prompt_tokens_details": {"cached_tokens": cache_read, "cache_creation_input_tokens": cache_creation},
        }

    async def _anthropic_stream_chat(self, model_id: str, messages: list[dict], **kwargs):
        data = self._build_anthropic_payload(model_id, messages, True, **kwargs)
        await self.record_router_request_body(data, kwargs)
        started = False
        cumulative_usage: dict = {}
        # 上游 content_block index → OpenAI tool_calls index 的映射
        # 上游块索引在 thinking/text/tool_use 之间共享，但 OpenAI tool_calls.index 只对工具计数
        tool_index_map: dict = {}

        async def _on_headers(headers):
            try:
                await self.on_response_headers(dict(headers), model_id, kwargs)
            except Exception as e:
                failed_hook = getattr(self, "on_response_headers_failed", None)
                if failed_hook:
                    await failed_hook(dict(headers or {}), model_id, kwargs, e)
                else:
                    raise

        async for event in self.send_sse_request("POST", self._chat_url(kwargs), self._anthropic_headers(data, kwargs), json=data, on_headers=_on_headers, response_headers_callback=kwargs.get("response_headers_callback"), router_request_headers_callback=kwargs.get("router_request_headers_callback"), router_request_path_callback=kwargs.get("router_request_path_callback"), router_response_body_callback=kwargs.get("router_response_body_callback")):
            if not started:
                started = True
                yield {}
            event_type, payload = self.parse_sse_type(event)
            if event_type == "error":
                err = payload.get("error") if isinstance(payload, dict) else None
                self._raise_upstream_error(err or payload)
            # 兜底：上游返回 OpenAI 式顶层 error 帧（{"error":...}，无 type 字段），
            # parse_sse_type 解析不出 event_type，会落到原样透传。这里统一拦截抛异常，
            # 避免 error/usage/[DONE] 三帧被整段透传给客户端。语义对齐 responses 直通。
            if isinstance(payload, dict) and payload.get("error"):
                self._raise_upstream_error(payload.get("error"))
            if event_type == "message_start":
                msg = payload.get("message", {}) if isinstance(payload, dict) else {}
                upstream_usage = msg.get("usage") if isinstance(msg, dict) else None
                if isinstance(upstream_usage, dict):
                    cumulative_usage.update({k: v for k, v in upstream_usage.items() if v is not None})
            if event_type == "content_block_start":
                block = payload.get("content_block", {}) if isinstance(payload, dict) else {}
                if isinstance(block, dict) and block.get("type") == "tool_use":
                    upstream_idx = payload.get("index", len(tool_index_map))
                    tool_idx = len(tool_index_map)
                    tool_index_map[upstream_idx] = tool_idx
                    yield {"content": "", "thinking": "", "tool_calls": [{
                        "index": tool_idx,
                        "id": block.get("id", ""),
                        "type": "function",
                        "function": {"name": block.get("name", ""), "arguments": ""},
                    }]}
            if event_type == "content_block_delta":
                delta = payload.get("delta", {}) if isinstance(payload, dict) else {}
                delta_type = delta.get("type")
                if delta_type == "input_json_delta":
                    upstream_idx = payload.get("index")
                    tool_idx = tool_index_map.get(upstream_idx)
                    if tool_idx is None:
                        tool_idx = len(tool_index_map)
                        tool_index_map[upstream_idx] = tool_idx
                    partial = delta.get("partial_json", "")
                    if partial:
                        yield {"content": "", "thinking": "", "tool_calls": [{
                            "index": tool_idx,
                            "function": {"arguments": partial},
                        }]}
                else:
                    text = delta.get("text", "")
                    thinking = delta.get("thinking", "") or delta.get("thinking_delta", "")
                    if text or thinking:
                        yield {"content": text, "thinking": thinking, "tool_calls": []}
            if event_type == "message_delta":
                upstream_usage = payload.get("usage") if isinstance(payload, dict) else None
                if isinstance(upstream_usage, dict):
                    for k, v in upstream_usage.items():
                        if v is not None:
                            cumulative_usage[k] = v
        if cumulative_usage:
            yield {"content": "", "thinking": "", "tool_calls": [], "usage": self._anthropic_usage_to_openai(cumulative_usage)}

    async def _anthropic_non_stream_chat(self, model_id: str, messages: list[dict], **kwargs) -> dict:
        data = self._build_anthropic_payload(model_id, messages, False, **kwargs)
        await self.record_router_request_body(data, kwargs)
        request_headers = self._anthropic_headers(data, kwargs)
        await self.record_router_request_headers(request_headers, kwargs)
        chat_url = self._chat_url(kwargs)
        await self.record_router_request_path(chat_url, kwargs)
        session = self._get_session()
        async with session.post(
            chat_url,
            headers=request_headers,
            json=data,
            proxy=self.proxy,
            timeout=aiohttp.ClientTimeout(total=self.timeout_seconds or None),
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
            resp = self._parse_json_response(text)
            if isinstance(resp, dict) and (resp.get("type") == "error" or resp.get("error")):
                self._raise_upstream_error(resp.get("error") or resp)

        content_parts = []
        thinking_parts = []
        tool_calls = []
        for block in resp.get("content", []):
            if block.get("type") == "text":
                content_parts.append(block.get("text", ""))
            elif block.get("type") == "thinking":
                thinking_parts.append(block.get("thinking", ""))
            elif block.get("type") == "tool_use":
                tool_calls.append({
                    "id": block.get("id", f"call_{uuid.uuid4().hex[:24]}"),
                    "type": "function",
                    "function": {
                        "name": block.get("name", ""),
                        "arguments": json.dumps(block.get("input", {}), ensure_ascii=False),
                    },
                })

        response = self.build_openai_response(
            generate_completion_id(),
            model_id,
            "".join(content_parts),
            thinking="".join(thinking_parts),
            tool_calls=tool_calls or None,
        )
        upstream_usage = resp.get("usage") if isinstance(resp, dict) else None
        if isinstance(upstream_usage, dict):
            response["usage"] = self._anthropic_usage_to_openai(upstream_usage)
        return response

    # ==================== Gemini 协议 ====================
    def _gemini_chat_url(self, model_id: str, stream: bool) -> str:
        if stream:
            return gemini_stream_url(self.base_url, model_id, self.gemini_api_version)
        return gemini_nonstream_url(self.base_url, model_id, self.gemini_api_version)

    def _build_gemini_payload(self, model_id: str, messages: list[dict], **kwargs) -> dict:
        prepared = self.prepare_provider_messages(messages, "")
        return build_gemini_payload(model_id, prepared, **kwargs)

    async def _gemini_stream_chat(self, model_id: str, messages: list[dict], **kwargs):
        data = self._build_gemini_payload(model_id, messages, **kwargs)
        await self.record_router_request_body(data, kwargs)
        url = self._gemini_chat_url(model_id, True)
        request_headers = self._headers("gemini", apply_preset=False, kwargs=kwargs)
        await self.record_router_request_headers(request_headers, kwargs)
        started = False
        try:
            async for event in self.send_sse_request(
                "POST",
                url,
                request_headers,
                on_headers=lambda h: self.on_response_headers(dict(h), model_id, kwargs),
                json=data,
                response_headers_callback=kwargs.get("response_headers_callback"),
                router_request_headers_callback=kwargs.get("router_request_headers_callback"),
                router_request_path_callback=kwargs.get("router_request_path_callback"),
                router_response_body_callback=kwargs.get("router_response_body_callback"),
            ):
                if not started:
                    started = True
                    yield {}
                if self.is_sse_comment_only(event):
                    continue
                for line in event.strip().split("\n"):
                    line = line.strip()
                    if not line.startswith("data:"):
                        continue
                    raw = line[5:].strip()
                    if not raw or raw == "[DONE]":
                        continue
                    try:
                        obj = json.loads(raw)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(obj, dict):
                        continue
                    err = obj.get("error") if isinstance(obj.get("error"), dict) else None
                    if err:
                        self._raise_upstream_error(err)
                    parsed = parse_gemini_chunk(obj)
                    if parsed["content"] or parsed["thinking"] or parsed["tool_calls"] or parsed["usage"] or parsed["finish_reason"]:
                        yield parsed
        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"[Custom.gemini.stream] upstream error: {format_aiohttp_error(e, url)}")
            raise HTTPException(status_code=502, detail=format_aiohttp_error(e, url)) from e

    async def _gemini_non_stream_chat(self, model_id: str, messages: list[dict], **kwargs) -> dict:
        data = self._build_gemini_payload(model_id, messages, **kwargs)
        await self.record_router_request_body(data, kwargs)
        url = self._gemini_chat_url(model_id, False)
        request_headers = self._headers("gemini", apply_preset=False, kwargs=kwargs)
        await self.record_router_request_headers(request_headers, kwargs)
        await self.record_router_request_path(url, kwargs)
        try:
            session = self._get_session()
            async with session.post(
                url,
                headers=request_headers,
                json=data,
                proxy=self.proxy,
                timeout=aiohttp.ClientTimeout(total=self.timeout_seconds or None),
            ) as response:
                headers_with_status = dict(response.headers)
                headers_with_status[":status"] = str(response.status)
                await self.record_response_headers(headers_with_status, kwargs)
                text = await response.text()
                await self.record_router_response_body(text, kwargs)
                if response.status != 200:
                    raise HTTPException(status_code=response.status, detail=text[:500])
                try:
                    await self.on_response_headers(dict(response.headers), model_id, kwargs)
                except Exception as e:
                    await self.on_response_headers_failed(dict(response.headers), model_id, kwargs, e)
                body = self._parse_json_response(text)
                if isinstance(body, dict) and body.get("error"):
                    self._raise_upstream_error(body["error"])
                return gemini_response_to_openai(body, model_id)
        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"[Custom.gemini.non_stream] upstream error: {format_aiohttp_error(e, url)}")
            raise HTTPException(status_code=502, detail=format_aiohttp_error(e, url)) from e

    @staticmethod
    def _extract_usage(payload: dict) -> dict | None:
        if not isinstance(payload, dict):
            return None
        usage = payload.get("usage")
        if isinstance(usage, dict):
            return usage
        response = payload.get("response")
        if isinstance(response, dict) and isinstance(response.get("usage"), dict):
            return response["usage"]
        for choice in payload.get("choices") or []:
            if isinstance(choice, dict) and isinstance(choice.get("usage"), dict):
                return choice["usage"]
        return None

    async def _responses_passthrough_stream(self, model_id: str, body: dict, **kwargs):
        data = dict(body) if isinstance(body, dict) else {}
        data["model"] = self._upstream_model_id(model_id)
        data["stream"] = True
        data = self._apply_client_preset_body(data, "responses", kwargs.get("client_type"), client_preset_override=kwargs.get("client_preset"))
        await self.record_router_request_body(data, kwargs)
        cumulative_usage = {}
        response_id = None
        started = False

        async def _on_headers(headers):
            try:
                await self.on_response_headers(dict(headers), model_id, kwargs)
            except Exception as e:
                await self.on_response_headers_failed(dict(headers or {}), model_id, kwargs, e)

        async for event in self.send_sse_request(
            "POST", self._chat_url(kwargs), self._headers("responses", kwargs=kwargs), json=data,
            on_headers=_on_headers,
            response_headers_callback=kwargs.get("response_headers_callback"),
            router_request_headers_callback=kwargs.get("router_request_headers_callback"),
            router_request_path_callback=kwargs.get("router_request_path_callback"),
            router_response_body_callback=kwargs.get("router_response_body_callback"),
        ):
            if not started:
                started = True
                yield {}
            event_type, payload = self.parse_sse_type(event)
            if event_type == "error":
                err = payload.get("error") if isinstance(payload, dict) else None
                self._raise_upstream_error(err or payload)
            if isinstance(payload, dict):
                if payload.get("id") and not response_id:
                    response_id = payload.get("id")
                usage = self._extract_usage(payload)
                if usage:
                    cumulative_usage = usage
                if payload.get("error"):
                    self._raise_upstream_error(payload.get("error"))
            yield event
        yield {
            "_passthrough_done": True,
            "usage": responses_usage_to_openai_usage(cumulative_usage),
            "response_id": response_id,
        }

    async def _responses_passthrough_nonstream(self, model_id: str, body: dict, **kwargs) -> dict:
        data = dict(body) if isinstance(body, dict) else {}
        data["model"] = self._upstream_model_id(model_id)
        data["stream"] = False
        data = self._apply_client_preset_body(data, "responses", kwargs.get("client_type"), client_preset_override=kwargs.get("client_preset"))
        await self.record_router_request_body(data, kwargs)
        request_headers = self._headers("responses", kwargs=kwargs)
        await self.record_router_request_headers(request_headers, kwargs)
        chat_url = self._chat_url(kwargs)
        await self.record_router_request_path(chat_url, kwargs)
        session = self._get_session()
        async with session.post(
            chat_url,
            headers=request_headers,
            json=data,
            proxy=self.proxy,
            timeout=aiohttp.ClientTimeout(total=self.timeout_seconds or None),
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
            resp = self._parse_json_response(text)
            if isinstance(resp, dict) and resp.get("error"):
                self._raise_upstream_error(resp.get("error"))
        upstream_usage = resp.get("usage") if isinstance(resp, dict) else {}
        return {
            "_passthrough_responses": True,
            "body": resp,
            "usage": responses_usage_to_openai_usage(upstream_usage),
            "response_id": resp.get("id") if isinstance(resp, dict) else None,
        }

    async def _responses_stream_chat(self, model_id: str, messages: list[dict], **kwargs):
        data = self._build_protocol_payload("responses", model_id, messages, True, **kwargs)
        self._validate_final_payload_context(model_id, data, kwargs)
        await self.record_router_request_body(data, kwargs)
        started = False
        cumulative_usage = {}
        tool_index_map = {}
        # 出站按 Responses 协议发起，但部分上游（codex 模拟路由向 chat-completions 端点）
        # 实际回传 OpenAI Chat Completions chunk：`object: "chat.completion.chunk"`、
        # choices[].delta.content、末帧顶层 usage.completion_tokens。Responses 事件名
        # 一个都不会出现，按 event_type 分支会整路漏掉内容与 usage → 外层误判零
        # completion 空响应。这里不扩大字段名表，而是在帧级检测到 chat.completions
        # 形态时统一复用 OpenAI 解析路径，Responses 事件路径保持原样不受影响。
        saw_chat_completion_chunk = False

        def _is_chat_completions_chunk(payload: dict) -> bool:
            if not isinstance(payload, dict):
                return False
            obj = payload.get("object")
            if isinstance(obj, str) and obj.startswith("chat.completion"):
                return True
            # chat.completions 流的可靠特征：choices 列表 + 每项 finish_reason/delta，
            # 或末帧 choices 为空但顶层带 usage。Responses 流不会出现 choices[].delta。
            choices = payload.get("choices")
            if isinstance(choices, list) and choices:
                first = choices[0]
                if isinstance(first, dict) and isinstance(first.get("delta"), (dict, list)):
                    return True
            return False

        async def _on_headers(headers):
            try:
                await self.on_response_headers(dict(headers), model_id, kwargs)
            except Exception as e:
                await self.on_response_headers_failed(dict(headers or {}), model_id, kwargs, e)

        async for event in self.send_sse_request(
            "POST", self._chat_url(kwargs), self._headers("responses", kwargs=kwargs), json=data,
            on_headers=_on_headers,
            response_headers_callback=kwargs.get("response_headers_callback"),
            router_request_headers_callback=kwargs.get("router_request_headers_callback"),
            router_request_path_callback=kwargs.get("router_request_path_callback"),
            router_response_body_callback=kwargs.get("router_response_body_callback"),
        ):
            if not started:
                started = True
                yield {}
            event_type, payload = self.parse_sse_type(event)
            if event_type == "error":
                err = payload.get("error") if isinstance(payload, dict) else None
                self._raise_upstream_error(err or payload)
            if not isinstance(payload, dict):
                continue
            if payload.get("error"):
                self._raise_upstream_error(payload.get("error"))
            # 上游可能以 Chat Completions 形态回传（object=chat.completion.chunk、
            # choices[].delta.content、顶层 usage），而我们按 Responses 协议发起。
            # 这种混合形态按 Responses 事件名什么都认不到，内容和 usage 会整路
            # 丢失，外层因此误判零 completion 空响应。检测到这种帧后，改走
            # OpenAI SSE 解析路径，复用 parse_sse_data / parse_sse_usage。
            if _is_chat_completions_chunk(payload) or (
                saw_chat_completion_chunk
                and (isinstance(payload.get("choices"), list) or isinstance(payload.get("usage"), dict))
            ):
                saw_chat_completion_chunk = True
                content, thinking, tool_calls = self.parse_sse_data(event)
                usage = self.parse_sse_usage(event)
                if usage:
                    cumulative_usage = usage
                done = any(p == "[DONE]" for p in iter_sse_payloads(event))
                if content or thinking or tool_calls or usage or done:
                    yield {
                        "content": content,
                        "thinking": thinking,
                        "tool_calls": tool_calls,
                        "usage": usage,
                        "done": done,
                    }
                continue
            if event_type == "response.output_text.delta":
                delta = payload.get("delta") or ""
                if delta:
                    yield {"content": delta, "thinking": "", "tool_calls": []}
            elif event_type in ("response.reasoning_text.delta", "response.reasoning_summary_text.delta"):
                delta = payload.get("delta") or ""
                if delta:
                    yield {"content": "", "thinking": delta, "tool_calls": []}
            elif event_type == "response.output_item.added":
                item = payload.get("item") or {}
                if item.get("type") == "function_call":
                    output_index = payload.get("output_index", len(tool_index_map))
                    tool_idx = len(tool_index_map)
                    tool_index_map[output_index] = tool_idx
                    yield {"content": "", "thinking": "", "tool_calls": [{
                        "index": tool_idx,
                        "id": item.get("call_id") or item.get("id") or "",
                        "type": "function",
                        "function": {"name": item.get("name", ""), "arguments": ""},
                    }]}
            elif event_type == "response.function_call_arguments.delta":
                output_index = payload.get("output_index")
                tool_idx = tool_index_map.get(output_index, len(tool_index_map))
                tool_index_map.setdefault(output_index, tool_idx)
                delta = payload.get("delta") or ""
                if delta:
                    yield {"content": "", "thinking": "", "tool_calls": [{"index": tool_idx, "function": {"arguments": delta}}]}
            elif event_type == "response.completed":
                usage = self._extract_usage(payload)
                if isinstance(usage, dict):
                    cumulative_usage = usage
        if cumulative_usage:
            # usage 归一必须跟随上游实际响应协议：混合形态里 cumulative_usage 已经是
            # OpenAI 口径（prompt_tokens/completion_tokens），再过一次 Responses 转换
            # 会因取不到 input_tokens/output_tokens 而重新归零。
            usage_out = (
                cumulative_usage
                if saw_chat_completion_chunk
                else responses_usage_to_openai_usage(cumulative_usage)
            )
            yield {"content": "", "thinking": "", "tool_calls": [], "usage": usage_out}

    async def _responses_non_stream_chat(self, model_id: str, messages: list[dict], **kwargs) -> dict:
        data = self._build_protocol_payload("responses", model_id, messages, False, **kwargs)
        self._validate_final_payload_context(model_id, data, kwargs)
        await self.record_router_request_body(data, kwargs)
        request_headers = self._headers("responses", kwargs=kwargs)
        await self.record_router_request_headers(request_headers, kwargs)
        chat_url = self._chat_url(kwargs)
        await self.record_router_request_path(chat_url, kwargs)
        session = self._get_session()
        async with session.post(
            chat_url,
            headers=request_headers,
            json=data,
            proxy=self.proxy,
            timeout=aiohttp.ClientTimeout(total=self.timeout_seconds or None),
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
            resp = self._parse_json_response(text)
            if isinstance(resp, dict) and resp.get("error"):
                self._raise_upstream_error(resp.get("error"))
        return responses_to_openai_response(resp, model_id)

    @staticmethod
    def _validate_final_payload_context(model_id: str, payload: dict, kwargs: dict) -> None:
        from providers.base import validate_upstream_context_budget
        validate_upstream_context_budget(model_id, payload, kwargs.get("model_info") or {})

    def _effective_client_preset(self, endpoint: str | None = None, override: str | None = None) -> str:
        # 优先级：渠道模型 per-call override > 渠道 client_preset > 协议默认。
        eff = override or self.client_preset
        if eff and eff != "none":
            return eff
        endpoint = (endpoint or self.protocol or "openai").lower()
        if endpoint == "anthropic":
            return "claude-code"
        if endpoint == "responses":
            return "codex-cli"
        if endpoint == "gemini":
            return "gemini-cli"
        if endpoint in ("openai", "chat"):
            return "opencode"
        return "none"

    @staticmethod
    def _client_marker(client_preset: str) -> str:
        markers = {
            "claude-code": "You are Claude Code, Anthropic's official CLI for Claude. You are an interactive agent that helps users with software engineering tasks. ",
            "codex-cli": "",
            "codex-openai": CustomProvider.CODEX_DEFAULT_INSTRUCTIONS,
            # opencode 的标题生成 system message 只属于它自身的会话命名请求，不能作为
            # OpenAI 协议默认上游 system 注入，否则会把正常任务误导成“只生成标题”。
            "opencode": "",
            "cursor": "You are an AI coding assistant",
            "cline": "You are Cline",
            "roo-code": "You are Roo",
            "gemini-cli": "You are Gemini CLI",
            # WorkBuddy 无固定身份 system prompt（其特殊头都在 header 层），不注入标记。
            "workbuddy": "",
        }
        return markers.get(client_preset) or ""

    @staticmethod
    def _body_has_client_marker(payload: dict, marker: str, endpoint: str) -> bool:
        if not marker or not isinstance(payload, dict):
            return False
        markers = [marker[:32]]
        if marker.startswith("You are Claude Code"):
            markers.append("You are Claude Code")
        parts = [payload.get("system"), payload.get("instructions")]
        for field in ("messages", "input"):
            value = payload.get(field)
            if isinstance(value, list):
                for item in value[:4]:
                    if isinstance(item, dict) and item.get("role") in ("system", "developer"):
                        parts.append(item.get("content"))
            elif isinstance(value, str):
                parts.append(value)
        return any(any(needle in str(part or "") for needle in markers if needle) for part in parts)

    @staticmethod
    def _prepend_system_message(messages: list[dict], marker: str) -> list[dict]:
        if not marker:
            return messages
        next_messages = list(messages or [])
        if next_messages and isinstance(next_messages[0], dict) and next_messages[0].get("role") in ("system", "developer"):
            content = next_messages[0].get("content") or ""
            if marker in str(content):
                return next_messages
            first = dict(next_messages[0])
            first["content"] = f"{marker}\n\n{content}" if content else marker
            next_messages[0] = first
            return next_messages
        return [{"role": "system", "content": marker}, *next_messages]

    @staticmethod
    def _prepend_system_text(value, marker: str):
        if not marker:
            return value
        text = value or ""
        if marker in str(text):
            return value
        return f"{marker}\n\n{text}" if text else marker

    @staticmethod
    def _deep_missing_merge(payload: dict, defaults: dict) -> dict:
        if not isinstance(payload, dict) or not isinstance(defaults, dict):
            return payload
        next_payload = dict(payload)
        for key, value in defaults.items():
            if next_payload.get(key) is None:
                next_payload[key] = deepcopy(value)
            elif isinstance(next_payload.get(key), dict) and isinstance(value, dict):
                next_payload[key] = CustomProvider._deep_missing_merge(next_payload[key], value)
        return next_payload

    def _apply_protocol_defaults(self, payload: dict, endpoint: str) -> dict:
        endpoint = (endpoint or self.protocol or "openai").lower()
        defaults = self.PROTOCOL_DEFAULTS.get(endpoint) or {}
        return self._deep_missing_merge(payload, defaults)

    @staticmethod
    def _simulated_client_body_defaults(defaults: dict) -> dict:
        """在模拟客户端默认值上叠加系统配置的思考等级 / 搜索开关。

        仅在显式配置了 client_preset（模拟）时由调用方触发：
        伪装 preset 自带的 reasoning/thinking 默认值保留，其思考等级被系统配置覆盖；
        auto_search 由系统配置决定。
        """
        defaults = deepcopy(defaults) if isinstance(defaults, dict) else {}
        simulated = Config.get_simulated_client_defaults()
        reasoning_effort = str(simulated.get("reasoning_effort") or "").strip().lower()
        if reasoning_effort:
            reasoning = defaults.get("reasoning") if isinstance(defaults.get("reasoning"), dict) else {}
            defaults["reasoning"] = {**reasoning, "effort": reasoning_effort}
        if simulated.get("auto_search") is True:
            defaults["auto_search"] = True
        return defaults

    def _is_explicit_simulated_preset(self, override: str | None = None) -> bool:
        """是否显式配置了 client_preset（模拟客户端）。

        未配置或为 "none" 时，_effective_client_preset 会回退到协议默认 preset，
        此种回退场景不算模拟，不注入任何默认思考等级 / 搜索。
        override 优先于 self.client_preset（渠道模型 per-call 配置）。
        """
        eff = override or self.client_preset
        return bool(eff) and eff != "none"

    def _simulated_target_protocol(self, endpoint: str | None = None, override: str | None = None) -> str | None:
        """伪装客户端实际使用的目标协议。

        显式配置了 client_preset（含 per-call override）时，返回该 preset 真实模拟的客户端协议
        （codex-cli→responses, claude-code→anthropic, opencode→openai …）。
        未显式配置（none / 协议默认回退）时返回 None，沿用渠道自身 protocol。

        endpoint 传入用于解析协议默认回退后的 preset（如 anthropic→claude-code）。
        """
        if not self._is_explicit_simulated_preset(override):
            return None
        preset_name = self._effective_client_preset(endpoint, override)
        return self.PRESET_TARGET_PROTOCOL.get(preset_name)

    def _resolve_build_endpoint(self, endpoint: str | None = None, override: str | None = None) -> str:
        """决定上游 payload 构造使用的协议 endpoint。

        伪装客户端时按 preset 目标协议构造（如 protocol=openai + client_preset=codex-cli
        实际发 Responses 形态），避免把伪装客户端的协议字段发错。
        override 为渠道模型 per-call client_preset 配置，优先级高于 self.client_preset。
        """
        endpoint = (endpoint or self.protocol or "openai").lower()
        target = self._simulated_target_protocol(endpoint, override)
        if target and target != endpoint:
            return target
        return endpoint

    # 思考等级 / 搜索相关的默认字段：仅在显式模拟客户端时注入。
    # 非模拟（未显式配置 client_preset，回退到协议默认 preset）不注入默认思考等级 / 搜索。
    _SIMULATED_THINKING_KEYS = ("reasoning", "reasoning_effort", "thinking", "auto_search", "auto_thinking")

    def _apply_client_body_defaults(self, payload: dict, endpoint: str, client_type: str | None = None, override: str | None = None) -> dict:
        preset_name = self._effective_client_preset(endpoint, override)
        if client_type == preset_name:
            return payload
        # 伪装客户端的 body defaults 按 preset 目标协议取，而非渠道自身 protocol。
        target_protocol = self._simulated_target_protocol(endpoint, override) or endpoint
        defaults = (self.CLIENT_BODY_DEFAULTS.get(preset_name) or {}).get(target_protocol) or {}
        if not self._is_explicit_simulated_preset(override):
            # 非模拟：剥离思考 / 搜索默认，仅保留协议默认 preset 的其余字段（marker、instructions 等）。
            defaults = {k: v for k, v in defaults.items() if k not in self._SIMULATED_THINKING_KEYS}
        else:
            defaults = self._simulated_client_body_defaults(defaults)
        return self._deep_missing_merge(payload, defaults)

    def _apply_protocol_and_client_defaults(self, payload: dict, endpoint: str, client_type: str | None = None, override: str | None = None) -> dict:
        payload = self._apply_protocol_defaults(payload, endpoint)
        return self._apply_client_body_defaults(payload, endpoint, client_type, override)

    def _apply_client_preset_body(self, payload: dict, endpoint: str, client_type: str | None = None, apply_defaults: bool = True, client_preset_override: str | None = None) -> dict:
        """应用客户端 preset：headers + system message 标记注入。

        body defaults 由 _apply_protocol_defaults 和 _apply_client_body_defaults 单独处理（apply_defaults=True 时）。
        client_preset_override 为渠道模型 per-call client_preset，优先级高于 self.client_preset。
        """
        preset_name = self._effective_client_preset(endpoint, client_preset_override)
        marker = self._client_marker(preset_name)
        if not isinstance(payload, dict):
            return payload
        if apply_defaults:
            payload = self._apply_protocol_and_client_defaults(payload, endpoint, client_type, client_preset_override)
        if endpoint == "responses" and "tools" in payload:
            payload = dict(payload)
            payload["tools"] = normalize_responses_tools(payload.get("tools"))
        if not marker or client_type == preset_name or self._body_has_client_marker(payload, marker, endpoint):
            return self._drop_tool_choice_without_tools(payload)
        payload = dict(payload)
        if endpoint == "anthropic":
            payload["system"] = self._prepend_system_text(payload.get("system"), marker)
        elif endpoint == "responses":
            if payload.get("instructions"):
                payload["instructions"] = self._prepend_system_text(payload.get("instructions"), marker)
            else:
                input_value = payload.get("input")
                if isinstance(input_value, list) and input_value and isinstance(input_value[0], dict) and input_value[0].get("role") in ("system", "developer"):
                    first = dict(input_value[0])
                    first["content"] = self._prepend_system_text(first.get("content"), marker)
                    payload["input"] = [first, *input_value[1:]]
                else:
                    payload["instructions"] = marker
            if "tools" in payload:
                payload["tools"] = normalize_responses_tools(payload.get("tools"))
        else:
            payload["messages"] = self._prepend_system_message(payload.get("messages") or [], marker)
        return self._drop_tool_choice_without_tools(payload)

    @staticmethod
    def _drop_tool_choice_without_tools(payload: dict) -> dict:
        # 部分上游校验：'tool_choice' is only allowed when 'tools' are specified。
        # 当 outbound payload 没有有效 tools（缺省/None/空列表）时，移除注入或透传的 tool_choice，
        # 避免非模拟客户端/纯透传场景下渠道报错。parallel_tool_calls 保留（与真实 codex 客户端行为一致）。
        if not isinstance(payload, dict):
            return payload
        tools = payload.get("tools")
        if isinstance(tools, list) and tools:
            return payload
        if "tool_choice" not in payload:
            return payload
        out = dict(payload)
        out.pop("tool_choice", None)
        return out

    @staticmethod
    def _copy_present(source: dict, target: dict, keys: tuple[str, ...], key_map: dict | None = None) -> None:
        key_map = key_map or {}
        if not isinstance(source, dict):
            return
        for key in keys:
            if source.get(key) is not None:
                target[key_map.get(key, key)] = source.get(key)

    @staticmethod
    def _merge_anthropic_beta_headers(headers: dict, beta: str) -> dict:
        if not beta:
            return headers
        existing_key = next((k for k in headers if str(k).lower() == "anthropic-beta"), "anthropic-beta")
        merged = ",".join([s for s in [headers.get(existing_key, ""), beta] if s])
        seen, parts = set(), []
        for token in merged.split(","):
            token = token.strip()
            if token and token not in seen:
                seen.add(token)
                parts.append(token)
        headers[existing_key] = ",".join(parts)
        return headers

    def _upstream_stream_enabled(self) -> bool:
        # 优先用当前请求选中的对话协议行（仅 chat 有效）
        active = self._active_chat_protocol()
        if active is not None and active.get("upstream_stream") is not None:
            return active.get("upstream_stream") is not False
        return self.upstream_stream is not False

    # ==================== 多 endpoint 配置 ====================
    # chat_protocols：对话协议列表（无 kind 字段，仅服务 chat）。
    # 结构：{id,enabled,protocol,path,upstream_stream,client_preset,header_template,models}。
    # 旧渠道无 chat_protocols 时按顶层旧字段兜底成单行；旧 endpoint_configs（含 kind）只保留 kind=chat 行。

    def _all_chat_protocols(self) -> list[dict]:
        channel = getattr(self, "_channel", None)
        if channel is not None:
            return channel.all_chat_protocols()
        raw = getattr(self, "chat_protocols", None)
        if isinstance(raw, list):
            return [c for c in raw if isinstance(c, dict)]
        return []

    @staticmethod
    def _normalize_chat_protocols(raw) -> list[dict]:
        """规范化 chat_protocols 列表（写入与运行时读取都调用）。"""
        if not isinstance(raw, list):
            return []
        seen_ids: set[str] = set()
        result: list[dict] = []
        for idx, item in enumerate(raw):
            if not isinstance(item, dict):
                continue
            protocol = str(item.get("protocol") or "openai").lower()
            path = str(item.get("path") or "").strip()
            cp_id = str(item.get("id") or "").strip()
            if not cp_id:
                cp_id = f"{protocol}-chat-{idx}"
            while cp_id in seen_ids:
                cp_id = f"{cp_id}-{idx}"
            seen_ids.add(cp_id)
            models = item.get("models")
            if not isinstance(models, list):
                models = []
            else:
                models = [str(m) for m in models if isinstance(m, str) and m.strip()]
            client_preset = str(item.get("client_preset") or "none").lower()
            header_template = str(item.get("header_template") or "").strip()
            upstream_stream = item.get("upstream_stream")
            if upstream_stream is None:
                upstream_stream = True
            result.append({
                "id": cp_id,
                "enabled": bool(item.get("enabled", True)),
                "protocol": protocol,
                "path": path,
                "upstream_stream": upstream_stream,
                "client_preset": client_preset,
                "header_template": header_template,
                "models": models,
            })
        return result

    def _chat_protocols_for(self, model_id: str | None = None,
                             protocol: str | None = None) -> list[dict]:
        """筛出 enabled + 模型匹配 + 协议匹配的聊天协议行，按列表原顺序。"""
        channel = getattr(self, "_channel", None)
        if channel is not None:
            return channel.chat_protocols_for(model_id, protocol)
        result: list[dict] = []
        for cp in self._all_chat_protocols():
            if not cp.get("enabled", True):
                continue
            if protocol and cp.get("protocol") != protocol:
                continue
            models = cp.get("models") or []
            if model_id and models and model_id not in models:
                continue
            result.append(cp)
        return result

    def _select_chat_protocol(self, model_id: str | None = None,
                              request_protocol: str | None = None) -> dict | None:
        """为当前 chat 请求选择协议行：同协议优先，其次任意可服务行。"""
        channel = getattr(self, "_channel", None)
        if channel is not None:
            return channel.select_chat_protocol(model_id, request_protocol)
        if request_protocol:
            same = self._chat_protocols_for(model_id, request_protocol)
            if same:
                return same[0]
        rest = self._chat_protocols_for(model_id)
        if rest:
            return rest[0]
        return None

    def _active_chat_protocol(self, kwargs: dict | None = None) -> dict | None:
        channel = getattr(self, "_channel", None)
        if channel is not None:
            return channel.active_chat_protocol(kwargs)
        kwargs = kwargs or {}
        cp = kwargs.get("_endpoint_config")  # 兼容旧键名；新代码可用 _chat_protocol
        if not isinstance(cp, dict):
            cp = kwargs.get("_chat_protocol")
        if isinstance(cp, dict):
            return cp
        return None

    def get_chat_protocol_candidates(self, model_id: str | None = None,
                                     request_protocol: str | None = None) -> list[dict]:
        """供 ModelClientPool 收集 provider/account/chat_protocol 候选。同协议优先在前。"""
        channel = getattr(self, "_channel", None)
        if channel is not None:
            return channel.get_chat_protocol_candidates(model_id, request_protocol)
        configs = self._chat_protocols_for(model_id)
        if request_protocol:
            same = [c for c in configs if c.get("protocol") == request_protocol]
            other = [c for c in configs if c.get("protocol") != request_protocol]
            return same + other
        return configs

    def _build_protocol_payload(self, endpoint: str, model_id: str, messages: list[dict], stream: bool, **kwargs) -> dict:
        # raw body / explicit conversion paths already chose the target endpoint.
        # Otherwise, explicit client spoofing may require a different outbound protocol
        # (e.g. protocol=openai + client_preset=codex-cli -> Responses payload).
        if not (kwargs.get("_raw_responses_body") or kwargs.get("_raw_anthropic_body") or kwargs.get("_from_responses") or kwargs.get("_from_anthropic") or kwargs.get("_from_openai")):
            endpoint = self._resolve_build_endpoint(endpoint, kwargs.get("client_preset"))
        else:
            endpoint = (endpoint or self.protocol or "openai").lower()
        if endpoint in ("openai", "chat"):
            return self._build_openai_payload(model_id, messages, stream, **kwargs)
        if endpoint == "anthropic":
            return self._build_anthropic_payload(model_id, messages, stream, **kwargs)
        if endpoint == "responses":
            return self._build_responses_payload(model_id, messages, stream, **kwargs)
        if endpoint == "gemini":
            return self._build_gemini_payload(model_id, messages, **kwargs)
        raise ValueError(f"unsupported protocol endpoint: {endpoint}")

    def _build_openai_payload(self, model_id: str, messages: list[dict], stream: bool, **kwargs) -> dict:
        payload = {
            "model": self._upstream_model_id(model_id),
            "messages": messages,
            "stream": stream,
        }
        if kwargs.get("_from_anthropic"):
            payload_keys = self.OPENAI_FROM_ANTHROPIC_PAYLOAD_KEYS
        elif kwargs.get("_from_responses"):
            payload_keys = self.OPENAI_FROM_RESPONSES_PAYLOAD_KEYS
        else:
            payload_keys = self.OPENAI_PAYLOAD_KEYS
        self._copy_present(kwargs, payload, payload_keys)
        # tools 默认值不在转换层注入：非伪装客户端纯透传客户端字段（未传 tools 则不发 tools）；
        # 伪装客户端由后续默认值补全层（_apply_client_body_defaults / CLIENT_BODY_DEFAULTS）按 preset 决定是否补 tools。
        if kwargs.get("_skip_client_preset_body"):
            return payload
        if kwargs.get("_from_anthropic") or kwargs.get("_from_responses"):
            return payload
        payload = self._apply_client_preset_body(payload, "chat", kwargs.get("client_type"), client_preset_override=kwargs.get("client_preset"))
        preset_name = self._effective_client_preset("chat", kwargs.get("client_preset"))
        if preset_name == "codex-openai" and "input" not in payload:
            payload = dict(payload)
            payload["input"] = openai_messages_to_responses_payload(
                payload.get("model") or self._upstream_model_id(model_id),
                payload.get("messages") or messages,
                stream,
                {},
            ).get("input", [])
        return payload

    def _build_responses_payload(self, model_id: str, messages: list[dict], stream: bool, **kwargs) -> dict:
        raw_body = kwargs.get("_raw_responses_body")
        if isinstance(raw_body, dict) and raw_body.get("input") is not None:
            data = {k: v for k, v in raw_body.items() if k not in ("stream", "model")}
            if isinstance(data.get("input"), list):
                data["input"] = normalize_responses_input(data.get("input"))
            data["model"] = self._upstream_model_id(model_id)
            data["stream"] = stream
            client_type = kwargs.get("client_type")
            return self._apply_client_preset_body(data, "responses", client_type, apply_defaults=True, client_preset_override=kwargs.get("client_preset"))
        if kwargs.get("_from_anthropic"):
            payload_kwargs = {k: kwargs[k] for k in self.RESPONSES_FROM_ANTHROPIC_PAYLOAD_KEYS if kwargs.get(k) is not None}
        elif kwargs.get("_from_openai"):
            payload_kwargs = {k: kwargs[k] for k in self.RESPONSES_FROM_OPENAI_PAYLOAD_KEYS if kwargs.get(k) is not None}
        else:
            payload_kwargs = kwargs
        data = openai_messages_to_responses_payload(self._upstream_model_id(model_id), messages, stream, payload_kwargs)
        return self._apply_client_preset_body(data, "responses", kwargs.get("client_type"), apply_defaults=True, client_preset_override=kwargs.get("client_preset"))

    def _openai_request_to_anthropic(self, payload: dict) -> dict:
        try:
            system_parts, messages = openai_messages_to_anthropic_messages(payload.get("messages", []))
        except ValueError as e:
            raise HTTPException(status_code=400, detail={
                "error": {
                    "message": str(e),
                    "type": "invalid_request_error",
                    "code": "invalid_message_content",
                    "param": "messages",
                }
            }) from e

        data = {
            "model": payload.get("model"),
            "messages": messages,
            "stream": payload.get("stream", False),
        }
        if payload.get("max_tokens") is not None:
            data["max_tokens"] = payload.get("max_tokens")
        if system_parts:
            data["system"] = "\n\n".join(system_parts)
        for key in ("temperature", "top_p", "top_k", "metadata", "service_tier", "container", "context_management", "mcp_servers"):
            if payload.get(key) is not None:
                data[key] = payload[key]
        if payload.get("thinking") is not None:
            data["thinking"] = payload["thinking"]
        if payload.get("stop") is not None:
            data["stop_sequences"] = payload["stop"] if isinstance(payload["stop"], list) else [payload["stop"]]
        if payload.get("tools"):
            data["tools"] = [
                self._openai_tool_to_anthropic(t)
                for t in payload["tools"]
                if isinstance(t, dict) and t.get("type") == "function"
            ]
        if payload.get("tool_choice") is not None:
            data["tool_choice"] = self._openai_tool_choice_to_anthropic(payload["tool_choice"])
        # 跨协议 thinking 映射：OpenAI reasoning_effort → Anthropic thinking (+ output_config.effort)
        # effort 值域对齐：OpenAI 的 xhigh ↔ Anthropic 的 max，其余原样。
        if payload.get("thinking") is None:
            effort = payload.get("reasoning_effort")
            if effort in ("minimal", "none"):
                data["thinking"] = {"type": "disabled"}
            elif effort in ("low", "medium", "high", "xhigh"):
                data["thinking"] = {"type": "enabled", "budget_tokens": payload.get("thinking_budget") or 1024}
                data["output_config"] = {"effort": "max" if effort == "xhigh" else effort}
        if payload.get("_skip_client_preset_body"):
            return self._drop_tool_choice_without_tools(data)
        return self._apply_client_preset_body(data, "anthropic", payload.get("client_type"), client_preset_override=payload.get("client_preset"))

    @staticmethod
    def _openai_tool_to_anthropic(tool: dict) -> dict:
        fn = tool.get("function") or {}
        if not isinstance(fn, dict):
            fn = {}
        return {
            "name": fn.get("name") or "tool",
            "description": fn.get("description", ""),
            "input_schema": fn.get("parameters") or {"type": "object", "properties": {}},
        }

    @staticmethod
    def _openai_tool_choice_to_anthropic(tool_choice):
        if isinstance(tool_choice, dict):
            if tool_choice.get("type") == "function":
                return {"type": "tool", "name": (tool_choice.get("function") or {}).get("name", "")}
            return tool_choice
        if tool_choice == "required":
            return {"type": "any"}
        if tool_choice in ("auto", "none"):
            return {"type": tool_choice}
        return tool_choice

    @staticmethod
    def _workbuddy_headers(headers: dict, kwargs: dict | None = None) -> dict:
        """为 WorkBuddy 伪装请求每请求现场生成 trace/会话类头。

        authorization / x-api-key / x-user-id 不在此处生成（走账号运行态）。
        trace_id/span_id/parent_span_id 用 uuid4 现场取，保证每次请求唯一——
        硬编码样本值会被上游 dedup/校验，不符真实客户端行为。
        会话类头（x-conversation-* / acp-connection-id）同样每请求新生成；
        若入站透传了 client_session_id / client_request_id（同协议直通场景，
        呼应 protocol_passthrough 策略），则覆盖对应 conversation id，不另造新值。
        """
        kwargs = kwargs or {}
        trace_id = uuid.uuid4().hex
        span_id = uuid.uuid4().hex[:16]
        parent_span_id = uuid.uuid4().hex[:16]
        # 会话/请求 id：优先透传入站值，否则新生成。
        conversation_id = str(kwargs.get("client_session_id") or uuid.uuid4())
        conversation_request_id = str(kwargs.get("client_request_id") or uuid.uuid4())
        next_headers = dict(headers)
        next_headers.update({
            "x-trace-id": trace_id,
            "x-request-id": trace_id,
            "x-b3-traceid": trace_id,
            "x-b3-spanid": span_id,
            "x-b3-parentspanid": parent_span_id,
            "x-b3-sampled": "1",
            "b3": f"{trace_id}-{span_id}-1-{parent_span_id}",
            "traceparent": f"00-{trace_id}-{span_id}-01",
            "x-conversation-id": conversation_id,
            "x-conversation-request-id": conversation_request_id,
            "x-conversation-message-id": str(uuid.uuid4()),
            "acp-connection-id": str(uuid.uuid4()),
        })
        return next_headers

    @staticmethod
    def _codex_headers(headers: dict) -> dict:
        session_id = headers.get("session-id") or headers.get("x-client-request-id") or "019ea213-658d-78a1-97bb-cf61a69729d8"
        thread_id = headers.get("thread-id") or session_id
        window_id = headers.get("x-codex-window-id") or f"{session_id}:0"
        turn_metadata = {
            "session_id": session_id,
            "thread_id": thread_id,
            "thread_source": "user",
            "turn_id": "019ea2bd-a57f-7f11-9f4b-9001bfc8cc9c",
            "sandbox": "windows_elevated",
            "turn_started_at_unix_ms": 1780846798451,
            "workspace_kind": "projectless",
            "request_kind": "turn",
            "window_id": window_id,
        }
        headers["x-client-request-id"] = session_id
        headers["session-id"] = session_id
        headers["thread-id"] = thread_id
        headers["x-codex-window-id"] = window_id
        headers["x-codex-turn-metadata"] = json.dumps(turn_metadata, ensure_ascii=False, separators=(",", ":"))
        return headers

    def _headers(self, endpoint: str | dict | None = None, apply_preset: bool = True, kwargs: dict | None = None) -> dict:
        if isinstance(endpoint, dict) and kwargs is None:
            kwargs = endpoint
            endpoint = None
        kwargs = kwargs or {}
        # 认证头按「真实上游协议」决定，与出站 URL（_chat_url）同源：活跃协议行 protocol > 渠道主协议。
        # 关键：不能用传入的 endpoint 参数，也不能用 client_preset 的模拟目标协议——
        #   各 chat 方法传给 _headers 的 endpoint 是「payload 构造 / 伪装客户端」协议
        #   （_resolve_build_endpoint 会把 protocol=openai + client_preset=claude-code
        #   解析成 anthropic 去构造 payload），但真实上游仍是 OpenAI 中转，只认
        #   Authorization: Bearer。认证方式是真实上游的属性，client_preset 只改 payload
        #   形态与伪装头，绝不改上游鉴权。
        # 反向的多协议场景（主协议 anthropic 的渠道路由到 responses 协议行出站，URL 为
        #   /v1/responses）：活跃协议行 protocol=responses，认证随之走 Bearer，与 URL 一致，
        #   不会把 x-api-key 发给只认 Bearer 的 responses 端点。
        active = self._active_chat_protocol(kwargs)
        if active and active.get("protocol"):
            auth_protocol = str(active.get("protocol")).lower()
        else:
            auth_protocol = self.protocol
        headers = {
            "Content-Type": "application/json",
        }
        if auth_protocol == "anthropic":
            headers["x-api-key"] = self.api_key
            headers["anthropic-version"] = "2023-06-01"
        elif auth_protocol == "gemini":
            if self.auth_header_style in ("bearer", "authorization", "qoder"):
                headers["Authorization"] = f"Bearer {self.api_key}"
            else:
                headers["x-goog-api-key"] = self.api_key
        else:
            headers["Authorization"] = f"Bearer {self.api_key}"
        if not apply_preset:
            return headers
        preset_name = self._effective_client_preset(endpoint if isinstance(endpoint, str) else None, kwargs.get("client_preset"))
        active = self._active_chat_protocol(kwargs)
        if active and active.get("client_preset"):
            preset_name = str(active.get("client_preset") or "none").lower()
        preset = dict(self.CLIENT_PRESETS.get(preset_name) or {})
        if preset_name == "codex-cli" or preset_name == "codex-openai":
            preset = self._codex_headers(preset)
        elif preset_name == "workbuddy":
            preset = self._workbuddy_headers(preset, kwargs)
        for k, v in preset.items():
            if k.lower() == "anthropic-beta" and headers.get("anthropic-beta"):
                merged = headers["anthropic-beta"] + "," + v
                seen, parts = set(), []
                for token in merged.split(","):
                    token = token.strip()
                    if token and token not in seen:
                        seen.add(token)
                        parts.append(token)
                headers["anthropic-beta"] = ",".join(parts)
            else:
                headers[k] = v
        client_session_id = kwargs.get("client_session_id")
        client_request_id = kwargs.get("client_request_id")
        if client_session_id:
            if preset_name == "claude-code":
                headers["x-claude-code-session-id"] = str(client_session_id)
            elif preset_name == "codex-cli":
                headers["session-id"] = str(client_session_id)
            elif preset_name in ("opencode", "opencode-cli"):
                headers["x-session-affinity"] = str(client_session_id)
            else:
                headers.setdefault("x-session-id", str(client_session_id))
        if client_request_id:
            headers["x-client-request-id"] = str(client_request_id)
        # 协议行 header 模板覆盖（最后合并，优先级最高，仅键值对覆盖，不删协议鉴权头）。
        # 模板 headers 由运行时异步解析系统 header 模板库；解析失败或模板不存在时不覆盖。
        header_template_id = active.get("header_template") if active else None
        if header_template_id:
            try:
                template_headers = _resolve_header_template_sync(header_template_id)
            except Exception:
                template_headers = None
            if isinstance(template_headers, dict):
                for k, v in template_headers.items():
                    if v is None:
                        continue
                    headers[str(k)] = _render_header_template_value(v, kwargs)
        return headers

    @staticmethod
    def _anthropic_beta_for_payload(data: dict) -> str:
        if not isinstance(data, dict):
            return ""
        flags = []
        if data.get("context_management") is not None:
            flags.append("context-management-2025-06-27")
        if data.get("mcp_servers") is not None:
            flags.append("mcp-client-2025-04-04")
        if data.get("container") is not None:
            flags.append("code-execution-2025-05-22")
        return ",".join(flags)

    def _anthropic_headers(self, data: dict, kwargs: dict | None = None, apply_preset: bool = True) -> dict:
        headers = self._headers("anthropic", apply_preset=apply_preset, kwargs=kwargs)
        if self.protocol != "anthropic":
            return headers
        beta = self._anthropic_beta_for_payload(data)
        if beta:
            existing = headers.get("anthropic-beta") or headers.get("Anthropic-Beta") or ""
            merged = ",".join([s for s in [existing, beta] if s])
            seen, parts = set(), []
            for token in merged.split(","):
                token = token.strip()
                if token and token not in seen:
                    seen.add(token)
                    parts.append(token)
            headers["anthropic-beta"] = ",".join(parts)
        return headers

    def _make_session(self, timeout: aiohttp.ClientTimeout | None = None) -> aiohttp.ClientSession:
        # 非流式请求（fetch_models/generate_image 等）沿用渠道 timeout_seconds 作 total 上限，
        # 与历史行为一致；再经基类工厂装 url_prefix 前缀转发拦截。
        return super()._make_session(
            timeout=timeout if timeout is not None else aiohttp.ClientTimeout(total=self.timeout_seconds),
        )

    async def generate_image(self, model_id: str, prompt: str, **kwargs) -> dict:
        payload = {
            "model": self._upstream_model_id(model_id),
            "prompt": prompt,
        }
        self._copy_present(kwargs, payload, (
            "size", "quality", "n", "response_format", "style", "user", "image", "input_image", "input_image_mime_type",
        ))
        return await self._post_media(self._image_url(kwargs), payload, "image", kwargs)

    async def generate_video(self, model_id: str, prompt: str, **kwargs) -> dict:
        if not self.supports_video_generation:
            raise HTTPException(status_code=400, detail=f"渠道 {self.PROVIDER_NAME} 不支持视频生成")
        payload = {
            "model": self._upstream_model_id(model_id),
            "prompt": prompt,
        }
        self._copy_present(kwargs, payload, (
            "size", "duration", "seconds", "fps", "resolution", "quality", "n", "response_format", "user",
            "image", "input_image", "input_image_mime_type",
        ))
        return await self._post_media(self._video_url(kwargs), payload, "video", kwargs)

    async def generate_speech(self, model_id: str, text: str, **kwargs) -> dict:
        if not self.supports_tts:
            raise HTTPException(status_code=400, detail=f"渠道 {self.PROVIDER_NAME} 不支持语音合成")
        payload = {
            "model": self._upstream_model_id(model_id),
            "input": text,
        }
        self._copy_present(kwargs, payload, (
            "voice", "response_format", "speed", "instructions", "user",
        ))
        return await self._post_media(self._speech_url(kwargs), payload, "tts", kwargs)

    async def _post_media(self, url: str, payload: dict, endpoint: str, kwargs: dict) -> dict:
        headers = self._headers("openai", kwargs=kwargs)
        await self.record_router_request_headers(headers, kwargs)
        await self.record_router_request_body(payload, kwargs)
        await self.record_router_request_path(url, kwargs)
        try:
            async with self._make_session() as session:
                async with session.post(url, headers=headers, json=payload, proxy=self.proxy) as response:
                    await self.record_response_headers({**dict(response.headers), ":status": str(response.status)}, kwargs)
                    text = await response.text()
                    try:
                        data = json.loads(text) if text else {}
                    except (json.JSONDecodeError, ValueError):
                        data = text
                    await self.record_router_response_body(data, kwargs)
                    if response.status >= 400:
                        self._raise_upstream_error(data, response.status)
                    if isinstance(data, dict):
                        return data
                    return {"created": int(time.time()), "data": [{"url": data}]}
        except HTTPException:
            raise
        except Exception as e:
            raise HTTPException(status_code=502, detail=f"{endpoint} generation upstream error: {format_aiohttp_error(e, url)}")

    def _chat_url(self, kwargs: dict | None = None) -> str:
        channel = getattr(self, "_channel", None)
        if channel is not None:
            active = channel.active_chat_protocol(kwargs)
            if active and active.get("path"):
                return self._url(active["path"])
            if channel.chat_path:
                return self._url(channel.chat_path)
            if channel.protocol == "anthropic":
                return self._url("/v1/messages")
            if channel.protocol == "responses":
                return self._url("/v1/responses")
            return self._url("/v1/chat/completions")
        active = self._active_chat_protocol(kwargs)
        if active and active.get("path"):
            return self._url(active["path"])
        if self.chat_path:
            return self._url(self.chat_path)
        if self.protocol == "anthropic":
            return self._url("/v1/messages")
        if self.protocol == "responses":
            return self._url("/v1/responses")
        return self._url("/v1/chat/completions")

    def _image_url(self, kwargs: dict | None = None) -> str:
        channel = getattr(self, "_channel", None)
        if channel is not None:
            return self._url(channel.image_path or "/v1/images/generations")
        return self._url(self.image_path or "/v1/images/generations")

    def _video_url(self, kwargs: dict | None = None) -> str:
        channel = getattr(self, "_channel", None)
        if channel is not None:
            return self._url(channel.video_path or "/v1/videos/generations")
        return self._url(self.video_path or "/v1/videos/generations")

    def _speech_url(self, kwargs: dict | None = None) -> str:
        channel = getattr(self, "_channel", None)
        if channel is not None:
            return self._url(channel.speech_path or "/v1/audio/speech")
        return self._url(self.speech_path or "/v1/audio/speech")

    def _url(self, path: str) -> str:
        if path.startswith("http://") or path.startswith("https://"):
            return path
        return f"{self.base_url}/{path.lstrip('/')}"

    def _upstream_model_id(self, model_id: str) -> str:
        channel = getattr(self, "_channel", None)
        if channel is not None:
            return channel.resolve_upstream_id(model_id)
        return model_id

    def _public_model_id(self, upstream_model_id: str) -> str:
        return upstream_model_id

    @staticmethod
    def _get_path_value(data: dict, path: str):
        value = data
        for part in path.split("."):
            if isinstance(value, dict):
                value = value.get(part)
            else:
                return None
        return value

    @staticmethod
    def _raise_upstream_error(err, default_status: int = 502):
        """根据上游 error 体抛出 HTTPException。"""
        if isinstance(err, dict):
            code = err.get("code") or err.get("status") or err.get("status_code")
            code_text = str(code or "").lower()
            try:
                status = int(code) if code is not None else 0
            except (TypeError, ValueError):
                status = 0
            if not (400 <= status < 600):
                if "rate_limit" in code_text or "cooldown" in code_text:
                    status = 429
                else:
                    status = default_status
            detail = err.get("message") or json.dumps(err, ensure_ascii=False)
        else:
            status = default_status
            detail = str(err)
        if is_degraded_function_error(detail):
            status = 503
            detail = normalize_upstream_error_message(detail)
        raise HTTPException(status_code=status, detail=detail)

    @staticmethod
    def _extract_upstream_error(body) -> tuple[str, object] | None:
        """从上游响应体抽出错误信息，兼容 OpenAI ``error`` 与 Cloudflare ``errors`` 等形状。

        返回 (message, code) 或 None；code 可能为 None。
        """
        if not isinstance(body, dict):
            return None
        err = body.get("error")
        if isinstance(err, dict):
            message = err.get("message")
            if message:
                return str(message), (err.get("code") or err.get("status") or err.get("status_code"))
        elif isinstance(err, str) and err:
            return err, None
        errors = body.get("errors")
        if isinstance(errors, list) and errors:
            first = errors[0]
            if isinstance(first, dict) and first.get("message"):
                return str(first.get("message")), (first.get("code") or first.get("status"))
            if isinstance(first, str) and first:
                return first, None
        elif isinstance(errors, dict) and errors.get("message"):
            return str(errors.get("message")), (errors.get("code") or errors.get("status"))
        return None

    @classmethod
    def _raise_upstream_error_from_body(cls, body) -> None:
        """识别 OpenAI ``error`` / Cloudflare ``errors`` 等错误形状并抛出 HTTPException。

        非错误体（无 error/errors）则不抛。返回原始 body 便于链式调用。
        """
        extracted = cls._extract_upstream_error(body)
        if extracted is None:
            return
        message, code = extracted
        err = {"message": message} if code is None else {"message": message, "code": code}
        cls._raise_upstream_error(err)

    @classmethod
    def _check_openai_sse_error(cls, event_str: str) -> None:
        """检测 OpenAI 兼容 SSE 事件及裸 JSON 尾帧中的上游错误。"""
        for line in event_str.strip().split("\n"):
            if not line.startswith("data:"):
                continue
            payload = line[5:].strip()
            if not payload or payload == "[DONE]":
                continue
            try:
                obj = json.loads(payload)
            except (json.JSONDecodeError, ValueError):
                continue
            if isinstance(obj, dict) and (obj.get("error") or obj.get("errors")):
                cls._raise_upstream_error_from_body(obj)

        # 部分上游会先发 SSE 心跳，最后以 HTTP 200 返回不带 data: 的 JSON 错误。
        # 仅识别“去掉注释后恰好一个完整 JSON 错误对象”，避免扩大普通 SSE 的解析范围。
        bare_lines = [
            line.strip()
            for line in event_str.splitlines()
            if line.strip() and not line.strip().startswith(":")
        ]
        if len(bare_lines) != 1 or bare_lines[0].startswith(("data:", "event:", "id:", "retry:")):
            return
        try:
            obj = json.loads(bare_lines[0])
        except (json.JSONDecodeError, ValueError):
            return
        if isinstance(obj, dict) and (obj.get("error") or obj.get("errors")):
            raise HTTPException(status_code=502, detail=obj)

    @property
    def invitation_interval(self):
        return 0
