from __future__ import annotations

import pytest

from providers.channel_middleware import (
    MiddlewareReject,
    ThinkTagStreamStripper,
    apply_param_override,
    apply_required_array,
    apply_sensitive_words,
    apply_system_prompt,
    strip_think_tags,
)


def test_param_override_conditions_and_operations():
    body = {"model": "fast", "temperature": 0.9, "messages": [{"role": "user", "content": "x"}]}
    apply_param_override(body, {"operations": [
        {"path": "temperature", "mode": "set", "value": 0.2,
         "conditions": [{"path": "model", "mode": "full", "value": "fast"}]},
        {"path": "messages.0.content", "mode": "append", "value": "!"},
        {"path": "temperature", "mode": "delete"},
    ]}, {"model": "fast"})
    assert body["messages"][0]["content"] == "x!"
    assert "temperature" not in body


def test_system_prompt_protocol_shapes():
    chat = {"messages": [{"role": "user", "content": "hi"}]}
    apply_system_prompt(chat, "Answer in Chinese.", "openai")
    assert chat["messages"][0]["role"] == "system"
    assert chat["messages"][0]["content"] == "Answer in Chinese."

    responses = {}
    apply_system_prompt(responses, {"text": "Be brief", "position": "prepend"}, "responses")
    assert responses["instructions"] == "Be brief"

    gemini = {}
    apply_system_prompt(gemini, "Use JSON.", "gemini")
    assert gemini["systemInstruction"]["parts"][0]["text"] == "Use JSON."


def test_required_array_fixes_nested_tool_schema():
    body = {"tools": [{"type": "function", "function": {
        "name": "x", "parameters": {"type": "object", "properties": {"a": {"type": "string"}}}
    }}]}
    apply_required_array(body)
    assert body["tools"][0]["function"]["parameters"]["required"] == []


def test_sensitive_words_reject_and_mask():
    with pytest.raises(MiddlewareReject):
        apply_sensitive_words({"messages": [{"role": "user", "content": "secret-code"}]},
                              {"words": ["secret-code"], "action": "reject"})
    body = {"messages": [{"role": "user", "content": "secret-code"}]}
    apply_sensitive_words(body, {"words": ["secret-code"], "action": "mask"})
    assert body["messages"][0]["content"] == "***"


def test_think_tags_stream_across_chunks():
    stripper = ThinkTagStreamStripper()
    assert stripper.feed("before<thi") == "before"
    assert stripper.feed("nk>hidden</thinking>after") == "after"
    assert stripper.flush() == ""
    assert strip_think_tags("a<think>x</think>b") == "ab"


def test_strip_think_sse_only_touches_delta_content():
    """raw SSE 路径：只改 delta.content，别的帧原样。"""
    from providers.base import BaseProvider

    stripper = ThinkTagStreamStripper()
    chunk = ('data: {"choices":[{"delta":{"content":"a<thinking>x</thinking>b"}}]}\n\n'
             'data: {"choices":[{"delta":{"reasoning_content":"keep"}}]}\n\n'
             'data: [DONE]\n\n')
    out = BaseProvider._strip_think_sse(object(), chunk, stripper)
    assert '"content": "ab"' in out.replace("ab", '"ab"') or '"content": "ab"' in out
    assert "reasoning_content" in out
    assert "data: [DONE]" in out


def test_strip_think_payload_non_stream():
    from providers.base import BaseProvider

    body = {"choices": [{"message": {"content": "hi<thought>secret</thought>!"}}]}
    out = BaseProvider._strip_think_payload(object(), body)
    assert out["choices"][0]["message"]["content"] == "hi!"

