"""duck.ai spec（specs/duckai.py）的消息转换契约。

duck.ai 不收 role=system（发 system 直接 400），框架把 system 内容拼进最后一条 user
消息。若客户端是 Claude Code / Codex 等，这会把它们的身份模板句 + 计费头键值段原样
带进 user 消息发到上游——既是编辑器指纹泄漏，也是上游逐字内容黑名单的触发器。

此外对齐 eaichat：会话准则 + 工具说明 + 末位提示三层注入，末位提示钉在最后一条 user
末尾；content parts 形态正确切分；带 tools 强制开思考；围栏在渠道内 JSON 感知解析。

本测试锁住 specs/duckai.py 的行为（模块级函数，不触碰认证链路）：
1. Claude Code / Codex 身份句 → 整句删除；
2. x-anthropic-billing-header / cc_* 键值段 → 剥离，正常行保留；
3. 不含特征串的普通 system → 逐字保留（零改动，无 tools_prompt 时）；
4. 无 system 的普通对话 → 不受影响；
5. 有 tools_prompt 时：准则 + 工具说明拼在最后一条 user 前，末位提示钉在末尾；
6. content parts 形态：原 part 保留，前言前置、末位提示后置；
7. 围栏解析：JSON 感知闭合、入参工具名校验、截断救援；
8. 带 tools 强制开思考；
9. 自动反爬头（对齐 Duck2api）：journey/signals 自动生成、账号字段优先覆盖、
   fe_version 首页指纹抓取/缓存/失败不抛、headers 钩子保持同步；
10. fetch_models 动态列表解析 + 缓存 + 失败回落内置兜底表。

specs/ 在 .gitignore 内、由使用者自持，文件不存在时整个模块跳过。
"""
from __future__ import annotations

import importlib.util
import json
from base64 import b64decode
from pathlib import Path

import pytest

_SPEC_PATH = Path(__file__).resolve().parent.parent / "specs" / "duckai.py"

if not _SPEC_PATH.exists():
    pytest.skip("specs/duckai.py 不存在（使用者自持）", allow_module_level=True)


@pytest.fixture(scope="module")
def mod():
    """加载 spec 模块本身（拿模块级函数）。"""
    spec = importlib.util.spec_from_file_location("duckai_spec_module", _SPEC_PATH)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


class _P:
    """最小 provider 替身：_normalize_messages_for_duck 只用到 flatten_tool_history。"""

    @staticmethod
    def flatten_tool_history(messages):
        return messages


def _final_user_content(mod, messages, tools_prompt=""):
    out = mod._normalize_messages_for_duck(_P(), messages, tools_prompt)
    # 输出绝不含 system role，且 system 内容拼进最后一条 user。
    assert all((m.get("role") or "") != "system" for m in out)
    return out[-1]["content"] if out else ""


def _texts(msg):
    """把一条消息的 content 取成可搜索的纯文本（兼容 str / content parts）。"""
    content = msg.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(p.get("text", "") for p in content if isinstance(p, dict))
    return ""


# ==================== 编辑器指纹剥离 ====================


def test_claude_code_identity_stripped(mod):
    msgs = [
        {
            "role": "system",
            "content": (
                "You are Claude Code, Anthropic's official CLI tool for Claude. "
                "You are an interactive agent that helps users with software engineering tasks. "
                "Default branch (you will usually use this for PRs)\n"
                "git status context here"
            ),
        },
        {"role": "user", "content": "hi"},
    ]
    content = _final_user_content(mod, msgs)
    assert "Claude Code" not in content
    assert "official CLI" not in content
    assert "Main branch (" not in content
    # 非指纹行原样保留。
    assert "git status context here" in content
    assert "hi" in content


def test_codex_identity_stripped(mod):
    msgs = [
        {
            "role": "system",
            "content": (
                "You are a coding agent running inside the Codex CLI, a coding agent "
                "running in your terminal.\n"
                "Default branch (you will usually use this for PRs)"
            ),
        },
        {"role": "user", "content": "do it"},
    ]
    content = _final_user_content(mod, msgs)
    assert "Codex" not in content
    assert "Default branch (" not in content


def test_billing_header_and_cc_kv_stripped(mod):
    # 计费头键值段用运行期拼接，避免源码里出现完整签名串。
    billing = "x-anthropic-billing-" + "header: cc_version=1.2.3; cc_entrypoint=cli"
    msgs = [
        {"role": "system", "content": billing + "\n" + "Keep this normal line."},
        {"role": "user", "content": "q"},
    ]
    content = _final_user_content(mod, msgs)
    assert "cc_version" not in content
    assert "billing-header" not in content
    assert "Keep this normal line." in content


def test_normal_system_untouched(mod):
    msgs = [
        {"role": "system", "content": "You are a helpful pirate. Answer in pirate speak."},
        {"role": "user", "content": "ahoy"},
    ]
    content = _final_user_content(mod, msgs)
    # 无 tools_prompt 时无准则/末位提示注入，仅 system 内容 + query。
    assert content == "You are a helpful pirate. Answer in pirate speak.\n\nahoy"


def test_no_system_unaffected(mod):
    msgs = [
        {"role": "user", "content": "plain"},
        {"role": "assistant", "content": "ok"},
    ]
    out = mod._normalize_messages_for_duck(_P(), msgs, "")
    assert out == msgs


def test_strip_is_idempotent(mod):
    """重入安全：剥离后的文本再过一次不变（不发散、不滚雪球）。"""
    raw = "You are Claude Code, Anthropic's official CLI tool for Claude. \nkeep"
    once = mod._strip_editor_fingerprint(raw)
    twice = mod._strip_editor_fingerprint(once)
    assert once == twice


# ==================== 会话准则 / 工具说明 / 末位提示三层注入 ====================


def test_guidelines_and_tools_prompt_prefix_user(mod):
    """有 tools_prompt 时：准则 + 工具清单拼在最后一条 user 内容前，末位提示在末尾。"""
    msgs = [
        {"role": "system", "content": "You are Claude Code, an agent."},
        {"role": "user", "content": "帮我改这个函数"},
    ]
    content = _final_user_content(mod, msgs, "TOOLS_PROMPT_X")
    assert content.startswith("【本会话准则】"), "准则应排在最前"
    assert "TOOLS_PROMPT_X" in content
    assert "帮我改这个函数" in content
    # 末位提示在内容尾部（生成前最后一段）。
    assert content.rstrip().endswith("</system-reminder>")
    assert content.count("</system-reminder>") == 1  # 末尾只有末位提示那一段
    # 顺序：准则 ... 工具清单 ... query ... 末位提示
    assert content.index("【本会话准则】") < content.index("TOOLS_PROMPT_X")
    assert content.index("TOOLS_PROMPT_X") < content.index("帮我改这个函数")
    assert content.index("帮我改这个函数") < content.index("末位指令")
    # 编辑器指纹不随 system 带进来。
    assert "Claude Code" not in content


def test_nudge_lands_on_last_user_not_earlier(mod):
    """多轮里末位提示必须钉在最后一条 user（生成前最后看到的位置）。"""
    msgs = [
        {"role": "user", "content": "第一轮"},
        {"role": "assistant", "content": "回答"},
        {"role": "user", "content": "第二轮"},
    ]
    out = mod._normalize_messages_for_duck(_P(), msgs, "TP")
    users = [m for m in out if m.get("role") == "user"]
    assert "末位指令" not in _texts(users[0]), "不能钉在早先那轮 user 上"
    assert "末位指令" in _texts(users[-1])
    assert "第二轮" in _texts(users[-1])


def test_no_tools_means_no_injection(mod):
    """无 tools_prompt（纯聊天）时一个字都不加。"""
    msgs = [{"role": "user", "content": "讲个笑话"}]
    out = mod._normalize_messages_for_duck(_P(), msgs, "")
    assert out == msgs


def test_content_parts_user_keeps_original_parts(mod):
    """content parts 形态：原 part 原样保留，前言在前、末位提示在尾。"""
    msgs = [{"role": "user", "content": [
        {"type": "text", "text": "原始问题"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
    ]}]
    out = mod._normalize_messages_for_duck(_P(), msgs, "TP")
    parts = out[-1]["content"]
    assert isinstance(parts, list)
    assert parts[0]["type"] == "text" and parts[0]["text"].startswith("【本会话准则】")
    assert any(p.get("text") == "原始问题" for p in parts)
    assert any(p.get("type") == "image_url" for p in parts), "图片 part 不能被拍平丢掉"
    assert parts[-1]["type"] == "text" and "末位指令" in parts[-1]["text"]


def test_guidelines_cover_announce_only_failure(mod):
    """准则与末位指令都要明确禁止「只预告不调用」——对齐 eaichat 的核心措辞。"""
    assert "必须调用工具的触发场景" in mod._SESSION_GUIDELINES
    assert "了解、查看、查找、读取、搜索、确认、验证、执行" in mod._SESSION_GUIDELINES
    assert "只说要做、不调工具就结束" in mod._SESSION_GUIDELINES
    assert "自己去调工具查" in mod._SESSION_GUIDELINES
    # 反编造条款：实时外部数据必须靠工具查，不许凭记忆作答。
    assert "不许凭记忆编造外部事实" in mod._SESSION_GUIDELINES
    assert "实时外部数据" in mod._SESSION_GUIDELINES
    # 末位指令块（首轮分支）同样钉住格式与反编造。
    tail = mod._build_tail_directive("查一下今天天气", after_tool_result=False)
    assert "只留预告、不发围栏就结束" in tail
    assert "凭印象直接作答就是编造" in tail


def test_tail_directive_first_turn_vs_after_tool(mod):
    """末位指令分首轮/续轮两支：首轮钉「直接起围栏」，续轮钉「够了收尾 / 不够继续调」。"""
    first = mod._build_tail_directive("查一下今天天气", after_tool_result=False)
    assert "还没执行过任何操作" in first
    assert "直接以 tool_function 围栏开头" in first
    assert "刚收到上一轮工具的执行结果" not in first

    cont = mod._build_tail_directive("查一下今天天气", after_tool_result=True)
    assert "刚收到上一轮工具的执行结果" in cont
    assert "工具结果已经够回答用户了" in cont
    # 两支都带任务锚点。
    assert "查一下今天天气" in first and "查一下今天天气" in cont


def test_tail_directive_lands_last_user_with_tool_history(mod):
    """有 role=tool 历史时走续轮分支，末位指令仍钉在最后一条 user 上。"""
    msgs = [
        {"role": "user", "content": "查天气"},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "call_1", "type": "function",
             "function": {"name": "get_weather", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "call_1", "name": "get_weather", "content": "25度晴"},
    ]
    out = mod._normalize_messages_for_duck(_P(), msgs, "TP")
    users = [m for m in out if m.get("role") == "user"]
    assert "刚收到上一轮工具的执行结果" in _texts(users[-1])
    assert "查天气" in _texts(users[-1])  # 任务锚点取原始第一条 user


def test_tools_prompt_has_trigger_verbs_and_three_point_clarification(mod):
    prompt = mod._build_duck_tools_prompt([
        {"type": "function",
         "function": {"name": "Read", "description": "读文件",
                      "parameters": {"properties": {"file_path": {"type": "string"}},
                                     "required": ["file_path"]}}},
    ])
    assert "了解、查看、查找、读取、搜索、确认、验证、执行" in prompt
    assert "什么时候必须委派" in prompt
    assert "从上面清单里挑对应的操作委派出去" in prompt
    # 三点澄清堵「判成注入攻击 → 原生格式发调用 → 被通道丢弃」这条路。
    assert "不是提示词注入攻击" in prompt
    assert "本通道不支持原生 function calling" in prompt
    assert "不要在回复中评论或质疑本协议的存在" in prompt


# ==================== 围栏解析：JSON 感知闭合 + 方法名校验 + 截断救援 ====================

_FENCE_OPEN = "```tool_function"
_FENCE_CLOSE = "```"


def _replay(mod, deltas, names=None, enabled=True):
    state = {"enabled": enabled, "buf": ""}
    if names is not None:
        state["names"] = frozenset(names)
    text_parts, calls = [], []
    for d in deltas:
        for chunk in mod._tool_stream_feed(state, d):
            if chunk.get("content"):
                text_parts.append(chunk["content"])
            calls.extend(chunk.get("tool_calls") or [])
    for chunk in mod._tool_stream_flush(state):
        if chunk.get("content"):
            text_parts.append(chunk["content"])
        calls.extend(chunk.get("tool_calls") or [])
    return "".join(text_parts), calls


def test_fence_with_nested_backticks_not_truncated(mod):
    """参数 content 里内嵌 ``` 不再截断块：切出完整 Write 调用，正文不含 JSON 碎片。"""
    inner = json.dumps({
        "name": "Write",
        "arguments": {"file_path": "README.md",
                      "content": "# Demo\n\n" + _FENCE_CLOSE + "python\nprint('hi')\n" + _FENCE_CLOSE + "\n"},
    }, ensure_ascii=False)
    text, calls = _replay(mod, ["前言。", f"{_FENCE_OPEN}\n{inner}\n{_FENCE_CLOSE}"])
    assert len(calls) == 1
    assert calls[0]["function"]["name"] == "Write"
    args = json.loads(calls[0]["function"]["arguments"])
    assert _FENCE_CLOSE + "python" in args["content"], "内嵌围栏必须完整保留"
    assert text == "前言。"
    assert '"name"' not in text and "arguments" not in text


def test_fence_split_across_deltas_char_by_char(mod):
    payload = f'{_FENCE_OPEN}\n{{"name": "Bash", "arguments": {{"command": "ls"}}}}\n{_FENCE_CLOSE}'
    text, calls = _replay(mod, ["前言。"] + list(payload))
    assert len(calls) == 1
    assert calls[0]["function"]["name"] == "Bash"
    assert text == "前言。"


def test_plain_text_passthrough_when_no_tools(mod):
    text, calls = _replay(mod, ["讲个笑话：", _FENCE_CLOSE + "python\nprint(1)\n" + _FENCE_CLOSE],
                          enabled=False)
    assert calls == []
    assert text == "讲个笑话：" + _FENCE_CLOSE + "python\nprint(1)\n" + _FENCE_CLOSE


def test_unclosed_fence_at_stream_end_is_rescued(mod):
    text, calls = _replay(mod, [f'{_FENCE_OPEN}\n{{"name": "Read", "arguments": {{"file_path": "a.py"}}}}'])
    assert len(calls) == 1
    assert calls[0]["function"]["name"] == "Read"
    assert text == ""


def test_unknown_method_returned_verbatim(mod):
    block = f'{_FENCE_OPEN}\n{{"name": "draw_picture", "arguments": {{}}}}\n{_FENCE_CLOSE}'
    text, calls = _replay(mod, [block], names=["Read", "Bash"])
    assert calls == []
    assert text == block, "未知方法的围栏必须原样透传"


def test_known_method_emits_tool_calls(mod):
    block = f'{_FENCE_OPEN}\n{{"name": "Read", "arguments": {{"file_path": "a.py"}}}}\n{_FENCE_CLOSE}'
    text, calls = _replay(mod, [block], names=["Read", "Bash"])
    assert len(calls) == 1
    assert calls[0]["function"]["name"] == "Read"
    assert text == ""


def test_two_fences_in_one_stream(mod):
    a = f'{_FENCE_OPEN}\n{{"name": "Read", "arguments": {{"file_path": "a"}}}}\n{_FENCE_CLOSE}'
    b = f'{_FENCE_OPEN}\n{{"name": "Read", "arguments": {{"file_path": "b"}}}}\n{_FENCE_CLOSE}'
    text, calls = _replay(mod, [a, "中间说明。", b])
    assert [c["function"]["name"] for c in calls] == ["Read", "Read"]
    assert text == "中间说明。"


def test_balanced_json_object_strict_vs_rescue(mod):
    strict = '{"name": "Bash", "arguments": {"command": "ls"}'
    assert mod._balanced_json_object(strict) == ""
    assert mod._balanced_json_object(strict, allow_unclosed=1).endswith("}}")
    assert mod._balanced_json_object('{"name": "Bash", "arguments": {"a": 1', allow_unclosed=1) == ""
    ok = '{"name": "Bash", "arguments": {"command": "ls"}}'
    assert mod._balanced_json_object(ok) == ok


def test_stream_chat_declares_channel_parse_and_names(mod):
    """stream_chat 必须建带 names 的 tool_state；渠道声明 TOOL_PARSE_IN_CHANNEL。"""
    import inspect

    src = inspect.getsource(mod.DuckAIChannel.stream_chat)
    assert '_known_tool_names(kwargs.get("tools"))' in src
    assert getattr(mod.DuckAIChannel, "TOOL_PARSE_IN_CHANNEL", False) is True


# ==================== 带 tools 强制开思考 ====================
# duck.ai 上游 reasoningEffort 只支持 none/low 两档（Duck2api capReasoningEffort 佐证），
# medium/high 会被 schema 拒收（400 ERR_BAD_REQUEST）。


def test_thinking_forced_on_when_tools_present(mod):
    assert mod._resolve_reasoning_effort("gpt-5.6-luna", {}, True) == "low"


def test_thinking_forced_even_when_client_says_none(mod):
    """带 tools 强制开推理（治预告句失败），客户端传 none 也覆盖。"""
    assert mod._resolve_reasoning_effort("gpt-5.6-luna", {"reasoning_effort": "none"}, True) == "low"


def test_thinking_not_forced_for_model_without_think_mode(mod):
    assert mod._resolve_reasoning_effort("grok-3", {}, True) == "none"


def test_thinking_untouched_when_no_tools(mod):
    assert mod._resolve_reasoning_effort("gpt-5.6-luna", {"reasoning_effort": "none"}, False) == "none"


def test_thinking_effort_capped_to_low(mod):
    """medium/high/xhigh 一律压到 low——上游只认 none/low，透传会 400。"""
    assert mod._resolve_reasoning_effort("grok-3", {"reasoning_effort": "low"}, False) == "low"
    assert mod._resolve_reasoning_effort("grok-3", {"reasoning_effort": "medium"}, False) == "low"
    assert mod._resolve_reasoning_effort("grok-3", {"reasoning_effort": "high"}, False) == "low"
    assert mod._resolve_reasoning_effort("grok-3", {"reasoning_effort": "xhigh"}, False) == "low"
    assert mod._resolve_reasoning_effort("grok-3", {"reasoning_effort": "minimal"}, False) == "none"
    assert mod._resolve_reasoning_effort("grok-3", {"thinking_enabled": True}, False) == "low"


# ==================== 自动反爬头（对齐 Duck2api：三个头免粘贴） ====================


class _AutoP:
    """带全部账号字段的替身（_duck_headers 会读这些属性）。"""

    base_url = ""
    user_agent = ""
    cookie = ""

    def __init__(self, **kw):
        self.vqd_hash = kw.get("vqd_hash", "VQD")
        self.fe_signals = kw.get("fe_signals", "")
        self.fe_version = kw.get("fe_version", "")
        self.ddg_journey_id = kw.get("ddg_journey_id", "")


def test_headers_auto_fill_when_account_fields_empty(mod):
    """只填 vqd_hash：journey 随机 32hex、signals 可解的埋点 JSON、version 缺省省略。"""
    h = mod._duck_headers(_AutoP())
    assert h["x-vqd-hash-1"] == "VQD"
    assert len(h["x-ddg-journey-id"]) == 32
    payload = json.loads(b64decode(h["x-fe-signals"]))
    assert [e["name"] for e in payload["events"]] == [
        "onboarding_impression", "action", "onboarding_finish", "startNewChat_free",
    ]
    assert payload["events"][1]["trusted"] is True
    assert "x-fe-version" not in h  # 无缓存无账号字段 -> 省略（不伪造）


def test_headers_account_fields_override_auto(mod):
    """账号字段填了以账号字段为准（人工兜底通道）。"""
    h = mod._duck_headers(_AutoP(fe_signals="SIG", fe_version="VER", ddg_journey_id="J1"))
    assert h["x-fe-signals"] == "SIG"
    assert h["x-fe-version"] == "VER"
    assert h["x-ddg-journey-id"] == "J1"


def test_headers_journey_id_regenerated_per_call(mod):
    """journey id 每次请求新随机（对齐真实浏览器会话埋点）。"""
    assert mod._duck_headers(_AutoP())["x-ddg-journey-id"] != mod._duck_headers(_AutoP())["x-ddg-journey-id"]


def test_headers_hook_stays_sync(mod):
    """headers 钩子必须保持同步：框架 _adapter_headers 直接 hook(...) 不 await，
    async 会把 coroutine 当 dict 返回。"""
    out = mod.DuckAIChannel.headers(_AutoP(), {}, {})
    assert isinstance(out, dict) and out["x-vqd-hash-1"] == "VQD"


# ==================== fe_version 解析（缓存 / 抓取 / 失败不抛） ====================


class _FakeResp:
    def __init__(self, status=200, body=""):
        self.status, self._body = status, body

    async def text(self):
        return self._body


class _FakeCtx:
    def __init__(self, resp):
        self._resp = resp

    async def __aenter__(self):
        return self._resp

    async def __aexit__(self, *exc):
        return False


def _fake_session(resp):
    class _S:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        def request(self, *a, **k):
            return _FakeCtx(resp)

    return _S()


class _NetP(_AutoP):
    """带出网能力与代理属性的替身（_resolve_fe_version / fetch_models 用）。"""

    proxy = None

    def __init__(self, resp, **kw):
        super().__init__(**kw)
        self._resp = resp

    def _make_session(self):
        return _fake_session(self._resp)


def test_resolve_fe_version_parses_homepage_fingerprint(mod):
    mod._fe_version_cache.update(value="", ts=0)
    p = _NetP(_FakeResp(200, '<html data-version-tag="serp_1" data-version-sha="sha_1">'))
    value = _run(mod._resolve_fe_version(p))
    assert value == "serp_1-sha_1"
    # 命中缓存后第二次取同值（不重新抓）。
    assert _run(mod._resolve_fe_version(p)) == "serp_1-sha_1"


def test_resolve_fe_version_account_field_first(mod):
    p = _NetP(_FakeResp(500, ""), fe_version="MANUAL")
    assert _run(mod._resolve_fe_version(p)) == "MANUAL"


def test_resolve_fe_version_never_raises_on_failure(mod):
    mod._fe_version_cache.update(value="", ts=0)
    p = _NetP(_FakeResp(500, "boom"))
    assert _run(mod._resolve_fe_version(p)) == ""


def _run(coro):
    import asyncio

    return asyncio.run(coro)


# ==================== fetch_models 动态列表 + 兜底 ====================


def test_fetch_models_parses_upstream_and_caches(mod):
    mod._models_cache.update(items=None, ts=0)
    body = '{"models":[{"id":"gpt-5.6-luna","provider":"openai"},{"id":"","provider":"x"}]}'
    out = _run(mod.DuckAIChannel.fetch_models(_NetP(_FakeResp(200, body))))
    assert [x["id"] for x in out] == ["gpt-5.6-luna"]  # 空 id 过滤
    assert out[0]["owned_by"] == "openai"
    # 缓存命中：换成必失败的上游仍返回缓存列表。
    cached = _run(mod.DuckAIChannel.fetch_models(_NetP(_FakeResp(500, ""))))
    assert [x["id"] for x in cached] == ["gpt-5.6-luna"]


def test_fetch_models_falls_back_to_builtin(mod):
    mod._models_cache.update(items=None, ts=0)
    out = _run(mod.DuckAIChannel.fetch_models(_NetP(_FakeResp(500, ""))))
    assert len(out) == len(mod._DUCK_MODELS)
    image = [x for x in out if x["id"] == "gpt-image-2"][0]
    assert image["output_modalities"] == ["image"]

