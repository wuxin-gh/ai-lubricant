"""Jiekou 渠道流式工具调用适配回归测试。

覆盖的核心场景：Claude Code 等客户端触发工具调用时，jiekou 上游发出
tool-input-start / tool-input-delta 事件流，但终止事件（tool-input-available）
可能缺失或参数只放在 input 字段。旧实现只在 tool-input-available 到达时才
yield 工具调用，导致这些情况下工具调用被丢弃 → 空流 → 主链路判
`upstream response usage reports zero completion tokens` 而失败。
"""
import asyncio
import json
from types import SimpleNamespace

from providers.jiekou import JiekouProvider


class _FakeContent:
    """模拟 aiohttp response.content，按预设分片 yield 字节。"""

    def __init__(self, chunks: list[bytes]):
        self._chunks = chunks

    async def iter_any(self):
        for chunk in self._chunks:
            yield chunk


class _FakeResponse:
    def __init__(self, chunks: list[bytes], status: int = 200):
        self.status = status
        self.headers = {}
        self.content = _FakeContent(chunks)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def text(self):
        return ""


class _FakeSession:
    def __init__(self, chunks: list[bytes]):
        self._chunks = chunks

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def post(self, *args, **kwargs):
        return _FakeResponse(self._chunks)


def _sse(events: list[dict], sep: str = "\n\n") -> list[bytes]:
    """把事件列表编码成 jiekou 风格的 SSE 字节分片（每事件一片）。

    sep 为事件分隔符：默认 LF（\\n\\n）；真实 jiekou/前置反代常用 CRLF（\\r\\n\\r\\n）。
    """
    return [f"data: {json.dumps(e, ensure_ascii=False)}{sep}".encode("utf-8") for e in events]


def _run_stream(provider: JiekouProvider, events: list[dict], sep: str = "\n\n") -> list[dict]:
    async def _collect():
        chunks = []
        async for chunk in provider._do_stream_chat("test-model", [{"role": "user", "content": "hi"}]):
            chunks.append(chunk)
        return chunks

    import providers.jiekou as jk

    original = jk.aiohttp.ClientSession
    jk.aiohttp.ClientSession = lambda *a, **k: _FakeSession(_sse(events, sep))
    try:
        return asyncio.run(_collect())
    finally:
        jk.aiohttp.ClientSession = original


def _tool_calls(chunks: list[dict]) -> list[dict]:
    calls = []
    for chunk in chunks:
        for tc in chunk.get("tool_calls") or []:
            calls.append(tc)
    return calls


def _make_provider() -> JiekouProvider:
    provider = JiekouProvider("u", "p", token="tok")
    # 关掉 record_* 埋点，避免依赖运行时上下文。
    async def _noop(*a, **k):
        return None
    for name in (
        "record_router_request_headers",
        "record_router_request_body",
        "record_router_request_path",
        "record_response_headers",
        "record_router_response_body",
    ):
        setattr(provider, name, _noop)
    return provider


def test_tool_input_available_yields_tool_call():
    """完整事件流（有 tool-input-available）应正常转出工具调用。"""
    provider = _make_provider()
    chunks = _run_stream(provider, [
        {"type": "tool-input-start", "toolCallId": "call_1", "toolName": "TodoWrite"},
        {"type": "tool-input-delta", "toolCallId": "call_1", "inputTextDelta": '{"todos"'},
        {"type": "tool-input-delta", "toolCallId": "call_1", "inputTextDelta": ":[]}"},
        {"type": "tool-input-available", "toolCallId": "call_1", "toolName": "TodoWrite", "input": {"todos": []}},
    ])

    calls = _tool_calls(chunks)
    assert len(calls) == 1
    assert calls[0]["function"]["name"] == "TodoWrite"
    assert calls[0]["function"]["arguments"] == '{"todos":[]}'


def test_missing_tool_input_available_flushes_at_stream_end():
    """缺失 tool-input-available 时，流末尾应兜底 flush 缓冲的工具调用。

    这是导致 `zero completion tokens` 报错的主因：终止事件缺失（或被反代截断）
    时旧实现丢弃整个工具调用。
    """
    provider = _make_provider()
    chunks = _run_stream(provider, [
        {"type": "tool-input-start", "toolCallId": "call_1", "toolName": "TodoWrite"},
        {"type": "tool-input-delta", "toolCallId": "call_1", "inputTextDelta": '{"todos"'},
        {"type": "tool-input-delta", "toolCallId": "call_1", "inputTextDelta": ":[]}"},
        # 没有 tool-input-available，直接结束
    ])

    calls = _tool_calls(chunks)
    assert len(calls) == 1
    assert calls[0]["function"]["name"] == "TodoWrite"
    assert calls[0]["function"]["arguments"] == '{"todos":[]}'


def test_tool_input_available_falls_back_to_input_when_no_deltas():
    """参数只放在 tool-input-available.input、delta 为空时，应回退用 input。"""
    provider = _make_provider()
    chunks = _run_stream(provider, [
        {"type": "tool-input-start", "toolCallId": "call_1", "toolName": "search"},
        {"type": "tool-input-available", "toolCallId": "call_1", "toolName": "search", "input": {"q": "hello"}},
    ])

    calls = _tool_calls(chunks)
    assert len(calls) == 1
    args = json.loads(calls[0]["function"]["arguments"])
    assert args == {"q": "hello"}


def test_flush_not_duplicated_after_available():
    """已通过 tool-input-available 发出的工具调用不应在流末尾被重复 flush。"""
    provider = _make_provider()
    chunks = _run_stream(provider, [
        {"type": "tool-input-start", "toolCallId": "call_1", "toolName": "TodoWrite"},
        {"type": "tool-input-delta", "toolCallId": "call_1", "inputTextDelta": '{"a":1}'},
        {"type": "tool-input-available", "toolCallId": "call_1", "toolName": "TodoWrite", "input": {"a": 1}},
    ])

    calls = _tool_calls(chunks)
    assert len(calls) == 1


def test_crlf_separated_events_are_parsed():
    """CRLF（\\r\\n\\r\\n）分隔的 SSE 事件必须能被切分与解析。

    这是 `zero completion tokens` 的真正根因：真实 jiekou/前置反代用 CRLF 分隔事件，
    旧实现只找 \\n\\n（字节 0a 0a），CRLF 的字节是 0d 0a 0d 0a，永远切不开 →
    所有事件卡在 buffer 里被丢弃 → 零输出 → 主链路判零 completion 重试失败。
    """
    provider = _make_provider()
    chunks = _run_stream(provider, [
        {"type": "tool-input-start", "toolCallId": "call_1", "toolName": "codegraph_explore"},
        {"type": "tool-input-delta", "toolCallId": "call_1", "inputTextDelta": '{"query"'},
        {"type": "tool-input-delta", "toolCallId": "call_1", "inputTextDelta": ':"agent_main"}'},
        {"type": "tool-input-available", "toolCallId": "call_1", "toolName": "codegraph_explore", "input": {"query": "agent_main"}},
    ], sep="\r\n\r\n")

    calls = _tool_calls(chunks)
    assert len(calls) == 1
    assert calls[0]["function"]["name"] == "codegraph_explore"
    assert json.loads(calls[0]["function"]["arguments"]) == {"query": "agent_main"}


def test_crlf_text_delta_streams():
    """CRLF 分隔下普通文本增量也应正常解析。"""
    provider = _make_provider()
    chunks = _run_stream(provider, [
        {"type": "text-start", "id": "t1"},
        {"type": "text-delta", "delta": "hello "},
        {"type": "text-delta", "delta": "world"},
        {"type": "text-end"},
    ], sep="\r\n\r\n")

    content = "".join(c.get("content", "") for c in chunks)
    assert content == "hello world"


def test_text_delta_still_streams():
    """普通文本增量不受工具调用改动影响。"""
    provider = _make_provider()
    chunks = _run_stream(provider, [
        {"type": "text-start", "id": "t1"},
        {"type": "text-delta", "delta": "hello "},
        {"type": "text-delta", "delta": "world"},
        {"type": "text-end"},
    ])

    content = "".join(c.get("content", "") for c in chunks)
    assert content == "hello world"
    assert _tool_calls(chunks) == []


def test_text_response_format_and_provider_metadata_stream():
    """新版 text response_format 与带 providerMetadata 的文本事件应兼容。"""
    provider = _make_provider()
    chunks = _run_stream(provider, [
        {"type": "start"},
        {"type": "start-step"},
        {"type": "text-start", "id": "txt-0"},
        {
            "type": "text-delta",
            "id": "txt-0",
            "delta": "你好",
            "providerMetadata": {"provider": {"tps": 12.0, "ttft_ms": 2382}},
        },
        {
            "type": "text-delta",
            "id": "txt-0",
            "delta": "！",
            "providerMetadata": {"provider": {"tps": 24.0, "ttft_ms": 2382}},
        },
        {"type": "text-end", "id": "txt-0"},
        {"type": "finish-step"},
        {"type": "finish"},
    ])

    content = "".join(c.get("content", "") for c in chunks)
    assert content == "你好！"


def test_stream_request_uses_text_response_format():
    """jiekou 上游已废弃 json_object，聊天请求应声明 text 格式。"""
    provider = _make_provider()
    recorded_bodies = []

    async def _record_body(body, *_args, **_kwargs):
        recorded_bodies.append(body)

    provider.record_router_request_body = _record_body
    _run_stream(provider, [{"type": "finish"}])

    assert recorded_bodies[0]["response_format"] == {"type": "text"}


def test_convert_messages_tool_no_name_uses_tool_not_id():
    """role=tool 仅含 tool_call_id 时，文本用 "tool" 兜底，绝不把 call_ id 当工具名。

    复现线上症状：`工具 call_a6ce550dae0949f48df56953 返回：...`。
    """
    provider = _make_provider()
    out = provider._convert_messages([
        {"role": "tool", "tool_call_id": "call_a6ce550dae0949f48df56953", "content": "ok"},
    ])
    text = out[0]["parts"][0]["text"]
    assert text.startswith("工具 tool 返回")
    assert "call_" not in text


def test_convert_messages_tool_uses_real_name_when_present():
    """带 name 时用真实工具名。"""
    provider = _make_provider()
    out = provider._convert_messages([
        {"role": "tool", "name": "search", "tool_call_id": "call_x", "content": "ok"},
    ])
    text = out[0]["parts"][0]["text"]
    assert text.startswith("工具 search 返回")
