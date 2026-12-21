"""流式路径 tool_function 围栏工具调用解析回归测试。

意图驱动后，工具调用的唯一边界是 tool_function 围栏。流式出口仅当请求带 tools
时启用 extract_complete_tool_calls 缓冲解析，把围栏块切成标准 OpenAI tool_calls
delta 下发、围栏外文本原样下发；半截围栏留 buffer 等补全；流结束 flush 残留。

围栏外的 XML / Hermes / 裸 JSON / 普通 json 代码块在流式路径不当工具调用，
原样透传成可见文本（它们是正文，不是意图信号）。
"""
import asyncio
import json

from providers.base import BaseProvider


class _ToolStreamProvider(BaseProvider):
    PROVIDER_NAME = "tool-stream-fake"

    def __init__(self, frames):
        super().__init__("user", "password")
        self._frames = frames

    async def init_auth(self, is_check: bool = False) -> bool:
        return True

    async def check_auth(self) -> bool:
        return True

    async def fetch_upstream_model_list(self):
        return []

    async def _do_stream_chat(self, model_id, messages, **kwargs):
        yield {}
        for frame in self._frames:
            yield frame

    async def _do_non_stream_chat(self, model_id, messages, **kwargs):  # pragma: no cover
        return {}


def _collect(provider, tools=None):
    out = []

    async def run():
        kwargs = {}
        if tools is not None:
            kwargs["tools"] = tools
        async for piece in provider.chat("m", [{"role": "user", "content": "hi"}], stream=True, **kwargs):
            out.append(piece)

    asyncio.run(run())
    return out


def _deltas(pieces):
    """从 SSE chunk 字符串里抽出所有 delta dict。"""
    deltas = []
    for p in pieces:
        if not isinstance(p, str):
            continue
        for line in p.splitlines():
            line = line.strip()
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if not data or data == "[DONE]":
                continue
            try:
                obj = json.loads(data)
            except json.JSONDecodeError:
                continue
            for choice in obj.get("choices") or []:
                delta = choice.get("delta")
                if isinstance(delta, dict):
                    deltas.append(delta)
    return deltas


def _one_tool():
    return [{
        "type": "function",
        "function": {
            "name": "get_weather",
            "description": "天气",
            "parameters": {"type": "object", "properties": {"city": {"type": "string"}}},
        },
    }]


_FENCE_OPEN = "```tool_function"
_FENCE_CLOSE = "```"


def _fence_stream_frames(payload: str):
    """把一个 tool_function 围栏块拆成逐字符 delta 帧。"""
    text = _FENCE_OPEN + "\n" + payload + "\n" + _FENCE_CLOSE
    return [{"content": ch} for ch in text]


def test_stream_fence_tool_call_becomes_tool_calls_delta():
    """带 tools 时，围栏内的 JSON 必须被解析成 tool_calls delta，围栏文本不泄漏。"""
    payload = '{"name": "get_weather", "arguments": {"city": "北京"}}'
    frames = [
        {"content": "好的，我帮你查。"},
        *_fence_stream_frames(payload),
        {"finish_reason": "tool_calls"},
    ]
    pieces = _collect(_ToolStreamProvider(frames), tools=_one_tool())
    deltas = _deltas(pieces)

    contents = "".join(d.get("content") or "" for d in deltas)
    flat = [tc for d in deltas if d.get("tool_calls") for tc in d["tool_calls"]]

    assert "好的，我帮你查。" in contents
    assert "tool_function" not in contents
    assert "get_weather" not in contents
    assert '"name"' not in contents
    assert flat, "no tool_calls delta emitted"
    assert flat[0]["function"]["name"] == "get_weather"
    assert json.loads(flat[0]["function"]["arguments"]) == {"city": "北京"}


def test_stream_fence_split_across_many_chunks():
    """围栏被逐字符切帧仍要解析成完整 tool_calls。"""
    payload = '{"name": "get_weather", "arguments": {"city": "上海"}}'
    frames = _fence_stream_frames(payload) + [{"finish_reason": "tool_calls"}]
    pieces = _collect(_ToolStreamProvider(frames), tools=_one_tool())
    deltas = _deltas(pieces)
    contents = "".join(d.get("content") or "" for d in deltas)
    assert "tool_function" not in contents
    flat = [tc for d in deltas if d.get("tool_calls") for tc in d["tool_calls"]]
    assert flat
    assert flat[0]["function"]["name"] == "get_weather"


def test_stream_text_only_passes_through_when_tools_disabled():
    """无 tools 时不启用缓冲，普通文本原样透传（含围栏也不解析）。"""
    text = _FENCE_OPEN + '\n{"name": "foo"}\n' + _FENCE_CLOSE + " 是普通文本"
    frames = [{"content": text}, {"finish_reason": "stop"}]
    pieces = _collect(_ToolStreamProvider(frames), tools=None)
    deltas = _deltas(pieces)
    contents = "".join(d.get("content") or "" for d in deltas)
    assert contents == text
    assert not any(d.get("tool_calls") for d in deltas)


def test_stream_trailing_text_after_fence_flushed():
    """围栏闭合后若还有普通文本，要正常下发，不能被吞。"""
    payload = '{"name": "get_weather", "arguments": {"city": "深圳"}}'
    frames = [
        {"content": _FENCE_OPEN + "\n" + payload + "\n" + _FENCE_CLOSE},
        {"content": "查到了。"},
        {"finish_reason": "tool_calls"},
    ]
    pieces = _collect(_ToolStreamProvider(frames), tools=_one_tool())
    deltas = _deltas(pieces)
    contents = "".join(d.get("content") or "" for d in deltas)
    assert "查到了。" in contents
    assert "tool_function" not in contents
    assert "get_weather" not in contents


def test_stream_incomplete_fence_held_no_premature_leak():
    """未闭合的围栏留 buffer，前置文本可即时下发，半截围栏/JSON 不泄漏。"""
    frames = [
        {"content": "前置文本。" + _FENCE_OPEN + "\n"},
        {"content": '{"name": "get_weather", "arguments": {"city":'},  # 未闭合
        {"finish_reason": "tool_calls"},
    ]
    pieces = _collect(_ToolStreamProvider(frames), tools=_one_tool())
    deltas = _deltas(pieces)
    contents = "".join(d.get("content") or "" for d in deltas)
    assert "前置文本。" in contents
    assert "tool_function" not in contents
    assert "get_weather" not in contents


def test_stream_xml_outside_fence_parsed_as_tool_call():
    """``<function=…>`` XML 形态在流式路径与非流式同口径解析成 tool_calls delta。

    原断言「围栏外 XML 当正文下发」是半截开标记不 hold 导致的泄漏——与非流式
    ``test_xml_function_tags_parsed_as_tool_call``（同形态要解析）矛盾。2026-11-19
    加 ``<function_calls`` 进流式 holdback 全集后，开标记能跨 delta 补全，块完整
    切出解析，与非流式一致。
    """
    text = " <function=get_weather><parameter=city>北京</parameter></function>"
    frames = [{"content": ch} for ch in text] + [{"finish_reason": "tool_calls"}]
    pieces = _collect(_ToolStreamProvider(frames), tools=_one_tool())
    deltas = _deltas(pieces)
    contents = "".join(d.get("content") or "" for d in deltas)
    flat = [tc for d in deltas if d.get("tool_calls") for tc in d["tool_calls"]]
    assert flat, "XML function 形态未解析成 tool_calls delta"
    assert flat[0]["function"]["name"] == "get_weather"
    assert json.loads(flat[0]["function"]["arguments"]) == {"city": "北京"}
    assert "function=" not in contents  # 块不泄漏成文本


def test_stream_dict_arguments_normalized_to_json_string():
    """上游 yield dict 形态 tool_calls arguments（eaichat 形态）时，流式出口必须
    序列化成 JSON 字符串再下发——原样下发 dict 是协议违规，客户端 SDK 解析会炸。
    """
    frames = [
        {"content": "", "thinking": "", "tool_calls": [
            {"index": 0, "id": "c1", "type": "function",
             "function": {"name": "get_weather", "arguments": {"city": "北京"}}}]},
        {"finish_reason": "tool_calls"},
    ]
    pieces = _collect(_ToolStreamProvider(frames), tools=_one_tool())
    deltas = _deltas(pieces)
    flat = [tc for d in deltas if d.get("tool_calls") for tc in d["tool_calls"]]
    assert flat
    args = flat[0]["function"]["arguments"]
    assert isinstance(args, str), "dict arguments leaked to client unserialized"
    assert json.loads(args) == {"city": "北京"}


# ---- GLM-4 chat-template 形态：<tool_calls><invoke name=...> 流式回归 ----

_GLM_TCO = "<" + "tool_calls>"
_GLM_TCC = "</" + "tool_calls>"
_GLM_INV = "<" + "invoke name="


def _glm_stream_frames(inner: str):
    """把 GLM-4 形态块拆成逐字符 delta 帧。"""
    text = _GLM_TCO + "\n" + inner + "\n" + _GLM_TCC
    return [{"content": ch} for ch in text]


def test_stream_glm_xml_becomes_tool_calls_delta():
    """GLM-4 形态在流式路径必须解析成 tool_calls delta，XML 不得漏成可见文本。

    回归：opencode Zen 免费模型（mimo 等）偶发把工具调用写成 GLM chat-template
    XML 塞进 content；解析器不认这种形态时 XML 原样下发给客户端——编辑器显示成
    字符串、工具不执行。本用例锁住「逐字符流 -> tool_calls delta」整条链路。
    """
    inner = ('<invoke name="Grep">'
             '<parameter name="path">main.py</parameter>'
             '<parameter name="-n">true</parameter></invoke>')
    frames = _glm_stream_frames(inner) + [{"finish_reason": "tool_calls"}]
    pieces = _collect(_ToolStreamProvider(frames), tools=_one_tool())
    deltas = _deltas(pieces)
    contents = "".join(d.get("content") or "" for d in deltas)
    flat = [tc for d in deltas if d.get("tool_calls") for tc in d["tool_calls"]]

    assert "tool_calls" not in contents  # 块不泄漏
    assert "invoke" not in contents
    assert "parameter" not in contents
    assert flat, "no tool_calls delta emitted"
    assert flat[0]["function"]["name"] == "Grep"
    args = json.loads(flat[0]["function"]["arguments"])
    assert args["path"] == "main.py"
    assert args["-n"] is True


def test_stream_glm_partial_marker_split_across_chunks():
    """半截 GLM 开标记（<tool_cal…）跨 delta 时不泄漏，补全后整块解析。"""
    frames = [
        {"content": "前置。" + "<tool_cal"},
        {"content": "ls>"},
        {"content": '<invoke name="Read">'},
        {"content": '<parameter name="path">a.py</parameter>'},
        {"content": "</invoke>" + _GLM_TCC},
        {"finish_reason": "tool_calls"},
    ]
    pieces = _collect(_ToolStreamProvider(frames), tools=_one_tool())
    deltas = _deltas(pieces)
    contents = "".join(d.get("content") or "" for d in deltas)
    flat = [tc for d in deltas if d.get("tool_calls") for tc in d["tool_calls"]]

    assert "前置。" in contents
    assert "<tool_cal" not in contents, "半截开标记泄漏成正文"
    assert flat, "no tool_calls delta emitted"
    assert flat[0]["function"]["name"] == "Read"
    assert json.loads(flat[0]["function"]["arguments"]) == {"path": "a.py"}


# ---- Claude / DeepSeek 形态：<function_calls><invoke ...> 流式回归 ----
# 同一上游模型（deepseek-v4.1-flash）的统一行为：工具调用写进正文，开标签带 DSML
# 特殊 token 前缀。magpie orcaterm 2026-11-11、本平台 ch-48 2026-11-18 双向实测。

_BAR = "\uff5c"
_TOK = "<" + _BAR + _BAR + "DSML" + _BAR + _BAR
_TOK1 = "<" + _BAR + "DSML" + _BAR


def _dsml_stream_frames(inner: str):
    """DSML 形态块拆成逐字符 delta（单全角竖线前缀 + function_calls 外壳）。"""
    text = (_TOK1 + "function_calls>" + "\n" + inner + "\n" + "</function_calls>")
    text = text.replace("<invoke ", _TOK1 + "invoke ").replace("<parameter ", _TOK1 + "parameter ")
    return [{"content": ch} for ch in text]


def test_stream_dsml_function_calls_become_tool_calls_delta():
    """DSML <function_calls> 形态解析成 tool_calls delta，XML 与特殊 token 都不泄漏。"""
    inner = ('<invoke name="Read">'
             '<parameter name="file_path" string="true">a.py</parameter>'
             '<parameter name="offset" string="false">1490</parameter></invoke>')
    frames = _dsml_stream_frames(inner) + [{"finish_reason": "tool_calls"}]
    pieces = _collect(_ToolStreamProvider(frames), tools=_one_tool() + [{
        "type": "function", "function": {"name": "Read", "parameters": {"type": "object"}}}])
    deltas = _deltas(pieces)
    contents = "".join(d.get("content") or "" for d in deltas)
    flat = [tc for d in deltas if d.get("tool_calls") for tc in d["tool_calls"]]

    assert "DSML" not in contents
    assert "function_calls" not in contents
    assert "invoke" not in contents
    assert flat, "no tool_calls delta emitted"
    assert flat[0]["function"]["name"] == "Read"
    assert json.loads(flat[0]["function"]["arguments"]) == {"file_path": "a.py", "offset": 1490}


def test_stream_dsml_partial_token_split_across_chunks():
    """半截 DSML 特殊 token（<｜ / <｜DSML｜ / <｜DSML｜ calls）跨 delta 时不泄漏。"""
    frames = [
        {"content": "前置。"},
        {"content": "<" + _BAR},
        {"content": "DSML"},
        {"content": _BAR + " calls>"},
        {"content": '<invoke name="Read">'},
        {"content": '<parameter name="path">a.py</parameter>'},
        {"content": "</invoke></function_calls>"},
        {"finish_reason": "tool_calls"},
    ]
    pieces = _collect(_ToolStreamProvider(frames), tools=_one_tool() + [{
        "type": "function", "function": {"name": "Read", "parameters": {"type": "object"}}}])
    deltas = _deltas(pieces)
    contents = "".join(d.get("content") or "" for d in deltas)

    assert "前置。" in contents
    assert "DSML" not in contents, "半截 DSML token 泄漏成正文"
    assert "<" + _BAR not in contents
    flat = [tc for d in deltas if d.get("tool_calls") for tc in d["tool_calls"]]
    assert flat, "no tool_calls delta emitted"
    assert flat[0]["function"]["name"] == "Read"
    assert json.loads(flat[0]["function"]["arguments"]) == {"path": "a.py"}
