import asyncio

import pytest
from fastapi import HTTPException

from message_utils import (
    combine_messages,
    iter_sse_payloads,
    openai_messages_to_responses_payload,
    parse_sse_data_value,
)
from providers.base import BaseProvider, IncompleteStreamError
from providers.custom import CustomProvider


def _provider(protocol="anthropic"):
    return CustomProvider(
        "user",
        "password",
        base_url="https://example.com",
        protocol=protocol,
        api_key="test-key",
    )


def test_openai_text_parts_convert_to_anthropic_text_blocks():
    payload = _provider()._openai_request_to_anthropic({
        "model": "claude-test",
        "stream": False,
        "messages": [{
            "role": "user",
            "content": [
                {"type": "text", "text": "hello"},
                {"type": "text", "text": "world"},
            ],
        }],
    })

    assert payload["messages"] == [{
        "role": "user",
        "content": [
            {"type": "text", "text": "hello"},
            {"type": "text", "text": "world"},
        ],
    }]


def test_openai_image_url_converts_to_anthropic_url_source():
    payload = _provider()._openai_request_to_anthropic({
        "model": "claude-test",
        "messages": [{
            "role": "user",
            "content": [
                {"type": "text", "text": "describe"},
                {"type": "image_url", "image_url": {"url": "https://example.com/a.png", "detail": "high"}},
            ],
        }],
    })

    content = payload["messages"][0]["content"]
    assert content == [
        {"type": "text", "text": "describe"},
        {"type": "image", "source": {"type": "url", "url": "https://example.com/a.png"}},
    ]
    assert "image_url" not in str(payload)


def test_openai_data_url_converts_to_anthropic_base64_source():
    payload = _provider()._openai_request_to_anthropic({
        "model": "claude-test",
        "messages": [{
            "role": "user",
            "content": [{"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}],
        }],
    })

    assert payload["messages"][0]["content"] == [{
        "type": "image",
        "source": {"type": "base64", "media_type": "image/png", "data": "AAAA"},
    }]


def test_openai_assistant_reasoning_and_list_content_convert_to_blocks():
    payload = _provider()._openai_request_to_anthropic({
        "model": "claude-test",
        "messages": [{
            "role": "assistant",
            "reasoning_content": "thinking",
            "content": [{"type": "text", "text": "answer"}],
        }],
    })

    assert payload["messages"][0]["content"] == [
        {"type": "thinking", "thinking": "thinking", "signature": ""},
        {"type": "text", "text": "answer"},
    ]


def test_openai_tool_calls_convert_to_anthropic_tool_use_blocks():
    payload = _provider()._openai_request_to_anthropic({
        "model": "claude-test",
        "messages": [{
            "role": "assistant",
            "content": "",
            "tool_calls": [{
                "id": "call_1",
                "type": "function",
                "function": {"name": "lookup", "arguments": "{\"q\": \"abc\"}"},
            }],
        }],
    })

    assert payload["messages"][0]["content"] == [{
        "type": "tool_use",
        "id": "call_1",
        "name": "lookup",
        "input": {"q": "abc"},
    }]


def test_openai_tool_message_converts_to_anthropic_tool_result():
    payload = _provider()._openai_request_to_anthropic({
        "model": "claude-test",
        "messages": [{"role": "tool", "tool_call_id": "call_1", "content": "done"}],
    })

    assert payload["messages"] == [{
        "role": "user",
        "content": [{"type": "tool_result", "tool_use_id": "call_1", "content": "done"}],
    }]


def test_anthropic_style_image_block_in_openai_request_returns_400():
    try:
        _provider()._openai_request_to_anthropic({
            "model": "claude-test",
            "messages": [{
                "role": "user",
                "content": [{"type": "image", "source": {"type": "url", "url": "https://example.com/a.png"}}],
            }],
        })
    except HTTPException as exc:
        assert exc.status_code == 400
        assert exc.detail["error"]["code"] == "invalid_message_content"
        assert "Unsupported OpenAI content part type" in exc.detail["error"]["message"]
    else:
        raise AssertionError("expected HTTPException")


def test_openai_custom_payload_preserves_content_parts():
    messages = [{
        "role": "user",
        "content": [
            {"type": "text", "text": "describe"},
            {"type": "image_url", "image_url": {"url": "https://example.com/a.png"}},
        ],
    }]

    payload = _provider("openai")._build_openai_payload("gpt-test", messages, False)

    assert payload["messages"] is messages
    assert payload["messages"][0]["content"][1]["type"] == "image_url"


def test_raw_anthropic_body_passthrough_preserves_messages_and_overrides_model_stream():
    raw = {
        "model": "client-model",
        "stream": True,
        "system": [{"type": "text", "text": "sys", "cache_control": {"type": "ephemeral"}}],
        "messages": [{
            "role": "user",
            "content": [{"type": "image", "source": {"type": "url", "url": "https://example.com/a.png"}}],
        }],
        "tools": [{"name": "lookup", "input_schema": {"type": "object"}}],
    }

    payload = _provider("anthropic")._build_anthropic_payload(
        "routed-model",
        [{"role": "user", "content": "ignored"}],
        False,
        _raw_anthropic_body=raw,
    )

    assert payload["model"] == "routed-model"
    assert payload["stream"] is False
    assert payload["messages"] is raw["messages"]
    assert "You are Claude Code" in payload["system"]
    assert str(raw["system"]) in payload["system"]
    assert payload["tools"] is raw["tools"]


def test_openai_to_responses_payload_preserves_text_and_image_parts_without_metadata():
    payload = openai_messages_to_responses_payload(
        "resp-test",
        [{
            "role": "user",
            "content": [
                {"type": "text", "text": "describe"},
                {"type": "image_url", "image_url": {"url": "https://example.com/a.png"}},
            ],
        }],
        False,
        {"metadata": {"trace_id": "abc"}, "max_tokens": 8},
    )

    assert payload["input"] == [{
        "role": "user",
        "content": [
            {"type": "input_text", "text": "describe"},
            {"type": "input_image", "image_url": "https://example.com/a.png"},
        ],
    }]
    assert payload["metadata"] == {"trace_id": "abc"}


def test_text_fallback_does_not_emit_python_list_repr():
    messages = [{
        "role": "user",
        "content": [
            {"type": "text", "text": "hello"},
            {"type": "image_url", "image_url": {"url": "https://example.com/a.png"}},
        ],
    }]

    combined = combine_messages(messages)
    latest = _provider("openai").get_latest_user_message(messages)

    assert "[{'type'" not in combined
    assert "[{'type'" not in latest
    assert "hello" in combined
    assert "[image_url: https://example.com/a.png]" in combined
    assert latest == "hello\n[image_url: https://example.com/a.png]"


def test_iter_sse_payloads_mixed_done_events():
    json_then_done = (
        "data: {\"choices\":[{\"delta\":{\"content\":\"hi\"}}]}\n\n"
        "data: done\n\n"
    )
    results = list(iter_sse_payloads(json_then_done))
    assert results == [
        {"choices": [{"delta": {"content": "hi"}}]},
        "[DONE]",
    ]

    assert list(iter_sse_payloads("data: done\n\ndata: [DONE]\n\n")) == [
        "[DONE]",
        "[DONE]",
    ]

    assert list(iter_sse_payloads("data: done\n\n")) == ["[DONE]"]

    assert list(iter_sse_payloads("data: [DONE]\n\n")) == ["[DONE]"]

    assert list(iter_sse_payloads("data: not-json-content\n\n")) == []


def test_parse_sse_data_value_done_markers():
    assert parse_sse_data_value("done") == "[DONE]"
    assert parse_sse_data_value("DONE") == "[DONE]"
    assert parse_sse_data_value("Done") == "[DONE]"
    assert parse_sse_data_value("[DONE]") == "[DONE]"
    assert parse_sse_data_value("") is None
    assert parse_sse_data_value('{"key": "value"}') == {"key": "value"}


# ===================== BaseProvider 不完整流检测 (Task 4) =====================


class _FakeStreamProvider(BaseProvider):
    """最小可实例化的 BaseProvider 子类，_do_stream_chat 直接 yield 预置 chunk。"""

    PROVIDER_NAME = "fake"

    def __init__(self, chunks):
        super().__init__("user", "password")
        self._chunks = chunks

    async def init_auth(self, is_check: bool = False) -> bool:  # pragma: no cover - 未使用
        return True

    async def check_auth(self) -> bool:  # pragma: no cover - 未使用
        return True

    async def fetch_upstream_model_list(self):  # pragma: no cover - 未使用
        return []

    async def _do_stream_chat(self, model_id, messages, **kwargs):
        # 先 yield 空 dict 表示连接成功（触发 role chunk），再 yield 预置 chunk。
        yield {}
        for chunk in self._chunks:
            yield chunk

    async def _do_non_stream_chat(self, model_id, messages, **kwargs):  # pragma: no cover
        return {}


async def _drain_chat(provider, **kwargs):
    out = []
    async for piece in provider.chat("fake-model", [{"role": "user", "content": "hi"}], stream=True, **kwargs):
        out.append(piece)
    return out


def test_base_chat_raises_on_done_only_stream():
    """场景1：上游只发 data: [DONE]，无任何内容 -> 抛 IncompleteStreamError。"""
    provider = _FakeStreamProvider(["data: [DONE]\n\n"])
    with pytest.raises(IncompleteStreamError):
        asyncio.run(_drain_chat(provider))


def test_base_chat_raises_on_bare_done_only_stream():
    """场景2：上游只发 data: done（裸 done）-> 抛 IncompleteStreamError。"""
    provider = _FakeStreamProvider(["data: done\n\n"])
    with pytest.raises(IncompleteStreamError):
        asyncio.run(_drain_chat(provider))


def test_base_chat_normal_content_stream_completes():
    """场景3：上游有正常内容 + [DONE] -> 不抛异常，内容完整送达客户端。"""
    provider = _FakeStreamProvider([
        'data: {"choices":[{"delta":{"content":"Hello"}}]}\n\n',
        'data: {"choices":[{"delta":{"content":" world"}}]}\n\n',
        "data: [DONE]\n\n",
    ])
    out = asyncio.run(_drain_chat(provider))
    joined = "".join(p for p in out if isinstance(p, str))
    assert "Hello" in joined
    assert "world" in joined
    assert "data: [DONE]" in joined


def test_base_chat_respects_disabled_flag():
    """场景4：stream_incomplete_error_enabled=False + 空流 -> 不抛异常。"""
    provider = _FakeStreamProvider(["data: [DONE]\n\n"])
    out = asyncio.run(_drain_chat(provider, stream_incomplete_error_enabled=False))
    assert any(isinstance(p, str) and "data: [DONE]" in p for p in out)


def test_base_chat_reasoning_only_stream_completes():
    """场景5：上游仅返回 reasoning_content（思考）+ [DONE] -> 视为真实输出，不抛异常。

    base.py 中 has_real_output 的判定包含 delta.reasoning_content（line 394），
    因此 thinking-only 流应被视为有真实生成，不能判定为不完整流。
    """
    provider = _FakeStreamProvider([
        'data: {"choices":[{"delta":{"reasoning_content":"thinking..."}}]}\n\n',
        "data: [DONE]\n\n",
    ])
    out = asyncio.run(_drain_chat(provider))
    assert any(isinstance(p, str) and "data: [DONE]" in p for p in out)


def test_base_chat_usage_tokens_only_stream_completes():
    """场景6：上游无 content/tool_calls，但 usage.completion_tokens>0 + [DONE] -> 不抛异常。

    usage 中存在 completion tokens 证明上游确实产生了生成，
    _completion_tokens(full_usage) > 0 使不完整流条件不成立。
    """
    provider = _FakeStreamProvider([
        'data: {"choices":[],"usage":{"prompt_tokens":5,"completion_tokens":7}}\n\n',
        "data: [DONE]\n\n",
    ])
    out = asyncio.run(_drain_chat(provider))
    assert any(isinstance(p, str) and "data: [DONE]" in p for p in out)


def test_base_chat_tool_calls_only_stream_completes():
    """场景7：上游仅返回 tool_calls + [DONE] -> 视为真实输出，不抛异常。

    has_real_output 的判定包含 delta.tool_calls（line 395），tool-call-only 是合法生成。
    """
    provider = _FakeStreamProvider([
        'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"call_1",'
        '"type":"function","function":{"name":"get_weather","arguments":"{}"}}]}}]}\n\n',
        "data: [DONE]\n\n",
    ])
    out = asyncio.run(_drain_chat(provider))
    assert any(isinstance(p, str) and "data: [DONE]" in p for p in out)


def test_base_chat_raises_on_finish_reason_without_done():
    """场景8：上游只发 finish_reason=stop（无 content、无 [DONE]）-> 抛 IncompleteStreamError。

    terminator_only 同时覆盖 seen_finish_output / upstream_finish_reason，
    即使没有 [DONE]，仅终止信号无真实输出也应判定为不完整流。
    """
    provider = _FakeStreamProvider([
        'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n',
    ])
    with pytest.raises(IncompleteStreamError):
        asyncio.run(_drain_chat(provider))
