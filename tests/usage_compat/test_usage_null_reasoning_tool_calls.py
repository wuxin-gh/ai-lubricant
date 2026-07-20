"""usage=null + reasoning/tool_calls 流式报文兼容回归测试。"""

import asyncio
import json

import admin
import main
from providers.base import BaseProvider


STREAM_ID = "msg_ROGWVSx6sEneC29oTMOot2Ra"
MODEL = "claude-opus-4-8"
CREATED = 1784512982


def _sse(payload) -> str:
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


def _chunk(delta=None, finish_reason=None):
    return {
        "id": STREAM_ID,
        "object": "chat.completion.chunk",
        "created": CREATED,
        "model": MODEL,
        "system_fingerprint": None,
        "choices": [{
            "delta": delta or {},
            "logprobs": None,
            "finish_reason": finish_reason,
            "index": 0,
        }],
        "usage": None,
    }


class UsageNullReasoningToolProvider(BaseProvider):
    PROVIDER_NAME = "usage-null-reasoning-tool-test"

    def __init__(self, frames: list[str]):
        super().__init__("user", "password")
        self.frames = frames

    async def init_auth(self, is_check: bool = False) -> bool:
        return True

    async def check_auth(self) -> bool:
        return True

    async def fetch_upstream_model_list(self):
        return []

    async def _do_stream_chat(self, model_id, messages, **kwargs):
        yield {}
        for frame in self.frames:
            yield frame

    async def _do_non_stream_chat(self, model_id, messages, **kwargs):
        return {}


def _frames() -> list[str]:
    return [
        _sse(_chunk({"content": "", "role": "assistant"})),
        _sse(_chunk()),
        _sse(_chunk({"reasoning_content": "Looking"})),
        _sse(_chunk({"reasoning_content": " for"})),
        _sse(_chunk({"reasoning_content": " the `_headers` method in"})),
        _sse(_chunk({"reasoning_content": " custom.py."})),
        "data: null\n\n",
        _sse(_chunk({
            "tool_calls": [{
                "index": 0,
                "id": "toolu_bdrk_01RatiQjG4RWnRoZm31GkZ8K",
                "type": "function",
                "function": {"name": "Grep", "arguments": ""},
            }],
        })),
        _sse(_chunk({
            "tool_calls": [{
                "index": 0,
                "type": "function",
                "function": {
                    "arguments": '{"output_mode": "content", "pattern": "def _headers", '
                    '"path": "d:\\\\code\\\\model-api\\\\providers\\\\custom.py", "-n": true}',
                },
            }],
        })),
        "data: null\n\n",
        _sse(_chunk({}, finish_reason="tool_calls")),
        "data: [DONE]\n\n",
    ]


def _collect(provider):
    async def run():
        return [
            chunk
            async for chunk in provider.chat(
                MODEL,
                [{"role": "user", "content": "inspect the headers method"}],
                stream=True,
            )
        ]

    return asyncio.run(run())


def _usage_chunks(chunks):
    usages = []
    for chunk in chunks:
        if not isinstance(chunk, str):
            continue
        for line in chunk.splitlines():
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if not data or data == "[DONE]":
                continue
            payload = json.loads(data)
            if isinstance(payload, dict) and isinstance(payload.get("usage"), dict):
                usages.append(payload["usage"])
    return usages


def test_usage_null_reasoning_and_tool_calls_estimate_without_zero_error():
    raw_frames = _frames()
    provider = UsageNullReasoningToolProvider(raw_frames)
    chunks = _collect(provider)

    usages = _usage_chunks(chunks)
    assert usages, "usage=null 上游应在流结束时补发估算 usage"
    assert usages[-1]["completion_tokens"] > 0
    assert usages[-1]["prompt_tokens"] > 0
    assert not any("upstream response usage reports zero completion tokens" in str(chunk) for chunk in chunks)


def test_usage_null_payloads_do_not_hide_reasoning_or_tool_output():
    reasoning_chunk = _sse(_chunk({"reasoning_content": "Looking"}))
    tool_chunk = _sse(_chunk({"tool_calls": [{"index": 0, "function": {"name": "Grep", "arguments": ""}}]}))

    assert main._chunk_has_stream_content(reasoning_chunk)
    assert main._chunk_has_stream_content(tool_chunk)
    assert admin._has_first_token_content(reasoning_chunk)
    assert admin._has_first_token_content(tool_chunk)
    assert not main._chunk_has_stream_content("data: null\n\n")
    assert not admin._has_first_token_content("data: null\n\n")
