"""eaichat 渠道 token 统计为 0 回归测试。

历史 bug：eaichat 上游不返回 usage，`build_openai_response` 的 usage 恒为全 0
（`message_utils.make_openai_response` 写死 `{0,0,0}`）。全 0 usage 在主链路校验
阶段（`main._validate_upstream_usage_payload`）会被删除，随后渠道请求日志的
`finalize_usage_body` 变成 None → `_usage()` 根本不执行估算 → 统计落 0。

修复后：eaichat 在自己的非流式出口按真实输入/输出内容自行估算补齐 usage，
不依赖 custom 渠道逻辑，也不改动其他渠道。
"""

import asyncio
import json

import pytest

import main
from providers.eaichat import EaiChatProvider


class _TestEaiChat(EaiChatProvider):
    """注入固定 SSE 流，跳过认证/模型列表的网络调用。"""

    def __init__(self, frames, username="test", password="test", **kwargs):
        super().__init__(username, password, **kwargs)
        self.tenant_id = "test-tenant"
        self.token = "test-token"
        self.ssid = "test-ssid"
        EaiChatProvider._model_key_map["eaichat-model"] = "eaichat-model"
        self._frames = frames

    async def init_auth(self, is_check: bool = False) -> bool:
        return True

    async def _delete_conversation(self, conversation_id: str):
        return None

    async def send_sse_request(self, method, url, headers, on_headers=None, **kwargs):
        for frame in self._frames:
            yield frame


def _frame(delta, status="generating", finish_reason=None, conversation_id="conv-1"):
    choice = {"delta": delta, "index": 0}
    if finish_reason:
        choice["finish_reason"] = finish_reason
    payload = {
        "created": 1785296142,
        "conversation_id": conversation_id,
        "model": "deepseek-v4-ctyunmass-api",
        "message_id": 32944878,
        "id": "",
        "choices": [choice],
        "object": "chat.completion.chunk",
        "status": status,
    }
    return f"data:{json.dumps(payload, ensure_ascii=False)}\n\n"


def _upstream_frames():
    """还原用户上报的 eaichat 上游报文：全程无 usage 字段。"""
    return [
        _frame({"role": "assistant", "type": "text", "content": ""}),
        _frame({"role": "assistant", "type": "text", "content": "你好"}),
        _frame({"role": "assistant", "type": "text", "content": "！"}),
        _frame({"role": "assistant", "type": "text", "content": "我在"}),
        _frame({"role": "assistant", "type": "text", "content": "。"}),
        _frame({"role": "assistant", "type": "text"}, finish_reason="stop"),
    ]


MESSAGES = [{"role": "user", "content": "你好，在吗"}]


def test_eaichat_non_stream_estimates_usage_when_upstream_has_none():
    provider = _TestEaiChat(_upstream_frames())

    result = asyncio.run(provider._do_non_stream_chat("eaichat-model", MESSAGES))

    usage = result.get("usage") or {}
    assert usage.get("prompt_tokens", 0) > 0, usage
    assert usage.get("completion_tokens", 0) > 0, usage
    assert usage["total_tokens"] == usage["prompt_tokens"] + usage["completion_tokens"], usage
    assert result["choices"][0]["message"]["content"] == "你好！我在。"


def test_eaichat_non_stream_usage_survives_main_stats_path():
    """estimate 后的 usage 必须能被主链路统计路径直接采纳，不再退化为 0。"""
    provider = _TestEaiChat(_upstream_frames())
    result = asyncio.run(provider._do_non_stream_chat("eaichat-model", MESSAGES))

    # 主链路校验：有内容 + 非零 usage → 不删 usage、不判失败
    main._validate_upstream_usage_payload(result, stream=False, had_content=True)
    assert "usage" in result, "非零 usage 不应被校验阶段删除"

    usage_for_stats = main._usage(result, {"messages": MESSAGES})
    assert usage_for_stats["prompt_tokens"] > 0, usage_for_stats
    assert usage_for_stats["completion_tokens"] > 0, usage_for_stats


def test_eaichat_stream_emits_nonzero_usage_chunk():
    """流式：base 层末尾必须补出非零 usage（上游无 usage 时按内容估算）。"""
    provider = _TestEaiChat(_upstream_frames())

    async def collect():
        return [
            chunk
            async for chunk in provider.chat("eaichat-model", MESSAGES, stream=True)
        ]

    chunks = asyncio.run(collect())

    usage = None
    for chunk in chunks:
        if not isinstance(chunk, str):
            continue
        for line in chunk.splitlines():
            line = line.strip()
            if not line.startswith("data:"):
                continue
            body = line[5:].strip()
            if body in ("", "[DONE]"):
                continue
            obj = json.loads(body)
            if isinstance(obj, dict) and isinstance(obj.get("usage"), dict):
                usage = obj["usage"]

    assert usage is not None, chunks
    assert usage["prompt_tokens"] > 0, usage
    assert usage["completion_tokens"] > 0, usage
    assert not any(
        "upstream response usage reports zero completion tokens" in str(c) for c in chunks
    ), chunks


def test_eaichat_stream_summary_feeds_main_stats():
    """流式统计路径：main 的 summary → _usage 必须拿到非零 token。"""
    provider = _TestEaiChat(_upstream_frames())

    async def collect():
        return [
            chunk
            async for chunk in provider.chat("eaichat-model", MESSAGES, stream=True)
        ]

    chunks = asyncio.run(collect())

    summary = main._new_stream_summary()
    for chunk in chunks:
        if isinstance(chunk, str):
            main._append_stream_summary(summary, chunk)

    usage_body = main._stream_summary_to_openai_response("eaichat-model", summary) or {}
    usage_for_stats = main._usage(usage_body, {"messages": MESSAGES})

    assert usage_for_stats["prompt_tokens"] > 0, (usage_for_stats, summary)
    assert usage_for_stats["completion_tokens"] > 0, (usage_for_stats, summary)
