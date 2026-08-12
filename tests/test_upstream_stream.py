import asyncio
import json

import pytest
from fastapi import HTTPException
from message_utils import make_openai_response
from providers.custom import CustomProvider
from channel import normalize_chat_protocols


class StreamCollectProvider(CustomProvider):
    async def _do_stream_chat(self, model_id, messages, **kwargs):
        yield {"content": "hel", "thinking": "", "tool_calls": []}
        yield {"content": "lo", "thinking": "", "tool_calls": []}
        yield {"content": "", "thinking": "", "tool_calls": [], "usage": {"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3}}


class SSEErrorProvider(CustomProvider):
    async def _do_stream_chat(self, model_id, messages, **kwargs):
        yield 'data: {"error":{"message":"Function id \'3b9748d8-1d85-40e8-8573-0eeaa63a4b63\': DEGRADED function cannot be invoked"}}\n\n'


class NonStreamFallbackProvider(CustomProvider):
    async def _do_non_stream_chat(self, model_id, messages, **kwargs):
        return make_openai_response("chatcmpl_test", model_id, "hello")


def test_stream_openai_error_payload_normalizes_degraded_function():
    import pytest
    from fastapi import HTTPException

    provider = SSEErrorProvider(
        "user",
        "key",
        provider_name="test-provider",
        base_url="https://example.test",
    )

    async def collect():
        chunks = []
        async for chunk in provider.chat("test-model", [{"role": "user", "content": "hi"}], stream=True):
            chunks.append(chunk)
        return chunks

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(collect())

    assert exc_info.value.status_code == 503
    assert exc_info.value.detail == {
        "error": {
            "message": "上游函数临时不可用，已按上游异常处理",
            "type": "server_error",
            "code": "upstream_function_degraded",
        }
    }


def test_openai_sse_error_detects_bare_json_after_heartbeat():
    upstream_error = {
        "error": {
            "message": (
                "This model's maximum context length is 202752 tokens. "
                "However, your messages resulted in 364164 tokens."
            ),
            "type": "bad_response_status_code",
            "param": "",
            "code": "bad_response_status_code",
        }
    }

    with pytest.raises(HTTPException) as exc_info:
        CustomProvider._check_openai_sse_error(
            ": PING\n\n" + json.dumps(upstream_error)
        )

    assert exc_info.value.status_code == 502
    assert exc_info.value.detail == upstream_error


def test_openai_sse_error_ignores_non_error_bare_json():
    CustomProvider._check_openai_sse_error(': PING\n\n{"status":"ok"}')


class CloudflareErrorsProvider(CustomProvider):
    """占位，仅用于通过 ``_do_non_stream_chat`` 触发真实响应。"""
    pass


def _cloudflare_errors_body():
    return {
        "success": False,
        "errors": [{
            "message": "Function id '3b9748d8-1d85-40e8-8573-0eeaa63a4b63': DEGRADED function cannot be invoked",
            "code": "function_degraded",
        }],
    }


def test_non_stream_cloudflare_errors_array_is_raised_and_normalized():
    import pytest
    from fastapi import HTTPException

    provider = CloudflareErrorsProvider(
        "user",
        "key",
        provider_name="test-provider",
        base_url="https://example.test",
        upstream_stream=False,
    )

    # 直接测试 error body 提取器 + 抛异常入口，避免 mock 整条 aiohttp 链路。
    with pytest.raises(HTTPException) as exc_info:
        provider._raise_upstream_error_from_body(_cloudflare_errors_body())

    assert exc_info.value.status_code == 503
    message = exc_info.value.detail
    assert "上游函数临时不可用，已按上游异常处理" in message
    assert "Function id" not in message
    assert "DEGRADED function cannot be invoked" not in message


def test_extract_upstream_error_matches_cloudflare_errors_shape():
    from providers.custom import CustomProvider

    message, code = CustomProvider._extract_upstream_error(_cloudflare_errors_body())
    assert "Function id" in message
    assert code == "function_degraded"


def test_non_stream_client_collects_forced_upstream_stream_response():
    provider = StreamCollectProvider(
        "user",
        "key",
        provider_name="test-provider",
        base_url="https://example.test",
        upstream_stream=True,
    )

    result = asyncio.run(provider._do_non_stream_chat("test-model", [{"role": "user", "content": "hi"}]))

    assert result["choices"][0]["message"]["content"] == "hello"
    assert result["usage"] == {"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3}


def test_stream_client_simulates_stream_when_upstream_stream_disabled():
    provider = NonStreamFallbackProvider(
        "user",
        "key",
        provider_name="test-provider",
        base_url="https://example.test",
        chat_protocols=[{"protocol": "openai", "path": "/v1/chat/completions", "upstream_stream": False}],
    )

    async def collect():
        chunks = []
        async for chunk in CustomProvider._do_stream_chat(provider, "test-model", [{"role": "user", "content": "hi"}]):
            chunks.append(chunk)
        return chunks

    chunks = asyncio.run(collect())

    assert chunks == [{"content": "hello", "thinking": "", "tool_calls": [], "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}}]


# ---------------------------------------------------------------------------
# 上游有真实内容但 usage 缺失 / completion_tokens=0 时，绝不能判失败：
# 流式结束兜底应按内容估算 usage，非流式应删除零 usage 交给 _usage 估算。
# 只有「无内容 + 零 completion」才视为上游空响应。
# ---------------------------------------------------------------------------
from main import (  # noqa: E402
    _chunk_has_stream_content,
    _response_has_content,
    _validate_stream_completion,
    _validate_upstream_usage_payload,
    EmptyNonStreamResponseError,
    IncompleteStreamError,
)


def test_stream_content_detection_accepts_reasoning_dict_chunks():
    # 部分 provider 会先把上游 SSE 解析成 dict，再交给主链路。
    # content 为空但 thinking/reasoning_content 非空，仍属于真实模型输出。
    assert _chunk_has_stream_content({
        "content": "",
        "thinking": "These",
        "tool_calls": [],
        "usage": {"prompt_tokens": 5, "completion_tokens": 0, "total_tokens": 5},
    })
    assert _chunk_has_stream_content({
        "choices": [{"delta": {"content": "", "reasoning_content": " two"}}],
        "usage": None,
    })

    # 已见 reasoning 输出后，结束帧的零 completion usage 不应再判为空流。
    _validate_stream_completion(
        {"prompt_tokens": 5, "completion_tokens": 0, "total_tokens": 5},
        had_content=True,
    )

    # delta.reasoning（OpenRouter/gateway 形态）也属于真实模型输出。
    assert _chunk_has_stream_content({
        "choices": [{"delta": {"content": "", "reasoning": " thinking"}}],
        "usage": None,
    })
    assert _response_has_content({"choices": [{"message": {"reasoning": " thinking"}}]})


def test_stream_content_detection_keeps_empty_dict_chunk_invalid():
    assert not _chunk_has_stream_content({
        "content": "",
        "thinking": "",
        "tool_calls": [],
        "usage": {"prompt_tokens": 5, "completion_tokens": 0, "total_tokens": 5},
    })
    with pytest.raises(IncompleteStreamError):
        _validate_stream_completion(
            {"prompt_tokens": 5, "completion_tokens": 0, "total_tokens": 5},
            had_content=False,
        )


def test_validate_upstream_usage_skips_zero_completion_when_content_present():
    # usage 与 content 同 payload：有内容 → 删 usage、不抛
    payload_with_content_and_zero_usage = {
        "choices": [{"message": {"content": "我把 CodeBuddy 的 UA/版本头补齐。"}}],
        "usage": {"prompt_tokens": 1, "completion_tokens": 0, "total_tokens": 1},
    }
    _validate_upstream_usage_payload(payload_with_content_and_zero_usage, stream=False)
    assert "usage" not in payload_with_content_and_zero_usage

    # usage 与 content 分属不同 chunk：同 attempt 累计已见过内容 → 不抛
    _validate_upstream_usage_payload(
        {"usage": {"prompt_tokens": 1, "completion_tokens": 0, "total_tokens": 1}},
        stream=False,
        had_content=True,
    )

    # Anthropic 直通形态：content 为非空 list、usage output_tokens=0 → 不抛、删 usage
    anthropic_payload = {
        "id": "msg_x",
        "type": "message",
        "content": [{"type": "text", "text": "hello"}],
        "usage": {"input_tokens": 5, "output_tokens": 0},
    }
    _validate_upstream_usage_payload(anthropic_payload, stream=False)
    assert "usage" not in anthropic_payload


def test_validate_upstream_usage_fails_on_empty_response_with_zero_completion():
    import pytest

    with pytest.raises(EmptyNonStreamResponseError):
        _validate_upstream_usage_payload(
            {"usage": {"prompt_tokens": 1, "completion_tokens": 0, "total_tokens": 1}},
            stream=False,
            had_content=False,
        )


# ---------------------------------------------------------------------------
# 部分上游在结束帧会回非法 "delta": []（应为 dict）。所有 OpenAI delta 解析路径
# 必须兜底成空 dict，保留 finish_reason，不能抛 'list' object has no attribute 'get'。
# ---------------------------------------------------------------------------
from message_utils import convert_stream_to_anthropic as _csa  # noqa: E402


def _bailu_chunks():
    return [
        'data: {"id":"x","object":"chat.completion.chunk","model":"bailu-2.7-free","choices":[{"index":0,"delta":{"reasoning_content":"嗯","role":"assistant"},"finish_reason":null}]}\n\n',
        'data: {"id":"x","object":"chat.completion.chunk","model":"bailu-2.7-free","choices":[{"index":0,"delta":{"content":"你的"},"finish_reason":null}]}\n\n',
        'data: {"id":"x","object":"chat.completion.chunk","model":"bailu-2.7-free","choices":[{"index":0,"delta":[],"finish_reason":null}]}\n\n',
        'data: {"id":"x","object":"chat.completion.chunk","model":"bailu-2.7-free","choices":[{"index":0,"delta":[],"finish_reason":"stop"}]}\n\n',
        'data: [DONE]\n\n',
    ]


def test_convert_stream_to_anthropic_tolerates_list_delta():
    async def gen():
        for c in _bailu_chunks():
            yield c

    events: list[str] = []

    async def collect():
        async for ev in _csa(gen(), "bailu-2.7-free"):
            events.append(ev)

    asyncio.run(collect())

    types = [l for ev in events for l in ev.splitlines() if l.startswith("event:")]
    assert types[0] == "event: message_start"
    assert types[-1] == "event: message_stop"
    assert any("thinking_delta" in ev for ev in events)
    assert any("text_delta" in ev for ev in events)
    assert any('"stop_reason": "end_turn"' in ev for ev in events)


def test_convert_stream_to_anthropic_fallback_estimates_input_and_output_usage():
    """上游不返回 usage 时，message_start / message_delta 必须按请求和输出内容兜底估算。"""
    import json as _json

    async def gen():
        # 无任何 usage chunk，纯内容 + 结束
        yield 'data: {"id":"x","object":"chat.completion.chunk","model":"m","choices":[{"index":0,"delta":{"content":"你的吗？"},"finish_reason":null}]}\n\n'
        yield 'data: {"id":"x","choices":[{"index":0,"delta":[],"finish_reason":"stop"}]}\n\n'
        yield "data: [DONE]\n\n"

    events: list[str] = []

    async def collect():
        async for ev in _csa(
            gen(),
            "m",
            request_messages=[{"role": "user", "content": "你在吗"}],
        ):
            events.append(ev)

    asyncio.run(collect())

    message_start_line = next(
        line for ev in events for line in ev.splitlines()
        if line.startswith("data:") and '"message_start"' in line
    )
    message_delta_line = next(
        line for ev in events for line in ev.splitlines()
        if line.startswith("data:") and '"message_delta"' in line
    )

    start_usage = _json.loads(message_start_line[5:].strip())["message"]["usage"]
    delta_usage = _json.loads(message_delta_line[5:].strip())["usage"]

    assert start_usage["input_tokens"] > 0, start_usage  # 由请求估算
    assert delta_usage["output_tokens"] > 0, delta_usage  # 由输出内容估算
    assert delta_usage["input_tokens"] >= start_usage["input_tokens"], delta_usage


def test_parse_sse_data_tolerates_list_delta():
    from providers.base import BaseProvider

    content, thinking, tool_calls = BaseProvider.parse_sse_data(
        'data: {"choices":[{"index":0,"delta":[],"finish_reason":"stop"}]}\n\n'
    )
    assert content == "" and thinking == "" and tool_calls == []

    content, thinking, tool_calls = BaseProvider.parse_sse_data(
        'data: {"choices":[{"index":0,"delta":{"content":"hi","reasoning_content":"想"},"finish_reason":null}]}\n\n'
    )
    assert content == "hi" and thinking == "想" and tool_calls == []




# ---------------------------------------------------------------------------
# 端到端：发送给上游的请求体 stream 字段必须跟随渠道 upstream_stream 配置，
# 而不是客户端请求的 stream。捕获实际发往上游的 payload 验证。
# ---------------------------------------------------------------------------


class _FakeResp:
    def __init__(self):
        self.status = 200
        self.headers = {}

    async def text(self):
        return '{"choices":[{"message":{"content":"hi"}}]}'

    async def read(self):
        return b'{"choices":[{"message":{"content":"hi"}}]}'

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


class _FakeSession:
    def __init__(self, capture):
        self._capture = capture

    def post(self, url, headers=None, json=None, data=None, proxy=None):
        self._capture.append(json if isinstance(json, dict) else {})
        return _FakeResp()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


class UpstreamCaptureProvider(CustomProvider):
    """记录所有发往上游的请求体，用于断言 stream 字段。"""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.captured_bodies = []

    async def send_sse_request(self, method, url, headers, on_headers=None, **kwargs):
        body = kwargs.get("json")
        self.captured_bodies.append(body if isinstance(body, dict) else {})
        yield 'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n'
        yield 'data: [DONE]\n\n'

    def _make_session(self):
        return _FakeSession(self.captured_bodies)


def _run_chat(client_stream: bool, provider_stream: bool):
    provider = UpstreamCaptureProvider(
        "user",
        "key",
        provider_name="test-provider",
        base_url="https://example.test",
        protocol="openai",
        upstream_stream=provider_stream,
    )

    async def go():
        async for _ in provider.chat("test-model", [{"role": "user", "content": "hi"}], stream=client_stream):
            pass

    asyncio.run(go())
    return provider.captured_bodies


def test_client_nonstream_with_channel_stream_sends_upstream_stream_true():
    """客户端非流式 + 渠道配置流式：发给上游的 stream 必须是 true。"""
    bodies = _run_chat(client_stream=False, provider_stream=True)
    assert bodies, "no upstream body captured"
    assert all(b.get("stream") is True for b in bodies), bodies


def test_client_stream_with_channel_nonstream_sends_upstream_stream_false():
    """客户端流式 + 渠道配置非流式：发给上游的 stream 必须是 false。"""
    bodies = _run_chat(client_stream=True, provider_stream=False)
    assert bodies, "no upstream body captured"
    assert all(b.get("stream") is False for b in bodies), bodies


def test_client_stream_matches_channel_stream():
    """客户端与渠道一致时：上游 stream 跟随渠道配置。"""
    bodies_stream = _run_chat(client_stream=True, provider_stream=True)
    assert all(b.get("stream") is True for b in bodies_stream), bodies_stream

    bodies_nonstream = _run_chat(client_stream=False, provider_stream=False)
    assert all(b.get("stream") is False for b in bodies_nonstream), bodies_nonstream


def _run_chat_with_protocols(client_stream: bool, upstream_stream):
    """用显式 chat_protocols 行（含三态 upstream_stream）驱动 provider。"""
    provider = UpstreamCaptureProvider(
        "user",
        "key",
        provider_name="test-provider",
        base_url="https://example.test",
        protocol="openai",
        chat_protocols=[{
            "id": "openai-chat-0",
            "enabled": True,
            "protocol": "openai",
            "path": "/v1/chat/completions",
            "upstream_stream": upstream_stream,
            "client_preset": "none",
            "header_template": "",
            "models": [],
        }],
    )

    async def go():
        async for _ in provider.chat("test-model", [{"role": "user", "content": "hi"}], stream=client_stream):
            pass

    asyncio.run(go())
    return provider.captured_bodies


def test_auto_follows_client_stream_true():
    """auto（随客户端）：客户端流式 → 上游 stream 必须为 true。"""
    bodies = _run_chat_with_protocols(client_stream=True, upstream_stream="auto")
    assert bodies, "no upstream body captured"
    assert all(b.get("stream") is True for b in bodies), bodies


def test_auto_follows_client_stream_false():
    """auto（随客户端）：客户端非流式 → 上游 stream 必须为 false。"""
    bodies = _run_chat_with_protocols(client_stream=False, upstream_stream="auto")
    assert bodies, "no upstream body captured"
    assert all(b.get("stream") is False for b in bodies), bodies


def test_explicit_true_via_protocols_overrides_client():
    """协议行固定开：客户端非流式也强制上游 stream=true。"""
    bodies = _run_chat_with_protocols(client_stream=False, upstream_stream=True)
    assert bodies, "no upstream body captured"
    assert all(b.get("stream") is True for b in bodies), bodies


def test_explicit_false_via_protocols_overrides_client():
    """协议行固定关：客户端流式也强制上游 stream=false。"""
    bodies = _run_chat_with_protocols(client_stream=True, upstream_stream=False)
    assert bodies, "no upstream body captured"
    assert all(b.get("stream") is False for b in bodies), bodies


# ---------------------------------------------------------------------------
# 回归：上游错误帧务必立即转异常、不能原样透传/continue 吞掉。
# custom Anthropic 直通流/转写流、eaichat 流式/非流式、xiaomi 流式/非流式
# 现在统一把检测到的错误转 HTTPException → 由 _chat_with_retry 切换账号重试。
# ---------------------------------------------------------------------------

class _ErrorSSEFeedProvider(CustomProvider):
    """可注入 send_sse_request 产出的 provider 基类，用于模拟上游 SSE 错误帧。"""
    def __init__(self, events: list[str] | None = None, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._events = events or []

    async def send_sse_request(self, method, url, headers, on_headers=None, **kwargs):
        for ev in self._events:
            yield ev


def test_anthropic_passthrough_stream_raises_on_openai_style_error_frame():
    """Anthropic 直通流收到 OpenAI 风格 {"error":...} 帧（无 type 字段）必须抛异常。

    修复前：parse_sse_type 返回 event_type="" → 绕过 ``if event_type=="error"``
    → 原样 ``yield event`` 透传给客户端。
    修复后：兜底 ``if isinstance(payload, dict) and payload.get("error")`` 拦截。
    """
    import pytest

    provider = _ErrorSSEFeedProvider(
        events=[
            'data: {"error":{"message":"Console API returned 429","type":"upstream_error","code":"upstream_error"}}\\n\\n',
            'data: {"type":"message","usage":{"input_tokens":100,"output_tokens":0}}\\n\\n',
            'data: [DONE]\\n\\n',
        ],
        username="user", password="key",
        provider_name="test-anthropic", base_url="https://example.test",
        protocol="anthropic",
    )

    async def collect():
        async for _ in provider._anthropic_passthrough_stream(
            "claude-sonnet-4-5", {"messages": [{"role":"user","content":"hi"}]},
        ):
            pass

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(collect())

    assert exc_info.value.status_code == 502
    detail = exc_info.value.detail
    assert "Console API returned 429" in detail


def test_anthropic_stream_chat_raises_on_openai_style_error_frame():
    """Anthropic 转写流（生成 OpenAI chunk 的 _anthropic_stream_chat）收到 OpenAI 风格
    error 帧也必须抛异常（与 passthrough 一致的兜底逻辑）。
    """
    import pytest

    provider = _ErrorSSEFeedProvider(
        events=[
            'data: {"error":{"message":"Rate limit exceeded","type":"rate_limit_error","code":"rate_limit_exceeded"}}\\n\\n',
        ],
        username="user", password="key",
        provider_name="test-anthropic", base_url="https://example.test",
        protocol="anthropic",
    )

    async def collect():
        async for _ in provider._anthropic_stream_chat(
            "claude-sonnet-4-5", {"messages": [{"role":"user","content":"hi"}]},
        ):
            pass

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(collect())

    assert exc_info.value.status_code == 429
    assert "Rate limit exceeded" in exc_info.value.detail



def test_eai_chat_tools_are_injected_locally_not_sent_upstream():
    from providers.eaichat import EaiChatProvider

    class _TestEaiChat(EaiChatProvider):
        def __init__(self, username="test", password="test", **kwargs):
            super().__init__(username, password, **kwargs)
            self.tenant_id = "test-tenant"
            EaiChatProvider._model_key_map["eaichat-model"] = "eaichat-model"
            self.payload = None

        async def init_auth(self, is_check=False):
            return True

        async def send_sse_request(self, method, url, headers, **kwargs):
            self.payload = json.loads(kwargs["data"])
            yield 'data: {"choices":[{"delta":{"content":"ok"}}]}\n\n'

    provider = _TestEaiChat()

    async def collect():
        async for _ in provider._do_stream_chat(
            "eaichat-model",
            [{"role": "user", "content": "hi"}],
            tools=[{
                "type": "function",
                "function": {
                    "name": "lookup",
                    "description": "lookup data",
                    "parameters": {"type": "object", "properties": {}},
                },
            }],
        ):
            pass

    asyncio.run(collect())

    assert provider.payload is not None
    assert "tools" not in provider.payload
    assert provider.payload["messages"][0]["role"] == "system"
    assert "<tool_instructions" in provider.payload["messages"][0]["content"]
    assert provider.payload["messages"][1]["content"] == "hi"


def test_eai_chat_stream_raises_on_bare_json_error():
    """EaiChat 流式收到裸 JSON 错误帧 {"code":...,"message":...} 即抛异常。

    修复前：continue 吞掉 → 下游可能收到空响应/误判成功。
    """
    import pytest
    from providers.eaichat import EaiChatProvider

    class _TestEaiChat(EaiChatProvider):
        def __init__(self, username="test", password="test", **kwargs):
            super().__init__(username, password, **kwargs)
            self.tenant_id = "test-tenant"
            self.token = "test-token"
            self.ssid = "test-ssid"
            # 预置模型映射，避免 _do_stream_chat 触发 fetch_model_list 网络调用
            EaiChatProvider._model_key_map["eaichat-model"] = "eaichat-model"

        async def init_auth(self, is_check=False):
            self.tenant_id = self.tenant_id or "test-tenant"
            return True

        async def send_sse_request(self, method, url, headers, on_headers=None, **kwargs):
            yield '{"code": 429, "message": "Too Many Requests"}\\n\\n'

    provider = _TestEaiChat()

    async def collect():
        async for _ in provider._do_stream_chat(
            "eaichat-model", [{"role": "user", "content": "hi"}],
        ):
            pass

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(collect())

    assert exc_info.value.status_code == 429
    assert "Too Many Requests" in exc_info.value.detail


def test_eai_chat_non_stream_raises_on_bare_json_error():
    """EaiChat 非流式收到裸 JSON 错误帧也必须抛异常。"""
    import pytest
    from providers.eaichat import EaiChatProvider

    class _TestEaiChat(EaiChatProvider):
        def __init__(self, username="test", password="test", **kwargs):
            super().__init__(username, password, **kwargs)
            self.tenant_id = "test-tenant"
            self.token = "test-token"
            self.ssid = "test-ssid"
            EaiChatProvider._model_key_map["eaichat-model"] = "eaichat-model"

        async def init_auth(self, is_check=False):
            self.tenant_id = self.tenant_id or "test-tenant"
            return True

        async def send_sse_request(self, method, url, headers, on_headers=None, **kwargs):
            yield '{"code": 500, "message": "Internal Server Error"}'

    provider = _TestEaiChat()

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(provider._do_non_stream_chat(
            "eaichat-model", [{"role": "user", "content": "hi"}],
        ))

    assert exc_info.value.status_code == 500
    assert "Internal Server Error" in exc_info.value.detail


def test_eai_chat_stream_raises_on_sse_error_frame_without_choices():
    """EaiChat 流式收到 SSE 帧带 choices=[] + error 字段时必须抛异常。

    修复前：``if not choices: continue`` 吞掉 error 帧。
    """
    import pytest
    from providers.eaichat import EaiChatProvider

    class _TestEaiChat(EaiChatProvider):
        def __init__(self, username="test", password="test", **kwargs):
            super().__init__(username, password, **kwargs)
            self.tenant_id = "test-tenant"
            self.token = "test-token"
            self.ssid = "test-ssid"
            EaiChatProvider._model_key_map["eaichat-model"] = "eaichat-model"

        async def init_auth(self, is_check=False):
            self.tenant_id = self.tenant_id or "test-tenant"
            return True

        async def send_sse_request(self, method, url, headers, on_headers=None, **kwargs):
            yield 'data: {"choices":[],"error":{"message":"Model overloaded","type":"server_error","code":"503"}}'

    provider = _TestEaiChat()

    async def collect():
        async for _ in provider._do_stream_chat(
            "eaichat-model", [{"role": "user", "content": "hi"}],
        ):
            pass

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(collect())

    assert exc_info.value.status_code == 503
    assert "Model overloaded" in exc_info.value.detail


def test_xiaomi_stream_raises_on_bare_json_error():
    """Xiaomi 流式收到裸 JSON 错误帧 {"code":...,"message":...} 即抛异常。

    修复前：continue 吞掉 → 下游可能收到空响应/误判成功。
    """
    import pytest
    from providers.xiaomi import XiaomiProvider

    class _TestXiaomi(XiaomiProvider):
        def __init__(self, username="test", password="test", **kwargs):
            super().__init__(username, password, cookies="xiaomichatbot_ph=test", **kwargs)

        async def init_auth(self, is_check=False):
            return True

        async def _create_conversation(self):
            return "test-conv-id"

        async def _finish_conversation(self, conv_id, content):
            pass

        async def _delete_conversation(self, conv_id):
            pass

        async def send_sse_request(self, method, url, headers, on_headers=None, **kwargs):
            yield '{"code": 1001, "message": "Rate limit"}'

    provider = _TestXiaomi()

    async def collect():
        async for _ in provider._do_stream_chat(
            "test-model", [{"role": "user", "content": "hi"}],
        ):
            pass

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(collect())

    assert exc_info.value.status_code == 400
    assert "Rate limit" in exc_info.value.detail


def test_xiaomi_non_stream_raises_on_bare_json_error():
    """Xiaomi 非流式收到裸 JSON 错误帧也必须抛异常。"""
    import pytest
    from providers.xiaomi import XiaomiProvider

    class _TestXiaomi(XiaomiProvider):
        def __init__(self, username="test", password="test", **kwargs):
            super().__init__(username, password, cookies="xiaomichatbot_ph=test", **kwargs)

        async def init_auth(self, is_check=False):
            return True

        async def _create_conversation(self):
            return "test-conv-id"

        async def _finish_conversation(self, conv_id, content):
            pass

        async def _delete_conversation(self, conv_id):
            pass

        async def send_sse_request(self, method, url, headers, on_headers=None, **kwargs):
            yield '{"code": 500, "message": "Internal Server Error"}'

    provider = _TestXiaomi()

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(provider._do_non_stream_chat(
            "test-model", [{"role": "user", "content": "hi"}],
        ))

    assert exc_info.value.status_code == 400
    assert "Internal Server Error" in exc_info.value.detail


# ---------------------------------------------------------------------------
# MiniMax 等上游把真实 token 统计放在 SSE 注释行（": {...}"）里，
# data: chunk 的 usage 恒为 null。parse_sse_usage 必须能从注释行兜底取 usage，
# 否则计费只能靠内容估算，丢掉上游真实 token 口径。
# ---------------------------------------------------------------------------


def test_parse_sse_usage_reads_comment_line_tokens():
    from providers.base import BaseProvider

    event = (
        'data: {"choices":[{"index":0,"delta":{"content":"<","role":"assistant"},'
        '"finish_reason":null}],"usage":null}\n'
        ': {"input_tokens":18930,"output_tokens":3,"chunk_tokens":1,"cached_tokens":null,'
        '"prefill_worker_id":7587896061590269241,"tokenize_latency":{"secs":0,"nanos":41098861}}\n\n'
    )
    usage = BaseProvider.parse_sse_usage(event)
    assert usage is not None
    assert usage["input_tokens"] == 18930
    assert usage["output_tokens"] == 3


def test_parse_sse_usage_ignores_non_token_comment_lines():
    """普通 keep-alive / ping 注释不含 token 字段，不能被误判成 usage。"""
    from providers.base import BaseProvider

    assert BaseProvider.parse_sse_usage(': keep-alive\n\n') is None
    assert BaseProvider.parse_sse_usage(': {"prefill_worker_id":123,"nanos":456}\n\n') is None
    # data: 层已有 usage 时优先用 data: 层，不看注释
    event = (
        'data: {"choices":[{"delta":{"content":"hi"}}],"usage":{"prompt_tokens":5,"completion_tokens":2,"total_tokens":7}}\n'
        ': {"input_tokens":999,"output_tokens":999}\n\n'
    )
    usage = BaseProvider.parse_sse_usage(event)
    assert usage == {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7}


class MiniMaxCommentUsageProvider(CustomProvider):
    """复刻 MiniMax 流：每个事件由 data: chunk + ": {token 统计}" 注释行组成，
    data: chunk 的 usage 恒为 null，真实 token 累计放在注释行。"""

    _CONTENT = ["<", "block", ">", "yes", "</", "block"]

    async def send_sse_request(self, method, url, headers, on_headers=None, **kwargs):
        input_tokens = 18930
        for i, piece in enumerate(self._CONTENT):
            output_tokens = i + 1
            data = {
                "id": "chatcmpl-mmx",
                "choices": [{"index": 0, "delta": {"content": piece, "role": "assistant"}, "finish_reason": None}],
                "model": "minimaxai/minimax-m3",
                "object": "chat.completion.chunk",
                "usage": None,
            }
            comment = {"input_tokens": input_tokens, "output_tokens": output_tokens, "chunk_tokens": 1, "cached_tokens": None}
            yield f"data: {json.dumps(data)}\n: {json.dumps(comment)}\n\n"
        # 结束帧：finish_reason=stop，仍带累计 token 注释
        final_data = {
            "id": "chatcmpl-mmx",
            "choices": [{"index": 0, "delta": {"content": "", "role": "assistant"}, "finish_reason": "stop"}],
            "model": "minimaxai/minimax-m3",
            "object": "chat.completion.chunk",
            "usage": None,
        }
        final_comment = {"input_tokens": input_tokens, "output_tokens": 7, "chunk_tokens": 1, "cached_tokens": None}
        yield f"data: {json.dumps(final_data)}\n: {json.dumps(final_comment)}\n\n"
        yield "data: [DONE]\n\n"


def test_minimax_comment_usage_flows_to_final_usage_chunk():
    """端到端：MiniMax 注释行 token 统计必须落到最终 usage chunk，而非内容估算。"""
    provider = MiniMaxCommentUsageProvider(
        "user",
        "key",
        provider_name="minimax",
        base_url="https://example.test",
        protocol="openai",
        upstream_stream=True,
    )

    async def collect():
        chunks = []
        async for chunk in provider.chat("minimax-m3", [{"role": "user", "content": "hi"}], stream=True):
            chunks.append(chunk)
        return chunks

    chunks = asyncio.run(collect())

    usage = None
    for chunk in chunks:
        if isinstance(chunk, str) and '"usage"' in chunk:
            for line in chunk.splitlines():
                line = line.strip()
                if not line.startswith("data:"):
                    continue
                body = line[5:].strip()
                if body in ("[DONE]", ""):
                    continue
                obj = json.loads(body)
                if isinstance(obj.get("usage"), dict):
                    usage = obj["usage"]
    assert usage is not None, chunks
    # input_tokens=18930 → prompt_tokens；output_tokens 累计到 7 → completion_tokens
    assert usage["prompt_tokens"] == 18930, usage
    assert usage["completion_tokens"] == 7, usage
    assert usage["total_tokens"] == 18937, usage


# ---------------------------------------------------------------------------
# 回归：convert_stream_to_anthropic 遇到 data:null 帧不能崩溃或中断内容输出。
# json.loads("null") 返回 None，原来代码直接 None.get("choices") 抛 AttributeError，
# 导致流中断、内容丢失、被误判为 zero completion 空响应。
# ---------------------------------------------------------------------------

def test_convert_stream_to_anthropic_tolerates_data_null_frames():
    """data: null 与真实内容帧混合时，转换不崩溃、内容正常输出、output_tokens > 0。"""
    import asyncio as _asyncio
    from message_utils import convert_stream_to_anthropic as _csa

    def _chunk(delta=None, finish_reason=None):
        return json.dumps({
            "id": "msg_test",
            "object": "chat.completion.chunk",
            "created": 1784701667,
            "model": "test-model",
            "choices": [{"delta": delta or {}, "finish_reason": finish_reason, "index": 0}],
            "usage": None,
        })

    async def gen():
        yield f"data: {_chunk({'content': 'Hello', 'role': 'assistant'})}\n\n"
        yield "data: null\n\n"
        yield f"data: {_chunk({'tool_calls': [{'index': 0, 'id': 'tc1', 'type': 'function', 'function': {'name': 'my_tool', 'arguments': ''}}]})}\n\n"
        yield f"data: {_chunk({'tool_calls': [{'index': 0, 'type': 'function', 'function': {'arguments': '{"key": "val"}'}}]})}\n\n"
        yield "data: null\n\n"
        yield f"data: {_chunk({}, finish_reason='tool_calls')}\n\n"
        yield "data: [DONE]\n\n"

    events: list[str] = []

    async def collect():
        async for ev in _csa(gen(), "test-model", request_messages=[{"role": "user", "content": "hi"}]):
            events.append(ev)

    _asyncio.run(collect())

    assert any("text_delta" in ev for ev in events), "文本内容应该输出到 Anthropic 事件"
    assert any("input_json_delta" in ev for ev in events), "tool_calls 应该转为 Anthropic input_json_delta"
    assert any('"type": "message_stop"' in ev for ev in events), "流应正常结束"

    message_delta_line = next(
        line for ev in events for line in ev.splitlines()
        if line.startswith("data:") and '"message_delta"' in line
    )
    delta_obj = json.loads(message_delta_line[5:].strip())
    assert delta_obj["usage"]["output_tokens"] > 0, "有内容时 output_tokens 应 > 0（估算兜底）"


def test_chunk_has_stream_content_on_user_reported_trace_frames():
    """用户 trace 的 content/tool_calls 帧应识别为有内容；data:null 和 [DONE] 不算内容。"""

    def _frame(delta=None, finish_reason=None):
        return f"data: {json.dumps({'id': 'x', 'object': 'chat.completion.chunk', 'choices': [{'delta': delta or {}, 'finish_reason': finish_reason, 'index': 0}], 'usage': None})}\n\n"

    assert _chunk_has_stream_content(_frame({"content": "This"}))
    assert _chunk_has_stream_content(_frame({
        "tool_calls": [{"index": 0, "id": "tc1", "type": "function", "function": {"name": "my_func", "arguments": ""}}]
    }))
    assert _chunk_has_stream_content(_frame({
        "tool_calls": [{"index": 0, "type": "function", "function": {"arguments": '{"key": "val"}'}}]
    }))
    # 空 delta + role 帧不算内容
    assert not _chunk_has_stream_content(_frame({"content": "", "role": "assistant"}))
    # data: null 不算内容
    assert not _chunk_has_stream_content("data: null\n\n")
    # [DONE] 不算内容
    assert not _chunk_has_stream_content("data: [DONE]\n\n")


# ---------------------------------------------------------------------------
# normalize_chat_protocols 三态：auto / true / false / 缺省
# ---------------------------------------------------------------------------

def test_normalize_upstream_stream_three_state():
    rows = normalize_chat_protocols([
        {"protocol": "openai", "path": "/a", "upstream_stream": "auto"},
        {"protocol": "openai", "path": "/b", "upstream_stream": False},
        {"protocol": "openai", "path": "/c", "upstream_stream": True},
        {"protocol": "openai", "path": "/d"},
    ])
    assert rows[0]["upstream_stream"] == "auto"
    assert rows[1]["upstream_stream"] is False
    assert rows[2]["upstream_stream"] is True
    # 缺省沿用既有默认 = 固定开
    assert rows[3]["upstream_stream"] is True


def test_normalize_upstream_stream_auto_case_insensitive():
    rows = normalize_chat_protocols([
        {"protocol": "openai", "path": "/a", "upstream_stream": "AUTO"},
    ])
    assert rows[0]["upstream_stream"] == "auto"


def test_upstream_stream_enum_constants():
    """三态枚举的存储形态锁定：JSON 原生布尔 + 字面量 "auto"。

    存量数据是 JSON 布尔，故 ON/OFF 必须保持 True/False —— 换成 int 会要求
    迁移所有 provider_configs.config 里的 chat_protocols 行。
    """
    from channel import (
        UPSTREAM_STREAM_ON,
        UPSTREAM_STREAM_OFF,
        UPSTREAM_STREAM_AUTO,
        UPSTREAM_STREAM_CHOICES,
    )

    assert UPSTREAM_STREAM_ON is True
    assert UPSTREAM_STREAM_OFF is False
    assert UPSTREAM_STREAM_AUTO == "auto"
    assert set(UPSTREAM_STREAM_CHOICES) == {True, False, "auto"}


def test_resolve_upstream_stream_only_auto_follows_client():
    """只有 auto 跟随客户端；固定开/关与缺省都无视客户端。"""
    from channel import resolve_upstream_stream

    # auto：完全跟随
    assert resolve_upstream_stream("auto", True) is True
    assert resolve_upstream_stream("auto", False) is False

    # 固定开/关：无视客户端
    assert resolve_upstream_stream(True, False) is True
    assert resolve_upstream_stream(False, True) is False

    # 缺省沿用固定开
    assert resolve_upstream_stream(None, False) is True

    # 非法字符串不得被当成 auto（否则会静默变成跟随客户端）
    assert resolve_upstream_stream("nonsense", False) is True


def test_normalize_upstream_stream_rejects_non_auto_strings():
    """只有 "auto" 是特殊值；其他字符串按普通真值 → 固定开。"""
    from channel import normalize_upstream_stream

    assert normalize_upstream_stream("auto") == "auto"
    assert normalize_upstream_stream("  Auto ") == "auto"
    assert normalize_upstream_stream("true") is True
    assert normalize_upstream_stream("stream") is True
    assert normalize_upstream_stream("") is True
