"""LLM Bridge — agent 服务侧的 LLM HTTP 客户端。

基于「LLM 管理」配置（agent_llm_configs：base_url / chat_path / api_key / models）
直接通过 HTTP 调用上游 LLM，**不走主系统 providers/渠道体系**。

每次调用写一条 request_logs 记录（provider_name 记 LLM 配置名），使前端请求日志
能查阅 agent 对话的每一轮 LLM 调用（成功/失败均记录，含上游 status、error、usage）。
"""
from __future__ import annotations

import asyncio
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, AsyncGenerator

import aiohttp
from loguru import logger

from message_utils import iter_sse_payloads
from providers.base import make_insecure_connector
from usage_utils import merge_usage


def _new_request_id() -> str:
    return f"req_{uuid.uuid4().hex[:12]}"


@dataclass(slots=True)
class LLMResponse:
    content: str = ""
    tool_calls: list[dict] = field(default_factory=list)
    usage: dict | None = None
    finish_reason: str | None = None
    raw: dict = field(default_factory=dict)


class LLMBridge:
    """基于 LLM 配置的 OpenAI 兼容 HTTP 客户端。

    llm_config: agent_llm_configs 行 dict，含 base_url/chat_path/api_key/protocol/name。
    """

    def __init__(self, llm_config: dict, model: str, *, session_id: str | None = None):
        self.llm_config = llm_config or {}
        self.model = model
        self.session_id = session_id
        self.base_url = (self.llm_config.get("base_url") or "").rstrip("/")
        self.chat_path = self.llm_config.get("chat_path") or "/chat/completions"
        self.api_key = self.llm_config.get("api_key") or ""
        self.name = self.llm_config.get("name") or "llm"
        self.protocol = (self.llm_config.get("protocol") or "openai").lower()

    def fork(self, model: str | None = None, *, session_id: str | None = None) -> "LLMBridge":
        return LLMBridge(
            self.llm_config,
            self.model if model is None else model,
            session_id=self.session_id if session_id is None else session_id,
        )

    def _endpoint(self) -> str:
        path = self.chat_path if self.chat_path.startswith("/") else f"/{self.chat_path}"
        return f"{self.base_url}{path}"

    def _make_session(self) -> aiohttp.ClientSession:
        return aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=600),
            connector=make_insecure_connector(),
        )

    def _headers(self) -> dict:
        return {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }

    def _build_body(self, messages: list[dict], tools: list[dict] | None, stream: bool) -> dict:
        body: dict = {"model": self.model, "messages": messages, "stream": stream}
        if tools:
            body["tools"] = tools
        return body

    async def chat(self, messages: list[dict], tools: list[dict] | None = None) -> LLMResponse:
        """非流式调用上游 LLM，返回 LLMResponse。失败抛异常（保真上游错误信息）。"""
        body = self._build_body(messages, tools, stream=False)
        request_id = _new_request_id()
        start_time = time.time()
        payload: dict | None = None
        upstream_status: str | None = None
        error_text = ""
        try:
            async with self._make_session() as session:
                async with session.post(self._endpoint(), headers=self._headers(), json=body) as resp:
                    upstream_status = str(resp.status)
                    text = await resp.text()
                    if resp.status != 200:
                        error_text = self._extract_error_message(text) or f"HTTP {resp.status}"
                        raise _LLMHttpError(resp.status, error_text, upstream_status)
                    try:
                        payload = await resp.json()
                    except Exception:
                        error_text = f"invalid JSON response: {text[:200]}"
                        raise _LLMHttpError(502, error_text, upstream_status)
            response = self._response_from_dict(payload or {})
        except _LLMHttpError:
            await self._record_log(
                request_id, messages, body, stream=False, start_time=start_time,
                success=False, status="error", upstream_status=upstream_status,
                error=error_text, response_body=None, usage=None,
            )
            raise
        except Exception as e:
            error_text = str(e)
            await self._record_log(
                request_id, messages, body, stream=False, start_time=start_time,
                success=False, status="error", upstream_status=upstream_status,
                error=error_text, response_body=None, usage=None,
            )
            raise

        usage = self._usage_for_stats(payload)
        await self._record_log(
            request_id, messages, body, stream=False, start_time=start_time,
            success=True, status="ok", upstream_status=upstream_status,
            error="", response_body=payload, usage=usage,
        )
        return response

    async def stream_chat(self, messages: list[dict], tools: list[dict] | None = None) -> AsyncGenerator[LLMResponse, None]:
        """流式调用上游 LLM，逐 chunk yield LLMResponse。"""
        body = self._build_body(messages, tools, stream=True)
        request_id = _new_request_id()
        start_time = time.time()
        tool_call_state: dict[int, dict] = {}
        upstream_status: str | None = None
        status = "ok"
        error_text = ""
        usage: dict | None = None
        try:
            async with self._make_session() as session:
                async with session.post(self._endpoint(), headers=self._headers(), json=body) as resp:
                    upstream_status = str(resp.status)
                    if resp.status != 200:
                        text = await resp.text()
                        error_text = self._extract_error_message(text) or f"HTTP {resp.status}"
                        status = "error"
                        raise _LLMHttpError(resp.status, error_text, upstream_status)
                    async for raw_line in resp.content:
                        if not raw_line:
                            continue
                        line = raw_line.decode("utf-8", errors="replace")
                        for payload in iter_sse_payloads(line):
                            if payload == "[DONE]":
                                continue
                            if not isinstance(payload, dict):
                                continue
                            if isinstance(payload.get("usage"), dict):
                                usage = merge_usage(usage, payload["usage"]) if usage else payload["usage"]
                                yield LLMResponse(usage=usage, raw=payload)
                            for choice in payload.get("choices", []) or []:
                                delta = choice.get("delta") or {}
                                content = delta.get("content") or ""
                                tool_calls = self._merge_stream_tool_calls(tool_call_state, delta.get("tool_calls") or [])
                                finish_reason = choice.get("finish_reason") or ""
                                if content or tool_calls or finish_reason:
                                    yield LLMResponse(content=content, tool_calls=tool_calls, finish_reason=finish_reason or None, raw=payload)
        except _LLMHttpError:
            status = "error"
            await self._record_log(
                request_id, messages, body, stream=True, start_time=start_time,
                success=False, status=status, upstream_status=upstream_status,
                error=error_text, response_body=None, usage=usage,
            )
            raise
        except Exception as e:
            status = "error"
            error_text = str(e)
            await self._record_log(
                request_id, messages, body, stream=True, start_time=start_time,
                success=False, status=status, upstream_status=upstream_status,
                error=error_text, response_body=None, usage=usage,
            )
            raise

        await self._record_log(
            request_id, messages, body, stream=True, start_time=start_time,
            success=True, status=status, upstream_status=upstream_status,
            error="", response_body=None, usage=usage,
        )

    # ── 日志记录 ──────────────────────────────────────────────
    async def _record_log(
        self,
        request_id: str,
        messages: list[dict],
        body: dict,
        *,
        stream: bool,
        start_time: float,
        success: bool,
        status: str,
        upstream_status: str | None,
        error: str,
        response_body: dict | None,
        usage: dict | None,
    ) -> None:
        try:
            from db import PostgresClient
            if not PostgresClient.pool:
                return
            prompt_tokens = int((usage or {}).get("prompt_tokens") or 0)
            completion_tokens = int((usage or {}).get("completion_tokens") or 0)
            total_tokens = int((usage or {}).get("total_tokens") or (prompt_tokens + completion_tokens))
            log_data = {
                "request_id": request_id,
                "created_at": start_time,
                "api_key": self.api_key,
                "api_key_name": self.name,
                "provider_name": self.name,
                "account_username": "",
                "model": self.model,
                "actual_model": self.model,
                "upstream_returned_model": "",
                "endpoint": self._endpoint(),
                "client_type": "agent",
                "session_id": self.session_id,
                "success": success,
                "status": status,
                "stream": stream,
                "duration_ms": int((time.time() - start_time) * 1000),
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "total_tokens": total_tokens,
                "request_body": body,
                "response_body": response_body,
                "upstream_status": upstream_status,
                "error": error,
            }
            await PostgresClient.insert_request_log(log_data)
        except Exception as e:
            logger.warning(f"[LLMBridge] 写入 request_log 失败: {e}")

    # ── 工具方法 ──────────────────────────────────────────────
    @staticmethod
    def _extract_error_message(text: str) -> str:
        try:
            import json as _json
            data = _json.loads(text)
            err = data.get("error") if isinstance(data, dict) else None
            if isinstance(err, dict) and err.get("message"):
                return str(err["message"])
            if isinstance(data, dict) and data.get("message"):
                return str(data["message"])
        except Exception:
            pass
        return text[:200]

    @staticmethod
    def _usage_for_stats(payload: dict | None) -> dict | None:
        if isinstance(payload, dict) and isinstance(payload.get("usage"), dict):
            return payload["usage"]
        return None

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


class _LLMHttpError(Exception):
    """上游 LLM 返回非 200，承载 status_code 与保真错误信息。"""

    def __init__(self, status_code: int, message: str, upstream_status: str | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.upstream_status = upstream_status or str(status_code)
        self.message = message
