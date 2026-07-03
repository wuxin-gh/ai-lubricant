import asyncio
import json

from message_utils import make_openai_response
from providers.custom import CustomProvider


class StreamCollectProvider(CustomProvider):
    async def _do_stream_chat(self, model_id, messages, **kwargs):
        yield {"content": "hel", "thinking": "", "tool_calls": []}
        yield {"content": "lo", "thinking": "", "tool_calls": []}
        yield {"content": "", "thinking": "", "tool_calls": [], "usage": {"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3}}


class NonStreamFallbackProvider(CustomProvider):
    async def _do_non_stream_chat(self, model_id, messages, **kwargs):
        return make_openai_response("chatcmpl_test", model_id, "hello")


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
        upstream_stream=False,
    )

    async def collect():
        chunks = []
        async for chunk in CustomProvider._do_stream_chat(provider, "test-model", [{"role": "user", "content": "hi"}]):
            chunks.append(chunk)
        return chunks

    chunks = asyncio.run(collect())

    assert chunks == [{"content": "hello", "thinking": "", "tool_calls": [], "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}}]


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

