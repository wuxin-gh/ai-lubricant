from fastapi import HTTPException

from message_utils import (
    combine_messages,
    iter_sse_payloads,
    openai_messages_to_responses_payload,
    parse_sse_data_value,
)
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
