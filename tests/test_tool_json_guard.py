"""出站 tool_use 参数 JSON 守卫：只对 dsh（deepseek-harness）客户端生效。"""

import asyncio
import json

import pytest

from providers.base import IncompleteStreamError
from message_utils import convert_stream_to_anthropic, openai_to_anthropic_response

TRUNCATED_ARGS = '{"file_path": "a.txt", "content": "hi'
VALID_ARGS = '{"file_path": "a.txt"}'


def _chunk(delta, finish=None):
    payload = {
        "id": "x",
        "object": "chat.completion.chunk",
        "model": "opus",
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
    }
    return "data: " + json.dumps(payload, ensure_ascii=False) + "\n\n"


def _tool_chunks(arguments):
    return [
        _chunk({
            "tool_calls": [{
                "index": 0,
                "id": "call_1",
                "type": "function",
                "function": {"name": "Write", "arguments": arguments},
            }]
        }),
        _chunk({}, "tool_calls"),
        "data: [DONE]\n\n",
    ]


def _events(arguments, **kwargs):
    async def gen():
        for c in _tool_chunks(arguments):
            yield c

    async def collect():
        out = []
        async for ev in convert_stream_to_anthropic(gen(), "opus", **kwargs):
            out.append(ev)
        return out

    return asyncio.run(collect())


def _openai_resp(arguments):
    return {
        "id": "x",
        "choices": [
            {
                "index": 0,
                "message": {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "call_1",
                            "type": "function",
                            "function": {"name": "Write", "arguments": arguments},
                        }
                    ],
                },
                "finish_reason": "tool_calls",
            }
        ],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1},
    }


# ---------------------------------------------------------------- 流式


def test_dsh_stream_raises_retryable_error_on_broken_tool_json():
    with pytest.raises(IncompleteStreamError) as excinfo:
        _events(TRUNCATED_ARGS, client_type="deepseek-harness", channel="demo-channel")

    err = excinfo.value
    assert err.code == "tool_json_invalid"
    assert "tool input is invalid JSON" in str(err)
    assert "demo-channel" in str(err)
    assert "Write" in str(err)


def test_dsh_stream_with_valid_args_is_unchanged():
    joined = "".join(_events(VALID_ARGS, client_type="deepseek-harness"))

    assert "input_json_delta" in joined
    assert "event: message_stop" in joined


def test_other_clients_keep_previous_passthrough():
    joined = "".join(_events(TRUNCATED_ARGS, client_type="claude-code"))

    assert "input_json_delta" in joined
    assert "event: message_stop" in joined


def test_missing_client_type_keeps_previous_passthrough():
    joined = "".join(_events(TRUNCATED_ARGS))

    assert "input_json_delta" in joined


# ---------------------------------------------------------------- 非流式


def test_dsh_non_stream_raises_retryable_error_on_broken_tool_json():
    with pytest.raises(IncompleteStreamError) as excinfo:
        openai_to_anthropic_response(
            _openai_resp(TRUNCATED_ARGS), "opus", client_type="deepseek-harness", channel="demo-channel"
        )

    assert excinfo.value.code == "tool_json_invalid"
    assert "demo-channel" in str(excinfo.value)


def test_dsh_non_stream_with_valid_args_is_unchanged():
    body = openai_to_anthropic_response(
        _openai_resp(VALID_ARGS), "opus", client_type="deepseek-harness"
    )
    tool_use = [b for b in body["content"] if b["type"] == "tool_use"][0]

    assert tool_use["input"] == {"file_path": "a.txt"}
    assert body["stop_reason"] == "tool_use"


def test_other_clients_non_stream_keep_previous_fallback():
    body = openai_to_anthropic_response(_openai_resp(TRUNCATED_ARGS), "opus", client_type="claude-code")
    tool_use = [b for b in body["content"] if b["type"] == "tool_use"][0]

    assert tool_use["input"] == {}


# ---------------------------------------------------------------- 端到端（provider 层）



def _make_provider(arguments):
    from providers.base import BaseProvider

    class _P(BaseProvider):
        PROVIDER_NAME = "demo-channel"

        def __init__(self):
            super().__init__("user", "password")

        async def init_auth(self, is_check: bool = False) -> bool:
            return True

        async def check_auth(self) -> bool:
            return True

        async def fetch_upstream_model_list(self):
            return []

        async def _do_stream_chat(self, model_id, messages, **kwargs):
            yield {}
            for c in _tool_chunks(arguments):
                yield c

        async def _do_non_stream_chat(self, model_id, messages, **kwargs):
            return _openai_resp(arguments)

    return _P()


def test_provider_stream_dsh_client_raises_with_channel_name():
    provider = _make_provider(TRUNCATED_ARGS)

    async def collect():
        return [
            c async for c in provider.chat_anthropic(
                "opus", [{"role": "user", "content": "x"}], stream=True,
                client_type="deepseek-harness",
            )
        ]

    with pytest.raises(IncompleteStreamError) as excinfo:
        asyncio.run(collect())

    assert excinfo.value.code == "tool_json_invalid"
    assert "demo-channel" in str(excinfo.value)


def test_provider_stream_other_client_does_not_raise():
    provider = _make_provider(TRUNCATED_ARGS)

    async def collect():
        return [
            c async for c in provider.chat_anthropic(
                "opus", [{"role": "user", "content": "x"}], stream=True,
                client_type="claude-code",
            )
        ]

    chunks = asyncio.run(collect())
    joined = "".join(c for c in chunks if isinstance(c, str))

    assert "input_json_delta" in joined
    assert "message_stop" in joined


def test_provider_non_stream_dsh_client_raises_with_channel_name():
    provider = _make_provider(TRUNCATED_ARGS)

    async def collect():
        return [
            c async for c in provider.chat_anthropic(
                "opus", [{"role": "user", "content": "x"}], stream=False,
                client_type="deepseek-harness",
            )
        ]

    with pytest.raises(IncompleteStreamError) as excinfo:
        asyncio.run(collect())

    assert excinfo.value.code == "tool_json_invalid"
    assert "demo-channel" in str(excinfo.value)

