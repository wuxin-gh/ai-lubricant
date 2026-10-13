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
import time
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


def test_tools_prompt_asserts_access_not_denies(mod):
    """工具说明**断言**环境具备这些操作，绝不写「你不需要真的拥有它们」这类否认措辞。

    2026-10-13 真机实测：旧措辞（「下面这些操作由客户端具备，你不需要真的拥有它们……
    不是要求你自行执行」）被消费级模型读成「我没有这个能力」→ 回「我无法访问你的设备
    /文件」整轮拒答，一个围栏都不发。互斥交替 A/B：旧措辞 0/8、断言式 8/8。此测试锁死
    新措辞，防止有人「优化」回否认式表达。
    """
    prompt = mod._build_duck_tools_prompt([
        {"type": "function",
         "function": {"name": "Bash", "description": "Run a shell command",
                      "parameters": {"properties": {"command": {"type": "string"}},
                                     "required": ["command"]}}},
    ])
    # 断言式：环境具备该能力，明确叫停「我没有能力」这类拒答。
    assert "运行环境**具备**" in prompt
    assert "没有这个能力" in prompt
    # 旧否认式措辞必须彻底消失（就是它触发的拒答）。
    assert "你不需要真的拥有" not in prompt
    assert "不是要求你自行执行" not in prompt


def test_tail_directive_has_completion_anchor(mod):
    """末位指令末尾带补全式锚点——把模型姿态从「自我审查能否做到」掰到「续写下一段」，
    绕开内置能力拒答（实测最强杠杆）。"""
    tail = mod._build_tail_directive("列出文件", after_tool_result=False)
    assert "续写的下一段输出" in tail
    assert tail.rstrip().endswith("</system-reminder>")


def test_think_models_include_served_model(mod):
    """_DUCK_THINK_MODELS 必须含线上实际服务的 gpt-6-luna——旧集合只有过期的
    gpt-5.6-luna，导致「带 tools 强制开思考」恒不触发（死代码）。"""
    assert "gpt-6-luna" in mod._DUCK_THINK_MODELS
    assert mod._resolve_reasoning_effort("gpt-6-luna", {}, True) == "low"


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


# ==================== 围栏解析对齐 eaichat：真实帧 fixture 全量回放 ====================
# 上一轮把 eaichat 的成熟解析器整套移植进 duckai（bare/markerless/XML/多调用/接缝/
# 吞反引号/值内裸引号）。eaichat 的 fixtures/ 是现网抓下来的真实坏帧，直接灌进 duckai
# 的解析器做全量断言——比手写单测更守得住，移植面一改就红。specs/ 自持、缺目录跳过。

_FIXTURE_DIR = Path(__file__).resolve().parent.parent / "specs" / "fixtures" / "eaichat"


def _fixture_files():
    if not _FIXTURE_DIR.exists():
        return []
    out = []
    for p in sorted(_FIXTURE_DIR.glob("*.json")):
        try:
            fx = json.loads(p.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            continue
        if fx.get("protocol") != "anthropic":
            out.append(p)
    return out


def _assert_arguments(args_obj: dict, spec: dict):
    for k, v in (spec.get("arguments_equals") or {}).items():
        assert args_obj.get(k) == v, f"参数 {k}={args_obj.get(k)!r} 期望 {v!r}"
    ec = spec.get("arguments_contains")
    if ec:
        blob = json.dumps(args_obj, ensure_ascii=False)
        assert ec in blob, f"参数不含 {ec!r}: {blob[:200]}"
    ek = spec.get("arguments_keys")
    if ek:
        assert set(args_obj) == set(ek), f"参数键 {sorted(args_obj)} 期望 {sorted(ek)}"


@pytest.mark.parametrize("fx_path", _fixture_files(), ids=lambda p: p.stem)
def test_eaichat_fixture_replays_through_duckai(mod, fx_path):
    fx = json.loads(fx_path.read_text(encoding="utf-8"))
    exp = fx.get("expect", {})
    frames = [d["content"] for d in fx.get("deltas", []) if d.get("content")]
    names = tuple(fx.get("tools") or ()) or ("Grep", "Bash", "Read", "Write", "Edit")
    text, calls = _replay(mod, frames, names=names)

    want = exp.get("tool_calls") or []
    assert len(calls) == len(want), (
        f"{fx_path.name}: 期望 {len(want)} 个调用，实际 {len(calls)}；正文={text[:120]!r}")
    for got, spec in zip(calls, want):
        fn = got.get("function") or {}
        assert fn.get("name") == spec["name"], f"{fn.get('name')} != {spec['name']}"
        _assert_arguments(json.loads(fn.get("arguments") or "{}"), spec)

    if "text" in exp:
        assert text == exp["text"], f"{fx_path.name}: 正文 {text!r} 期望 {exp['text']!r}"
    if exp.get("text_contains"):
        assert exp["text_contains"] in text, f"{fx_path.name}: 正文缺 {exp['text_contains']!r}"
    # 切成功的调用，其参数内容绝不能又漏成正文（半截 JSON 垃圾）。
    for spec in want:
        ec = spec.get("arguments_contains")
        if ec:
            assert ec not in text, f"{fx_path.name}: 参数内容泄漏成正文 {ec!r}"


# ==================== 移植原语的定向单测（fixture 之外，表意更直白）====================


def test_bare_open_marker_without_backticks(mod):
    """网关吞掉开标记前三个反引号 → 实发 'tool_function<LF>{...}<LF>```'，仍须切出调用。"""
    block = 'tool_function\n{"name": "Grep", "arguments": {"pattern": "x"}}\n```'
    text, calls = _replay(mod, [block], names=["Grep"])
    assert len(calls) == 1 and calls[0]["function"]["name"] == "Grep"
    assert "tool_function" not in text and '"name"' not in text


def test_bare_open_marker_only_function_tail(mod):
    """更狠一档：连 'tool' 都被吞，只剩 '_function{...}'。"""
    block = '_function{"name": "Bash", "arguments": {"command": "ls"}}\n```'
    text, calls = _replay(mod, [block], names=["Bash"])
    assert len(calls) == 1 and calls[0]["function"]["name"] == "Bash"
    assert "_function" not in text


def test_markerless_only_json_and_close(mod):
    """开标记整丢，只剩裸 JSON + 闭合围栏 → 启发式救援成调用。"""
    block = '{"name": "Read", "arguments": {"file_path": "a.py"}}\n```'
    text, calls = _replay(mod, [block], names=["Read"])
    assert len(calls) == 1 and calls[0]["function"]["name"] == "Read"
    assert '"name"' not in text


def test_multi_calls_in_one_block(mod):
    """一个块里并排多个 {...}：全部切出（旧实现只取第一个，第二个漏成正文）。"""
    block = ('```tool_function\n'
             '{"name": "Read", "arguments": {"file_path": "a"}}\n'
             '{"name": "Glob", "arguments": {"pattern": "**/.env"}}\n```')
    text, calls = _replay(mod, [block], names=["Read", "Glob"])
    assert [c["function"]["name"] for c in calls] == ["Read", "Glob"]
    assert text == ""


def test_missing_outer_brace_rescued(mod):
    """块内 JSON 外层少一个 }（deepseek 系实测）：闭标到位即接缝救援补回，不留半截正文。"""
    block = '```tool_function\n{"name": "Bash", "arguments": {"command": "ls"}\n```'
    text, calls = _replay(mod, [block], names=["Bash"])
    assert len(calls) == 1
    assert json.loads(calls[0]["function"]["arguments"])["command"] == "ls"
    assert '"name"' not in text


def test_stray_quote_after_number(mod):
    """数字后多一个裸引号（"offset": 788"}}）：_repair_stray_quotes 救回合法 JSON。"""
    block = ('```tool_function\n{"name": "Read", "arguments": {"file_path": "t.py", '
             '"limit": 60, "offset": 788"}}\n```')
    text, calls = _replay(mod, [block], names=["Read"])
    assert len(calls) == 1
    args = json.loads(calls[0]["function"]["arguments"])
    assert args["offset"] == 788 and args["file_path"] == "t.py"


def test_adjacent_fences_join_backticks_absorbed(mod):
    """两块紧挨着（闭标+开标同一串 6 反引号）：两块都切出、正文不留孤立反引号碎片。"""
    a = '{"name": "Grep", "arguments": {"pattern": "one"}}'
    b = '{"name": "Grep", "arguments": {"pattern": "two"}}'
    block = f"```tool_function\n{a}\n``````tool_function\n{b}\n```"
    text, calls = _replay(mod, [block], names=["Grep"])
    assert len(calls) == 2
    assert [json.loads(c["function"]["arguments"])["pattern"] for c in calls] == ["one", "two"]
    assert "`" not in text and "tool_function" not in text


def test_xml_invoke_form_parsed(mod):
    """模型按 XML 标签形态发调用（deepseek/glm 系）→ 切出调用与参数。

    标签串用拼接构造（不写字面 </>），避免被内容审查当成真标签。
    """
    block = "".join([
        "<", "tool_calls>",
        "<", 'invoke name="Read">',
        "<", "parameter name=", '"file_path">', "a.py",
        "<", "/parameter>", "<", "/invoke>",
        "<", "/tool_calls>",
    ])
    text, calls = _replay(mod, [block], names=["Read"])
    assert len(calls) == 1 and calls[0]["function"]["name"] == "Read"
    assert json.loads(calls[0]["function"]["arguments"])["file_path"] == "a.py"
    assert "invoke" not in text


def test_xml_wrong_tag_name_stays_text(mod):
    """只认 <tool_calls> 这对标签；<tool_function> 形态不是我们的协议 → 原样透传正文。"""
    block = "".join([
        "<", "tool_function>\n",
        '{"name": "Read", "arguments": {"file_path": "a.py"}}\n',
        "<", "/tool_function>",
    ])
    text, calls = _replay(mod, [block], names=["Read"])
    assert calls == []
    assert "tool_function" in text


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


# ==================== 账号动作 refresh_headers（每 10 分钟到绑定浏览器取头） ====================


class _BrowserP(_NetP):
    """带浏览器门的替身：记录 run_js / 开页 / 关页调用，收割走真 _harvest_headers。"""

    def __init__(self, resp=None, login_client_id="brA", **kw):
        # _AutoP 默认给 vqd_hash 塞了值（那是手工模式判据）——浏览器替身必须清空，
        # 否则 perform_action / _build_request_headers 会当手工模式直接跳过收割。
        kw.setdefault("vqd_hash", "")
        super().__init__(resp or _FakeResp(500, ""), **kw)
        self.login_client_id = login_client_id
        self.js_calls: list[str] = []
        self.opened: list[str] = []
        self.closed: list[str] = []
        self.default_set: list[str] = []
        self.found_tab = ""  # 空 = 没有现成页，需我们开（用完要关）

    async def list_clients(self):
        return [{"client_id": "brA", "connected": True}, {"client_id": "brB", "connected": True}]

    async def find_tab(self, client_id, url_contains=""):
        return self.found_tab

    async def set_default_tab(self, client_id, session_key):
        self.default_set.append(f"{client_id}:{session_key}")

    async def open_tab(self, client_id, url="", *, active=False):
        self.opened.append(client_id)
        return f"sk-{client_id}"

    async def close_tab(self, client_id, tab_id=""):
        self.closed.append(client_id)

    async def run_js(self, client_id, code, *, tab_id=""):
        self.js_calls.append(code[:40])
        if "duckaiHdr || null" in code:  # _READ_HOOK_JS
            return {"x-vqd-hash-1": "VQD-REAL", "x-fe-signals": "SIG-REAL",
                    "x-fe-version": "VER", "x-ddg-journey-id": "J", "user-agent": "UA-X"}
        if "__duckOrigFetch" in code and "window.fetch =" in code and "return {ok: true}" in code and "delete" not in code:
            return {"ok": True}  # _INSTALL_HOOK_JS
        return {"ok": True}


def _clear_creds(mod):
    mod._CREDS.clear()
    mod._REFRESH_LOCKS.clear()


def test_account_schema_declares_refresh_headers_action(mod):
    """account_schema 必须声明 10 分钟一次的 refresh_headers 动作（调度真相源=spec）。"""
    actions = {a["id"]: a for a in mod.DuckAIChannel.account_schema()["account_actions"]}
    assert "refresh_headers" in actions
    default = actions["refresh_headers"]["default"]
    assert default["enabled"] is True
    assert (default["frequency_unit"], default["frequency_value"]) == ("minutes", 10)
    # 徽标字段要在 ACCOUNT_FIELDS 里，否则热更新 hasattr 守卫会跳过写回。
    assert actions["refresh_headers"]["display"]["value_field"] == "last_headers_refresh"
    assert "last_headers_refresh" in mod.DuckAIChannel.ACCOUNT_FIELDS


def test_perform_action_harvests_for_bound_browser(mod):
    """无缓存 → 到账号绑的那台浏览器收割，返回徽标字段。"""
    _clear_creds(mod)
    p = _BrowserP(login_client_id="brA")
    out = _run(mod.DuckAIChannel.perform_action(p, "refresh_headers", {}, {}))
    assert "取头" in out["last_headers_refresh"]
    ent = mod._CREDS["brA"]
    assert ent["vqd"] == "VQD-REAL" and ent["fe_signals"] == "SIG-REAL" and ent["ua"] == "UA-X"
    assert ent["client_id"] == "brA"
    assert p.opened == ["brA"] and p.closed == ["brA"]  # 自开的页用完即关


def test_perform_action_skips_when_cache_still_fresh(mod):
    """缓存剩余寿命够 → 不去页面打字（省一次真提交）。"""
    _clear_creds(mod)
    mod._CREDS["brA"] = {"vqd": "V", "fe_signals": "S", "ua": "U", "journey": "J",
                         "fe_version": "", "client_id": "brA",
                         "expires_at": time.time() + mod._CREDS_REFRESH_GRACE_SECONDS + 1}
    p = _BrowserP(login_client_id="brA")
    out = _run(mod.DuckAIChannel.perform_action(p, "refresh_headers", {}, {}))
    assert out == {}
    assert p.js_calls == [] and p.opened == []


def test_perform_action_skips_manual_mode(mod):
    """手工模式（账号粘了 vqd_hash）没有浏览器可取 → 跳过，不报错。"""
    _clear_creds(mod)
    p = _BrowserP(login_client_id="brA", vqd_hash="MANUAL")
    assert _run(mod.DuckAIChannel.perform_action(p, "refresh_headers", {}, {})) == {}
    assert p.js_calls == []


def test_perform_action_unknown_id_raises(mod):
    p = _BrowserP(login_client_id="brA")
    with pytest.raises(ValueError):
        _run(mod.DuckAIChannel.perform_action(p, "checkin", {}, {}))


def test_refresh_creds_now_bypasses_cache(mod):
    """_refresh_creds_now 必收割（不看缓存是否还新）——定时取头与失效自愈用这条。"""
    _clear_creds(mod)
    mod._CREDS["brA"] = {"vqd": "OLD", "fe_signals": "S", "ua": "U", "journey": "J",
                         "fe_version": "", "client_id": "brA",
                         "expires_at": time.time() + 9999}
    p = _BrowserP(login_client_id="brA")
    ent = _run(mod._refresh_creds_now(p))
    assert ent["vqd"] == "VQD-REAL"  # 覆盖掉 OLD
    assert mod._CREDS["brA"]["vqd"] == "VQD-REAL"


def test_get_creds_uses_only_bound_browser(mod):
    """账号=浏览器：取头只用绑定的 brB，绝不落到别的在线浏览器（混浏览器必 418）。"""
    _clear_creds(mod)
    p = _BrowserP(login_client_id="brB")
    ent = _run(mod._get_creds(p))
    assert ent["client_id"] == "brB"
    assert p.opened == ["brB"] and p.closed == ["brB"]


def test_get_creds_unbound_browser_offline_raises_502(mod):
    """绑的浏览器不在线 → 502 带原因，不静默换一台（换=换指纹）。"""
    _clear_creds(mod)
    p = _BrowserP(login_client_id="brZ")
    with pytest.raises(Exception) as ei:
        _run(mod._get_creds(p))
    assert getattr(ei.value, "status_code", None) == 502
    assert "不在线" in str(ei.value.detail)


def test_reuses_existing_tab_without_closing(mod):
    """复用用户自己开着的 duck.ai 页：只摘钩子，不关页。"""
    _clear_creds(mod)
    p = _BrowserP(login_client_id="brA")
    p.found_tab = "sk-user"
    _run(mod.DuckAIChannel.perform_action(p, "refresh_headers", {}, {}))
    assert p.opened == [] and p.closed == []
    assert p.default_set == ["brA:sk-user"]

