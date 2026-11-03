"""ZCode spec（specs/zcode.py）的翻译契约。

spec 移植自 zcode2api（https://github.com/dengyie/zcode2api，Python 网关）——本测试锁住
移植层的行为契约，防止后续改框架钩子模型时悄悄破坏：
1. spec 能被 code_loader 加载（普通类 + 可识别钩子）；
2. 凭据模式判定对齐 zcode2api Account.create（JWT 两段点 → jwt / 其它 → apiKey）；
3. body 变换对齐 gateway._normalize_body + body_transform（system 官方块前置 / cache_control /
   metadata.user_id / max_tokens 钳制 / 模型名大小写归一 / string content 桥接）；
4. 身份头形态对齐 identity.build_identity_headers（字段集 + start-plan 追踪头三件套，
   绝不发 x-query-id / x-session-id）；
5. anthropic SSE 事件 → 统一帧翻译（text/thinking/tool_use/input_json_delta/usage/finish）；
6. 非流式响应体转换（content blocks → OpenAI message + tool_calls）；
7. 验证码挑战判定（403 header 形态 / 400+3007 body 形态 / 文案形态）；
8. 额度摘要（同模型多窗口合并）。

specs/ 在 .gitignore 内、由使用者自持，文件不存在时整个模块跳过。
"""
from __future__ import annotations

import asyncio
import base64
import json
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from providers.code_loader import load_code_provider_class, invalidate_cache

_SPEC_PATH = Path(__file__).resolve().parent.parent / "specs" / "channels" / "zcode.py"

if not _SPEC_PATH.exists():
    pytest.skip("specs/zcode.py 不存在（使用者自持）", allow_module_level=True)

_SOURCE = _SPEC_PATH.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def channel_cls():
    cls = load_code_provider_class("zcode-test", _SOURCE)
    yield cls
    invalidate_cache("zcode-test")


def _make_provider(channel_cls, *, password: str = "", credential_mode: str = "", **extra):
    """造一个池外实例（不挂渠道），需要的字段全部 kwargs 注入。"""
    return channel_cls(username="test", password=password, credential_mode=credential_mode, _api_key=password, **extra)


def _module():
    """加载 spec 模块本身（拿模块级 helper；与 code_loader 的 exec 命名空间同一套定义）。"""
    import importlib.util
    spec = importlib.util.spec_from_file_location("zcode_spec_module", _SPEC_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ==================== 加载与声明 ====================

def test_spec_loads_with_expected_hooks(channel_cls):
    hooks = channel_cls._spec_hooks
    assert {
        "account_schema", "is_init", "init_auth", "check_auth", "health_check",
        "begin_device_flow", "poll_device_flow", "refresh_auth",
        "fetch_models", "stream_chat", "non_stream_chat",
    }.issubset(hooks)


def test_class_flags(channel_cls):
    assert channel_cls.SUPPORTS_MULTI_MESSAGES is True
    # JWT 无刷新链路（过期需重登），不支持自愈。
    assert channel_cls.SUPPORTS_TOKEN_AUTO_REFRESH is False
    assert channel_cls.SCHEDULED_REFRESH is True
    # ZCode 网关按自己的 CLI 头校验，必须关掉伪装头。
    assert channel_cls.APPLY_CLIENT_PRESET is False


def test_account_schema_declares_device_code(channel_cls):
    schema = channel_cls.account_schema()
    assert schema["provider_name"] == "zcode-test"
    assert schema["auth_start"]["mode"] == "device_code"
    keys = {f["key"] for f in schema["fields"]}
    assert {"credential_mode", "password", "plan_name", "quota_text", "quota_remaining",
            "last_claim", "pending_claim",
            "captcha_client_id",
            "last_checkin", "last_checkin_status",
            "team_org", "team_project", "team_key"} == keys
    # 站点服务已删：captcha_site_id/captcha_site_token 不再是账号字段，只留 client_id 钉位。
    assert "captcha_site_id" not in keys and "captcha_site_token" not in keys
    # 三件套已拆成独立账号动作 + refresh_auth（手动全刷，默认关）。
    actions = {a["id"]: a for a in schema["account_actions"]}
    assert set(actions) == {"checkin", "sync_quota", "claim", "refresh_auth"}
    assert actions["checkin"]["display"]["badge_field"] == "last_checkin"
    assert actions["sync_quota"]["display"]["value_field"] == "quota_text"
    assert actions["claim"]["display"]["value_field"] == "last_claim"
    assert actions["refresh_auth"]["default"]["enabled"] is False, "全刷入口默认不进自动调度"
    assert "perform_action" in channel_cls._spec_hooks


def test_account_fields_covers_device_profile(channel_cls):
    fields = set(channel_cls.ACCOUNT_FIELDS)
    assert {"device_mid", "fp_platform", "fp_arch", "fp_os_version", "fp_language",
            "fp_timezone", "fp_screen", "last_claim"} <= fields


def test_account_schema_declares_claim_display(channel_cls):
    schema = channel_cls.account_schema()
    keys = {f["key"] for f in schema["fields"]}
    assert "last_claim" in keys
    assert "last_claim" in schema["metadata_badges"]


# ==================== 凭据模式判定 ====================

def _make_jwt(payload: dict) -> str:
    seg = base64.urlsafe_b64encode(json.dumps(payload).encode()).rstrip(b"=").decode()
    return f"h1.{seg}.sig"


def test_mode_detects_jwt_by_shape(channel_cls):
    p = _make_provider(channel_cls, password=_make_jwt({"sub": "u1"}))
    assert p._mode(p) == "jwt" if hasattr(p, "_mode") else True
    mod = _module()
    assert mod._mode(p) == "jwt"
    assert mod._is_jwt_mode(p) is True


def test_mode_defaults_to_api_key(channel_cls):
    mod = _module()
    p = _make_provider(channel_cls, password="ak.sk123")
    assert mod._mode(p) == "apiKey"
    assert mod._is_jwt_mode(p) is False


def test_mode_explicit_override_wins(channel_cls):
    mod = _module()
    # 显式 apiKey 覆盖 JWT 形态判定（zcode2api Account.create 同语义：provider 才是主判据）
    p = _make_provider(channel_cls, password=_make_jwt({"sub": "u1"}), credential_mode="apiKey")
    assert mod._mode(p) == "apiKey"


def test_jwt_user_id_prefers_user_id_then_sub():
    mod = _module()
    assert mod._jwt_user_id(_make_jwt({"user_id": "u-uuid", "sub": "s-uuid"})) == "u-uuid"
    assert mod._jwt_user_id(_make_jwt({"sub": "s-uuid"})) == "s-uuid"
    for bad in ("", "not-a-jwt", "h1.!!!not-base64!!!.sig", None):
        assert mod._jwt_user_id(bad) is None


def test_resolve_model_name_maps_aliases_and_strips_prefix():
    mod = _module()
    assert mod._resolve_model_name("glm-5.3") == "GLM-5.3"
    assert mod._resolve_model_name("GLM-5.3") == "GLM-5.3"
    assert mod._resolve_model_name("glm-turbo") == "GLM-5-Turbo"
    assert mod._resolve_model_name("bigmodel/GLM-5.3") == "GLM-5.3"
    assert mod._resolve_model_name("glm-9.9") == "glm-9.9"  # 未知模型原样


# ==================== body 变换 ====================

def _jwt_body_channel(channel_cls):
    mod = _module()
    p = _make_provider(channel_cls, password=_make_jwt({"user_id": "u-uuid"}))
    return mod, p


def test_transform_prepends_official_system_blocks_idempotently(channel_cls):
    """system 恰好 3 块（真机 3.16.3 形态），powered-by 与 agent system 都并入第 3 块。"""
    mod, p = _jwt_body_channel(channel_cls)
    body = {"model": "GLM-5.3", "messages": [{"role": "user", "content": "hi"}], "system": "my prompt"}
    mod._transform_body(p, body, "GLM-5.3")
    system = body["system"]
    assert isinstance(system, list)
    # 恰好 3 块——第 4 块会被上游拒（405/3012）
    assert len(system) == 3
    assert system[0]["text"] == "You are ZCode, an interactive coding agent"
    # [0] 无 cache_control（真机一致），[1][2] 带
    assert "cache_control" not in system[0]
    assert system[1]["cache_control"] == {"type": "ephemeral"}
    assert system[2]["cache_control"] == {"type": "ephemeral"}
    # powered-by 并入第 3 块的 Environment 段（不是独立块）
    assert "- You are powered by the model named GLM-5.3." in system[2]["text"]
    # agent 自己的 system 也并入第 3 块末尾
    assert system[2]["text"].rstrip().endswith("my prompt")
    assert all(b.get("text") != "my prompt" for b in system[:2])
    # 幂等：再跑一遍不叠加
    mod._transform_body(p, body, "GLM-5.3")
    assert len(body["system"]) == 3
    assert sum(1 for b in body["system"] if b["text"].startswith("You are ZCode")) == 1


def test_transform_api_key_mode_skips_system_blocks(channel_cls):
    mod = _module()
    p = _make_provider(channel_cls, password="ak.sk")
    body = {"model": "GLM-5.3", "messages": [{"role": "user", "content": "hi"}], "system": "my prompt"}
    mod._transform_body(p, body, "GLM-5.3")
    assert body["system"] == "my prompt"  # apiKey 通道不动 system


def test_transform_injects_user_id_metadata(channel_cls):
    mod, p = _jwt_body_channel(channel_cls)
    body = {"model": "GLM-5.3", "messages": [], "metadata": {"trace": "x"}}
    mod._transform_body(p, body, "GLM-5.3")
    assert body["metadata"]["user_id"] == "u-uuid"
    assert body["metadata"]["trace"] == "x"  # 保留已有字段


def test_transform_cache_control_on_last_message(channel_cls):
    mod, p = _jwt_body_channel(channel_cls)
    body = {
        "model": "GLM-5.3",
        "messages": [
            {"role": "user", "content": [{"type": "text", "text": "q"}]},
            {"role": "assistant", "content": [{"type": "text", "text": "a"}]},
        ],
    }
    mod._transform_body(p, body, "GLM-5.3")
    msgs = body["messages"]
    assert msgs[-1]["content"][-1]["cache_control"] == {"type": "ephemeral"}
    assert msgs[0]["content"][0].get("cache_control") is None


def test_transform_cache_control_clears_stale_marks_and_tools(channel_cls):
    """清散落旧标记 + tools 全部去 cache_control（真机 55 工具 0 带）。"""
    mod, p = _jwt_body_channel(channel_cls)
    body = {
        "model": "GLM-5.3",
        "tools": [
            {"name": "t1", "input_schema": {}, "cache_control": {"type": "ephemeral"}},
            {"name": "t2", "input_schema": {}},
        ],
        "messages": [
            {"role": "user", "content": [{"type": "text", "text": "q", "cache_control": {"type": "ephemeral"}}]},
            {"role": "assistant", "content": [{"type": "text", "text": "a", "cache_control": {"type": "ephemeral"}}]},
        ],
    }
    mod._transform_body(p, body, "GLM-5.3")
    # tools 全清
    assert all("cache_control" not in t for t in body["tools"])
    # 旧标记清掉，只剩最后一枚
    assert body["messages"][0]["content"][0].get("cache_control") is None
    assert body["messages"][-1]["content"][-1]["cache_control"] == {"type": "ephemeral"}


def test_transform_clamps_max_tokens(channel_cls):
    mod = _module()
    p = _make_provider(channel_cls, password="ak")
    body = {"model": "GLM-5.3", "messages": [], "max_tokens": 99999999}
    mod._transform_body(p, body, "GLM-5.3")
    assert body["max_tokens"] == mod.MAX_TOKENS_LIMIT
    body2 = {"model": "GLM-5.3", "messages": [], "max_tokens": 0}
    mod._transform_body(p, body2, "GLM-5.3")
    assert body2["max_tokens"] == 1
    body3 = {"model": "GLM-5.3", "messages": []}
    mod._transform_body(p, body3, "GLM-5.3")
    assert body3["max_tokens"] == mod.MAX_TOKENS_DEFAULT


def test_transform_bridges_string_content(channel_cls):
    mod = _module()
    p = _make_provider(channel_cls, password="ak")
    body = {"model": "GLM-5.3", "messages": [{"role": "user", "content": "plain"}]}
    mod._transform_body(p, body, "GLM-5.3")
    assert body["messages"][0]["content"] == [{"type": "text", "text": "plain"}]


def test_transform_maps_model_alias(channel_cls):
    mod = _module()
    p = _make_provider(channel_cls, password="ak")
    body = {"model": "glm-5.3-flash", "messages": []}
    mod._transform_body(p, body, "glm-5.3-flash")
    assert body["model"] == "GLM-5.3-Flash"


# ==================== 出站 body 构造 ====================

def test_build_outbound_body_prefers_raw_anthropic_body(channel_cls):
    mod = _module()
    p = _make_provider(channel_cls, password="ak")
    raw = {"model": "glm-5.3", "max_tokens": 100,
           "messages": [{"role": "user", "content": [{"type": "text", "text": "hi", "cache_control": {"type": "ephemeral"}}]}]}
    body = mod._build_outbound_body(p, "glm-5.3", [], False, {"_raw_anthropic_body": raw})
    # 直通保留 block 结构（cache_control 不丢），但 model 归一 + stream 覆写
    assert body["messages"][0]["content"][0]["cache_control"] == {"type": "ephemeral"}
    assert body["model"] == "GLM-5.3"
    assert body["stream"] is False
    assert body["max_tokens"] == 100


def test_build_outbound_body_converts_openai_messages(channel_cls):
    mod = _module()
    p = _make_provider(channel_cls, password="ak")
    messages = [{"role": "system", "content": "sys"},
                {"role": "user", "content": "hello"}]
    body = mod._build_outbound_body(p, "GLM-5.3", messages, True, {})
    assert body["stream"] is True
    assert body["model"] == "GLM-5.3"
    # system 抽出为顶层 system；user 转 block
    assert body["system"] == "sys"
    roles = [m.get("role") for m in body["messages"]]
    assert "system" not in roles
    assert any(isinstance(m.get("content"), list) for m in body["messages"])


# ==================== 身份头 / 追踪头 ====================

def test_identity_headers_full_shape(channel_cls):
    mod = _module()
    p = _make_provider(channel_cls, password="ak",
                       device_mid="mid-1", fp_platform="darwin", fp_arch="arm64",
                       fp_os_version="25.5.0", fp_language="zh-CN", fp_timezone="Asia/Shanghai")
    headers = mod._identity_headers(p)
    assert headers["User-Agent"] == "ZCode/3.14.4"
    assert headers["X-ZCode-App-Version"] == "3.14.4"
    assert headers["X-ZCode-Agent"] == "glm"
    assert headers["X-Platform"] == "darwin-arm64"
    assert headers["X-Os-Category"] == "macos"
    assert headers["X-Device-Mid"] == "mid-1"
    # 桌面端 electron 形态（有账号时不再用 cli）
    assert headers["X-Title"] == "Z Code@electron"
    assert headers["X-Release-Channel"] == "stable"
    # Referer 无尾斜杠（messages / billing 形状统一）
    assert headers["HTTP-Referer"] == "https://zcode.z.ai"


def test_trace_headers_six_pieces_and_session_stable():
    """追踪头六件全发（3.16.3 实证），其中只有 session 级字段跨轮稳定。

    旧断言「start-plan 只发三件、误发 query-id/session-id 触发 3012」是 3.10.2
    时代的静态分析结论，已被上游实测推翻（见 spec docstring），本测试随之更新。
    """
    mod = _module()
    sid = "6f1c2b1e-8f0a-4a2b-9c3d-1e2f3a4b5c6d"
    headers = mod._trace_headers(sid)
    assert set(headers) == {
        "x-request-id", "x-zcode-session-type", "x-zcode-trace-id",
        "x-query-id", "x-zcode-query-source", "x-session-id",
    }
    assert headers["x-zcode-session-type"] == "main"
    assert headers["x-zcode-query-source"] == "main_turn"
    assert headers["x-session-id"] == sid
    # 请求级三个必须每请求全新
    again = mod._trace_headers(sid)
    for key in ("x-request-id", "x-zcode-trace-id", "x-query-id"):
        assert headers[key] != again[key], f"{key} 必须每请求全新"
    # 会话级必须跨轮稳定
    assert again["x-session-id"] == sid


def test_session_id_of_prefers_uuid_and_is_stable():
    """会话 id：规范 UUID 原样小写沿用；非 UUID 由它派生稳定值；无入站由 device 派生。"""
    mod = _module()
    real = "6F1C2B1E-8F0A-4A2B-9C3D-1E2F3A4B5C6D"
    assert mod._session_id_of({"client_session_id": real}, "dev") == real.lower()

    # 非 UUID（opencode 的 ses_xxx）：同一输入恒得同一输出
    a = mod._session_id_of({"client_session_id": "ses_abc"}, "dev")
    b = mod._session_id_of({"client_session_id": "ses_abc"}, "dev")
    assert a == b
    assert mod._UUID_RE.match(a)

    # 无入站会话：由 device_mid 派生，同账号稳定、跨账号不同
    c = mod._session_id_of({}, "dev-1")
    assert c == mod._session_id_of({}, "dev-1")
    assert c != mod._session_id_of({}, "dev-2")


def test_messages_headers_jwt_vs_api_key(channel_cls):
    mod = _module()
    jwt = _make_jwt({"sub": "u1"})
    p_jwt = _make_provider(channel_cls, password=jwt, device_mid="m", fp_platform="linux", fp_arch="x64")
    h = mod._messages_headers(p_jwt, "param-1", "cn")
    assert h["Authorization"] == f"Bearer {jwt}"
    assert h["X-Aliyun-Captcha-Verify-Param"] == "param-1"
    assert h["X-Aliyun-Captcha-Verify-Region"] == "cn"
    assert "x-api-key" not in h

    p_ak = _make_provider(channel_cls, password="ak.sk")
    h2 = mod._messages_headers(p_ak, None, None)
    assert h2["x-api-key"] == "ak.sk"
    assert "Authorization" not in h2
    assert "X-Device-Mid" not in h2  # apiKey 通道无身份头
    assert mod.CAPTCHA_HEADER not in h2


class _StubChannel:
    """最小渠道 stub：模拟 server.channel.Channel.get(key, default) 读取原始配置键。"""

    def __init__(self, **raw):
        self._raw = raw

    def get(self, key, default=None):
        return self._raw.get(key, default)


def test_messages_url_split_by_mode(channel_cls):
    mod = _module()
    p_jwt = _make_provider(channel_cls, password=_make_jwt({"sub": "u"}))
    p_jwt._channel = _StubChannel(base_url="https://zcode.z.ai")
    assert mod._messages_url(p_jwt) == "https://zcode.z.ai/api/v1/zcode-plan/anthropic/v1/messages"
    p_ak = _make_provider(channel_cls, password="ak")
    p_ak._channel = _StubChannel(base_url="https://zcode.z.ai")
    assert mod._messages_url(p_ak) == "https://api.z.ai/api/anthropic/v1/messages"
    # api_key_base 渠道配置覆盖
    p_ak2 = _make_provider(channel_cls, password="ak")
    p_ak2._channel = _StubChannel(base_url="https://zcode.z.ai", api_key_base="https://open.bigmodel.cn/")
    assert mod._messages_url(p_ak2) == "https://open.bigmodel.cn/api/anthropic/v1/messages"


# ==================== SSE 事件 → 统一帧 ====================

def _feed(mod, state, events: list[str]):
    frames = []
    for event in events:
        event_type, payload = mod.__dict__["_parse_event"](event) if "_parse_event" in mod.__dict__ else (None, None)
    return frames


def _sse(event_type: str, payload: dict) -> str:
    return f"event: {event_type}\ndata: {json.dumps(payload)}\n\n"


def test_stream_parser_translates_full_event_sequence():
    mod = _module()
    state = mod._new_stream_parser()
    frames = []
    events = [
        _sse("message_start", {"message": {"id": "msg_1", "usage": {"input_tokens": 12}}}),
        _sse("content_block_start", {"index": 0, "content_block": {"type": "thinking", "thinking": ""}}),
        _sse("content_block_delta", {"index": 0, "delta": {"type": "thinking_delta", "thinking": "hmm"}}),
        _sse("content_block_start", {"index": 1, "content_block": {"type": "text", "text": ""}}),
        _sse("content_block_delta", {"index": 1, "delta": {"type": "text_delta", "text": "hi"}}),
        _sse("content_block_start", {"index": 2, "content_block": {"type": "tool_use", "id": "tu_1", "name": "search", "input": {}}}),
        _sse("content_block_delta", {"index": 2, "delta": {"type": "input_json_delta", "partial_json": "{\"q\":1}"}}),
        _sse("message_delta", {"delta": {"stop_reason": "tool_use"}, "usage": {"output_tokens": 34}}),
    ]
    for event in events:
        # parse_sse_type 是框架 BaseProvider 的 staticmethod；spec 侧直接手工拆
        import re as _re
        m = _re.search(r"^event: (\S+)\ndata: (.+)$", event.strip(), _re.S)
        event_type, payload = m.group(1), json.loads(m.group(2))
        frames.extend(mod._parser_feed(state, event_type, payload))

    assert {"thinking": "hmm"} in frames
    assert {"content": "hi"} in frames
    # tool_use 首帧带 id+name，后续帧带 arguments 增量
    tc_start = [f for f in frames if "tool_calls" in f][0]["tool_calls"][0]
    assert tc_start["id"] == "tu_1" and tc_start["function"]["name"] == "search" and tc_start["function"]["arguments"] == ""
    tc_delta = [f for f in frames if "tool_calls" in f][1]["tool_calls"][0]
    assert tc_delta["function"]["arguments"] == '{"q":1}'
    assert {"finish_reason": "tool_calls"} in frames
    # usage：message_start 的 input + message_delta 的 output
    final = mod._parser_final_usage(state)
    assert final == {"prompt_tokens": 12, "completion_tokens": 34, "total_tokens": 46}
    assert state["message_id"] == "msg_1"


def test_stream_parser_empty_usage_returns_none():
    mod = _module()
    state = mod._new_stream_parser()
    assert mod._parser_final_usage(state) is None


# ==================== 非流式响应体转换 ====================

def test_parse_anthropic_response_body_maps_blocks_and_tools(channel_cls):
    mod = _module()
    p = _make_provider(channel_cls, password="ak")
    data = {
        "id": "msg_9", "model": "GLM-5.3", "stop_reason": "tool_use",
        "content": [
            {"type": "thinking", "thinking": "let me think"},
            {"type": "text", "text": "hello "},
            {"type": "text", "text": "world"},
            {"type": "tool_use", "id": "tu_2", "name": "search", "input": {"q": "x"}},
        ],
        "usage": {"input_tokens": 5, "output_tokens": 7},
    }
    resp = mod._parse_anthropic_response_body(json.dumps(data), "GLM-5.3", p)
    msg = resp["choices"][0]["message"]
    assert msg["content"] == "hello world"
    assert msg["reasoning_content"] == "let me think"
    tc = msg["tool_calls"][0]
    assert tc["id"] == "tu_2" and tc["function"]["name"] == "search"
    assert json.loads(tc["function"]["arguments"]) == {"q": "x"}
    assert resp["usage"]["prompt_tokens"] == 5
    assert resp["usage"]["completion_tokens"] == 7
    assert resp["usage"]["total_tokens"] == 12
    # tool_calls 存在时 finish_reason 归一为 tool_calls（对齐 anthropic stop_reason 映射）
    assert resp["choices"][0]["finish_reason"] == "tool_calls"


def test_parse_anthropic_response_body_raises_upstream_error(channel_cls):
    mod = _module()
    p = _make_provider(channel_cls, password="ak")
    err = json.dumps({"type": "error", "error": {"type": "overloaded_error", "message": "overloaded"}})
    with pytest.raises(Exception) as excinfo:
        mod._parse_anthropic_response_body(err, "GLM-5.3", p)
    assert "overloaded" in str(excinfo.value)


# ==================== 验证码挑战判定 ====================

def test_captcha_challenge_detection():
    mod = _module()
    from fastapi import HTTPException as _HE
    assert mod._is_captcha_challenge(_HE(status_code=403, detail="captcha required")) is True
    assert mod._is_captcha_challenge(_HE(status_code=400, detail='{"code":3007}')) is True
    assert mod._is_captcha_challenge(_HE(status_code=403, detail="verify token expired")) is True
    # 非挑战：其它状态码 / 普通鉴权失败（403 已排除挑战形态的语义）
    assert mod._is_captcha_challenge(_HE(status_code=429, detail="captcha")) is False
    assert mod._is_captcha_challenge(_HE(status_code=401, detail="unauthorized")) is False
    assert mod._is_captcha_challenge(_HE(status_code=502, detail="bad gateway")) is False


def _reset_provision(mod):
    """重置共享探测状态（_CAPTCHA_STATE 是 spec 模块级单例，测试间互相污染）。"""
    mod._CAPTCHA_STATE.provision_ok = None
    mod._CAPTCHA_STATE.provision_at = 0
    mod._CAPTCHA_STATE.provision_error = ""
    mod._CAPTCHA_STATE.pool.clear()


def test_provision_solver_reports_concrete_reason(channel_cls, monkeypatch, tmp_path):
    """探测失败必须给出具体卡点，不是笼统的「已缓存」。

    cwd 换到无求解器的临时目录 + 清空环境变量：仓库若克隆了 .tmp-zcode2api，
    自动发现会在真实 cwd 命中求解器，必须隔离才能测「未找到」分支。
    """
    mod = _module()
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("ZCODE_CAPTCHA_SOLVER", raising=False)
    _reset_provision(mod)
    p = _make_provider(channel_cls, password=_make_jwt({"sub": "u"}))

    ok, msg = asyncio.run(mod._provision_solver(p))
    assert ok is False
    assert "captcha_solver_path" in msg
    assert "已缓存" not in msg


def test_provision_solver_fail_cache_preserves_reason_for_30s(channel_cls, monkeypatch, tmp_path):
    """失败缓存期内重入：仍返回上一次的具体原因，且提示自动重探倒计时。"""
    mod = _module()
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("ZCODE_CAPTCHA_SOLVER", raising=False)
    _reset_provision(mod)
    p = _make_provider(channel_cls, password=_make_jwt({"sub": "u"}))

    asyncio.run(mod._provision_solver(p))  # 触发一次探测（未找到路径）
    assert mod._CAPTCHA_STATE.provision_ok is False

    ok2, msg2 = asyncio.run(mod._provision_solver(p))  # 缓存期内重入
    assert ok2 is False
    assert "captcha_solver_path" in msg2      # 具体原因没被吞
    assert "自动重探" in msg2                 # 告知会重探


def test_provision_solver_recovers_after_fail_cache(channel_cls, monkeypatch, tmp_path):
    """配置就位后探测通过（pw 路线：solver_pw.js + node_modules/puppeteer-core）。"""
    import os as _os
    mod = _module()
    p = _make_provider(channel_cls, password=_make_jwt({"sub": "u"}))
    _reset_provision(mod)

    # 用真实临时目录模拟已装好的求解器：solver_pw.js + node_modules/puppeteer-core
    tmp = tempfile.mkdtemp()
    _os.makedirs(_os.path.join(tmp, "node_modules", "puppeteer-core"), exist_ok=True)
    solver_path = _os.path.join(tmp, "solver_pw.js")
    with open(solver_path, "w") as fh:
        fh.write("// stub\n")

    monkeypatch.setenv("ZCODE_CAPTCHA_SOLVER", solver_path)
    ok, msg = asyncio.run(mod._provision_solver(p))
    assert ok is True, msg


def test_provision_solver_legacy_requires_happy_dom(channel_cls, monkeypatch):
    """legacy 路线（solver.js）校验 happy-dom 依赖，缺了给具体指引。"""
    import os as _os
    mod = _module()
    p = _make_provider(channel_cls, password=_make_jwt({"sub": "u"}))
    _reset_provision(mod)

    tmp = tempfile.mkdtemp()
    solver_path = _os.path.join(tmp, "solver.js")
    with open(solver_path, "w") as fh:
        fh.write("// stub\n")

    monkeypatch.setenv("ZCODE_CAPTCHA_SOLVER", "legacy")
    monkeypatch.setattr(mod, "_solver_dir", lambda p_: tmp)
    ok, msg = asyncio.run(mod._provision_solver(p))
    assert ok is False
    assert "happy-dom" in msg


def test_solver_dir_and_script_discovery(channel_cls, monkeypatch, tmp_path):
    """自动发现：显式脚本 > 显式目录 > cwd 相对 .tmp-zcode2api > 都没有返回空。"""
    import os as _os
    mod = _module()
    p = _make_provider(channel_cls, password=_make_jwt({"sub": "u"}))

    # 1. 显式脚本路径优先（默认 pw 路线）
    _os.makedirs(_os.path.join(tmp_path, "explicit"), exist_ok=True)
    _os.makedirs(_os.path.join(tmp_path, "explicit", "node_modules", "puppeteer-core"), exist_ok=True)
    explicit_script = _os.path.join(tmp_path, "explicit", "solver_pw.js")
    with open(explicit_script, "w") as fh:
        fh.write("// stub\n")
    p._channel = _StubChannel(captcha_solver_path=explicit_script)
    assert mod._solver_dir(p) == _os.path.join(tmp_path, "explicit")
    assert mod._solver_script(p) == explicit_script
    p._channel = None

    # 2. cwd 下 .tmp-zcode2api/captcha_node 自动命中（默认解出 solver_pw.js）
    _os.makedirs(_os.path.join(tmp_path, ".tmp-zcode2api", "captcha_node"), exist_ok=True)
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("ZCODE_CAPTCHA_SOLVER", raising=False)
    assert mod._solver_dir(p) == _os.path.join(tmp_path, ".tmp-zcode2api", "captcha_node")
    assert mod._solver_script(p) == _os.path.join(tmp_path, ".tmp-zcode2api", "captcha_node", "solver_pw.js")

    # 3. legacy 路线解出 solver.js
    monkeypatch.setenv("ZCODE_CAPTCHA_SOLVER", "legacy")
    assert mod._solver_script(p) == _os.path.join(tmp_path, ".tmp-zcode2api", "captcha_node", "solver.js")
    monkeypatch.delenv("ZCODE_CAPTCHA_SOLVER", raising=False)

    # 4. 完全独立的空目录 + 无环境变量 → 空串（后续探测给带指引的报错）
    # （tmp_path 的上级会被第 2 步命中，必须用独立 mkdtemp 隔离）
    monkeypatch.chdir(tempfile.mkdtemp())
    assert mod._solver_dir(p) == ""


# ==================== 并发上限（3008/3009）与模型列表回落 ====================

def test_is_busy_only_429_with_busy_codes():
    """并发上限只认 429 + 3008/3009 或 concurrency 字样；别的状态码一律不算。"""
    mod = _module()
    H = HTTPException
    assert mod._is_busy(H(status_code=429, detail='{"code":3008,"msg":"busy"}'))
    assert mod._is_busy(H(status_code=429, detail='{"code": 3009}'))
    assert mod._is_busy(H(status_code=429, detail="concurrency limit exceeded"))
    # 429 但无并发语义 → 不是 busy（普通限流，交框架）
    assert not mod._is_busy(H(status_code=429, detail='{"code":429,"msg":"rate limited"}'))
    # 非 429 带 3008 字样 → 不算（避免把风控/额度误判成可重试）
    assert not mod._is_busy(H(status_code=403, detail='{"code":3008}'))
    assert not mod._is_busy(H(status_code=500, detail="concurrency limit exceeded"))


def test_is_busy_beats_quota_exhausted():
    """3008/3009 的错误体带 quota/limit 字样时，必须是 busy 而不是额度耗尽。

    误判会把好号打进「额度耗尽」态（无到期、只有签到 ok 才解冻）。
    """
    mod = _module()
    H = HTTPException
    exc = H(status_code=429, detail='{"code":3009,"msg":"model concurrency limit exceeded, quota window full"}')
    assert mod._is_busy(exc)
    assert not mod._is_quota_exhausted(exc)


def test_is_edge_block_html_page_not_account_freeze():
    """边缘防火墙页（HTML / errors.aliyun.com）不是账号风控——分流到 UpstreamTransient。

    spec 里的 TemporaryFreeze/QuotaExhausted/UpstreamTransient 是 code_loader 注入名，
    裸 import 的模块命名空间没有；测 `_chat_error` 前先把它们补进 mod。
    """
    from providers.base import TemporaryFreeze, QuotaExhausted, UpstreamTransient
    mod = _module()
    mod.TemporaryFreeze = TemporaryFreeze
    mod.QuotaExhausted = QuotaExhausted
    mod.UpstreamTransient = UpstreamTransient
    H = HTTPException
    edge = H(status_code=405, detail="<html><body>Request blocked. See errors.aliyun.com</body></html>")
    assert mod._is_edge_block(edge)
    # 分流：edge 优先于 risk control（不冻号）
    out = mod._chat_error(edge)
    assert type(out) is UpstreamTransient
    # 风控（3012 JSON）仍然冻号
    rc = H(status_code=405, detail='{"error":{"code":3012,"message":"unusual activity"}}')
    out2 = mod._chat_error(rc)
    assert type(out2) is TemporaryFreeze


def test_busy_waits_are_escalating_and_bounded():
    """退避序列递增、总时长约 10 秒——超过就说明账号真饱和，该交回框架换号。"""
    mod = _module()
    waits = list(mod.BUSY_WAITS_MS)
    assert waits == sorted(waits)
    assert sum(waits) == 10050
    assert mod.BUSY_CODES == ("3008", "3009")


def test_fetch_models_keeps_last_list_on_pull_failure(channel_cls):
    """balance 拉取失败 → 返回空 + 记错误（调用方保留上次列表），不用静态表覆盖。"""
    mod = _module()
    p = _make_provider(channel_cls, password=_make_jwt({"sub": "u"}))

    async def boom(_p):
        raise RuntimeError("network down")

    orig = mod._fetch_balance
    mod._fetch_balance = boom
    try:
        out = asyncio.run(mod.ZcodeChannel.fetch_models(p))
    finally:
        mod._fetch_balance = orig
    assert out == []
    assert "balance" in p._last_fetch_models_error


def test_fetch_models_api_key_account_returns_catalog(channel_cls):
    """API Key 账号没有 balance 可读（返回 None）→ 静态表就是真结论，不算失败。"""
    mod = _module()
    p = _make_provider(channel_cls, password="sk.abc")

    async def none_balance(_p):
        return None

    orig = mod._fetch_balance
    mod._fetch_balance = none_balance
    try:
        out = asyncio.run(mod.ZcodeChannel.fetch_models(p))
    finally:
        mod._fetch_balance = orig
    assert out, "API Key 账号应返回静态模型表"
    assert not getattr(p, "_last_fetch_models_error", "")


# ==================== 额度摘要 ====================

def test_summarize_quota_merges_same_model_windows():
    """同模型多窗口合并 remaining/total/used；有 breakdown 时摘要出「剩/总/已用」。"""
    mod = _module()
    balances = [
        {"show_name": "GLM-5.3", "total_units": 3000000, "used_units": 1000000, "remaining_units": 2000000},
        {"show_name": "GLM-5.3", "total_units": 1000000, "used_units": 900000, "remaining_units": 100000},
        {"show_name": "GLM-5-Turbo", "total_units": 500, "used_units": 500, "remaining_units": 0},
    ]
    quota, summary = mod._summarize_quota(balances)
    assert quota == {"GLM-5.3": 2100000, "GLM-5-Turbo": 0}   # remaining 合并
    # 摘要三段齐全，且合并了多窗口的总/已用
    assert "GLM-5.3: 剩 2,100,000 / 总 4,000,000 / 已用 1,900,000" in summary
    assert "GLM-5-Turbo: 剩 0 / 总 500 / 已用 500" in summary
    assert mod._summarize_quota([]) == ({}, "")


def test_summarize_quota_omits_breakdown_when_absent():
    """上游没回 total_units/used_units 时只显示「剩」，不显示误导性的「总 0」。"""
    mod = _module()
    balances = [
        {"show_name": "GLM-5.3", "remaining_units": 100},
        {"show_name": "GLM-5.3", "remaining_units": 50},
        {"show_name": "GLM-5-Turbo", "remaining_units": 0},
    ]
    quota, summary = mod._summarize_quota(balances)
    assert quota == {"GLM-5.3": 150, "GLM-5-Turbo": 0}
    assert "GLM-5.3: 剩 150" in summary
    assert "总" not in summary and "已用" not in summary


# ==================== 1005 额度耗尽：识别 + 触发刷新 ====================
# 现网样本 2026-11-01：{"code":1005,"msg":"exceed quota limit","logid":"..."}
# 这是「本周期额度用完」，不是账号永封 → QuotaExhausted（签到/次日重置后恢复），
# 同时在异常出口刷新一次账号额度（quota_text/plan_name/quota_remaining 写回）。

_1005_BODY = '{"code":1005,"msg":"exceed quota limit","logid":"202611011537363f4c596ea2c3b1119c5c"}'


def _quota_mod():
    """取 spec 模块，并把 code_loader 注入的语义异常名补进命名空间（裸 import 的模块没有）。

    与既有 `_chat_error` 测试同款：调 `mod.ZcodeChannel.xxx` 才能命中这里对模块级
    helper（_fetch_balance / _fetch_current_plan）的 monkeypatch——code_loader 加载出的
    适配器类属于另一个 exec 命名空间，patch 这个模块不影响它。
    """
    from providers.base import TemporaryFreeze, QuotaExhausted, UpstreamTransient
    mod = _module()
    mod.TemporaryFreeze = TemporaryFreeze
    mod.QuotaExhausted = QuotaExhausted
    mod.UpstreamTransient = UpstreamTransient
    return mod


def test_quota_exhausted_signal_recognizes_1005():
    """业务码 1005 / exceed quota limit 无论配什么 HTTP 状态都要认出（1005 不是 HTTP 码）。"""
    mod = _quota_mod()
    H = HTTPException
    for status in (200, 403, 429, 500):
        exc = H(status_code=status, detail=_1005_BODY)
        assert mod._quota_exhausted_signal(exc) is True, status
        assert mod._is_quota_exhausted(exc) is True, status
    # 归一后的标准 error 信封（嵌套 error.code）
    nested = H(status_code=403, detail='{"error":{"code":1005,"message":"exceed quota limit"}}')
    assert mod._is_quota_exhausted(nested) is True
    # 文案形态（错误体被截断/非 JSON）
    assert mod._is_quota_exhausted(H(status_code=429, detail="upstream: Exceed Quota Limit")) is True
    # 无关业务码不误判
    assert mod._quota_exhausted_signal(H(status_code=403, detail='{"code":1002,"msg":"活动已结束"}')) is False


def test_quota_exhausted_signal_still_yields_to_busy():
    """3009 并发上限体里出现 quota 字样时仍算 busy（不误把好号打成额度耗尽）。"""
    mod = _quota_mod()
    exc = HTTPException(status_code=429, detail='{"code":3009,"msg":"concurrency limit exceeded"}')
    assert mod._is_quota_exhausted(exc) is False


def test_bare_quota_error_catches_http200_1005():
    """HTTP 200 + 裸 JSON 顶层 code/msg（无 error 键）：框架不认，spec 自己认。"""
    mod = _quota_mod()
    exc = mod._bare_quota_error(_1005_BODY + "\n\n")
    assert exc is not None and exc.status_code == 429
    # 普通 SSE 帧 / 正常事件不拦
    assert mod._bare_quota_error('event: message_delta\ndata: {"type":"message_delta"}\n\n') is None
    assert mod._bare_quota_error('{"code":0,"data":{"balances":[]}}') is None


def test_parse_anthropic_response_body_raises_bare_1005(channel_cls):
    """非流式 HTTP 200 + 顶层 code/msg 业务错误体：解析层显式上抛，不再静默成空响应。"""
    mod = _quota_mod()
    p = _make_provider(channel_cls, password=_make_jwt({"user_id": "u-parse"}))

    with pytest.raises(Exception) as excinfo:
        mod._parse_anthropic_response_body(_1005_BODY, "glm-5.3", p)
    raised = excinfo.value
    assert getattr(raised, "status_code", None) == 429
    assert "1005" in str(getattr(raised, "detail", ""))

    # 正常 anthropic 响应体不受影响（无 code 键）
    ok_body = json.dumps({"id": "m1", "type": "message", "content": [{"type": "text", "text": "hi"}]})
    resp = mod._parse_anthropic_response_body(ok_body, "glm-5.3", p)
    assert resp["choices"][0]["message"]["content"] == "hi"


def test_chat_error_async_1005_triggers_quota_refresh(channel_cls):
    """撞 1005 → QuotaExhausted，且触发一次 _fetch_balance（写回 quota_text/quota_remaining）。"""
    from providers.base import QuotaExhausted
    mod = _quota_mod()
    p = _make_provider(channel_cls, password=_make_jwt({"user_id": "u-1005"}))
    calls = []
    persisted = []

    async def fake_current(p_):
        calls.append("current")
        return "CodingPlan Pro"

    async def fake_balance(p_):
        calls.append("balance")
        return [{"show_name": "GLM-5.3", "remaining_units": 0}]

    async def fake_persist(fields):
        persisted.append(dict(fields))
        return True

    mod._fetch_current_plan = fake_current
    mod._fetch_balance = fake_balance
    p.persist_account_fields = fake_persist
    p.quota_synced_at = ""   # 无近期同步 → 不触发 60s 冷却跳过

    out = asyncio.run(mod._chat_error_async(p, HTTPException(status_code=403, detail=_1005_BODY)))

    assert type(out) is QuotaExhausted
    assert calls == ["current", "balance"], "额度刷新必须真的打一轮 billing"
    assert persisted and persisted[0]["quota_remaining"] == 0
    assert "GLM-5.3" in persisted[0]["quota_text"]
    assert persisted[0]["plan_name"] == "CodingPlan Pro"
    # 写回实例（同请求后续可读到最新值）
    assert p.quota_remaining == 0
    assert p.plan_name == "CodingPlan Pro"


def test_chat_error_async_non_quota_does_not_refresh(channel_cls):
    """验证码/风控/普通错误不触发 billing 刷新（白打 billing 会加 WAF 风险）。"""
    mod = _quota_mod()
    p = _make_provider(channel_cls, password=_make_jwt({"user_id": "u-rc"}))
    calls = []

    async def fail_if_called(p_):
        calls.append(1)
        raise AssertionError("非额度类错误不应触发额度刷新")

    mod._fetch_current_plan = fail_if_called
    mod._fetch_balance = fail_if_called

    out = asyncio.run(mod._chat_error_async(
        p, HTTPException(status_code=405, detail='{"error":{"code":3012,"message":"unusual activity"}}')))
    assert type(out).__name__ == "TemporaryFreeze"
    assert calls == []


def test_chat_error_async_refresh_failure_still_raises_quota_exhausted(channel_cls):
    """刷新失败绝不改变错误语义：原异常照抛；且上游的 1005 结论仍落成额度 0。"""
    from providers.base import QuotaExhausted
    mod = _quota_mod()
    p = _make_provider(channel_cls, password=_make_jwt({"user_id": "u-fail"}))
    p.quota_synced_at = ""
    persisted = []

    async def boom(p_):
        raise RuntimeError("billing WAF")

    async def fake_persist(fields):
        persisted.append(dict(fields))
        return True

    mod._fetch_current_plan = boom
    mod._fetch_balance = boom
    p.persist_account_fields = fake_persist

    out = asyncio.run(mod._chat_error_async(p, HTTPException(status_code=429, detail=_1005_BODY)))
    assert type(out) is QuotaExhausted
    # billing 拉不到时仍按上游 1005 把额度标 0（比「未知」更强的信号），选路才能跳过它
    assert p.quota_remaining == 0
    assert persisted and persisted[0]["quota_remaining"] == 0


@pytest.fixture(autouse=True)
def _isolate_singleflight():
    """单飞表 + 1005 刷新冷却表按用例隔离（跨用例共用 username=test，会串冷却判定）。"""
    from providers import singleflight as _sf
    _sf._INFLIGHT.clear()
    try:
        _quota_mod()._QUOTA_REFRESH_LAST.clear()
    except Exception:  # noqa: BLE001 - 模块加载失败不挡其余用例
        pass
    yield
    _sf._INFLIGHT.clear()


def test_concurrent_quota_refresh_shares_leader_result(channel_cls):
    """同一账号并发撞 1005 → billing 只打一次，等待方共享 leader 的读数写回自己实例。

    本渠道 JWT 无 token 刷新链路，单飞去重的是一次只读 billing 网络往返（billing 族
    对连续查询敏感、易触发 WAF；并发窄写同一账号行也会互相覆盖），不是防烧号。
    """
    from providers import singleflight as _sf
    _sf._INFLIGHT.clear()
    mod = _quota_mod()
    mod._QUOTA_REFRESH_LAST.clear()
    calls = []

    async def fake_current(p_):
        return ""

    async def fake_balance(p_):
        calls.append(1)
        await asyncio.sleep(0)
        await asyncio.sleep(0)   # 真挂起点：不 sleep 两路协程不会交错
        return [{"show_name": "GLM-5.3", "remaining_units": 7}]

    async def fake_persist(fields):
        return True

    mod._fetch_current_plan = fake_current
    mod._fetch_balance = fake_balance
    # 单飞 key 用 username —— 两个实例必须同名才是「同账号并发」（_make_provider 固定 username=test）。
    p1 = _make_provider(channel_cls, password=_make_jwt({"user_id": "u-sf"}))
    p2 = _make_provider(channel_cls, password=_make_jwt({"user_id": "u-sf"}))
    assert p1.username == p2.username
    for p in (p1, p2):
        p.persist_account_fields = fake_persist
        p.quota_synced_at = ""
        p.quota_remaining = None

    async def _both():
        return await asyncio.gather(
            mod._refresh_quota_on_exhausted(p1),
            mod._refresh_quota_on_exhausted(p2),
        )

    asyncio.run(_both())
    assert len(calls) == 1, f"并发撞 1005 必须只打一次 billing（实际 {len(calls)} 次）"
    # 等待方（p2）不重打也要拿到新读数——共享结果写回各自实例。
    assert p1.quota_remaining == p2.quota_remaining == 7


def test_refresh_quota_on_exhausted_is_serial_and_throttled(channel_cls):
    """串行+冷却：同一账号并发/连续撞 1005 只打一次 billing。"""
    mod = _quota_mod()
    mod._QUOTA_REFRESH_LAST.clear()
    p = _make_provider(channel_cls, password=_make_jwt({"user_id": "u-serial"}))
    calls = []

    async def fake_current(p_):
        return ""

    async def fake_balance(p_):
        calls.append(1)
        await asyncio.sleep(0)
        return [{"show_name": "GLM-5.3", "remaining_units": 0}]

    async def fake_persist(fields):
        return True

    mod._fetch_current_plan = fake_current
    mod._fetch_balance = fake_balance
    p.persist_account_fields = fake_persist
    p.quota_synced_at = ""

    async def _twice():
        await asyncio.gather(
            mod._refresh_quota_on_exhausted(p),
            mod._refresh_quota_on_exhausted(p),
        )
        await mod._refresh_quota_on_exhausted(p)   # 冷却期内再撞一次

    asyncio.run(_twice())
    assert len(calls) == 1, "并发+连续撞 1005 只允许打一次 billing"


# ==================== 额度 0 过滤选路（check_message）====================

def test_check_message_filters_zero_quota(channel_cls):
    """额度确知为 0 → 不参与候选；有额度/未知/过期 → 放行。"""
    mod = _quota_mod()
    p = _make_provider(channel_cls, password=_make_jwt({"user_id": "u-q"}))
    now = int(time.time())

    p.quota_remaining = 0
    p.quota_synced_at = now
    assert asyncio.run(mod.ZcodeChannel.check_message(p, "glm-5.3")) == (False, "provider_message_quota_exceeded")

    p.quota_remaining = 100
    p.quota_synced_at = now
    assert asyncio.run(mod.ZcodeChannel.check_message(p, "glm-5.3")) is True

    # 未知（从没同步过）→ 放行，不能饿死好号
    p.quota_remaining = ""
    p.quota_synced_at = ""
    assert asyncio.run(mod.ZcodeChannel.check_message(p, "glm-5.3")) is True

    # 陈旧读数（超过 QUOTA_STALE_SECONDS）→ 按未知放行
    p.quota_remaining = 0
    p.quota_synced_at = now - mod.QUOTA_STALE_SECONDS - 60
    assert asyncio.run(mod.ZcodeChannel.check_message(p, "glm-5.3")) is True


def test_check_message_ignores_api_key_and_team_accounts(channel_cls):
    """apiKey 账号没有 billing 额度；团队席位额度是团队池——都不参与 0 值过滤。"""
    mod = _quota_mod()
    now = int(time.time())

    api = _make_provider(channel_cls, password="sk.abc")
    api.quota_remaining = 0
    api.quota_synced_at = now
    assert asyncio.run(mod.ZcodeChannel.check_message(api, "glm-5.3")) is True

    team = _make_provider(channel_cls, password=_make_jwt({"user_id": "u-t"}),
                          team_org="org", team_project="proj")
    team.quota_remaining = 0
    team.quota_synced_at = now
    assert asyncio.run(mod.ZcodeChannel.check_message(team, "glm-5.3")) is True


def test_step_quota_writes_numeric_remaining(channel_cls):
    """同步额度动作同时写 quota_remaining / quota_synced_at（选路过滤的 numeric 依据）。"""
    mod = _quota_mod()
    p = _make_provider(channel_cls, password=_make_jwt({"user_id": "u-step"}))
    fields: dict = {}

    async def fake_current(p_):
        return "Pro"

    async def fake_balance(p_):
        return [
            {"show_name": "GLM-5.3", "remaining_units": 40},
            {"show_name": "GLM-5-Turbo", "remaining_units": 2},
        ]

    mod._fetch_current_plan = fake_current
    mod._fetch_balance = fake_balance
    before = int(time.time())
    asyncio.run(mod.ZcodeChannel._step_quota(p, fields))
    assert fields["quota_remaining"] == 42
    assert fields["quota_synced_at"] >= before
    assert fields["plan_name"] == "Pro"
    assert "GLM-5.3" in fields["quota_text"]

    # 上游成功但窗口为空 = 确实没额度 → 0（不是「未知」）
    fields2: dict = {}

    async def empty_balance(p_):
        return []

    mod._fetch_balance = empty_balance
    asyncio.run(mod.ZcodeChannel._step_quota(p, fields2))
    assert fields2["quota_remaining"] == 0
    assert fields2["quota_text"] == "（无额度窗口）"


def test_account_schema_declares_quota_remaining(channel_cls):
    """numeric 字段要在 schema 里声明（整行替换不丢）+ 进徽标，否则前端看不到。"""
    schema = channel_cls.account_schema()
    fields = {f["key"]: f for f in schema["fields"]}
    assert fields["quota_remaining"]["readonly"] is True
    assert "quota_remaining" in channel_cls.ACCOUNT_FIELDS
    assert "quota_synced_at" in channel_cls.ACCOUNT_FIELDS
    assert "quota_remaining" in schema["metadata_badges"]
    assert "check_message" in channel_cls._spec_hooks


# ==================== 验证码浏览器求解（进程内直驱 CDP）====================

def test_captcha_client_id_resolution(channel_cls, monkeypatch):
    """captcha_client_id 取值：账号字段 > 渠道配置 > 环境变量 > 空。"""
    mod = _module()
    p = _make_provider(channel_cls, password=_make_jwt({"sub": "u"}))
    monkeypatch.delenv("ZCODE_CAPTCHA_CLIENT_ID", raising=False)
    p._channel = None
    assert mod._captcha_client_id(p) == ""
    # 渠道配置
    p._channel = _StubChannel(captcha_client_id="cid-chan")
    assert mod._captcha_client_id(p) == "cid-chan"
    # 环境变量
    p._channel = None
    monkeypatch.setenv("ZCODE_CAPTCHA_CLIENT_ID", "cid-env")
    assert mod._captcha_client_id(p) == "cid-env"
    # 账号字段优先
    p2 = _make_provider(channel_cls, password=_make_jwt({"sub": "u"}), captcha_client_id="cid-acct")
    p2._channel = _StubChannel(captcha_client_id="cid-chan")
    assert mod._captcha_client_id(p2) == "cid-acct"


def _stub_browser(p, *, pool, run_js_ret, calls, find_sk=""):
    """替身 p 的浏览器门：list_clients 返回 pool，run_js 返回 run_js_ret，find_tab 返回 find_sk。"""
    async def _list_clients():
        calls["list_clients"] = True
        return [{"client_id": cid, "connected": True} for cid in pool]
    async def _find_tab(cid, url_contains=""):
        calls.setdefault("find_tab", []).append((cid, url_contains))
        return find_sk
    async def _set_default_tab(cid, sk):
        calls.setdefault("set_default_tab", []).append((cid, sk))
    async def _open_tab(cid, url="", **kw):
        calls.setdefault("open_tab", []).append((cid, url))
        return f"{cid}:tab1"
    async def _run_js(cid, code, *, tab_id=""):
        calls.setdefault("run_js", []).append((cid, code))
        return run_js_ret
    p.list_clients = _list_clients
    p.find_tab = _find_tab
    p.set_default_tab = _set_default_tab
    p.open_tab = _open_tab
    p.run_js = _run_js


def _captcha_config_stub(monkeypatch, mod):
    async def fake_config(p_):
        return {"sceneId": "s", "region": "cn", "prefix": "no8xfe"}
    monkeypatch.setattr(mod, "_captcha_config", fake_config)


def test_solve_captcha_uses_browser_in_process(channel_cls, monkeypatch):
    """求解走进程内 CDP：refresh pool → pick(轮询) → ensure_page(find_tab 命中复用) → run_js 拿 token。"""
    mod = _module()
    p = _make_provider(channel_cls, password=_make_jwt({"sub": "u"}))
    _captcha_config_stub(monkeypatch, mod)
    long_param = "V" * 300
    calls = {}
    _stub_browser(p, pool=["c1", "c2"], run_js_ret=long_param, calls=calls, find_sk="c1:tab1")
    param, region = asyncio.run(mod._solve_captcha(p))
    assert param == long_param
    assert region == "cn"
    # find_tab 命中 → 复用 set_default_tab，不 open_tab
    assert ("c1", "https://zcode.z.ai") in calls["find_tab"]
    assert ("c1", "c1:tab1") in calls["set_default_tab"]
    assert "open_tab" not in calls
    # run_js 在选中的 client 上跑，JS 含 scene/region/prefix
    assert calls["run_js"][0][0] == "c1"
    assert '"s"' in calls["run_js"][0][1] and '"cn"' in calls["run_js"][0][1]
    assert "initAliyunCaptcha" in calls["run_js"][0][1]


def test_solve_captcha_opens_tab_when_find_misses(channel_cls, monkeypatch):
    """find_tab 未命中 → open_tab 新开 zcode 页（保证页面在）。"""
    mod = _module()
    p = _make_provider(channel_cls, password=_make_jwt({"sub": "u"}))
    _captcha_config_stub(monkeypatch, mod)
    calls = {}
    _stub_browser(p, pool=["c1"], run_js_ret="P" * 300, calls=calls, find_sk="")
    asyncio.run(mod._solve_captcha(p))
    assert ("c1", "https://zcode.z.ai") in calls["open_tab"]


def test_solve_captcha_picks_pinned_client_id(channel_cls, monkeypatch):
    """配了 captcha_client_id → run_js 在该 client 上跑（token 从该浏览器出）。"""
    mod = _module()
    p = _make_provider(channel_cls, password=_make_jwt({"sub": "u"}), captcha_client_id="cdp-9")
    _captcha_config_stub(monkeypatch, mod)
    calls = {}
    _stub_browser(p, pool=["c1", "cdp-9", "c3"], run_js_ret="P" * 300, calls=calls)
    asyncio.run(mod._solve_captcha(p))
    assert calls["run_js"][0][0] == "cdp-9"


def test_solve_captcha_pinned_client_not_in_pool_raises(channel_cls, monkeypatch):
    """captcha_client_id 指定的浏览器不在在线池 → 报明确错误（不静默回落本地）。"""
    mod = _module()
    p = _make_provider(channel_cls, password=_make_jwt({"sub": "u"}), captcha_client_id="offline-x")
    _captcha_config_stub(monkeypatch, mod)
    calls = {}
    _stub_browser(p, pool=["c1", "c2"], run_js_ret="P" * 300, calls=calls)
    with pytest.raises(HTTPException) as ei:
        asyncio.run(mod._solve_captcha(p))
    assert "offline-x" in str(ei.value.detail) and "不在在线浏览器池" in str(ei.value.detail)


def test_solve_captcha_browser_degraded_raises(channel_cls, monkeypatch):
    """run_js 返回短 token（疑似降级）→ 抛降级错误（不静默回落本地）。"""
    mod = _module()
    p = _make_provider(channel_cls, password=_make_jwt({"sub": "u"}))
    _captcha_config_stub(monkeypatch, mod)
    calls = {}
    _stub_browser(p, pool=["c1"], run_js_ret="short", calls=calls)
    with pytest.raises(HTTPException) as ei:
        asyncio.run(mod._solve_captcha(p))
    assert "降级" in str(ei.value.detail)


def test_solve_captcha_browser_run_js_error_propagates(channel_cls, monkeypatch):
    """run_js 抛错（浏览器报错）→ 不静默回落本地，照实上抛为 502。"""
    mod = _module()
    p = _make_provider(channel_cls, password=_make_jwt({"sub": "u"}))
    _captcha_config_stub(monkeypatch, mod)

    async def _list_clients():
        return [{"client_id": "c1", "connected": True}]
    async def _find_tab(cid, url_contains=""):
        return "c1:tab1"
    async def _set_default_tab(cid, sk):
        pass
    async def _run_js(cid, code, *, tab_id=""):
        raise RuntimeError("browser crashed")
    p.list_clients = _list_clients
    p.find_tab = _find_tab
    p.set_default_tab = _set_default_tab
    p.run_js = _run_js
    with pytest.raises(HTTPException) as ei:
        asyncio.run(mod._solve_captcha(p))
    assert ei.value.status_code == 502
    assert "browser crashed" in str(ei.value.detail)


def test_solve_captcha_falls_back_to_local_when_no_browser(channel_cls, monkeypatch, tmp_path):
    """无在线浏览器 → 抛 _NoCaptchaBrowserError → 回落本地求解器分支（此处无求解器 → 报错）。"""
    mod = _module()
    p = _make_provider(channel_cls, password=_make_jwt({"sub": "u"}))
    p._channel = None
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("ZCODE_CAPTCHA_SOLVER", raising=False)
    _reset_provision(mod)
    _captcha_config_stub(monkeypatch, mod)
    calls = {}
    _stub_browser(p, pool=[], run_js_ret=None, calls=calls)
    with pytest.raises(HTTPException) as ei:
        asyncio.run(mod._solve_captcha(p))
    assert "求解器不可用" in str(ei.value.detail)
    assert "run_js" not in calls


def test_scheduled_tasks_declares_keepalive(channel_cls):
    """SCHEDULED_TASKS 声明 keepalive（每 5 分钟），对应 spec 里的 keepalive 静态方法。"""
    mod = _module()
    assert mod.ZcodeChannel.SCHEDULED_TASKS == [{"id": "keepalive", "frequency_unit": "minutes", "frequency_value": 5}]
    assert callable(getattr(mod.ZcodeChannel, "keepalive", None))


# ==================== is_init / init_auth ====================

def test_is_init_requires_credential(channel_cls):
    mod = _module()
    assert channel_cls.is_init(_make_provider(channel_cls, password="")) is False
    assert channel_cls.is_init(_make_provider(channel_cls, password="x.y.z")) is True


def test_init_auth_assigns_device_profile(channel_cls):
    """init_auth 补齐设备档案；档案一经分配稳定幂等（device_mid 不抖动）。"""
    mod = _module()
    p = _make_provider(channel_cls, password=_make_jwt({"sub": "u"}))
    # 池外实例没有 admin 落库链路，_ensure_profile 内的 persist 会被吞异常
    ok = asyncio.run(channel_cls.init_auth(p))
    assert ok is True
    fields = ("fp_platform", "fp_arch", "fp_os_version", "fp_language", "fp_timezone", "fp_screen", "device_mid")
    assert all(getattr(p, f) for f in fields)
    first_mid = p.device_mid
    # 再跑一遍不换档案
    asyncio.run(channel_cls.init_auth(p))
    assert p.device_mid == first_mid


def test_device_profile_shape_is_plausible():
    """档案必须是成套桌面 SKU（platform/arch/os_version/screen 绑定），账号池不含 linux。"""
    mod = _module()
    profile = mod._new_device_profile()
    combo = (profile["fp_platform"], profile["fp_arch"],
             profile["fp_os_version"], profile["fp_screen"])
    assert combo in mod._SKU_POOL, "档案必须是成套 SKU（禁止字段笛卡尔积）"
    assert profile["fp_platform"] in ("darwin", "win32"), "账号池不含 linux"
    assert (profile["fp_language"], profile["fp_timezone"]) in mod._LOCALES
    import uuid as _uuid
    _uuid.UUID(profile["device_mid"])  # 合法 UUID


# ==================== 签到 / 额度 / 领取（对齐 claim.py + telemetry.py）====================

def test_activation_event_body_has_official_16_fields():
    mod = _module()
    p = SimpleNamespace(device_mid="mid-1", fp_platform="win32", fp_arch="x64",
                       fp_os_version="10.0.26200", fp_language="zh-CN",
                       fp_timezone="Asia/Shanghai", fp_screen="2560x1440")
    body = mod._activation_event_body(p, "app_daily_active", "u-uuid")
    # 官方 sendReport 字段集固定 16 个，逐字段核对（对齐 telemetry.build_activation_event_body）
    assert set(body) == {
        "event_id", "client_timezone", "client_language", "element_name", "event_region",
        "event_type", "event_text", "event_extra_detail", "user_id", "screen_resolution",
        "app_version", "device_os_category", "device_os_version", "device_mid", "mac_id",
        "marketing_params",
    }
    assert body["event_region"] == "app" and body["event_type"] == "view"
    assert body["user_id"] == "u-uuid"
    assert body["app_version"] == mod.BILLING_APP_VERSION          # 计费族版本 3.11.2
    assert body["device_os_category"] == "windows"
    assert body["device_mid"] == "mid-1"
    assert body["mac_id"] == "" and body["marketing_params"] == "{}"
    # event_id 每次全新（合法 UUID）
    import uuid as _uuid
    _uuid.UUID(body["event_id"])


def test_business_code_and_claim_fail_messages():
    mod = _module()
    assert mod._business_code({"code": 0}) == 0
    assert mod._business_code({"code": 3007}) == 3007
    assert mod._business_code({"code": "1003"}) == 1003
    assert mod._business_code(None) == -1
    assert mod._business_code({}) == -1
    assert mod._business_code({"code": "abc"}) == -1
    # 领取失败文案带上游 msg
    assert "该套餐已经领取过" in mod._claim_fail_message(1003, {"msg": "dup"})
    assert "（dup）" in mod._claim_fail_message(1003, {"msg": "dup"})
    assert mod._claim_fail_message(9999, {}) == "领取失败"


def test_parse_plan_extracts_grants_and_priority():
    mod = _module()
    raw = {
        "plan_id": "plan-1", "name": "限时体验套餐", "description": "活动", "priority": 5,
        "entitlements": [
            {"meter": "model_usage", "unit_type": "token", "show_name": "GLM-5.3", "grant_units": 3000000, "period": "daily"},
            {"meter": "model_usage", "unit_type": "token", "show_name": "GLM-5-Turbo", "grantUnits": 1000000},
            {"meter": "other", "unit_type": "token", "show_name": "忽略"},
            {"meter": "model_usage", "unit_type": "credit", "show_name": "忽略"},
        ],
    }
    plan = mod._parse_plan(raw)
    assert plan["plan_id"] == "plan-1"
    assert plan["name"] == "限时体验套餐"
    assert plan["priority"] == 5
    assert [(g["name"], g["units"], g["period"]) for g in plan["grants"]] == [
        ("GLM-5.3", 3000000.0, "daily"),
        ("GLM-5-Turbo", 1000000.0, "one_time"),
    ]
    assert mod._parse_plan({"plan_id": ""}) is None
    assert mod._parse_plan("junk") is None


def test_claim_headers_carry_captcha_and_version_floor(channel_cls):
    """claim 头带验证码 + 版本兜底；X-Platform 跟账号档案走（禁止盖全局 darwin-arm64）。"""
    mod = _module()
    p = _make_provider(channel_cls, password=_make_jwt({"sub": "u"}),
                       device_mid="m", fp_platform="win32", fp_arch="x64",
                       fp_os_version="10.0.26100")
    headers = mod._claim_headers(p, "param-1", "cn")
    # 实测缺版本/平台头时即使验证码有效也 3007 —— 显式兜底 BILLING_APP_VERSION
    assert headers["X-ZCode-App-Version"] == mod.BILLING_APP_VERSION
    # 平台必须跟账号档案走（profile.platform_full），不再盖全局 darwin-arm64
    assert headers["X-Platform"] == "win32-x64"
    assert headers["X-Aliyun-Captcha-Verify-Param"] == "param-1"
    assert headers["X-Aliyun-Captcha-Verify-Region"] == "cn"
    assert headers["Authorization"] == f"Bearer {p.password}"
    # region 为空时不发 Region 头
    headers2 = mod._claim_headers(p, "param-2", "")
    assert "X-Aliyun-Captcha-Verify-Region" not in headers2


def test_summarize_claims_formats_outcomes():
    """领取摘要带每个套餐领到的 token 数（grant_units）。"""
    mod = _module()
    assert mod._summarize_claims([]) == ""
    assert mod._summarize_claims([{"ok": True, "plan_name": "A", "plan_id": "p1"}]) == "领取 1 个：A"
    # 带 grants：显示额度
    with_units = [{"ok": True, "plan_name": "每日赠送", "plan_id": "p1",
                   "grants": [{"name": "GLM-5.3", "units": 100000000, "period": "daily"}]}]
    assert mod._summarize_claims(with_units) == "领取 1 个：每日赠送（GLM-5.3 1 亿）"
    mixed = [{"ok": True, "plan_name": "A", "plan_id": "p1",
              "grants": [{"name": "GLM-5.3", "units": 3000000}]},
             {"ok": False, "plan_name": "B", "plan_id": "p2", "message": "名额用完"}]
    assert mod._summarize_claims(mixed) == "领取 1/2：A（GLM-5.3 3,000,000）"


def test_fmt_units_humanizes_tokens():
    mod = _module()
    assert mod._fmt_units(100_000_000) == "1 亿"
    assert mod._fmt_units(200_000_000) == "2 亿"
    assert mod._fmt_units(3_000_000) == "3,000,000"
    assert mod._fmt_units(0) == "0"
    assert mod._fmt_units("junk") == "0"


def test_refresh_auth_orchestrates_checkin_quota_claim(channel_cls):
    """refresh_auth 三件套：签到 → 额度（current + balance）→ 领取；全部 best-effort。"""
    mod = _module()
    p = _make_provider(channel_cls, password=_make_jwt({"user_id": "u-uuid"}))
    calls = []

    async def fake_report(p_):
        calls.append("checkin")
        return None

    async def fake_current(p_):
        calls.append("current")
        return "CodingPlan Pro"

    async def fake_balance(p_):
        calls.append("balance")
        return [{"show_name": "GLM-5.3", "remaining_units": 100}]

    async def fake_claim(p_):
        calls.append("claim")
        return [{"plan_id": "p1", "plan_name": "A", "ok": True, "message": "领取成功"}]

    mod._report_activation_events = fake_report
    mod._fetch_current_plan = fake_current
    mod._fetch_balance = fake_balance
    mod._auto_claim_plans = fake_claim

    # 直接调 spec 类的 refresh_auth（与 adapter 的 refresh_account_auth 同一钩子；
    # 在 mod 上调用让上面的模块级 patch 生效）
    fields = asyncio.run(mod.ZcodeChannel.refresh_auth(p, {"password": p.password, "credential_mode": "jwt"}))
    assert calls == ["checkin", "current", "balance", "claim"]
    assert fields["plan_name"] == "CodingPlan Pro"
    assert "GLM-5.3" in fields["quota_text"] and "100" in fields["quota_text"]
    assert fields["last_claim"] == "领取 1 个：A"
    assert fields["credential_mode"] == "jwt"


def test_refresh_auth_api_key_account_short_circuits(channel_cls):
    """apiKey 账号无签到/额度/领取语义：只返回模式字段，不发 billing 流量。"""
    mod = _module()
    p = _make_provider(channel_cls, password="sk.abc")
    calls = []
    async def fail_if_called(p_):
        calls.append(1)
        raise AssertionError("apiKey 账号不应触发 billing 流量")
    mod._report_activation_events = fail_if_called
    mod._fetch_current_plan = fail_if_called
    mod._fetch_balance = fail_if_called
    mod._auto_claim_plans = fail_if_called
    fields = asyncio.run(mod.ZcodeChannel.refresh_auth(p, {}))
    assert fields == {"credential_mode": "apiKey"}
    assert calls == []


def test_refresh_auth_steps_fail_independently(channel_cls):
    """任一步失败不阻断后续：签到失败仍取额度，额度失败仍领取。"""
    mod = _module()
    p = _make_provider(channel_cls, password=_make_jwt({"user_id": "u"}))
    order = []

    async def report_fail(p_):
        order.append("checkin-fail")
        return "JWT 无 user_id"

    async def balance_fail(p_):
        order.append("balance-fail")
        raise RuntimeError("waf")

    async def current_fail(p_):
        order.append("current-fail")
        raise RuntimeError("waf")

    async def claim_ok(p_):
        order.append("claim")
        return [{"plan_id": "p1", "plan_name": "A", "ok": True, "message": "领取成功"}]

    mod._report_activation_events = report_fail
    mod._fetch_current_plan = current_fail
    mod._fetch_balance = balance_fail
    mod._auto_claim_plans = claim_ok
    fields = asyncio.run(mod.ZcodeChannel.refresh_auth(p, {}))
    assert order == ["checkin-fail", "current-fail", "balance-fail", "claim"]
    assert fields["last_claim"] == "领取 1 个：A"
    assert "quota_text" not in fields  # balance 失败不写
    assert "plan_name" not in fields   # current 失败不写


def test_claim_one_plan_3007_stops_and_1003_idempotent(channel_cls):
    """claim 流：3007 拒码单次即止（出池下轮重试，不换码连打）；1003 已领取过视为幂等成功。"""
    mod = _module()
    p = _make_provider(channel_cls, password=_make_jwt({"sub": "u"}))

    captcha_calls = []
    async def fake_captcha_get(p_):
        captcha_calls.append(1)
        return f"param-{len(captcha_calls)}", "cn"

    async def fake_config(p_):
        return {"region": "cn"}

    # 3007：拒绝一次即止（不再第 2 次换码连打）
    async def fake_billing_3007(p_, method, path, **kw):
        return {"code": 3007, "msg": "verify failed"}
    mod._captcha_get = fake_captcha_get
    mod._captcha_config = fake_config
    mod._billing_request = fake_billing_3007

    result = asyncio.run(mod._claim_one_plan(p, {"plan_id": "p1", "name": "A"}))
    assert result["ok"] is False
    assert result["plan_id"] == "p1"
    assert len(captcha_calls) == 1  # 3007 单次即止，不换码重试

    # 1003 幂等成功场景
    async def fake_billing_1003(p_, method, path, **kw):
        return {"code": 1003, "msg": "already claimed"}
    mod._billing_request = fake_billing_1003
    mod._captcha_get = fake_captcha_get
    result2 = asyncio.run(mod._claim_one_plan(p, {"plan_id": "p2", "name": "B"}))
    assert result2["ok"] is True
    assert "已领取过" in result2["message"]


def test_claim_one_plan_1005_carries_next_at(channel_cls):
    """1005 名额用完附带 next_at（data.plan.ends_at 秒 → 毫秒），供退避记忆。"""
    mod = _module()
    p = _make_provider(channel_cls, password=_make_jwt({"sub": "u"}))

    async def fake_captcha_get(p_):
        return "param-1", "cn"

    async def fake_config(p_):
        return {"region": "cn"}

    async def fake_billing(p_, method, path, **kw):
        return {"code": 1005, "msg": "fully claimed",
                "data": {"plan": {"ends_at": 1800}}}

    mod._captcha_get = fake_captcha_get
    mod._captcha_config = fake_config
    mod._billing_request = fake_billing

    result = asyncio.run(mod._claim_one_plan(p, {"plan_id": "p1", "name": "A"}))
    assert result["ok"] is False
    assert result["next_at"] == 1800 * 1000
    assert "名额已用完" in result["message"]


def test_step_claim_writes_next_run_at_on_quota_full(channel_cls):
    """撞 1005 名额用完 → _step_claim 写 _next_run_at（毫秒），供框架到点补跑一次。"""
    mod = _module()
    p = _make_provider(channel_cls, password=_make_jwt({"sub": "u"}))
    recovery_ms = 1_800_000_000_000

    async def fake_claim(p_):
        return [{"plan_id": "p1", "plan_name": "A", "grants": [],
                 "ok": False, "message": "今日领取名额已用完", "next_at": recovery_ms}]

    mod._auto_claim_plans = fake_claim
    fields: dict = {}
    asyncio.run(mod.ZcodeChannel._step_claim(p, fields))
    # 私有键请求框架补跑
    assert fields["_next_run_at"] == recovery_ms
    # 摘要照常写（展示字段），_next_run_at 不是展示字段
    assert fields["pending_claim"] and "A" in fields["pending_claim"]
    assert fields["last_claim"] == "领取 0/1：无成功"


def test_step_claim_omits_next_run_at_when_no_quota_signal(channel_cls):
    """正常领取（无 1005）不写 _next_run_at —— 不做多余补跑。"""
    mod = _module()
    p = _make_provider(channel_cls, password=_make_jwt({"sub": "u"}))

    async def fake_claim(p_):
        return [{"plan_id": "p1", "plan_name": "A", "grants": [],
                 "ok": True, "message": "领取成功"}]

    mod._auto_claim_plans = fake_claim
    fields: dict = {}
    asyncio.run(mod.ZcodeChannel._step_claim(p, fields))
    assert "_next_run_at" not in fields
    assert fields["last_claim"] == "领取 1 个：A"


def test_auto_claim_skips_when_no_plans(channel_cls):
    """preview 无套餐（活动未上线属正常态）：静默返回空，不触发 claim。"""
    mod = _module()
    p = _make_provider(channel_cls, password=_make_jwt({"sub": "u"}))
    calls = []

    async def fake_report(p_):
        calls.append("checkin")
        return None

    async def fake_preview(p_):
        calls.append("preview")
        raise HTTPException(status_code=409, detail="活动已结束或套餐暂不可领取")

    mod._report_activation_events = fake_report
    mod._preview_plans = fake_preview
    async def fail_if_claim(p_):
        raise AssertionError("无套餐不应 claim")
    mod._claim_one_plan = fail_if_claim

    outcomes = asyncio.run(mod._auto_claim_plans(p))
    assert outcomes == []
    assert calls == ["checkin", "preview"]


def test_auto_claim_claims_all_plans_and_reports_outcomes(channel_cls):
    """有可领套餐：激活上报 → preview → 逐个 claim，全部失败也只记 outcome 不抛。"""
    mod = _module()
    p = _make_provider(channel_cls, password=_make_jwt({"sub": "u"}))
    order = []

    async def fake_report(p_):
        order.append("checkin")
        return None

    async def fake_preview(p_):
        order.append("preview")
        return [{"plan_id": "p1", "name": "A", "priority": 2, "grants": []},
                {"plan_id": "p2", "name": "B", "priority": 1, "grants": []}]

    async def fake_claim(p_, plan):
        order.append(f"claim:{plan['plan_id']}")
        ok = plan["plan_id"] == "p1"
        return {"plan_id": plan["plan_id"], "plan_name": plan["name"], "ok": ok,
                "message": "领取成功" if ok else "今日领取名额已用完"}

    mod._report_activation_events = fake_report
    mod._preview_plans = fake_preview
    mod._claim_one_plan = fake_claim

    outcomes = asyncio.run(mod._auto_claim_plans(p))
    assert order == ["checkin", "preview", "claim:p1", "claim:p2"]
    assert len(outcomes) == 2
    assert outcomes[0]["ok"] is True and outcomes[1]["ok"] is False
    assert mod._summarize_claims(outcomes) == "领取 1/2：A"


def test_poll_device_flow_auto_claims_on_login(channel_cls):
    """OAuth 授权完成 → best-effort 自动领取 + 设备档案/领取结果随 account_data 回填。"""
    mod = _module()
    p = _make_provider(channel_cls, password="")
    jwt_token = _make_jwt({"sub": "uuid-12345678-aaaa"})

    async def fake_poll(p_, flow_id, poll_token):
        return {"status": "ready", "token": jwt_token}

    async def fake_claim(p_):
        return [{"plan_id": "p1", "plan_name": "A", "ok": True, "message": "领取成功"}]

    mod._oauth_poll = fake_poll
    mod._auto_claim_plans = fake_claim

    result = asyncio.run(mod.ZcodeChannel.poll_device_flow(p, {"flow_id": "f1", "poll_token": "t"}))
    assert result["status"] == "authorized"
    data = result["account_data"]
    assert data["password"] == jwt_token
    assert data["credential_mode"] == "jwt"
    assert data["device_mid"]  # 设备档案已生成并回填
    assert data["last_claim"] == "领取 1 个：A"
    # 用户名：上游无昵称时取 JWT user_id 前 8 位，同 JWT 幂等稳定
    assert data["username"] == "zai-uuid-123"


def test_poll_device_flow_username_prefers_upstream_nickname(channel_cls):
    """上游 poll 响应若带 user 昵称 → 优先作展示名。"""
    mod = _module()
    p = _make_provider(channel_cls, password="")
    jwt_token = _make_jwt({"user_id": "uuid-99999999-bbbb"})

    async def fake_poll(p_, flow_id, poll_token):
        return {"status": "ready", "token": jwt_token,
                "user": {"nickname": "张三", "id": "uuid-99999999-bbbb"}}

    async def fake_claim(p_):
        return []

    mod._oauth_poll = fake_poll
    mod._auto_claim_plans = fake_claim

    result = asyncio.run(mod.ZcodeChannel.poll_device_flow(p, {"flow_id": "f1", "poll_token": "t"}))
    data = result["account_data"]
    assert data["username"] == "张三"
    assert data["user_name"] == "张三"
    assert data["account_id"] == "uuid-99999999-bbbb"


def test_poll_device_flow_username_unique_without_user_id(channel_cls):
    """JWT 解不出 user_id 时兜底随机名，绝不两个账号同名（admin 按 username upsert）。"""
    mod = _module()
    p = _make_provider(channel_cls, password="")
    bad_jwt = "h1.!!!not-base64!!!.sig"  # 解不出 payload

    async def fake_poll(p_, flow_id, poll_token):
        return {"status": "ready", "token": bad_jwt}

    async def fake_claim(p_):
        return []

    mod._oauth_poll = fake_poll
    mod._auto_claim_plans = fake_claim

    r1 = asyncio.run(mod.ZcodeChannel.poll_device_flow(p, {"flow_id": "f1", "poll_token": "t"}))
    r2 = asyncio.run(mod.ZcodeChannel.poll_device_flow(p, {"flow_id": "f2", "poll_token": "t"}))
    u1, u2 = r1["account_data"]["username"], r2["account_data"]["username"]
    assert u1 != u2
    assert u1.startswith("zcode-")


def test_poll_device_flow_login_unaffected_by_claim_failure(channel_cls):
    """领取失败绝不阻断入池：account_data 仍完整，last_claim 留空。"""
    mod = _module()
    p = _make_provider(channel_cls, password="")
    jwt_token = _make_jwt({"sub": "u"})

    async def fake_poll(p_, flow_id, poll_token):
        return {"status": "ready", "token": jwt_token}

    async def claim_boom(p_):
        raise RuntimeError("solver not installed")

    mod._oauth_poll = fake_poll
    mod._auto_claim_plans = claim_boom

    result = asyncio.run(mod.ZcodeChannel.poll_device_flow(p, {"flow_id": "f1", "poll_token": "t"}))
    assert result["status"] == "authorized"
    assert result["account_data"]["password"] == jwt_token
    assert result["account_data"].get("last_claim", "") == ""


# ==================== 端到端：stream_chat / non_stream_chat（mock 上游）====================

def _sse_line(payload: dict) -> str:
    return f"event: {payload['type']}\ndata: {json.dumps(payload)}\n\n"


def test_stream_chat_end_to_end_api_key_mode(channel_cls):
    """apiKey 账号全链路：出站 URL/头 + anthropic SSE → 统一帧（content/usage/finish/done）。"""
    p = _make_provider(channel_cls, password="sk.abc123")

    events = [
        _sse_line({"type": "message_start", "message": {"id": "m1", "usage": {"input_tokens": 5}}}),
        _sse_line({"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}),
        _sse_line({"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "hello"}}),
        _sse_line({"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 3}}),
        _sse_line({"type": "message_stop"}),
    ]

    async def fake_send(method, url, headers, **kw):
        assert url == "https://api.z.ai/api/anthropic/v1/messages"
        assert headers["x-api-key"] == "sk.abc123"
        assert "Authorization" not in headers
        assert headers["anthropic-version"] == "2023-06-01"
        for e in events:
            yield e

    p.send_sse_request = fake_send
    raw_body = {"model": "glm-5.3", "max_tokens": 100, "stream": True,
                "messages": [{"role": "user", "content": "hi"}],
                "system": [{"type": "text", "text": "my system"}]}
    frames = [f for f in asyncio.run(_collect(channel_cls, p, raw_body)) if isinstance(f, dict)]

    contents = "".join(f.get("content") or "" for f in frames)
    assert contents == "hello"
    assert any(f.get("finish_reason") == "stop" for f in frames)
    usage_frame = next(f for f in frames if isinstance(f.get("usage"), dict))
    assert usage_frame["usage"] == {"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8}
    assert any(f.get("done") for f in frames)


async def _collect(channel_cls, p, raw_body, model_id="glm-5.3"):
    out = []
    async for f in channel_cls._do_stream_chat(p, model_id, [], _raw_anthropic_body=raw_body):
        out.append(f)
    return out


def test_non_stream_chat_end_to_end_api_key_mode(channel_cls):
    """非流式全链路：tool_use 块 → OpenAI tool_calls + usage + finish_reason。"""
    p = _make_provider(channel_cls, password="sk.x")
    upstream = {"id": "m2", "model": "GLM-5.3", "stop_reason": "tool_use",
                "content": [{"type": "text", "text": "let me search"},
                             {"type": "tool_use", "id": "tu_1", "name": "search", "input": {"q": "x"}}],
                "usage": {"input_tokens": 4, "output_tokens": 9}}

    class _Resp:
        def __init__(self, text): self._text = text; self.status = 200
        async def text(self): return self._text

    class _Post:
        async def __aenter__(self): return _Resp(json.dumps(upstream))
        async def __aexit__(self, *a): pass

    class _Sess:
        async def __aenter__(self): return self
        async def __aexit__(self, *a): pass
        def post(self, url, headers=None, json=None, proxy=None, timeout=None):
            assert url == "https://api.z.ai/api/anthropic/v1/messages"
            assert headers["x-api-key"] == "sk.x"
            return _Post()

    p._make_session = lambda timeout=None: _Sess()
    raw_body = {"model": "glm-5.3", "max_tokens": 100, "messages": [{"role": "user", "content": "go"}]}
    resp = asyncio.run(channel_cls._do_non_stream_chat(p, "glm-5.3", [], _raw_anthropic_body=raw_body))
    msg = resp["choices"][0]["message"]
    assert msg["content"] == "let me search"
    tc = msg["tool_calls"][0]
    assert tc["id"] == "tu_1" and tc["function"]["name"] == "search"
    assert json.loads(tc["function"]["arguments"]) == {"q": "x"}
    assert resp["choices"][0]["finish_reason"] == "tool_calls"
    assert resp["usage"] == {"prompt_tokens": 4, "completion_tokens": 9, "total_tokens": 13}


def test_stream_chat_jwt_mode_requires_captcha_solver(channel_cls, monkeypatch, tmp_path):
    """JWT 账号 + 求解器不可得：抛 500 且文案含安装指引（绝不静默失败）。

    自动发现会命中仓库的 .tmp-zcode2api（若已克隆），所以本测试把 cwd 换到
    无求解器的临时目录 + 清空环境变量，保证走「未找到」分支而不会拉起真实
    node 求解进程。
    """
    import os as _os
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("ZCODE_CAPTCHA_SOLVER", raising=False)
    p = _make_provider(channel_cls, password=_make_jwt({"sub": "u"}))
    with pytest.raises(Exception) as excinfo:
        asyncio.run(_collect(channel_cls, p, {"model": "glm-5.3", "messages": []}))
    msg = str(excinfo.value)
    assert "求解器" in msg or "captcha_solver_path" in msg or "ZCODE_CAPTCHA_SOLVER" in msg


# ==================== 团队席位 ====================

def test_team_headers_injection(channel_cls):
    """team_org+team_project 都有的 JWT 账号：消息头带 Bigmodel-Organization/Project。"""
    mod = _module()
    p = _make_provider(channel_cls, password=_make_jwt({"sub": "u"}),
                       team_org="org-1", team_project="proj-1")
    headers = mod._messages_headers(p, None, None, {})
    assert headers["Bigmodel-Organization"] == "org-1"
    assert headers["Bigmodel-Project"] == "proj-1"


def test_team_headers_absent_without_fields(channel_cls):
    """team 字段留空 = 不用团队：头集与原来完全一致（幂等/保守）。"""
    mod = _module()
    p = _make_provider(channel_cls, password=_make_jwt({"sub": "u"}))
    headers = mod._messages_headers(p, None, None, {})
    assert "Bigmodel-Organization" not in headers
    assert "Bigmodel-Project" not in headers
    # 只填一半也不注入（两个都有才算团队）
    p_half = _make_provider(channel_cls, password=_make_jwt({"sub": "u"}), team_org="org-1")
    headers_half = mod._messages_headers(p_half, None, None, {})
    assert "Bigmodel-Organization" not in headers_half


def test_account_fields_declare_team_seats(channel_cls):
    """team_org/team_project/team_key 进 ACCOUNT_FIELDS + account_schema。"""
    fields = set(channel_cls.ACCOUNT_FIELDS)
    assert {"team_org", "team_project", "team_key"} <= fields
    schema = channel_cls.account_schema()
    schema_keys = {f["key"] for f in schema["fields"]}
    assert {"team_org", "team_project", "team_key"} <= schema_keys


# ==================== -Trial 礼包模型路由 ====================

def test_trial_model_stripping(channel_cls):
    """-Trial 后缀剥离：还原真实模型名；非 Trial 原样返回。"""
    mod = _module()
    stripped, is_trial = mod._strip_trial_suffix("GLM-5.3-Trial")
    assert stripped == "GLM-5.3"
    assert is_trial is True
    stripped, is_trial = mod._strip_trial_suffix("GLM-5.3")
    assert stripped == "GLM-5.3"
    assert is_trial is False
    # 小写别名也剥（客户端可能传 glm-5.3-trial）
    stripped, is_trial = mod._strip_trial_suffix("GLM-5.3-trial")
    assert stripped == "GLM-5.3"
    assert is_trial is True


def test_gift_blocked_cooldown(channel_cls):
    """礼包额度耗尽 → 模型拉黑 60s；期内再请求 QuotaExhausted（不伤主套餐）；到期自动解。"""
    mod = _module()
    mod._GIFT_BLOCKED.clear()
    try:
        # 拉黑：直接调 _gift_block（stream_chat 内部同款逻辑）
        mod._gift_block("GLM-5.3")
        assert "glm-5.3" in mod._GIFT_BLOCKED
        blocked_until = mod._GIFT_BLOCKED["glm-5.3"]
        assert blocked_until > time.time()
        assert blocked_until <= time.time() + 61

        # 期内：被拉黑
        assert mod._is_gift_blocked("GLM-5.3") is True
        assert mod._is_gift_blocked("glm-5.3") is True  # 大小写不敏感
        # 未拉黑的模型不受影响
        assert mod._is_gift_blocked("GLM-5.3-Flash") is False
        # 非 Trial 模型不查拉黑（入口只对 is_trial 查）
        assert mod._is_gift_blocked("GLM-5.3-Trial") is False, "-Trial 名字本身不进拉黑表"
    finally:
        mod._GIFT_BLOCKED.clear()


def test_gift_spent_detection(channel_cls):
    """礼包耗尽信号判定：1113/1005 业务码 + 429；busy(3008/3009) 与其它错误不算。"""
    mod = _module()
    # 429 = 耗尽
    assert mod._is_gift_spent(429, "") is True
    # 业务码 1113（no resource package）/ 1005（exceed quota limit）
    assert mod._is_gift_spent(200, '{"code":1113,"msg":"no resource package"}') is True
    assert mod._is_gift_spent(200, '{"code":1005,"msg":"exceed quota limit"}') is True
    assert mod._is_gift_spent(200, '{"error":{"code":"1113"}}') is True
    # busy 上限不算耗尽（对齐 magpie spentUp：3008/3009 是在途上限不是余额归零）
    assert mod._is_gift_spent(429, '{"code":3008}') is False
    # 其它错误不算
    assert mod._is_gift_spent(405, '{"code":3012}') is False
    assert mod._is_gift_spent(200, '{"code":0}') is False
    assert mod._is_gift_spent(200, "not json") is False


def test_fetch_models_appends_trial_entries(channel_cls):
    """礼包路由：balance 有窗口的模型追加 <model>-Trial 条目。"""
    mod = _module()
    p = _make_provider(channel_cls, password=_make_jwt({"sub": "u"}))

    async def fake_balance(_p):
        return [
            {"show_name": "GLM-5.3", "total_units": 3000000, "used_units": 0, "remaining_units": 3000000},
            {"show_name": "GLM-5-Turbo", "remaining_units": 0},
        ]

    orig = mod._fetch_balance
    mod._fetch_balance = fake_balance
    try:
        out = asyncio.run(mod.ZcodeChannel.fetch_models(p))
    finally:
        mod._fetch_balance = orig
    ids = [m["id"] for m in out]
    assert "GLM-5.3" in ids
    assert "GLM-5.3-Trial" in ids
    # 无额度的模型不追加 Trial（礼包只挂在有窗口的模型上）
    assert "GLM-5-Turbo" not in ids
    assert "GLM-5-Turbo-Trial" not in ids


def test_stream_chat_blocked_trial_raises_quota_exhausted(channel_cls):
    """被拉黑的 -Trial 模型：入口直接 QuotaExhausted，不发出上游请求（不伤主套餐）。

    拉黑表住在 code_loader 的 exec 命名空间里（channel_cls 钩子的 __globals__），
    不是 _module() 单独加载的那份——从钩子函数取，保证与 stream_chat 同一状态。
    """
    from providers.base import QuotaExhausted
    ns = channel_cls._spec_hooks["stream_chat"].__globals__
    ns["_GIFT_BLOCKED"].clear()
    try:
        ns["_gift_block"]("GLM-5.3")
        assert ns["_is_gift_blocked"]("glm-5.3") is True
        p = _make_provider(channel_cls, password=_make_jwt({"sub": "u"}))

        async def _fail_send(*a, **kw):
            raise AssertionError("被拉黑的 -Trial 请求不该出站")

        p.send_sse_request = _fail_send
        with pytest.raises(QuotaExhausted):
            asyncio.run(_collect(channel_cls, p,
                                 {"model": "GLM-5.3-Trial", "messages": [{"role": "user", "content": "hi"}]},
                                 model_id="GLM-5.3-Trial"))
    finally:
        ns["_GIFT_BLOCKED"].clear()


# ==================== 团队席位：额度读取 + 聊天回退 ====================

def test_team_is_team_and_schema_readonly(channel_cls):
    """_is_team 判定：org+project 都有才算；缺一不算（对齐 magpie isTeam）。"""
    mod = _module()
    p_both = _make_provider(channel_cls, password=_make_jwt({"sub": "u"}),
                            team_org="o", team_project="pr")
    p_only_org = _make_provider(channel_cls, password=_make_jwt({"sub": "u"}), team_org="o")
    p_none = _make_provider(channel_cls, password=_make_jwt({"sub": "u"}))
    assert mod._is_team(p_both) is True
    assert mod._is_team(p_only_org) is False
    assert mod._is_team(p_none) is False


def test_team_subscribe_detail_usable_and_unusable(channel_cls):
    """querySubscribeDetail 判定三件（对齐 magpie teamUsage）：hasSubscription!=false
    且 status=EFFECTIVE 且 memberGrantStatus=VALID。UNASSIGNED 给「未分配席位」人话。"""
    mod = _module()

    def _patch(payload):
        async def fake_api(_p, _m, _path, **kw):
            return True, payload, ""
        return fake_api

    p = _make_provider(channel_cls, password=_make_jwt({"sub": "u"}),
                       team_org="o", team_project="pr")
    orig = mod._team_api
    try:
        mod._team_api = _patch({"hasSubscription": True, "status": "EFFECTIVE",
                                "memberGrantStatus": "VALID", "productName": "GLM Coding Team Max"})
        out = asyncio.run(mod._team_subscribe_detail(p))
        assert out["ok"] is True
        assert out["plan"] == "GLM Coding Team Max"

        mod._team_api = _patch({"hasSubscription": True, "status": "EFFECTIVE",
                                "memberGrantStatus": "UNASSIGNED"})
        out = asyncio.run(mod._team_subscribe_detail(p))
        assert out["ok"] is False
        assert "席位" in out["why"]

        mod._team_api = _patch({"hasSubscription": True, "status": "EXPIRED",
                                "memberGrantStatus": "VALID"})
        out = asyncio.run(mod._team_subscribe_detail(p))
        assert out["ok"] is False

        mod._team_api = _patch({"hasSubscription": False})
        out = asyncio.run(mod._team_subscribe_detail(p))
        assert out["ok"] is False
    finally:
        mod._team_api = orig


def test_team_step_quota_writes_fields(channel_cls):
    """团队账号 sync_quota：plan_name/quota_text 从团队订阅详情出，不读个人 billing。"""
    mod = _module()
    p = _make_provider(channel_cls, password=_make_jwt({"sub": "u"}),
                       team_org="o", team_project="pr")
    calls = []

    async def fake_detail(_p, _hint=None):
        calls.append("detail")
        return {"ok": True, "plan": "GLM Coding Team Max", "summary": "GLM Coding Team Max"}

    orig = mod._team_subscribe_detail
    mod._team_subscribe_detail = fake_detail
    try:
        fields: dict = {}
        asyncio.run(mod.ZcodeChannel._step_team_quota(p, fields))
    finally:
        mod._team_subscribe_detail = orig
    assert calls == ["detail"]
    assert fields["plan_name"] == "GLM Coding Team Max"
    assert fields["quota_text"] == "GLM Coding Team Max"


def test_refresh_auth_team_branch_dispatches_team_steps(channel_cls):
    """refresh_auth 对团队账号走 _step_team_quota/_step_team_claim，不碰个人三件套。"""
    mod = _module()
    p = _make_provider(channel_cls, password=_make_jwt({"sub": "u"}),
                       team_org="o", team_project="pr")
    called = []

    async def fake_team_quota(_p, fields):
        called.append("team_quota")
        fields["quota_text"] = "团队"

    async def fake_team_claim(_p, fields):
        called.append("team_claim")

    async def fail_personal(*a, **kw):
        called.append("personal")
        raise AssertionError("团队账号不该走个人 billing 三件套")

    p.team_key = ""
    orig_quota, orig_claim = mod._team_subscribe_detail, mod._report_activation_events
    ZC = mod.ZcodeChannel
    orig_m = (ZC._step_team_quota, ZC._step_team_claim, ZC._step_checkin, ZC._step_quota, ZC._step_claim)
    try:
        ZC._step_team_quota = fake_team_quota
        ZC._step_team_claim = fake_team_claim
        ZC._step_checkin = fail_personal
        ZC._step_quota = fail_personal
        ZC._step_claim = fail_personal
        fields = asyncio.run(ZC.refresh_auth(p, {"password": _make_jwt({"sub": "u"})}))
    finally:
        ZC._step_team_quota, ZC._step_team_claim, ZC._step_checkin, ZC._step_quota, ZC._step_claim = orig_m
        mod._team_subscribe_detail, mod._report_activation_events = orig_quota, orig_claim
    assert called == ["team_quota", "team_claim"]
    assert fields["quota_text"] == "团队"


def test_stream_chat_team_fallback_on_401(channel_cls):
    """团队账号个人凭据 401：换团队 key（x-api-key 形态，撤 Authorization）重发一次。

    出站走 spec 模块级 ``_stream_messages_request``（curl_cffi 已装时不经
    p.send_sse_request），所以桩打在 spec 全局的那一层。
    """
    ns = channel_cls._spec_hooks["stream_chat"].__globals__
    seen_headers = []

    async def fake_stream(_p, _url, headers, _body, _kwargs):
        seen_headers.append(dict(headers))
        if not any(h.get("x-api-key") for h in seen_headers):
            raise HTTPException(status_code=401, detail="token expired")
        yield _sse_line({"type": "message_start", "message": {"id": "m1", "usage": {"input_tokens": 1}}})
        yield _sse_line({"type": "message_delta", "delta": {"stop_reason": "end_turn"}})
        yield _sse_line({"type": "message_stop"})

    async def fake_team_key(_p):
        return "tk.tk-secret"

    p = _make_provider(channel_cls, password=_make_jwt({"sub": "u"}),
                       team_org="o", team_project="pr")
    orig_stream, orig_key = ns["_stream_messages_request"], ns["_team_key"]
    ns["_stream_messages_request"], ns["_team_key"] = fake_stream, fake_team_key
    try:
        frames = [f for f in asyncio.run(_collect(channel_cls, p,
                                                  {"model": "glm-5.3", "messages": [{"role": "user", "content": "hi"}]}))
                  if isinstance(f, dict)]
    finally:
        ns["_stream_messages_request"], ns["_team_key"] = orig_stream, orig_key
    # 第一轮个人凭据（Bearer），第二轮团队 key（x-api-key、无 Authorization）
    assert len(seen_headers) == 2
    assert seen_headers[0].get("Authorization", "").startswith("Bearer ")
    assert "x-api-key" not in seen_headers[0]
    assert seen_headers[1].get("x-api-key") == "tk.tk-secret"
    assert "Authorization" not in seen_headers[1]
    assert any(f.get("done") for f in frames)
