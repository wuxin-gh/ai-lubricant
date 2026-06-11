import asyncio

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
