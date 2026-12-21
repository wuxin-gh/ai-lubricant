"""duckai_v2 spec 测试：模型元数据接入 + 图片最终帧提取。

锁定（2026-10-15 用户定稿「接入模型元数据 + 图片生成」）：
- metadata.customization 三字段对齐真机抓包（shouldSeekClarity 恒发、
  assistantRole 走账号字段空则不发、additionalInstructions 常驻）；
- 图片流只收最终 success 帧（渐进分片帧另路缓存，截断时兜底补发）。
"""
from __future__ import annotations

import asyncio
import importlib.util
import json
from pathlib import Path

import pytest
from fastapi import HTTPException

_SPEC_PATH = Path(__file__).resolve().parent.parent / "specs" / "channels" / "duckai_v2.py"

if not _SPEC_PATH.exists():
    pytest.skip("specs/duckai_v2.py 不存在（使用者自持）", allow_module_level=True)


@pytest.fixture(scope="module")
def mod():
    spec = importlib.util.spec_from_file_location("duckai_v2_spec_module", _SPEC_PATH)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


class _P:
    """最小 provider 替身。"""

    @staticmethod
    def flatten_tool_history(messages):
        return messages


# ==================== 模型元数据：customization 三字段 ====================


def test_customization_always_present_with_should_seek_clarity(mod):
    """customization 恒发（对齐真机）：无 tools、无 system 也带 shouldSeekClarity=false。"""
    body = mod._build_chat_payload(_P(), "gpt-6-luna",
                                   [{"role": "user", "content": "hi"}], {})
    cust = body["metadata"]["customization"]
    assert cust["shouldSeekClarity"] is False
    assert cust["additionalInstructions"] == ""
    # assistantRole 未配置 → 不发该字段
    assert "assistantRole" not in cust


def test_customization_carries_tools_prompt_in_additional_instructions(mod):
    """tools_prompt 进 additionalInstructions（系统提示词唯一通道）。"""
    body = mod._build_chat_payload(
        _P(), "gpt-6-luna", [{"role": "user", "content": "hi"}],
        {"tools": [{"type": "function", "function": {
            "name": "get_weather",
            "description": "Get the current weather for a city",
            "parameters": {"type": "object",
                           "properties": {"city": {"type": "string"}},
                           "required": ["city"]}}}]},
    )
    cust = body["metadata"]["customization"]
    assert "get_weather" in cust["additionalInstructions"]
    assert cust["shouldSeekClarity"] is False


def test_customization_carries_caller_system_stripped(mod):
    """调用方 system 内容剥指纹后并入 additionalInstructions（整行删，非指纹行保留）。"""
    body = mod._build_chat_payload(
        _P(), "gpt-6-luna",
        [{"role": "system",
          "content": "You are Claude Code, Anthropic's official CLI tool for Claude.\nBe terse and concrete."},
         {"role": "user", "content": "hi"}],
        {},
    )
    cust = body["metadata"]["customization"]
    # 指纹整行删除；非指纹行原样保留。
    assert "Claude Code" not in cust["additionalInstructions"]
    assert "Be terse and concrete." in cust["additionalInstructions"]


def test_customization_assistant_role_from_account_field(mod):
    """assistant_role 账号字段 → customization.assistantRole；不配置不发。"""
    body = mod._build_chat_payload(_P(), "gpt-6-luna",
                                   [{"role": "user", "content": "hi"}], {})
    assert "assistantRole" not in body["metadata"]["customization"]

    class _P2(_P):
        assistant_role = "Coding coach"

    body2 = mod._build_chat_payload(_P2(), "gpt-6-luna",
                                    [{"role": "user", "content": "hi"}], {})
    assert body2["metadata"]["customization"]["assistantRole"] == "Coding coach"


def test_customization_should_seek_clarity_overridable(mod):
    """should_seek_clarity 账号字段覆盖默认 false。"""

    class _PTrue(_P):
        should_seek_clarity = "true"

    body = mod._build_chat_payload(_PTrue(), "gpt-6-luna",
                                   [{"role": "user", "content": "hi"}], {})
    assert body["metadata"]["customization"]["shouldSeekClarity"] is True


def test_metadata_shape_matches_real_client(mod):
    """metadata 顶层形状对齐真机：只有 customization（图片路径再叠 toolChoice）。"""
    body = mod._build_chat_payload(_P(), "gpt-6-luna",
                                   [{"role": "user", "content": "hi"}], {})
    assert set(body["metadata"].keys()) == {"customization"}


# ==================== 图片：最终帧提取 ====================


def test_extract_image_skips_partial_frames(mod):
    """渐进分片帧（type:image-partial / status:partial）不返回值——防 N 张渐进图。"""
    frame = {"role": "ui-component", "state": "data",
             "data": {"type": "image-partial", "status": "partial",
                      "b64Image": "QUJD"}}
    assert mod._extract_duck_image(frame) == ""
    # 分片单独可取（兜底用）
    assert mod._extract_duck_image_partial(frame) == "QUJD"


def test_extract_image_final_success_frame(mod):
    """最终帧（status:success + imageModelDisplayName）返回裸 base64。"""
    frame = {"role": "ui-component", "state": "data",
             "data": {"status": "success", "b64Image": "QUJD",
                      "width": 1024, "height": 1024, "format": "jpeg",
                      "generationDurationMs": 13548,
                      "moderationToken": "v1.1.abc",
                      "imageModelDisplayName": "GPT Image 2"}}
    assert mod._extract_duck_image(frame) == "QUJD"
    # 最终帧不是分片，partial 辅助不取
    assert mod._extract_duck_image_partial(frame) == ""


def test_extract_image_title_and_placement_skipped(mod):
    """标题帧 / 占位帧（无 b64Image）两种提取都返回空。"""
    assert mod._extract_duck_image(
        {"role": "ui-component", "state": "data",
         "data": {"type": "image-title", "title": "t"}}) == ""
    assert mod._extract_duck_image(
        {"role": "ui-component", "state": "placement", "data": {}}) == ""
    assert mod._extract_duck_image_partial(
        {"role": "ui-component", "state": "data",
         "data": {"type": "image-title", "title": "t"}}) == ""


def test_extract_image_requires_ui_component_role(mod):
    """role 非 ui-component（tool-invocation / message 帧）不取图。"""
    assert mod._extract_duck_image(
        {"role": "tool-invocation", "state": "call",
         "toolName": "GenerateImage", "data": {"b64Image": "QUJD"}}) == ""


# ==================== 图片路径 generate_image（流替身） ====================


def _fake_parse_sse_type(event_str):
    """替身 p.parse_sse_type：只认 data: 行 JSON；[DONE]/[PING]/空 → (t, None)。"""
    line = (event_str or "").strip()
    if line.startswith("data:"):
        payload = line[5:].strip()
        if not payload or payload in ("[DONE]", "[PING]"):
            return "", None
        try:
            return "", json.loads(payload)
        except Exception:
            return "", None
    return "", None


class _StreamP:
    """generate_image 测试替身：send_sse_request 吐预置帧，parse_sse_type 用替身。"""

    def __init__(self, frames):
        self._frames = frames

    @staticmethod
    def flatten_tool_history(messages):
        return messages

    async def send_sse_request(self, method, url, headers, **kw):
        for ev in self._frames:
            yield f"data: {ev}"

    def parse_sse_type(self, event_str):
        return _fake_parse_sse_type(event_str)


def _patch_outbound(mod, monkeypatch):
    """隔离 generate_image 出站依赖：_build_request_headers / _chat_url 打桩。"""
    async def _fake_headers(p):
        return {"content-type": "application/json"}
    monkeypatch.setattr(mod, "_build_request_headers", _fake_headers)
    monkeypatch.setattr(mod, "_chat_url", lambda p: "https://duck.ai/duckchat/v1/chat")
    return mod.DuckAIChannel


def test_generate_image_uses_final_frame_not_partials(mod, monkeypatch):
    """generate_image 只返回最终帧的图；两张分片不进结果。"""
    Channel = _patch_outbound(mod, monkeypatch)
    frames = [
        json.dumps({"role": "ui-component", "state": "placement"}),
        json.dumps({"role": "tool-invocation", "state": "call",
                    "toolName": "GenerateImage", "toolCallId": "tc1",
                    "toolArguments": "{\"prompt\": \"cat\"}"}),
        json.dumps({"role": "ui-component", "state": "data",
                    "data": {"type": "image-title", "title": "A cat"}}),
        json.dumps({"role": "ui-component", "state": "data",
                    "data": {"type": "image-partial", "status": "partial",
                             "b64Image": "UEFSVDE="}}),
        json.dumps({"role": "ui-component", "state": "data",
                    "data": {"type": "image-partial", "status": "partial",
                             "b64Image": "UEFSVDI="}}),
        json.dumps({"role": "tool-invocation", "state": "result"}),
        json.dumps({"role": "ui-component", "state": "data",
                    "data": {"status": "success", "b64Image": "RklOQUw=",
                             "generationDurationMs": 13548,
                             "imageModelDisplayName": "GPT Image 2"}}),
        "[DONE]",
    ]
    p = _StreamP(frames)
    result = asyncio.run(Channel.generate_image(p, "gpt-image-2", "a cat"))
    assert result["created"] > 0
    assert [d["b64_json"] for d in result["data"]] == ["RklOQUw="]


def test_generate_image_falls_back_to_last_partial_when_truncated(mod, monkeypatch):
    """流被截断（只到分片没到最终帧）→ 兜底返回最后一张分片，不 502。"""
    Channel = _patch_outbound(mod, monkeypatch)
    frames = [
        json.dumps({"role": "ui-component", "state": "data",
                    "data": {"type": "image-partial", "status": "partial",
                             "b64Image": "UEFSVDE="}}),
        json.dumps({"role": "ui-component", "state": "data",
                    "data": {"type": "image-partial", "status": "partial",
                             "b64Image": "UEFSVDI="}}),
        "[DONE]",
    ]
    p = _StreamP(frames)
    result = asyncio.run(Channel.generate_image(p, "gpt-image-2", "a cat"))
    assert [d["b64_json"] for d in result["data"]] == ["UEFSVDI="]


def test_generate_image_502_when_no_image_frames_at_all(mod, monkeypatch):
    """流里完全无图帧 → 502（有原因的报错）。"""
    Channel = _patch_outbound(mod, monkeypatch)
    frames = [json.dumps({"message": "no image here"}), "[DONE]"]
    p = _StreamP(frames)
    with pytest.raises(HTTPException) as ei:
        asyncio.run(Channel.generate_image(p, "gpt-image-2", "a cat"))
    assert ei.value.status_code == 502


# ==================== 图片路径 payload ====================


def test_image_payload_sets_generateimage_and_maps_model(mod):
    """gpt-image-2 → 编排模型 gpt-6-luna + metadata.toolChoice.GenerateImage=true。"""
    body = mod._build_chat_payload(_P(), "gpt-image-2",
                                   [{"role": "user", "content": "cat"}], {})
    assert body["model"] == "gpt-6-luna"
    assert body["metadata"]["toolChoice"]["GenerateImage"] is True
    # 与 customization 同层不互斥
    assert "customization" in body["metadata"]


def test_virtual_image_model_always_present_in_list(mod):
    """虚拟图片模型 gpt-image-2 恒在模型列表（上游列表不含它，必须补齐）。"""
    # 模拟上游返回（无 gpt-image-2）
    upstream_items = [
        {"id": "gpt-6-luna", "name": "gpt-6-luna", "object": "model",
         "owned_by": "openai", "created": 1},
        {"id": "claude-haiku-4-5", "name": "claude-haiku-4-5", "object": "model",
         "owned_by": "anthropic", "created": 1},
    ]
    out = mod._ensure_virtual_image_models(list(upstream_items))
    ids = [m["id"] for m in out]
    assert "gpt-image-2" in ids
    img = next(m for m in out if m["id"] == "gpt-image-2")
    assert img["output_modalities"] == ["image"]
    # 上游原模型不动
    assert "gpt-6-luna" in ids


def test_virtual_image_model_not_duplicated(mod):
    """上游万一真有同名 id → 不重复追加。"""
    items = [{"id": "gpt-image-2", "name": "x", "object": "model",
              "owned_by": "duckai", "created": 1}]
    out = mod._ensure_virtual_image_models(list(items))
    assert [m["id"] for m in out].count("gpt-image-2") == 1


def test_builtin_models_include_virtual_image_model(mod):
    """兜底表也带 gpt-image-2（标 image）。"""
    models = mod._builtin_models()
    ids = [m["id"] for m in models]
    assert "gpt-image-2" in ids
    img = next(m for m in models if m["id"] == "gpt-image-2")
    assert img["output_modalities"] == ["image"]
    # 兜底表已按上游刷新，不再含死 id
    assert "o3-mini" not in ids
    assert "gpt-5.6-luna" not in ids


def test_fetch_models_upstream_path_keeps_virtual_image_model(mod, monkeypatch):
    """★ 回归（用户实发「还是没有 gpt-image-2」）★
    上游 /duckchat/v1/models 成功（返回 10 个真实模型、**不含 gpt-image-2**）时，
    拿回的模型列表仍必须带 gpt-image-2，否则选择器里看不到图片模型。
    """
    import json as _json
    upstream_body = _json.dumps({"models": [
        {"id": "gpt-6-luna", "provider": "openai"},
        {"id": "gpt-5.4-mini", "provider": "openai"},
        {"id": "claude-haiku-4-5", "provider": "anthropic"},
    ]})

    async def fake_get_text(p, url, headers):
        return 200, upstream_body

    monkeypatch.setattr(mod, "_duck_get_text", fake_get_text)
    monkeypatch.setattr(mod, "_light_headers", lambda p: {})
    monkeypatch.setitem(mod._models_cache, "items", None)
    monkeypatch.setitem(mod._models_cache, "ts", 0.0)

    models = asyncio.run(mod.DuckAIChannel.fetch_models(_P()))
    ids = [m["id"] for m in models]
    assert "gpt-image-2" in ids
    # 上游真实模型原样保留
    assert {"gpt-6-luna", "gpt-5.4-mini", "claude-haiku-4-5"} <= set(ids)


# ==================== 超长消息拆条（2026-10-25 用户实测：单条 ≤ 16000 字符，可多条） ====================


def test_split_keeps_short_message_intact(mod):
    """未超单条上限的消息原样保留，不拆。"""
    msgs = [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "yo"}]
    assert mod._split_long_messages(msgs) == msgs


def test_split_long_single_message(mod):
    """超过 16000 字符的一条 user 消息拆成多条，每条 ≤ 上限、拼回等价。"""
    text = "x" * (mod._DUCK_MAX_MESSAGE_CHARS * 2 + 500)
    out = mod._split_long_messages([{"role": "user", "content": text}])
    assert len(out) >= 3
    assert all(m["role"] == "user" for m in out)
    assert all(len(m["content"]) <= mod._DUCK_MAX_MESSAGE_CHARS for m in out)
    assert "".join(m["content"] for m in out) == text


def test_split_preserves_role(mod):
    """assistant 的超长历史也拆，且角色不变。"""
    out = mod._split_long_messages(
        [{"role": "assistant", "content": "y" * (mod._DUCK_MAX_MESSAGE_CHARS + 10)}])
    assert all(m["role"] == "assistant" for m in out)
    assert len(out) == 2


def test_split_prefers_line_boundaries(mod):
    """有换行时按行切，内容拼回等价（换行不丢）。"""
    limit = mod._DUCK_MAX_MESSAGE_CHARS
    # 每行 ~100 字符，凑够 >2 倍上限
    text = "\n".join(f"line{i:05d}_" + "z" * 90 for i in range(limit // 40))
    out = mod._split_long_messages([{"role": "user", "content": text}])
    assert len(out) >= 2
    assert all(len(m["content"]) <= limit for m in out)
    assert "\n".join(m["content"] for m in out) == text


def test_split_hard_cuts_one_giant_line(mod):
    """整个消息只有一行且远超上限（无换行可依）→ 按上限硬切，仍每段合规、拼回等价。"""
    limit = mod._DUCK_MAX_MESSAGE_CHARS
    text = "a" * (limit * 3 + 7)
    out = mod._split_long_messages([{"role": "user", "content": text}])
    assert all(len(m["content"]) <= limit for m in out)
    assert "".join(m["content"] for m in out) == text


def test_build_payload_splits_oversized_input(mod):
    """端到端：超长 user 输入进 _build_chat_payload，body.messages 每条 ≤ 上限。"""
    text = "word " * 5000  # ~25000 字符 > 16000
    body = mod._build_chat_payload(_P(), "gpt-6-luna",
                                   [{"role": "user", "content": text}], {})
    assert len(body["messages"]) >= 2
    assert all(len(m["content"]) <= mod._DUCK_MAX_MESSAGE_CHARS for m in body["messages"])
    assert all(m["role"] in ("user", "assistant") for m in body["messages"])


def test_conversation_limit_message_mentions_chars(mod):
    """错误文案按新口径：单条说 16000 字符、会话说 ~50000 字符（不再是 tokens）。"""
    input_lim = mod._UPSTREAM_ERR_TYPES["ERR_INPUT_LIMIT"][1]
    conv_lim = mod._UPSTREAM_ERR_TYPES["ERR_CONVERSATION_LIMIT"][1]
    assert "字符" in input_lim and "tokens" not in input_lim
    assert str(mod._DUCK_MAX_MESSAGE_CHARS) in input_lim
    assert str(mod._DUCK_MAX_CONVERSATION_CHARS) in conv_lim


# ==================== 选路预判钩子（2026-10-25：会话总量超 50000 字符在选路阶段拦掉） ====================


def test_check_message_passes_under_limit(mod):
    """总字符数 ≤ 上限 → 放行（返回 True，不是 tuple）。"""
    msgs = [{"role": "user", "content": "x" * 1000},
            {"role": "assistant", "content": "y" * 2000}]
    assert asyncio.run(mod.DuckAIChannel.check_message(_P(), "gpt-6-luna", msgs)) is True


def test_check_message_rejects_over_conversation_limit(mod):
    """总字符数 > 50000 → 拒绝并带 context_window_exceeded reason。"""
    msgs = [{"role": "user", "content": "x" * (mod._DUCK_MAX_CONVERSATION_CHARS + 1)}]
    out = asyncio.run(mod.DuckAIChannel.check_message(_P(), "gpt-6-luna", msgs))
    assert isinstance(out, tuple) and out == (False, "context_window_exceeded")


def test_check_message_counts_all_roles(mod):
    """system / assistant / tool 的 content 都计入总量（duck.ai 不收 system 但内容会拼进 user）。"""
    n = mod._DUCK_MAX_CONVERSATION_CHARS // 3 + 100
    msgs = [{"role": "system", "content": "s" * n},
            {"role": "user", "content": "u" * n},
            {"role": "assistant", "content": "a" * n}]
    out = asyncio.run(mod.DuckAIChannel.check_message(_P(), "gpt-6-luna", msgs))
    assert out == (False, "context_window_exceeded")


def test_check_message_counts_list_content_parts(mod):
    """content 是 list（多模态 parts）时按各 part 的 text 拼起来量。"""
    n = mod._DUCK_MAX_CONVERSATION_CHARS + 10
    msgs = [{"role": "user", "content": [
        {"type": "text", "text": "a" * (n // 2)},
        {"type": "text-pasted", "content": "b" * (n - n // 2)},
    ]}]
    out = asyncio.run(mod.DuckAIChannel.check_message(_P(), "gpt-6-luna", msgs))
    assert out == (False, "context_window_exceeded")


def test_check_message_empty_or_none_safe(mod):
    """空 messages / None 不崩，放行。"""
    assert asyncio.run(mod.DuckAIChannel.check_message(_P(), "gpt-6-luna", [])) is True
    assert asyncio.run(mod.DuckAIChannel.check_message(_P(), "gpt-6-luna", None)) is True


# ==================== 工具桥格式示例按 schema 渲染 + 判废可观测 ====================
# 根因（2026-10-26，日志 686671）：原示例 {k:"value"} 平铺渲染，表达不了必填嵌套结构
# （ask_user 的 questions: object[]）。模型照示例抄出平铺 arguments，被
# _calls_missing_arguments 判废、围栏原样当正文下发且零日志，连续两轮后模型放弃围栏
# 直接拒答。修复：示例按真实 schema 递归生成 + 判废出口打 warning。


_ASK_USER = {"type": "function", "function": {"name": "ask_user", "description": "Ask the user a question",
    "parameters": {"type": "object", "properties": {
        "attachments": {"type": "array", "items": {"type": "string"}},
        "questions": {"type": "array", "items": {"type": "object",
            "properties": {"question": {"type": "string"},
                           "options": {"type": "array", "items": {"type": "string"}}},
            "required": ["question"]}}},
        "required": ["questions"]}}}
_CODE_RUN = {"type": "function", "function": {"name": "code_run", "description": "Run code",
    "parameters": {"type": "object", "properties": {"operation": {"type": "string"},
                                                    "code": {"type": "string"}},
                   "required": ["operation", "code"]}}}


def test_example_arguments_renders_nested_required(mod):
    """示例 arguments 必须按 schema 渲染嵌套结构：questions 是 [{question:...}] 不是 "value"。"""
    prompt = mod._build_duck_tools_prompt([_ASK_USER, _CODE_RUN])
    ex_line = next(l for l in prompt.splitlines() if '"name"' in l)
    ex = json.loads(ex_line)
    assert ex["name"] == "ask_user"
    args = ex["arguments"]
    assert isinstance(args.get("questions"), list), args
    assert isinstance(args["questions"][0], dict) and "question" in args["questions"][0], args


def test_example_call_passes_required_validation(mod):
    """提示词示例本身实例化后必须能过 _finalize_calls 必填校验（示例与 schema 自洽）。"""
    prompt = mod._build_duck_tools_prompt([_ASK_USER, _CODE_RUN])
    ex = json.loads(next(l for l in prompt.splitlines() if '"name"' in l))
    idx = mod._tool_schema_index([_ASK_USER, _CODE_RUN])
    names = mod._known_tool_names([_ASK_USER, _CODE_RUN])
    calls = [{"type": "function",
              "function": {"name": ex["name"], "arguments": json.dumps(ex["arguments"])}}]
    assert mod._finalize_calls(calls, names, idx) is not None


def test_tool_signature_marks_nested_types(mod):
    """签名对 array/object 参数加 []/{} 标记，让模型从签名看出嵌套结构。"""
    sig = mod._tool_signature(_ASK_USER)
    assert "questions:array[]" in sig
    assert "attachments:array[]?" in sig
    plain = mod._tool_signature(_CODE_RUN)
    assert "operation:string" in plain and "code:string" in plain


def test_flat_arguments_still_rejected_and_logged(mod):
    """686668 形态（平铺 {"question": ...}）仍判废不伪造 tool_calls，但必须打判废日志。"""
    from loguru import logger as lg
    captured = []
    handler = lg.add(lambda msg: captured.append(str(msg.record["message"])), level="WARNING")
    try:
        idx = mod._tool_schema_index([_ASK_USER])
        names = mod._known_tool_names([_ASK_USER])
        calls = [{"type": "function",
                  "function": {"name": "ask_user", "arguments": json.dumps({"question": "..."})}}]
        assert mod._finalize_calls(calls, names, idx) is None
    finally:
        lg.remove(handler)
    assert any("判废" in m and "ask_user" in m and "questions" in m for m in captured), captured


def test_missing_scalar_required_gets_filled(mod):
    """688432 根因：Agent 工具必填 description（标量），模型漏填 → 不再判废，补空串下发。

    缺标量必填（string/integer/number/boolean）→ 按类型补空默认值照常发 tool_calls，
    避免整轮围栏降级成正文导致客户端误读为代码块、模型下一轮放弃围栏的连锁反应。
    """
    from loguru import logger as lg
    captured = []
    handler = lg.add(lambda msg: captured.append(str(msg.record["message"])), level="DEBUG")
    try:
        AGENT = {"type": "function", "function": {
            "name": "Agent", "description": "Delegate work",
            "parameters": {"type": "object",
                           "properties": {"description": {"type": "string"},
                                          "prompt": {"type": "string"},
                                          "subagent_type": {"type": "string"}},
                           "required": ["description", "prompt"]}}}
        idx = mod._tool_schema_index([AGENT])
        names = mod._known_tool_names([AGENT])
        # 模型给了 prompt/subagent_type，漏了 description（688432 实况）
        calls = [{"type": "function", "function": {
            "name": "Agent",
            "arguments": json.dumps({"prompt": "do the thing", "subagent_type": "general-purpose"})}}]
        out = mod._finalize_calls(calls, names, idx)
    finally:
        lg.remove(handler)
    assert out is not None, "缺标量必填应补空串下发，不是判废"
    args = json.loads(out[0]["function"]["arguments"])
    assert args["description"] == "", args
    assert args["prompt"] == "do the thing", args
    assert any("补缺失必填" in m and "Agent" in m for m in captured), captured


def test_missing_container_required_still_rejected(mod):
    """缺容器型必填（array/object）不补空——补空容器语义可能坑客户端，仍判废打日志。"""
    idx = mod._tool_schema_index([_ASK_USER])
    names = mod._known_tool_names([_ASK_USER])
    calls = [{"type": "function",
              "function": {"name": "ask_user", "arguments": json.dumps({})}}]
    assert mod._finalize_calls(calls, names, idx) is None


def test_stream_emits_tool_call_from_schema_conformant_fence(mod):
    """端到端：模型按新示例输出嵌套围栏 → 流式切出 1 条 tool_calls、围栏不泄漏进正文。"""
    prompt = mod._build_duck_tools_prompt([_ASK_USER])
    ex = json.loads(next(l for l in prompt.splitlines() if '"name"' in l))
    idx = mod._tool_schema_index([_ASK_USER])
    names = mod._known_tool_names([_ASK_USER])
    fence = "```tool_function\n" + json.dumps(
        {"name": ex["name"], "arguments": ex["arguments"]}, ensure_ascii=False) + "\n```"
    state = {"enabled": True, "buf": "", "names": names, "schema": idx}
    chunks = []
    for ch in fence:
        chunks.extend(mod._tool_stream_feed(state, ch))
    chunks.extend(mod._tool_stream_flush(state))
    calls = [c for c in chunks if c.get("tool_calls")]
    content = "".join(c.get("content", "") for c in chunks)
    assert len(calls) == 1
    assert calls[0]["tool_calls"][0]["function"]["name"] == "ask_user"
    assert "tool_function" not in content


# ==================== 收割单飞（并发只起一台浏览器） ====================


@pytest.fixture(autouse=True)
def _isolate_creds_and_flight(mod):
    """收割缓存 + 单飞表按用例隔离（用例共用 cid，跨用例会串）。"""
    from providers import singleflight as _sf
    _sf._INFLIGHT.clear()
    mod._CREDS.clear()
    yield
    mod._CREDS.clear()
    _sf._INFLIGHT.clear()


class _HarvestP:
    """收割用 provider 替身：只带 login_client_id。"""

    PROVIDER_NAME = "duckai-test"

    def __init__(self, cid: str = "brA"):
        self.login_client_id = cid


def test_concurrent_get_creds_harvests_once(mod, monkeypatch):
    """同 cid 并发取头 → 只真收割一次，等待方复用同一套头并各计一次使用。

    收割 = 起真浏览器到页面真发一条（烧上游额度、可能互相覆盖 _CREDS），单飞去重是
    正确性要求，不只是省一次往返。
    """
    harvests = []

    async def fake_harvest(p, cid):
        harvests.append(cid)
        await asyncio.sleep(0)
        await asyncio.sleep(0)   # 真挂起点：不 sleep 两路协程不会交错
        mod._CREDS[cid] = {"vqd": "V-NEW", "fe_signals": "S", "ua": "U", "journey": "J",
                           "fe_version": "", "client_id": cid,
                           "expires_at": __import__("time").time() + 9999, "uses": 0}
        return dict(mod._CREDS[cid])

    monkeypatch.setattr(mod, "_harvest_headers", fake_harvest)

    async def _both():
        return await asyncio.gather(
            mod._get_creds(_HarvestP("brA")),
            mod._get_creds(_HarvestP("brA")),
        )

    e1, e2 = asyncio.run(_both())
    assert harvests == ["brA"], f"并发取头必须只收割一次（实际 {len(harvests)} 次）"
    assert e1["vqd"] == e2["vqd"] == "V-NEW"
    # 两路各计一次使用（_get_creds 语义：触发本次收割的请求自己也算一次）。
    assert mod._CREDS["brA"]["uses"] == 2


def test_refresh_creds_now_and_get_creds_share_flight(mod, monkeypatch):
    """定时强制取头与请求惰性取头同刻到达 → 共用同一飞，只起一台浏览器。"""
    harvests = []

    async def fake_harvest(p, cid):
        harvests.append(cid)
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        mod._CREDS[cid] = {"vqd": "V-REAL", "fe_signals": "S", "ua": "U", "journey": "J",
                           "fe_version": "", "client_id": cid,
                           "expires_at": __import__("time").time() + 9999, "uses": 0}
        return dict(mod._CREDS[cid])

    monkeypatch.setattr(mod, "_harvest_headers", fake_harvest)

    async def _both():
        return await asyncio.gather(
            mod._refresh_creds_now(_HarvestP("brA")),
            mod._get_creds(_HarvestP("brA")),
        )

    ent, got = asyncio.run(_both())
    assert harvests == ["brA"], f"同刻到达必须只收割一次（实际 {len(harvests)} 次）"
    assert ent["vqd"] == got["vqd"] == "V-REAL"
