from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, AsyncGenerator

import config
from main import (
    _api_key_name,
    _apply_global_request_defaults,
    _build_openai_kwargs,
    validate_api_key,
)
from message_utils import iter_sse_payloads
from rate_limiter import ModelClientPool


@dataclass(slots=True)
class LLMResponse:
    content: str = ""
    tool_calls: list[dict] = field(default_factory=list)
    usage: dict | None = None
    raw: dict = field(default_factory=dict)


class LLMBridge:
    def __init__(self, api_key: str, model: str):
        self.api_key = api_key
        self.model = model

    def fork(self, api_key: str | None = None, model: str | None = None) -> "LLMBridge":
        return LLMBridge(
            api_key=self.api_key if api_key is None else api_key,
            model=self.model if model is None else model,
        )

    async def chat(self, messages: list[dict], tools: list[dict] | None = None) -> LLMResponse:
        kwargs = await self._build_chat_kwargs(messages, tools=tools, stream=False)
        client, _provider_name, account_client = await self._acquire_client(messages)
        try:
            public_model, upstream_model = self._resolve_models(account_client, _provider_name)
            result = None
            async for chunk in client.chat(upstream_model, messages, stream=False, public_model_id=public_model, **kwargs):
                result = chunk
            return self._response_from_dict(result or {})
        finally:
            await account_client.release()

    async def stream_chat(self, messages: list[dict], tools: list[dict] | None = None) -> AsyncGenerator[LLMResponse, None]:
        kwargs = await self._build_chat_kwargs(messages, tools=tools, stream=True)
        client, provider_name, account_client = await self._acquire_client(messages)
        tool_call_state: dict[int, dict] = {}
        try:
            public_model, upstream_model = self._resolve_models(account_client, provider_name)
            async for chunk in client.chat(upstream_model, messages, stream=True, public_model_id=public_model, **kwargs):
                if not isinstance(chunk, str):
                    continue
                for payload in iter_sse_payloads(chunk):
                    if payload == "[DONE]":
                        continue
                    usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else None
                    if usage:
                        yield LLMResponse(usage=usage, raw=payload)
                    for choice in payload.get("choices", []) or []:
                        delta = choice.get("delta") or {}
                        content = delta.get("content") or ""
                        tool_calls = self._merge_stream_tool_calls(tool_call_state, delta.get("tool_calls") or [])
                        if content or tool_calls:
                            yield LLMResponse(content=content, tool_calls=tool_calls, raw=payload)
        finally:
            await account_client.release()

    async def _build_chat_kwargs(self, messages: list[dict], *, tools: list[dict] | None, stream: bool) -> dict:
        body = {"model": self.model, "messages": messages, "stream": stream}
        if tools is not None:
            body["tools"] = tools
        kwargs = _build_openai_kwargs(body)
        return await _apply_global_request_defaults(self.model, kwargs)

    async def _acquire_client(self, messages: list[dict]):
        await validate_api_key(self.api_key)
        api_key_name = await _api_key_name(self.api_key)
        route = await config.Config.resolve_model_route(self.model, self.api_key, api_key_name)
        return await ModelClientPool.acquire_client_with_provider(
            self.model,
            messages=messages,
            route=route,
            api_key=self.api_key,
            operation="chat",
        )

    def _resolve_models(self, account_client: Any, provider_name: str) -> tuple[str, str]:
        route_info = dict(getattr(account_client, "last_route_info", {}) or {})
        public_model = route_info.get("public_model_id") or route_info.get("routed_model") or self.model
        upstream_model = route_info.get("upstream_model_id") or ModelClientPool.resolve_upstream_id(provider_name, public_model)
        return public_model, upstream_model

    @staticmethod
    def _response_from_dict(payload: dict) -> LLMResponse:
        choices = payload.get("choices") or []
        first_choice = choices[0] if choices else {}
        message = first_choice.get("message") or {}
        return LLMResponse(
            content=message.get("content") or "",
            tool_calls=list(message.get("tool_calls") or []),
            usage=payload.get("usage") if isinstance(payload.get("usage"), dict) else None,
            raw=payload,
        )

    @staticmethod
    def _merge_stream_tool_calls(state: dict[int, dict], deltas: list[dict]) -> list[dict]:
        changed: list[dict] = []
        for delta_call in deltas:
            if not isinstance(delta_call, dict):
                continue
            index = int(delta_call.get("index", 0))
            current = state.setdefault(index, {"id": "", "type": "function", "function": {"name": "", "arguments": ""}})
            if delta_call.get("id"):
                current["id"] = delta_call["id"]
            if delta_call.get("type"):
                current["type"] = delta_call["type"]
            function_delta = delta_call.get("function") or {}
            function_state = current.setdefault("function", {"name": "", "arguments": ""})
            if function_delta.get("name"):
                function_state["name"] = function_delta["name"]
            if function_delta.get("arguments"):
                function_state["arguments"] += function_delta["arguments"]
            changed.append({
                "id": current.get("id") or "",
                "type": current.get("type") or "function",
                "function": {
                    "name": function_state.get("name") or "",
                    "arguments": function_state.get("arguments") or "",
                },
            })
        return changed
