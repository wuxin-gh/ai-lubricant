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
    assert {"cdp_client_id", "credential_mode", "login_provider", "login_site", "password",
            "plan_name", "quota_text",
            "quota_remaining",
            "last_claim", "pending_claim",
            "last_checkin", "last_checkin_status",
            "team_org", "team_project", "team_key",
            "provider_access_token", "coding_key", "coding_plan"} == keys
    # 验证码求解钉位已合并到账号「CDP 浏览器」(cdp_client_id)：
    # 旧的「求解浏览器 Client ID」(captcha_client_id) 不再出现在表单。
    assert "captcha_client_id" not in keys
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
    """system 恰好 3 块（4.x 形态），动态段与 agent system 都并入第 3 块。

    2026-12-13 随 4.2.0 改版：cliPrefix 换成 35 字版本、身份段换成 4.x 文本、
    # Environment 不再进 system（改走 meta turn，见下一条测试）。
    """
    mod, p = _jwt_body_channel(channel_cls)
    body = {"model": "GLM-5.3", "messages": [{"role": "user", "content": "hi"}], "system": "my prompt"}
    mod._transform_body(p, body, "GLM-5.3")
    system = body["system"]
    assert isinstance(system, list)
    # 恰好 3 块——第 4 块会被上游拒（405/3012）
    assert len(system) == 3
    assert system[0]["text"] == "You are ZCode, an interactive agent"
    # 4.x 三个 system 段都带 cache_control（3.16.3 时代 block[0] 不带）
    assert all(b["cache_control"] == {"type": "ephemeral"} for b in system)
    # [1] 身份 + Harness 段是 4.x 文本
    assert system[1]["text"].startswith(
        "\nYou are an agent working with the user toward their goals, using your own judgment"
    )
    assert "# Harness" in system[1]["text"]
    # [2] 两个换行 + 4.x 动态段，agent 自己的 system 并在末尾
    assert system[2]["text"].startswith("\n\n")
    assert "# Context management" in system[2]["text"]
    assert "# Finishing work" in system[2]["text"]
    assert system[2]["text"].rstrip().endswith("my prompt")
    # # Environment 已从 system 移出（4.x 走 meta turn）
    assert all("# Environment" not in b["text"] for b in system)
    assert all("powered by the model named" not in b["text"] for b in system)
    # 幂等：再跑一遍不叠加
    mod._transform_body(p, body, "GLM-5.3")
    assert len(body["system"]) == 3
    assert sum(1 for b in body["system"] if b["text"].startswith("You are ZCode")) == 1


def test_transform_prepends_4x_meta_user_turn(channel_cls):
    """4.x 把 environment / desktop context / powered-by / 日期放进首条 user 轮。

    这段缺了 = 正文仍是 3.x 形态，头报 4.2.0 也对不上 → 405/3012（2026-12-13 定案）。
    """
    mod, p = _jwt_body_channel(channel_cls)
    body = {"model": "GLM-5.3", "messages": [{"role": "user", "content": "hi"}]}
    mod._transform_body(p, body, "GLM-5.3")
    messages = body["messages"]
    assert len(messages) == 2  # meta turn + 原首条
    meta = messages[0]
    assert meta["role"] == "user"
    text = meta["content"][0]["text"]
    assert text.startswith("<system-reminder>\n# Environment\n")
    assert "You have been invoked in the following environment: " in text
    assert "# ZCode Desktop Context" in text
    assert "You are powered by the model named account:zai-start-plan/GLM-5.3." in text
    assert "Today's date is " in text
    assert text.endswith("\n</system-reminder>")
    # 客户端原首条保留在其后（内容可能被转成块并带 cache 标记，见 _apply_cache_control）
    tail = messages[1]["content"]
    if isinstance(tail, str):
        assert tail == "hi"
    else:
        assert tail[0]["text"] == "hi"
    # 幂等：再跑一遍不加第二个 meta turn
    mod._transform_body(p, body, "GLM-5.3")
    assert len(body["messages"]) == 2


def test_transform_meta_turn_omits_unknown_place(channel_cls):
    """没有工作目录时不发 cwd / git 两行（官方客户端同样不发，不写 unknown）。"""
    mod, p = _jwt_body_channel(channel_cls)
    body = {"model": "GLM-5.3", "messages": [{"role": "user", "content": "hi"}]}
    mod._transform_body(p, body, "GLM-5.3")
    text = body["messages"][0]["content"][0]["text"]
    assert "Primary working directory" not in text
    assert "Is a git repository" not in text
    assert " - Platform: " in text
    assert " - OS Version: " in text


def test_prompt_constants_match_magpie_sha(channel_cls):
    """4.2.0 prompt 文本的 SHA-256 前 16 位必须与 magpie prompt.mjs 注释一致。

    这是防手滑的闸：文本改一个字符、上游换一版，这里先红，别等线上 405。
    """
    import hashlib
    mod = _module()
    expect = {
        "_ZCODE_CLI_PREFIX": "7779642ea44a4696",
        "_ZCODE_STABLE_SECTION": "aac4ba4cc7b555b3",
        "_ZCODE_DYNAMIC_BEHAVIOR": "7d843753f3adae93",
        "_ZCODE_SESSION_GUIDANCE": "6596a0131800c779",
        "_ZCODE_CONTEXT_MANAGEMENT": "406a0480d88086cd",
        "_ZCODE_FINISHING_WORK": "1e5fddd219170280",
        "_ZCODE_MEMORY_NOTES": "6725e50b481e213a",
        "_ZCODE_DESKTOP_CONTEXT": "39a1e86c93452c01",
    }
    for name, want in expect.items():
        got = hashlib.sha256(getattr(mod, name).encode()).hexdigest()[:16]
        assert got == want, f"{name} 与 4.2.0 不一致（{got} != {want}）"


def test_session_guidance_only_with_skill_tool(channel_cls):
    """4.x 只在请求带 Skill 工具时加「# Session-specific guidance」。"""
    mod, p = _jwt_body_channel(channel_cls)
    base = [{'name': 'Read', 'description': 'r', 'input_schema': {'type': 'object'}}]
    body = {"model": "GLM-5.3", "messages": [{"role": "user", "content": "hi"}], "tools": base}
    mod._transform_body(p, body, "GLM-5.3")
    assert "# Session-specific guidance" not in body["system"][2]["text"]

    body2 = {"model": "GLM-5.3", "messages": [{"role": "user", "content": "hi"}],
             "tools": base + [{'name': 'Skill', 'description': 's', 'input_schema': {'type': 'object'}}]}
    mod._transform_body(p, body2, "GLM-5.3")
    assert "# Session-specific guidance" in body2["system"][2]["text"]

def test_transform_api_key_mode_skips_system_blocks(channel_cls):
    mod = _module()
    p = _make_provider(channel_cls, password="ak.sk")
    body = {"model": "GLM-5.3", "messages": [{"role": "user", "content": "hi"}], "system": "my prompt"}
    mod._transform_body(p, body, "GLM-5.3")
    assert body["system"] == "my prompt"  # apiKey 通道不动 system


def test_transform_injects_user_id_metadata(channel_cls):
    """metadata.user_id 必须是 4.x 的 JSON 形态，不是 JWT 的裸 user_id（2026-12-13）。"""
    mod, p = _jwt_body_channel(channel_cls)
    p.device_mid = "11111111-2222-4333-8444-555555555555"
    body = {"model": "GLM-5.3", "messages": [], "metadata": {"trace": "x"}}
    mod._transform_body(p, body, "GLM-5.3")
    raw = body["metadata"]["user_id"]
    parsed = json.loads(raw)
    assert parsed["account_uuid"] == ""
    assert parsed["device_id"] == "11111111-2222-4333-8444-555555555555"
    # session_id 由 device_mid 派生：同账号跨请求稳定
    assert mod._UUID_RE.match(parsed["session_id"])
    assert parsed["session_id"] == mod._session_id_of({}, p.device_mid)
    assert body["metadata"]["trace"] == "x"  # 保留已有字段
    # 幂等：再跑一遍值不变
    mod._transform_body(p, body, "GLM-5.3")
    assert body["metadata"]["user_id"] == raw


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
    # 版本单一真相源：2026-12-12 起统一 4.2.0（对齐 magpie 0.1.81 的 APP_VERSION——
    # magpie 每个请求都用同一个 APP_VERSION，不再分 messages / 计费 / 领取三档）
    assert headers["User-Agent"] == f"ZCode/{mod.CLIENT_APP_VERSION}"
    assert headers["X-ZCode-App-Version"] == mod.CLIENT_APP_VERSION
    assert headers["X-ZCode-Agent"] == "glm"
    assert headers["X-Platform"] == "darwin-arm64"
    assert headers["X-Os-Category"] == "macos"
    assert headers["X-Device-Mid"] == "mid-1"
    # 桌面端 electron 形态（有账号时不再用 cli）
    assert headers["X-Title"] == "Z Code@electron"
    assert headers["X-Release-Channel"] == "production"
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
    mod._provision_reset()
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


def test_provision_cache_not_shared_across_accounts(channel_cls, monkeypatch, tmp_path):
    """探测结论按探测输入分键：一个账号的「未找到求解器」不能串到另一个配好的账号上。"""
    import os as _os
    mod = _module()
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("ZCODE_CAPTCHA_SOLVER", raising=False)
    _reset_provision(mod)

    p_bad = _make_provider(channel_cls, password=_make_jwt({"sub": "a"}))
    ok1, _msg = asyncio.run(mod._provision_solver(p_bad))
    assert ok1 is False
    assert mod._CAPTCHA_STATE.provision_ok is False   # 失败结论已缓存

    tmp = tempfile.mkdtemp()
    _os.makedirs(_os.path.join(tmp, "node_modules", "puppeteer-core"), exist_ok=True)
    solver = _os.path.join(tmp, "solver_pw.js")
    with open(solver, "w") as fh:
        fh.write("// stub\n")
    p_ok = _make_provider(channel_cls, password=_make_jwt({"sub": "b"}))
    p_ok._channel = _StubChannel(captcha_solver_path=solver)

    ok2, msg2 = asyncio.run(mod._provision_solver(p_ok))
    assert ok2 is True, msg2           # 换了求解器配置 → 立刻重探，不吃上一个账号的失败


def test_step_claim_resets_solver_probe_cache(channel_cls, monkeypatch):
    """每轮签到 / 领取开头清掉求解器探测结论：上一轮的失败不能带到下一轮。"""
    mod = _module()
    p = _make_provider(channel_cls, password=_make_jwt({"sub": "u"}))

    mod._CAPTCHA_STATE.provision_ok = False
    mod._CAPTCHA_STATE.provision_at = time.time()
    mod._CAPTCHA_STATE.provision_error = "未找到验证码求解器目录"

    async def fake_auto_claim(_p):
        return []

    monkeypatch.setattr(mod, "_auto_claim_plans", fake_auto_claim)
    asyncio.run(mod.ZcodeChannel._step_claim(p, {}))
    assert mod._CAPTCHA_STATE.provision_ok is None
    assert mod._CAPTCHA_STATE.provision_error == ""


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


def test_busy_waits_align_official_client():
    """busy 重问节奏对齐官方客户端（magpie 0.1.56：wqo={3008,3009,3010}，kqo=[1e3,2e3]）。

    旧值 250..4000 六次共约 10 秒会把在途槽位占满、招来更多并发上限
    （"rate limited 5 times in a minute" 实报的根因）；官方 3.17.2 只重问两次。
    """
    mod = _module()
    waits = list(mod.BUSY_WAITS_MS)
    assert waits == [1000, 2000], "官方客户端重问间隔就是精确的 1s/2s，无抖动"
    # 三种并发码：3008（user concurrency）/3009（model concurrency）/3010（系统繁忙）
    assert mod.BUSY_CODES == ("3008", "3009", "3010")


def test_is_busy_recognizes_3010():
    """3010 = 官方客户端与 3008/3009 同读的第三种并发码（magpie 0.1.56 对齐）。"""
    mod = _module()
    H = HTTPException
    assert mod._is_busy(H(status_code=429, detail='{"code":3010,"msg":"当前系统繁忙"}'))
    assert mod._is_busy(H(status_code=429, detail='{"code": 3010}'))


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
    """撞 1005 → QuotaExhausted，且触发一次 balance 读取（写回 quota_text/quota_remaining）。"""
    from providers.base import QuotaExhausted
    mod = _quota_mod()
    p = _make_provider(channel_cls, password=_make_jwt({"user_id": "u-1005"}))
    calls = []
    persisted = []

    async def fake_balance_data(p_):
        calls.append("balance")
        return {"plans": [{"name": "CodingPlan Pro", "status": "active"}],
                "balances": [{"show_name": "GLM-5.3", "remaining_units": 0}]}

    async def fake_persist(fields):
        persisted.append(dict(fields))
        return True

    mod._fetch_balance_data = fake_balance_data
    p.persist_account_fields = fake_persist
    p.quota_synced_at = ""   # 无近期同步 → 不触发 60s 冷却跳过

    out = asyncio.run(mod._chat_error_async(p, HTTPException(status_code=403, detail=_1005_BODY)))

    assert type(out) is QuotaExhausted
    assert calls == ["balance"], "额度刷新必须真的打一轮 billing"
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

    mod._fetch_balance_data = fail_if_called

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

    mod._fetch_balance_data = boom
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

    async def fake_balance_data(p_):
        calls.append(1)
        await asyncio.sleep(0)
        await asyncio.sleep(0)   # 真挂起点：不 sleep 两路协程不会交错
        return {"balances": [{"show_name": "GLM-5.3", "remaining_units": 7}]}

    async def fake_persist(fields):
        return True

    mod._fetch_balance_data = fake_balance_data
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

    async def fake_balance_data(p_):
        calls.append(1)
        await asyncio.sleep(0)
        return {"balances": [{"show_name": "GLM-5.3", "remaining_units": 0}]}

    async def fake_persist(fields):
        return True

    mod._fetch_balance_data = fake_balance_data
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

    async def fake_balance_data(p_):
        return {"plans": [{"name": "Pro", "status": "active"}],
                "balances": [
                    {"show_name": "GLM-5.3", "remaining_units": 40},
                    {"show_name": "GLM-5-Turbo", "remaining_units": 2},
                ]}

    mod._fetch_balance_data = fake_balance_data
    before = int(time.time())
    asyncio.run(mod.ZcodeChannel._step_quota(p, fields))
    assert fields["quota_remaining"] == 42
    assert fields["quota_synced_at"] >= before
    assert fields["plan_name"] == "Pro"
    assert "GLM-5.3" in fields["quota_text"]

    # 上游成功但窗口为空 = 确实没额度 → 0（不是「未知」）
    fields2: dict = {}

    async def empty_balance(p_):
        return {"plans": [], "balances": []}

    mod._fetch_balance_data = empty_balance
    asyncio.run(mod.ZcodeChannel._step_quota(p, fields2))
    assert fields2["quota_remaining"] == 0
    assert fields2["quota_text"] == ""  # 什么都没有 → 不写占位文案（2026-11-16）


def test_dual_quota_gift_read_failure_keeps_gift_ledger(channel_cls):
    """礼包侧（billing/balance）瞬断 ≠ 礼包为空：不能抹掉 quota_by_model / plan_name。

    2026-11-08 实报「套餐莫名其妙没了」：双池合并旧实现无条件写
    ``quota_by_model = gift.get(...) or {}``，balance 一次失败就把模型窗口账本写成
    空表，配合 coding 侧的 synced_at 刷新鲜 → check_message 把每个模型都判成
    「礼包不覆盖」、plan_name 的礼包段也消失。现在没读到的一侧整体退出合并。
    """
    mod = _quota_mod()
    # 双池账号 = coding key + JWT。
    p = _make_provider(channel_cls, password=_make_jwt({"sub": "u-dual"}),
                       coding_key="ck.secret")

    async def gift_fail(p_):
        return None  # billing/balance 撞 WAF / 网络失败

    async def coding_ok(p_):
        return None

    async def fake_coding_windows(p_):
        return {"windows": [{"name": "5h", "used": 0.0, "aside": False,
                             "amount": 1, "limit": 100, "resetsAt": time.time() + 3600}],
                "plan_name": "GLM Coding Max", "coding_plan": "GLM Coding Max"}

    mod._fetch_balance_data = gift_fail
    mod._fetch_coding_windows = fake_coding_windows
    fields: dict = {}
    asyncio.run(mod.ZcodeChannel._step_quota(p, fields))
    # 礼包侧失败：账本/新鲜度戳/合并套餐名一律不写（保留旧值，不伪造成空表）。
    assert "quota_by_model" not in fields
    assert "quota_synced_at" not in fields
    assert "plan_name" not in fields
    # coding 侧读到：单侧字段照常更新。
    assert fields["coding_plan"] == "GLM Coding Max"
    assert isinstance(fields.get("quota_remaining"), int)


def test_dual_quota_both_read_merges_plan_name_and_ledger(channel_cls):
    """两侧都读到才写合并值：礼包套餐 ‖ Coding 套餐 + 礼包模型窗口账本。"""
    mod = _quota_mod()
    p = _make_provider(channel_cls, password=_make_jwt({"sub": "u-dual"}),
                       coding_key="ck.secret")

    async def gift_ok(p_):
        return {"plans": [{"name": "ZCode Start Plan", "status": "active"}],
                "balances": [{"show_name": "GLM-5.3-Flash", "remaining_units": 300}]}

    async def fake_coding_windows(p_):
        return {"windows": [{"name": "5h", "used": 0.0, "aside": False,
                             "amount": 1, "limit": 100, "resetsAt": time.time() + 3600}],
                "plan_name": "GLM Coding Max", "coding_plan": "GLM Coding Max"}

    mod._fetch_balance_data = gift_ok
    mod._fetch_coding_windows = fake_coding_windows
    fields: dict = {}
    asyncio.run(mod.ZcodeChannel._step_quota(p, fields))
    assert fields["plan_name"] == "ZCode Start Plan ‖ GLM Coding Max"
    assert fields["quota_by_model"] == {"GLM-5.3-Flash": 300}
    assert fields["coding_plan"] == "GLM Coding Max"
    assert fields["quota_synced_at"] >= int(time.time()) - 5


def test_dual_quota_coding_read_failure_keeps_gift_plan_name(channel_cls):
    """礼包侧读到、coding 侧瞬断：plan_name 仍按礼包侧当前值写（签到领到的套餐要显示）。

    「双侧都读到才写 plan_name」会把刚领取的礼包套餐卡在 coding 瞬断后面（2026-11-09
    实报）。礼包侧读到就是权威：写礼包段；coding 段没读到就不拼（coding_plan 单独展示）。
    """
    mod = _quota_mod()
    p = _make_provider(channel_cls, password=_make_jwt({"sub": "u-dual"}),
                       coding_key="ck.secret")

    async def gift_ok(p_):
        return {"plans": [{"name": "ZCODE GLOBAL BUILD", "status": "active"}],
                "balances": [{"show_name": "GLM-5.3-Flash", "remaining_units": 300}]}

    async def coding_fail(p_):
        raise HTTPException(status_code=500, detail="quota/limit waf")

    mod._fetch_balance_data = gift_ok
    mod._fetch_coding_windows = coding_fail
    fields: dict = {}
    asyncio.run(mod.ZcodeChannel._step_quota(p, fields))
    assert fields["plan_name"] == "ZCODE GLOBAL BUILD"
    assert fields["quota_by_model"] == {"GLM-5.3-Flash": 300}
    assert fields["quota_synced_at"] >= int(time.time()) - 5


def test_step_quota_records_future_effective_at(channel_cls):
    """有未生效套餐 → 记 quota_effective_at，额度文本说明生效时刻。"""
    mod = _quota_mod()
    p = _make_provider(channel_cls, password=_make_jwt({"sub": "u-eff"}))
    future = int(time.time()) + 1800

    async def fake_balance(p_):
        return {"plans": [{"name": "A", "status": "active", "starts_at": future}],
                "balances": []}

    mod._fetch_balance_data = fake_balance
    fields: dict = {}
    asyncio.run(mod.ZcodeChannel._step_quota(p, fields))
    assert fields["quota_effective_at"] == future
    assert "起生效" in fields["quota_text"]

    # 没有未生效套餐 → 不写该字段（不残留旧语义）。
    async def no_future(p_):
        return {"plans": [{"name": "B", "status": "active"}], "balances": []}

    mod._fetch_balance_data = no_future
    fields2: dict = {}
    asyncio.run(mod.ZcodeChannel._step_quota(p, fields2))
    assert "quota_effective_at" not in fields2


def test_ledger_before_plan_effective_does_not_block_after_effective(channel_cls):
    """账本取于套餐生效点之前：到点后判不了覆盖 → 放行探测，不拿旧读数拦住。

    2026-11-10 实报场景：领取时套餐未生效，balance 拉到空/缺窗口 → 新鲜读数把
    GLM-5.3-Flash 一直拦着（QUOTA_STALE_SECONDS=24h），套餐 14 小时就过期了，
    可能「到点了也不能用」。quota_effective_at 让到点后的旧读数失效（未知 → 放行）。
    """
    mod = _quota_mod()
    p = _make_provider(channel_cls, password=_make_jwt({"sub": "u-eff2"}))
    now = time.time()
    # 账本：有 GLM-5.3 的读数、没有 GLM-5.3-Flash（套餐刚领、还没生效）。
    p.quota_by_model = {"GLM-5.3": 100}
    p.quota_synced_at = int(now)          # 账本读取时刻 = 现在
    p.quota_remaining = 0
    p.quota_effective_at = int(now) + 1800  # 生效点在未来

    # 生效点之前：账本权威（读的时候套餐确实没生效）→ 该模型判 0 拦住。
    assert mod._model_quota_remaining(p, "GLM-5.3-Flash") == 0
    ok = asyncio.run(mod.ZcodeChannel.check_message(p, "GLM-5.3-Flash"))
    assert ok is False or (isinstance(ok, tuple) and ok[0] is False)

    # 到点后：读数仍是生效前那份（synced_at 早于生效点、现在已过生效点）→ 判不了 → 放行。
    p.quota_synced_at = int(now) - 100
    p.quota_effective_at = int(now) - 10
    assert mod._model_quota_remaining(p, "GLM-5.3-Flash") is None
    assert mod._account_quota_remaining(p) is None
    ok = asyncio.run(mod.ZcodeChannel.check_message(p, "GLM-5.3-Flash"))
    assert ok is True

    # 生效点之后重新同步的读数（synced_at > effective_at）→ 恢复权威判定。
    p.quota_synced_at = int(now) + 60
    p.quota_by_model = {"GLM-5.3-Flash": 300000000}
    p.quota_remaining = 300000000
    assert mod._model_quota_remaining(p, "GLM-5.3-Flash") == 300000000


def test_step_claim_clears_quota_freeze_even_when_balance_read_fails(channel_cls, monkeypatch):
    """领取成功 = 上游直接发额度：无条件清冻结，不等 balance 回读出正余额。

    2026-11-10 实报：领取成功但账号不能用——回读 balance 撞 WAF 时 fields 无正余额，
    旧链路 _clear_quota_condition_if_funded 判「未知」不清，刚到账的套餐被旧冻结闷着。
    """
    mod = _module()
    p = _make_provider(channel_cls, password=_make_jwt({"sub": "u"}))
    cleared = []

    class _Pool:
        def clear_runtime_freeze_on_success(self, username, model_id=None):
            cleared.append(username)
            return True

    import rate_limiter
    monkeypatch.setattr(rate_limiter.ModelClientPool, "get_provider_pool",
                        classmethod(lambda cls, name: _Pool()))

    async def fake_auto_claim(p_):
        return [{"plan_id": "p1", "plan_name": "A", "ok": True}]

    async def fail_refresh(p_):
        return {}  # balance 回读失败（无任何字段）

    mod._auto_claim_plans = fake_auto_claim
    mod._refresh_quota_async = fail_refresh
    fields: dict = {}
    asyncio.run(mod.ZcodeChannel._step_claim(p, fields))
    assert cleared == [p.username]  # 领取成功即清冻结，不依赖回读


def test_step_claim_failed_claim_does_not_clear_freeze(channel_cls, monkeypatch):
    """领取失败（1005 名额用完/求解器缺位）≠ 到账：不清冻结。"""
    mod = _module()
    p = _make_provider(channel_cls, password=_make_jwt({"sub": "u"}))
    cleared = []

    class _Pool:
        def clear_runtime_freeze_on_success(self, username, model_id=None):
            cleared.append(username)
            return True

    import rate_limiter
    monkeypatch.setattr(rate_limiter.ModelClientPool, "get_provider_pool",
                        classmethod(lambda cls, name: _Pool()))

    async def fake_auto_claim(p_):
        return [{"plan_id": "p1", "plan_name": "A", "ok": False, "message": "名额用完"}]

    mod._auto_claim_plans = fake_auto_claim
    fields: dict = {}
    asyncio.run(mod.ZcodeChannel._step_claim(p, fields))
    assert cleared == []


def test_step_claim_falls_back_to_outcome_plan_name(channel_cls):
    """领取成功但回读没带出 plan_name → 用 outcome 套餐名兜底补进 plan_name。"""
    mod = _module()
    p = _make_provider(channel_cls, password=_make_jwt({"sub": "u"}))
    p.plan_name = ""

    async def fake_auto_claim(p_):
        return [{"plan_id": "p1", "plan_name": "ZCODE GLOBAL BUILD", "ok": True,
                 "message": "领取成功"}]

    async def fake_refresh(p_):
        return {"quota_text": "GLM-5.3-Flash: 剩 300,000,000", "quota_remaining": 300000000}

    mod._auto_claim_plans = fake_auto_claim
    mod._refresh_quota_async = fake_refresh

    fields: dict = {}
    asyncio.run(mod.ZcodeChannel._step_claim(p, fields))
    assert fields["plan_name"] == "ZCODE GLOBAL BUILD"

    # 旧 plan_name 里已有的段不重复拼；没提到的领到套餐补在后面。
    p2 = _make_provider(channel_cls, password=_make_jwt({"sub": "u2"}))
    p2.plan_name = "GLM Coding Max"
    fields2: dict = {}
    asyncio.run(mod.ZcodeChannel._step_claim(p2, fields2))
    assert fields2["plan_name"] == "GLM Coding Max ‖ ZCODE GLOBAL BUILD"

    # 回读带了 plan_name → 以回读为准，不再兜底；但若回读快照里没提到刚领到的套餐
    # （上游窗口尚未刷新/领取后余额与套餐不同步），仍补上领到的套餐名。
    async def fake_refresh_with_name(p_):
        return {"plan_name": "ZCode Start Plan（至 11-09 23:59）"}

    mod._refresh_quota_async = fake_refresh_with_name
    fields3: dict = {}
    asyncio.run(mod.ZcodeChannel._step_claim(p2, fields3))
    assert fields3["plan_name"] == "ZCode Start Plan（至 11-09 23:59） ‖ ZCODE GLOBAL BUILD"

    # 回读快照已含刚领的套餐 → 不重复拼。
    async def fake_refresh_same_plan(p_):
        return {"plan_name": "ZCODE GLOBAL BUILD"}

    mod._refresh_quota_async = fake_refresh_same_plan
    fields4: dict = {}
    asyncio.run(mod.ZcodeChannel._step_claim(p2, fields4))
    assert fields4["plan_name"] == "ZCODE GLOBAL BUILD"


def test_coding_plan_not_cleared_on_subscription_read_failure(channel_cls):
    """订阅列表读取失败 = 未知，不是「掉订阅」——coding_plan 保留旧值不清空。"""
    mod = _quota_mod()
    p = _make_provider(channel_cls, password=_make_jwt({"sub": "u"}),
                       coding_key="ck.secret", coding_plan="GLM Coding Max")

    async def quota_ok(p_, method, url, key, **kw):
        if "subscription" in url:
            raise HTTPException(status_code=500, detail="waf")
        return {"level": "max", "limits": []}

    mod._biz_call = quota_ok
    data = asyncio.run(mod._fetch_coding_windows(p))
    assert data["coding_plan"] is None  # 未知，调用方不得据此清空
    fields: dict = {}
    asyncio.run(mod._step_coding_quota(p, fields))
    assert "coding_plan" not in fields
    assert fields["plan_name"].startswith("GLM Coding Max")


def test_no_coding_plan_error_is_definitive_not_transient(channel_cls):
    """quota/limit 回「当前用户不存在coding plan」= 确知无套餐，不当失败抛。

    套餐退订/到期被上游清空后回 code=500 + 该文案（2026-11-11 实报「Coding 额度
    读取失败: 业务 API code=500: 当前用户不存在coding plan」）。这是上游的明确答复，
    与 WAF/网络类瞬断语义相反——返回 no_plan 空读数；其它 500 仍照旧抛。
    """
    mod = _quota_mod()
    p = _make_provider(channel_cls, coding_key="ck.secret")

    async def no_plan(p_, method, url, key, **kw):
        raise HTTPException(status_code=502, detail="业务 API code=500: 当前用户不存在coding plan")

    mod._biz_call = no_plan
    data = asyncio.run(mod._fetch_coding_windows(p))
    assert data == {"windows": [], "plan_name": "", "coding_plan": "", "no_plan": True}

    async def transient(p_, method, url, key, **kw):
        raise HTTPException(status_code=502, detail="业务 API code=500: 系统繁忙，请稍后重试")

    mod._biz_call = transient
    with pytest.raises(HTTPException):
        asyncio.run(mod._fetch_coding_windows(p))


def test_step_quota_coding_no_plan_leaves_quota_text_empty(channel_cls):
    """Coding key 账号套餐没了：quota_text 留空（不写占位文案），更不是「读取失败」。"""
    mod = _quota_mod()
    p = _make_provider(channel_cls, coding_key="ck.secret", coding_plan="GLM Coding Max")

    async def no_plan(p_, method, url, key, **kw):
        raise HTTPException(status_code=502, detail="业务 API code=500: 当前用户不存在coding plan")

    mod._biz_call = no_plan
    fields: dict = {}
    asyncio.run(mod.ZcodeChannel._step_quota(p, fields))
    assert fields["quota_text"] == ""
    assert "读取失败" not in fields["quota_text"]
    assert fields["coding_plan"] == "" and fields["plan_name"] == ""  # 确知无 → 清旧值
    assert fields["coding_exhausted"] == 1
    assert fields["quota_remaining"] is None
    assert "_read_ok" not in fields  # 内部标记不落库


def test_dual_quota_coding_no_plan_keeps_gift_and_clears_coding(channel_cls):
    """双池账号 coding 套餐退订：礼包段保留，coding 段/旧订阅名清掉，coding 记死。"""
    mod = _quota_mod()
    p = _make_provider(channel_cls, password=_make_jwt({"sub": "u-dual"}),
                       coding_key="ck.secret", coding_plan="GLM Coding Max")

    async def gift_ok(p_):
        return {"plans": [{"name": "ZCode Start Plan", "status": "active"}],
                "balances": [{"show_name": "GLM-5.3-Flash", "remaining_units": 300}]}

    async def no_plan(p_, method, url, key, **kw):
        raise HTTPException(status_code=502, detail="业务 API code=500: 当前用户不存在coding plan")

    mod._fetch_balance_data = gift_ok
    mod._biz_call = no_plan
    fields: dict = {}
    asyncio.run(mod.ZcodeChannel._step_quota(p, fields))
    assert fields["plan_name"] == "ZCode Start Plan"  # coding 段确知无 → 不拼
    assert fields["coding_plan"] == ""                 # 确知无 → 清旧值
    assert fields["coding_exhausted"] == 1
    assert fields["quota_by_model"] == {"GLM-5.3-Flash": 300}
    assert fields["quota_remaining"] == 300            # 只算礼包侧
    assert "（无 Coding 套餐）" not in fields["quota_text"]  # coding 确知无 → 不拼占位
    assert "GLM-5.3-Flash" in fields["quota_text"]
    assert "读取失败" not in fields["quota_text"]


def test_dual_quota_both_sides_gone_clears_plan_name(channel_cls):
    """礼包确知空（plans 为空）+ coding 确知无套餐 → 旧套餐名清掉，不挂过期名字。"""
    mod = _quota_mod()
    p = _make_provider(channel_cls, password=_make_jwt({"sub": "u-dual"}),
                       coding_key="ck.secret", coding_plan="GLM Coding Max")

    async def gift_empty(p_):
        return {"plans": [], "balances": []}

    async def no_plan(p_, method, url, key, **kw):
        raise HTTPException(status_code=502, detail="业务 API code=500: 当前用户不存在coding plan")

    mod._fetch_balance_data = gift_empty
    mod._biz_call = no_plan
    fields: dict = {}
    asyncio.run(mod.ZcodeChannel._step_quota(p, fields))
    assert fields["plan_name"] == ""
    assert fields["coding_plan"] == ""
    assert "读取失败" not in fields.get("quota_text", "")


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
    """captcha_client_id 取值：账号「CDP 浏览器」绑定 > 旧 captcha_client_id 字段 > 渠道配置 > 环境变量 > 空。"""
    mod = _module()
    p = _make_provider(channel_cls, password=_make_jwt({"sub": "u"}))
    monkeypatch.delenv("ZCODE_CAPTCHA_CLIENT_ID", raising=False)
    p._channel = None
    assert mod._captcha_client_id(p) == ""
    # 渠道配置（存量兼容）
    p._channel = _StubChannel(captcha_client_id="cid-chan")
    assert mod._captcha_client_id(p) == "cid-chan"
    # 环境变量
    p._channel = None
    monkeypatch.setenv("ZCODE_CAPTCHA_CLIENT_ID", "cid-env")
    assert mod._captcha_client_id(p) == "cid-env"
    # 账号「CDP 浏览器」绑定（标准入口）最优先
    p2 = _make_provider(channel_cls, password=_make_jwt({"sub": "u"}), cdp_client_id="cid-bound")
    p2._channel = _StubChannel(captcha_client_id="cid-chan")
    assert mod._captcha_client_id(p2) == "cid-bound"
    # 旧账号字段 captcha_client_id 只作存量兼容兜底
    p3 = _make_provider(channel_cls, password=_make_jwt({"sub": "u"}), captcha_client_id="cid-acct")
    p3._channel = _StubChannel(captcha_client_id="cid-chan")
    assert mod._captcha_client_id(p3) == "cid-acct"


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
    """账号绑定「CDP 浏览器」→ run_js 在该 client 上跑（token 从该浏览器出）。"""
    mod = _module()
    p = _make_provider(channel_cls, password=_make_jwt({"sub": "u"}), cdp_client_id="cdp-9")
    _captcha_config_stub(monkeypatch, mod)
    calls = {}
    _stub_browser(p, pool=["c1", "cdp-9", "c3"], run_js_ret="P" * 300, calls=calls)
    asyncio.run(mod._solve_captcha(p))
    assert calls["run_js"][0][0] == "cdp-9"


def test_solve_captcha_pinned_client_not_in_pool_falls_back(channel_cls, monkeypatch):
    """账号绑定的浏览器不在在线池 → pin 是**优先而非硬约束**：池内其它浏览器接着解。

    旧行为（报错不回落）已被 2026-11 的池化改造推翻：绑定的机器掉线/关窗口时死磕单台会让
    整个账号的请求全挂，实际踩过；现在候选序把 pinned 排最前，失败/不在线就换下一台。
    """
    mod = _module()
    p = _make_provider(channel_cls, password=_make_jwt({"sub": "u"}), cdp_client_id="offline-x")
    _captcha_config_stub(monkeypatch, mod)
    calls = {}
    _stub_browser(p, pool=["c1", "c2"], run_js_ret="P" * 300, calls=calls)
    param, region = asyncio.run(mod._solve_captcha(p))
    assert param == "P" * 300
    assert calls["run_js"][0][0] == "c1"   # pinned 不在线 → 池内第一台顶上
    # 冷却中的 pinned（先失败过一次）排到最后，其它浏览器先试
    calls2 = {}
    p2 = _make_provider(channel_cls, password=_make_jwt({"sub": "u"}), cdp_client_id="cdp-9")
    _stub_browser(p2, pool=["c1", "cdp-9"], run_js_ret="P" * 300, calls=calls2)
    mod._browser_mark_bad("cdp-9")
    asyncio.run(mod._solve_captcha(p2))
    assert calls2["run_js"][0][0] == "c1"
    mod._CAPTCHA_BROWSER["bad"].clear()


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
    """SCHEDULED_TASKS 声明 keepalive（每 5 分钟）与 quota_watch（每 60 秒），
    均带中文 label/description（管理端任务列表展示用），对应 spec 里的同名静态方法。"""
    mod = _module()
    tasks = {t["id"]: t for t in mod.ZcodeChannel.SCHEDULED_TASKS}
    assert tasks["keepalive"]["frequency_unit"] == "minutes"
    assert tasks["keepalive"]["frequency_value"] == 5
    assert tasks["keepalive"]["label"] == "浏览器保活"
    assert "浏览器" in tasks["keepalive"]["description"]
    assert tasks["quota_watch"]["frequency_unit"] == "seconds"
    assert tasks["quota_watch"]["frequency_value"] == 60
    assert tasks["quota_watch"]["label"] == "额度冻结对账"
    assert "冻结" in tasks["quota_watch"]["description"]
    assert callable(getattr(mod.ZcodeChannel, "keepalive", None))
    assert callable(getattr(mod.ZcodeChannel, "quota_watch", None))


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


def test_ensure_profile_rebuilds_on_locale_mismatch():
    """语言/时区与本机真实环境不符（旧随机抽签残留 en-SG/Asia-Singapore）也整组重建。

    平台迁对（win32）但语言/时区残留随机值的号，指纹仍与真机矛盾 → 405；device_mid 保持。
    """
    mod = _module()
    # 钉死本机真实语言/时区，测试不依赖运行机器的 locale
    mod._detected_language = lambda: "zh-CN"
    mod._local_language = lambda: "zh-CN"
    mod._local_timezone = lambda: "Asia/Shanghai"
    p = SimpleNamespace(
        device_mid="mid-stable", fp_platform="win32", fp_arch="x64",
        fp_os_version="10.0.26200", fp_language="en-SG", fp_timezone="Asia/Singapore",
        fp_screen="1920x1080",
    )
    mod._ensure_profile(p)
    assert (p.fp_language, p.fp_timezone) == ("zh-CN", "Asia/Shanghai")
    assert p.device_mid == "mid-stable"  # device_mid 永不抖动
    # 已与本机一致 → 不再重建（幂等）
    mod._ensure_profile(p)
    assert (p.fp_language, p.fp_timezone) == ("zh-CN", "Asia/Shanghai")


def test_ensure_profile_keeps_language_when_locale_is_posix():
    """容器里探测不出语言（LANG=C.UTF-8）时不能拿 en-US 覆盖已有 zh-CN 档案。

    POSIX/C 是「本机没有意见」，不是「本机说的是 en-US」——按空值比对会让
    已有档案每轮判成不符、反复重建（2026-12-08）。
    """
    mod = _module()
    mod._detected_language = lambda: ""
    mod._local_language = lambda: "en-US"
    mod._local_timezone = lambda: "Asia/Shanghai"
    p = SimpleNamespace(
        device_mid="mid-stable", fp_platform="darwin", fp_arch="arm64",
        fp_os_version="25.6.0", fp_language="zh-CN", fp_timezone="Asia/Shanghai",
        fp_screen="1920x1080",
    )
    mod._ensure_profile(p)
    assert p.fp_language == "zh-CN"


def test_normalize_language_rejects_posix_and_keeps_bcp47():
    """locale 串归一：zh_CN.UTF-8 → zh-CN；C/POSIX 不是语言标签。"""
    mod = _module()
    assert mod._normalize_language("zh_CN.UTF-8") == "zh-CN"
    assert mod._normalize_language("en_US.utf8") == "en-US"
    assert mod._normalize_language("zh-Hans-CN") == "zh-Hans-CN"
    assert mod._normalize_language("en-GB@euro") == "en-GB"
    for bad in ("C", "C.UTF-8", "POSIX", "", None):
        assert mod._normalize_language(bad) == "", f"{bad!r} 不是语言标签"


def test_local_os_version_is_version_shaped_not_kernel_build():
    """os_version 必须是版本号形态；platform.version() 的内核构建串不算。"""
    mod = _module()
    v = mod._local_os_version()
    assert mod._OS_VERSION_RE.match(v), f"os_version 形态不合法: {v!r}"
    assert " " not in v
    # 合成的「电脑五件」必须过 _computer（否则身份头静默回落默认值）
    p = SimpleNamespace(device_mid="m", fp_platform="darwin", fp_arch="arm64",
                       fp_os_version=v, fp_language=mod._local_language(),
                       fp_timezone=mod._local_timezone())
    assert mod._computer(p) is not None


def test_device_profile_shape_is_plausible():
    """档案取**本机真实环境**（与 ZCode 客户端同机同指纹）：平台/架构与真机一致、
    os_version 是真机版本、screen 是真机分辨率、语言/时区成对合法、device_mid 合法 UUID。

    旧断言「combo 必须落在成套 SKU 池」随 _new_device_profile 改真机指纹（2026-11-06，
    防同号双设备身份冲突 → 上游风控 405/3012）而失效——真机（如 Windows 11 26300 +
    2560x1440）不必然在 SKU 池里，SKU 池只约束**随机抽签**路径（已下线）。
    """
    mod = _module()
    import platform as _plt
    profile = mod._new_device_profile()
    system = _plt.system().lower()
    expect_platform = {"windows": "win32", "darwin": "darwin"}.get(system, system)
    assert profile["fp_platform"] == expect_platform, "平台必须跟真机走"
    assert profile["fp_platform"] in ("darwin", "win32"), "账号池不含 linux"
    # os_version 取版本号形态（platform.version() 在 macOS/Linux 是内核构建串，
    # 那样 _computer 判整组非法 → 身份头永远回落写死默认，2026-12-08 实锤）
    assert profile["fp_os_version"] == mod._local_os_version(), "os_version 是版本号形态"
    assert mod._OS_VERSION_RE.match(profile["fp_os_version"]), "os_version 必须匹配上游形态"
    assert "x" in profile["fp_screen"], "screen 是 WxH 分辨率形态"
    # 语言必须是 BCP-47 标签（上游 computerOf 同款正则）；POSIX 的 C 不算
    assert mod._LANGUAGE_RE.match(profile["fp_language"]), "语言必须是 BCP-47"
    # 整组档案必须能被 _computer 接受——否则身份头会静默回落默认 darwin-arm64
    assert mod._computer(SimpleNamespace(**profile)) is not None, "生成的档案必须合法"
    import uuid as _uuid
    _uuid.UUID(profile["device_mid"])  # 合法 UUID
    # 幂等性：档案由 _ensure_profile 分配后稳定（这里只锁 new 不崩、字段齐）
    for key in ("fp_platform", "fp_arch", "fp_os_version", "fp_language",
                "fp_timezone", "fp_screen", "device_mid"):
        assert profile.get(key)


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
        # 非 token / 非 model_usage 的授权项也保留（可能送积分/credits，领到了要能展示）
        ("忽略", 0.0, "one_time"),
        ("忽略", 0.0, "one_time"),
    ]
    assert [g["unit_type"] for g in plan["grants"]] == ["token", "token", "token", "credit"]
    assert mod._parse_plan({"plan_id": ""}) is None
    assert mod._parse_plan("junk") is None


def test_claim_headers_carry_captcha_and_version_floor(channel_cls):
    """claim 头带验证码 + 领取链版本（3.18.2 投放门槛）；X-Platform 跟账号档案走（禁止盖全局 darwin-arm64）。"""
    mod = _module()
    p = _make_provider(channel_cls, password=_make_jwt({"sub": "u"}),
                       device_mid="m", fp_platform="win32", fp_arch="x64",
                       fp_os_version="10.0.26100")
    headers = mod._claim_headers(p, "param-1", "cn")
    # 实测缺版本/平台头时即使验证码有效也 3007 —— 显式兜底领取链版本。
    # claim 与喂食同属领取链，抬到 3.17.2（3.16.3 下逐号回 1004 且喂食恒空）。
    assert headers["X-ZCode-App-Version"] == mod.MARKETING_APP_VERSION == mod.CLIENT_APP_VERSION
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
    # 有失败时 x/y 形态 + 失败项带原因（_summarize_claims 的 failed 分支）
    assert mod._summarize_claims(mixed) == "领取 1/2：A（GLM-5.3 3,000,000）；失败 1 个：B·名额用完"


def test_fmt_units_humanizes_tokens():
    mod = _module()
    assert mod._fmt_units(100_000_000) == "1 亿"
    assert mod._fmt_units(200_000_000) == "2 亿"
    assert mod._fmt_units(3_000_000) == "3,000,000"
    assert mod._fmt_units(0) == "0"
    assert mod._fmt_units("junk") == "0"


def test_refresh_auth_orchestrates_checkin_quota_claim(channel_cls):
    """refresh_auth 三件套：签到 → 额度（balance 一次取全，current 已废）→ 领取；全部 best-effort。"""
    mod = _module()
    p = _make_provider(channel_cls, password=_make_jwt({"user_id": "u-uuid"}))
    calls = []

    async def fake_report(p_):
        calls.append("checkin")
        return None

    async def fake_balance_data(p_):
        calls.append("balance")
        return {"plans": [{"name": "CodingPlan Pro", "status": "active"}],
                "balances": [{"show_name": "GLM-5.3", "remaining_units": 100}]}

    async def fake_claim(p_):
        calls.append("claim")
        return [{"plan_id": "p1", "plan_name": "A", "ok": True, "message": "领取成功"}]

    mod._report_activation_events = fake_report
    mod._fetch_balance_data = fake_balance_data
    mod._auto_claim_plans = fake_claim

    # 直接调 spec 类的 refresh_auth（与 adapter 的 refresh_account_auth 同一钩子；
    # 在 mod 上调用让上面的模块级 patch 生效）
    fields = asyncio.run(mod.ZcodeChannel.refresh_auth(p, {"password": p.password, "credential_mode": "jwt"}))
    # 第三次 balance 是「领到套餐后立即回读额度」（_step_claim 的成功分支）
    assert calls == ["checkin", "balance", "claim", "balance"]
    assert fields["plan_name"] == "CodingPlan Pro ‖ A"
    assert "GLM-5.3" in fields["quota_text"] and "100" in fields["quota_text"]
    assert fields["last_claim"].endswith("领取 1 个：A")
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
    mod._fetch_balance_data = fail_if_called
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

    async def claim_ok(p_):
        order.append("claim")
        return [{"plan_id": "p1", "plan_name": "A", "ok": True, "message": "领取成功"}]

    mod._report_activation_events = report_fail
    mod._fetch_balance_data = balance_fail
    mod._auto_claim_plans = claim_ok
    fields = asyncio.run(mod.ZcodeChannel.refresh_auth(p, {}))
    # 末尾那次 balance-fail 是领取成功后的额度回读（失败被吞，不影响领取结果）
    assert order == ["checkin-fail", "balance-fail", "claim", "balance-fail"]
    assert fields["last_claim"].endswith("领取 1 个：A")
    assert "quota_text" not in fields  # balance 失败不写额度窗口
    # balance 失败时 plan_name 用领取 outcome 的套餐名兜底展示（2026-11-09 实报：
    # 签到刚领到的套餐在管理端「套餐」列看不到——只靠 balance 同源会在它瞬断时丢）。
    assert fields["plan_name"] == "A"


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


def test_touch_seq_counts_requests_not_pages(channel_cls):
    """marketing/touch 的 seq 是 ZCode 的请求计数（进程内从 0 计、每次 GET +1），不是页码。

    上游 docs/marketing-touch-client.md 明说「仅供服务端日志定位，不改变投放判断」——
    首个请求 seq=0（与官方 bootRequestSeq 同形），一次签到只问一次，绝不 0..8 连问。
    """
    mod = _module()
    p = _make_provider(channel_cls, password=_make_jwt({"sub": "u"}))
    urls: list[str] = []

    class _Resp:
        status = 200
        async def json(self):
            return {"code": 0, "data": {"deliveries": []}}

    class _Ctx:
        async def __aenter__(self):
            return _Resp()
        async def __aexit__(self, *a):
            return False

    class _Sess:
        def __init__(self, **kw):
            pass
        async def __aenter__(self):
            return self
        async def __aexit__(self, *a):
            return False
        def get(self, url, **kw):
            urls.append(url)
            return _Ctx()

    orig = mod._billing_session
    mod._billing_session = lambda _p: _Sess()
    start = mod._TOUCH_SEQ["n"]
    try:
        first = asyncio.run(mod._touch_plans_for(p))
        second = asyncio.run(mod._touch_plans_for(p))
    finally:
        mod._billing_session = orig
    assert first == [] and second == []
    assert urls[0].endswith(f"/api/v1/marketing/touch?seq={start}")
    assert urls[1].endswith(f"/api/v1/marketing/touch?seq={start + 1}")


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


def test_claim_one_plan_1004_is_ineligible_not_dead(channel_cls):
    """1004 = 暂无领取资格（不是死号）：半小时后再读，带 next_at（magpie 0.1.50 NOT_ELIGIBLE）。

    ZCode 可能在当天晚些才投放套餐（11-04 实证：某号登录 28 分钟后横幅才出现），
    所以按 recheck() 半小时后补跑一次，而不是把这个号当「不再投放」判死。
    """
    mod = _module()
    p = _make_provider(channel_cls, password=_make_jwt({"sub": "u"}))

    async def fake_captcha_get(p_):
        return "param-1", "cn"

    async def fake_config(p_):
        return {"region": "cn"}

    async def fake_billing(p_, method, path, **kw):
        return {"code": 1004, "msg": "not eligible for this plan yet"}

    mod._captcha_get = fake_captcha_get
    mod._captcha_config = fake_config
    mod._billing_request = fake_billing

    before = time.time()
    result = asyncio.run(mod._claim_one_plan(p, {"plan_id": "p1", "name": "A"}))
    assert result["ok"] is False
    assert result["plan_id"] == "p1"
    assert "暂无领取资格" in result["message"]
    # 半小时后（±1 分钟容差）补跑一次
    assert before + 29 * 60 <= result["next_at"] / 1000 <= before + 31 * 60
    # _step_claim 把它写进框架私有键 _next_run_at（不落库），到点自动补跑
    fields: dict = {}

    async def fake_auto(p_):
        return [result]

    mod._auto_claim_plans = fake_auto
    asyncio.run(mod.ZcodeChannel._step_claim(p, fields))
    assert fields["_next_run_at"] == result["next_at"]


def test_claim_one_plan_parses_granted_plan_from_response(channel_cls):
    """领取成功响应体带套餐全量（data.plan）→ grants/ends_at 补进 outcome。

    touch 发现源只有 plan_id+name，领到的是什么模型、多少量、什么时候过期只能从
    claim 响应体补（#503 实证 data.plan 带 entitlements[] 与 ends_at）。
    """
    mod = _module()
    p = _make_provider(channel_cls, password=_make_jwt({"sub": "u"}))

    async def fake_captcha_get(p_):
        return "param-1", "cn"

    async def fake_config(p_):
        return {"region": "cn"}

    async def fake_billing(p_, method, path, **kw):
        return {"code": 0, "msg": "", "data": {
            "server_time": 1793369500,
            "plan": {"plan_id": "p1", "name": "ZCODE GLOBAL BUILD", "ends_at": 1800000000,
                     "entitlements": [{"show_name": "GLM-5.3-Flash", "grant_units": 300000000,
                                       "period": "one_time", "unit_type": "token"}]},
            "message": "Plan claimed successfully."}}

    mod._captcha_get = fake_captcha_get
    mod._captcha_config = fake_config
    mod._billing_request = fake_billing

    result = asyncio.run(mod._claim_one_plan(p, {"plan_id": "p1", "name": "p1"}))
    assert result["ok"] is True
    assert result["plan_name"] == "ZCODE GLOBAL BUILD"
    assert result["ends_at"] == 1800000000
    assert [g["name"] for g in result["grants"]] == ["GLM-5.3-Flash"]
    # 摘要同时亮出领到的额度与有效期（光有名字会被读成「现在还能用」）
    ends = time.strftime("%m-%d %H:%M", time.localtime(1800000000))
    assert mod._summarize_claims([result]) == (
        f"领取 1 个：ZCODE GLOBAL BUILD（GLM-5.3-Flash 3 亿、至 {ends}）")


def test_plan_start_time_displayed_when_not_yet_effective(channel_cls):
    """未生效的套餐要亮出生效时刻：领取成功≠立刻有额度/能用（2026-11-10 实报）。

    - 套餐列（_format_plan_summary）：「11-11 00:00 起生效，至 …」
    - 额度列：balances 空但存在未生效套餐 → 写明生效时刻，不再光秃秃「无额度窗口」
    - 领取记录（_outcome_label）：未生效带「起生效」，已生效不带（避免噪声）
    """
    mod = _module()
    now = time.time()
    future_start = int(now) + 3600
    past_start = int(now) - 3600
    ends = int(now) + 7200

    # 套餐列：未来 starts_at → 显示；过去/缺失 → 与旧格式一致。
    assert mod._format_plan_summary([
        {"name": "A", "status": "active", "starts_at": future_start, "ends_at": ends},
    ]) == f"A（{time.strftime('%m-%d %H:%M', time.localtime(future_start))} 起生效，至 {time.strftime('%Y-%m-%d %H:%M', time.localtime(ends))}）"
    assert mod._format_plan_summary([
        {"name": "B", "status": "active", "ends_at": ends},
    ]) == f"B（至 {time.strftime('%Y-%m-%d %H:%M', time.localtime(ends))}）"

    # 额度列：balances 空 + 未生效套餐 → 说明生效时刻；无时刻/空 → 不写占位文案（2026-11-16）。
    assert mod._empty_window_note([
        {"name": "A", "status": "active", "starts_at": future_start},
    ]) == f"（无额度窗口：套餐 {time.strftime('%m-%d %H:%M', time.localtime(future_start))} 起生效）"
    assert mod._empty_window_note([{"name": "B", "status": "active"}]) == ""
    assert mod._empty_window_note([]) == ""
    # 过期套餐 → 写明结束时刻（不再光秃秃「无额度窗口」）。
    expired_end = int(now) - 3600
    assert mod._empty_window_note([
        {"name": "C", "status": "active", "starts_at": past_start, "ends_at": expired_end},
    ]) == f"（无额度窗口：套餐已于 {time.strftime('%m-%d %H:%M', time.localtime(expired_end))} 结束）"

    # 领取记录：未生效 → 带「起生效」；已生效/无值 → 不带。
    lbl = mod._outcome_label({"plan_name": "A", "grants": [], "starts_at": future_start})
    assert lbl == f"A（{time.strftime('%m-%d %H:%M', time.localtime(future_start))} 起生效）"
    assert mod._outcome_label({"plan_name": "B", "grants": [], "starts_at": past_start}) == "B"
    assert mod._outcome_label({"plan_name": "C", "grants": []}) == "C"

    # _parse_plan 捕获 starts_at（claim 响应体带了才能一路带到展示层）。
    parsed = mod._parse_plan({"plan_id": "p1", "name": "A", "starts_at": future_start})
    assert parsed["starts_at"] == future_start


def test_gift_route_url_for_dual_pool_account(channel_cls):
    """双池账号（有 coding_key）走 gift 路线必须回 zcode-plan JWT 端点。

    旧实现 _messages_url 先判 _is_coding_chat：双池号恒真，礼包请求带着 JWT 被发到
    coding 直连端点（api.z.ai/api/anthropic）→ 上游 401（空体）→ 框架永久冻号
    （2026-11-07 fgwsodok：领取解冻后 3 分钟连吃 8 个 401 又冻回去，DB 请求日志
    router_request_path=/api/anthropic/v1/messages 实锤）。
    """
    mod = _module()
    p = _make_provider(channel_cls, password=_make_jwt({"sub": "u"}),
                       coding_key="keyid.secret")
    assert mod._is_coding_chat(p) is True
    # gift 路线（route 显式）→ zcode-plan JWT 端点，绝不落 coding 直连
    assert mod._messages_url(p, route="gift").endswith("/api/v1/zcode-plan/anthropic/v1/messages")
    # coding 路线 → 直连端点
    assert "/api/anthropic" in mod._messages_url(p, route="coding")
    # 不带 route（纯 coding 账号语义）→ 直连端点（旧行为保留）
    assert "/api/anthropic" in mod._messages_url(p)


def test_gift_401_maps_to_credential_invalid_not_raw_pass_through():
    """gift 路由裸 401（空体）→ CredentialInvalid 条件态，绝不裸透传。

    裸 401 透传到框架状态码规则表会写出「永久冻结+空原因」（页面显示
    「账号（无原因）（永久）」而状态列仍已认证——2026-11-07 实锤）。
    额度体（1005）包在 403 里仍是 QuotaExhausted（判定次序：体先于状态码）。
    """
    from providers.base import CredentialInvalid, QuotaExhausted
    mod = _module()
    out = mod._chat_error(HTTPException(status_code=401, detail=""))
    assert isinstance(out, CredentialInvalid)
    assert "重新授权" in out.detail
    out403 = mod._chat_error(HTTPException(status_code=403, detail=""))
    assert isinstance(out403, CredentialInvalid)
    # 1005 体优先：403 + exceed quota limit → 额度耗尽（不是凭证）
    quota = mod._chat_error(HTTPException(
        status_code=403, detail='{"code":1005,"msg":"exceed quota limit"}'),
        model_id="GLM-5.3-Flash")
    assert isinstance(quota, QuotaExhausted)
    # 1113 信封（coding 路线语义）不由 gift 分支抢走
    from providers.base import ChannelError as _CE
    out1113 = mod._chat_error(HTTPException(status_code=401, detail='{"error":{"code":"1113"}}'))
    assert not isinstance(out1113, CredentialInvalid)


def test_coding_windows_fields_mark_exhausted():
    """Coding 窗口耗尽时必须声明 coding_exhausted=1（check_message 双池判定靠它）。"""
    mod = _module()
    now = time.time()
    windows = [
        {"name": "5h", "used": 100.0, "amount": 5000, "limit": 5000,
         "display": "5,000/5,000", "resetsAt": now + 3600, "aside": False},
    ]
    fields = mod._coding_windows_fields(windows)
    assert fields["quota_remaining"] == 0
    assert fields["coding_exhausted"] == 1
    # 没耗尽时是 0（未耗尽=活着）
    windows_ok = [{"name": "5h", "used": 0.0, "amount": 0, "limit": 5000,
                   "resetsAt": now + 3600, "aside": False}]
    assert mod._coding_windows_fields(windows_ok)["coding_exhausted"] == 0


def test_app_version_override_via_env(monkeypatch):
    """ZCODE_APP_VERSION 覆盖问作版本（对齐 magpie 0.1.74 appVersion()）。

    版本是上游的门槛参数：换版本该是运维动作（改环境变量），不是改源码。
    非 semver 的取值一律忽略、回落 FALLBACK_APP_VERSION。
    """
    import importlib.util as _ilu
    from pathlib import Path as _Path

    def _load():
        _spec = _ilu.spec_from_file_location("zcode_version_probe",
                                            _Path(_module().__file__))
        m = _ilu.module_from_spec(_spec)
        _spec.loader.exec_module(m)
        return m

    monkeypatch.setenv("ZCODE_APP_VERSION", "4.0.1")
    m = _load()
    assert m.CLIENT_APP_VERSION == "4.0.1"
    assert m.BILLING_APP_VERSION == "4.0.1"      # 单一真相源
    assert m.MARKETING_APP_VERSION == "4.0.1"
    assert m.USER_AGENT == "ZCode/4.0.1"

    monkeypatch.setenv("ZCODE_APP_VERSION", "latest")   # 不是版本号 → 忽略
    m = _load()
    assert m.CLIENT_APP_VERSION == m.FALLBACK_APP_VERSION


def test_claim_chain_sends_marketing_app_version(channel_cls):
    """领取链（touch/claim）与计费族用 3.18.2 版本头，聊天正文锁仍 3.16.3。

    上游按 X-ZCode-App-Version 门槛投放：3.17.2 的 marketing/touch 已回空 deliveries
    （2026-11-21 跟进 magpie 77deb0d，3.18.2 → 1 条），billing 族与领取链抬到 3.18.2；
    聊天 messages 通道（CLIENT_APP_VERSION）保持 3.16.3 正文锁不动（头新于正文即
    405/3012——聊天抄新版本与真机指纹矛盾会 405/3012——只抬只读/领取链）。
    """
    mod = _module()
    p = _make_provider(channel_cls, password=_make_jwt({"sub": "u"}))
    # 2026-12-12 起三档统一 4.2.0（magpie 0.1.81 抬版；0.1.74+ 全请求共用一个 APP_VERSION）
    assert mod.MARKETING_APP_VERSION == mod.BILLING_APP_VERSION == mod.CLIENT_APP_VERSION
    assert mod.CLIENT_APP_VERSION == "4.2.0"     # 默认问作版本（上游 0.1.81 抬到 4.2.0）
    assert mod.FALLBACK_APP_VERSION == "4.2.0"   # 兜底值跟随（可被 ZCODE_APP_VERSION 覆盖）
    # claim 头
    claim_headers = mod._claim_headers(p, "verify-param", "cn")
    assert claim_headers["X-ZCode-App-Version"] == mod.MARKETING_APP_VERSION
    # 额度/普通 billing 同版（计费族与投放不分离）
    assert mod._billing_headers(p)["X-ZCode-App-Version"] == mod.BILLING_APP_VERSION


def test_touch_request_carries_marketing_app_version(channel_cls):
    """marketing/touch 请求头必须带投放门槛版本（3.18.2；3.17.2 起已回空喂食），否则喂食恒空。"""
    mod = _module()
    p = _make_provider(channel_cls, password=_make_jwt({"sub": "u"}))
    seen = {}

    class _Resp:
        status = 200
        async def json(self):
            return {"code": 0, "data": {"deliveries": []}}
        async def __aenter__(self):
            return self
        async def __aexit__(self, *a):
            return False

    class _Session:
        def get(self, url, headers=None):
            seen["url"] = url
            seen.update(headers or {})
            return _Resp()
        async def __aenter__(self):
            return self
        async def __aexit__(self, *a):
            return False

    mod._billing_session = lambda p_: _Session()
    plans = asyncio.run(mod._touch_plans_for(p))
    assert plans == []
    assert seen["X-ZCode-App-Version"] == mod.MARKETING_APP_VERSION
    assert "marketing/touch" in seen["url"]


def test_step_claim_rereads_quota_after_success(channel_cls):
    """领到套餐 → 立即回读额度写回展示字段，不等下一轮 sync_quota（默认 6h）。"""
    mod = _module()
    p = _make_provider(channel_cls, password=_make_jwt({"sub": "u"}))
    refreshed = []

    async def fake_auto_claim(p_):
        return [{"plan_id": "p1", "plan_name": "A", "ok": True, "message": "领取成功"}]

    async def fake_refresh(p_):
        refreshed.append(1)
        return {"quota_text": "GLM-5.3-Flash: 剩 300,000,000", "quota_remaining": 300000000,
                "quota_by_model": {"GLM-5.3-Flash": 300000000}, "quota_synced_at": 123}

    mod._auto_claim_plans = fake_auto_claim
    mod._refresh_quota_async = fake_refresh

    fields: dict = {}
    asyncio.run(mod.ZcodeChannel._step_claim(p, fields))
    assert len(refreshed) == 1
    # last_claim 带时间戳（历史记录语义，无可领时保持不变——不带时间戳会被
    # 读成「每轮都在重新领取」）；时间戳固定 11 字符「MM-DD HH:MM」前缀。
    assert fields["last_claim"].endswith("领取 1 个：A")
    assert time.strptime(fields["last_claim"][:11], "%m-%d %H:%M")
    assert fields["quota_remaining"] == 300000000
    assert fields["quota_by_model"] == {"GLM-5.3-Flash": 300000000}
    assert fields["quota_synced_at"] == 123


def test_summarize_claims_separates_already_claimed():
    """1003（已领取过）与新领取分开计数——喂食会对已领过的号继续推 banner，
    每轮回 1003 混计成「领取 N 个」看着像每轮都在领新的。"""
    mod = _module()
    done_only = [{"ok": True, "already": True, "plan_name": "ZCODE GLOBAL BUILD", "plan_id": "p1",
                  "message": "该套餐已领取过"}]
    assert mod._summarize_claims(done_only) == "已领过 1 个：ZCODE GLOBAL BUILD"
    mixed = [
        {"ok": True, "plan_name": "A", "plan_id": "p1",
         "grants": [{"name": "GLM-5.3", "units": 100000000}]},
        {"ok": True, "already": True, "plan_name": "B", "plan_id": "p2", "message": "该套餐已领取过"},
    ]
    assert mod._summarize_claims(mixed) == "领取 1 个：A（GLM-5.3 1 亿）；已领过 1 个：B"
    # 失败项一律带原因（_summarize_claims 的全失败/混合分支都拼 plan·message，
    # 只报个数没法排查——2026-12-07 校正本断言，与实现对齐）
    done_and_fail = [
        {"ok": True, "already": True, "plan_name": "B", "plan_id": "p2"},
        {"ok": False, "plan_name": "C", "plan_id": "p3", "message": "名额用完"},
    ]
    assert mod._summarize_claims(done_and_fail) == "已领过 1 个：B；失败 1 个：C·名额用完"
    all_fail = [{"ok": False, "plan_name": "C", "plan_id": "p3", "message": "名额用完"}]
    assert mod._summarize_claims(all_fail) == "领取 0/1：无成功（C·名额用完）"


def test_step_claim_skips_quota_reread_when_nothing_claimed(channel_cls):
    """没领到东西（无可领 / 全失败）不多打 balance——billing 族流量要最小化。"""
    mod = _module()
    p = _make_provider(channel_cls, password=_make_jwt({"sub": "u"}))
    refreshed = []

    async def fake_auto_claim(p_):
        return [{"plan_id": "p1", "plan_name": "A", "ok": False, "message": "已领取过"}]

    async def fake_refresh(p_):
        refreshed.append(1)
        return {"quota_remaining": 1}

    mod._auto_claim_plans = fake_auto_claim
    mod._refresh_quota_async = fake_refresh

    fields: dict = {}
    asyncio.run(mod.ZcodeChannel._step_claim(p, fields))
    assert refreshed == []
    assert "quota_remaining" not in fields
    assert fields["pending_claim"]  # 可领清单照旧写回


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
    # 摘要照常写（展示字段），_next_run_at 不是展示字段；last_claim 带时间戳前缀
    assert fields["pending_claim"] and "A" in fields["pending_claim"]
    # 全失败摘要带原因（_summarize_claims 全失败分支），细节为「plan·message」
    assert fields["last_claim"].endswith("领取 0/1：无成功（A·今日领取名额已用完）")


def test_step_claim_omits_next_run_at_when_no_quota_signal(channel_cls):
    """正常领取（无 1005）不写 _next_run_at —— 不做多余补跑。"""
    mod = _module()
    p = _make_provider(channel_cls, password=_make_jwt({"sub": "u"}))

    async def fake_claim(p_):
        return [{"plan_id": "p1", "plan_name": "A", "grants": [],
                 "ok": True, "message": "领取成功"}]

    async def fake_refresh(p_):
        return {}

    mod._auto_claim_plans = fake_claim
    mod._refresh_quota_async = fake_refresh  # 领取成功会回读额度；锁住不打真实 balance
    fields: dict = {}
    asyncio.run(mod.ZcodeChannel._step_claim(p, fields))
    assert "_next_run_at" not in fields
    assert fields["last_claim"].endswith("领取 1 个：A")


def test_auto_claim_skips_when_no_plans(channel_cls):
    """touch/preview 无套餐（活动未上线属正常态）：不触发领取、不上报活跃；
    返回 inactive 复查条（+30min，上游 inactive 同口径），不写 last_claim。"""
    mod = _module()
    p = _make_provider(channel_cls, password=_make_jwt({"sub": "u"}))
    calls = []

    async def fake_report(p_):
        calls.append("checkin")
        return None

    async def fake_touch(p_):
        calls.append("touch")
        return []

    async def fake_preview(p_):
        calls.append("preview")
        raise HTTPException(status_code=409, detail="活动已结束或套餐暂不可领取")

    mod._report_activation_events = fake_report
    mod._touch_plans_for = fake_touch
    mod._preview_plans = fake_preview
    async def fail_if_claim(p_, plan=None):
        raise AssertionError("无套餐不应 claim")
    mod._claim_one_plan = fail_if_claim

    outcomes = asyncio.run(mod._auto_claim_plans(p))
    assert len(outcomes) == 1 and outcomes[0].get("inactive") is True
    assert outcomes[0]["next_at"] > int(time.time() * 1000)
    # 发现源顺序：marketing/touch 先问（空）→ 回落 preview；没有可领才不报活跃事件
    assert calls == ["touch", "preview"]


def test_auto_claim_claims_all_plans_and_reports_outcomes(channel_cls):
    """有可领套餐：touch 发现 → 激活上报 → 逐个 claim，全部失败也只记 outcome 不抛。"""
    mod = _module()
    p = _make_provider(channel_cls, password=_make_jwt({"sub": "u"}))
    order = []

    async def fake_report(p_):
        order.append("checkin")
        return None

    async def fake_touch(p_):
        order.append("touch")
        return [{"plan_id": "p1", "name": "A", "priority": 2, "grants": []},
                {"plan_id": "p2", "name": "B", "priority": 1, "grants": []}]

    async def fake_claim(p_, plan):
        order.append(f"claim:{plan['plan_id']}")
        ok = plan["plan_id"] == "p1"
        return {"plan_id": plan["plan_id"], "plan_name": plan["name"], "ok": ok,
                "message": "领取成功" if ok else "今日领取名额已用完"}

    mod._report_activation_events = fake_report
    mod._touch_plans_for = fake_touch
    mod._claim_one_plan = fake_claim

    outcomes = asyncio.run(mod._auto_claim_plans(p))
    # touch 已有套餐 → 不再回落 preview
    assert order == ["touch", "checkin", "claim:p1", "claim:p2"]
    claims = [o for o in outcomes if o.get("plan_id")]
    assert len(claims) == 2
    assert claims[0]["ok"] is True and claims[1]["ok"] is False
    assert mod._summarize_claims(outcomes) == "领取 1/2：A；失败 1 个：B·今日领取名额已用完"
    # 本轮有领到 → 追加一条 +30min 复查标记（不带 plan_id、不算领取结果）
    assert len(outcomes) == 3 and outcomes[-1].get("settled") is True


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


def _force_aiohttp_outbound(channel_cls, monkeypatch):
    """关掉 curl_cffi 专用会话 → 走框架统一出站（p.send_sse_request / p._make_session 可打桩）。

    正式路径 curl_cffi(chrome TLS) 优先且会话按 (凭据, 代理) 复用，测试打桩打不进它；
    hook 的 exec 命名空间里把开关翻 False，回落分支的出站桩才会被命中。
    """
    ns = channel_cls._spec_hooks["stream_chat"].__globals__
    monkeypatch.setitem(ns, "_HAS_CURL_CFFI", False)


async def _needs_captcha_true(p_):
    return True


def test_stream_chat_end_to_end_api_key_mode(channel_cls, monkeypatch):
    """apiKey 账号全链路：出站 URL/头 + anthropic SSE → 统一帧（content/usage/finish/done）。"""
    _force_aiohttp_outbound(channel_cls, monkeypatch)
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


def test_non_stream_chat_end_to_end_api_key_mode(channel_cls, monkeypatch):
    """非流式全链路：tool_use 块 → OpenAI tool_calls + usage + finish_reason。"""
    _force_aiohttp_outbound(channel_cls, monkeypatch)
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
    线上首请求不带码（client/configs 的 skip_model_request=true，3007 挑战才补码），
    本测试把 ``_needs_captcha`` 钉成 True 强制走「每请求现解」分支才能命中求解器。
    """
    import os as _os
    _force_aiohttp_outbound(channel_cls, monkeypatch)
    ns = channel_cls._spec_hooks["stream_chat"].__globals__
    monkeypatch.setitem(ns, "_needs_captcha", _needs_captcha_true)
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
    """礼包路由：balance 有窗口的模型追加 <model>-Trial 条目；只出 balance 点名的模型。"""
    mod = _module()
    p = _make_provider(channel_cls, password=_make_jwt({"sub": "u"}))

    async def fake_balance_data(_p):
        return {"plans": [], "balances": [
            {"show_name": "GLM-5.3", "total_units": 3000000, "used_units": 0, "remaining_units": 3000000},
            {"show_name": "GLM-5-Turbo", "remaining_units": 0},
        ]}

    orig = mod._fetch_balance_data
    mod._fetch_balance_data = fake_balance_data
    try:
        out = asyncio.run(mod.ZcodeChannel.fetch_models(p))
    finally:
        mod._fetch_balance_data = orig
    ids = [m["id"] for m in out]
    assert "GLM-5.3" in ids
    assert "GLM-5.3-Trial" in ids
    # balance 点名的模型按读数保留（0.1.51：名单即上游给的清单），
    # 但无额度的模型不追加 -Trial（礼包只挂在有窗口的模型上）
    assert "GLM-5-Turbo" in ids
    assert "GLM-5-Turbo-Trial" not in ids


def test_fetch_models_gift_only_lists_balance_named_models(channel_cls):
    """纯礼包号只公布 balance 点名的模型（magpie 0.1.51，对齐 resolveStartPlanBalanceAvailability）。

    目录里的模型 balance 没点名 = 上游不给这个号，发过去只会被拒 → 收掉；
    balance 点名了目录外的模型（如 Start Plan 只送 GLM-5.3-Flash）→ 按读数补行；
    -Trial 只挂在 remaining>0 的模型上。
    """
    mod = _module()
    p = _make_provider(channel_cls, password=_make_jwt({"sub": "u"}))

    async def fake_balance_data(_p):
        return {"plans": [], "balances": [
            {"show_name": "GLM-5.3-Flash", "remaining_units": 8000},
        ]}

    orig = mod._fetch_balance_data
    mod._fetch_balance_data = fake_balance_data
    try:
        out = asyncio.run(mod.ZcodeChannel.fetch_models(p))
    finally:
        mod._fetch_balance_data = orig
    ids = [m["id"] for m in out]
    assert ids == ["GLM-5.3-Flash", "GLM-5.3-Flash-Trial"]


def test_fetch_models_balance_without_names_keeps_catalog(channel_cls):
    """balance 一个模型都没点名 → 没有任何「balance 不给」的结论，保留目录列表。"""
    mod = _module()
    p = _make_provider(channel_cls, password=_make_jwt({"sub": "u"}))

    async def fake_balance_data(_p):
        return {"plans": [], "balances": [{"show_name": "credits", "remaining_units": 5,
                                           "unit_type": "credit"}]}

    orig = mod._fetch_balance_data
    mod._fetch_balance_data = fake_balance_data
    try:
        out = asyncio.run(mod.ZcodeChannel.fetch_models(p))
    finally:
        mod._fetch_balance_data = orig
    # 目录来自官方 provider 配置（CDN 拉不到 → 静态 FALLBACK_MODELS 兜底）；
    # 一个模型都没点名 → 保留目录列表（没有「balance 不给」的结论）。
    assert [m["id"] for m in out] == list(mod.FALLBACK_MODELS)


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


# ==================== 2026-11-08 第四次增量（magpie 0.1.52 → 0.1.56 ====================

def test_1113_spent_bucket_200_is_429(channel_cls):
    """0.1.53（#817）：花光桶的 HTTP 200 带 code 1005/1113 → 429，不是「空响应」。

    之前只认 1005：纯礼包号打主模型（GLM-5.3）吃到 200+1113 被当成空响应 →
    框架按「无产出」冷却整号，连带饿死有独立桶的 GLM-5.3-Flash（上游实测 ~22h）。
    """
    mod = _module()
    from providers.base import QuotaExhausted
    # 1113 = no resource package，也进额度耗尽识别
    assert "1113" in mod.QUOTA_EXHAUSTED_CODES
    assert "1005" in mod.QUOTA_EXHAUSTED_CODES
    # 流式裸 JSON 事件层：顶层 1113
    bare = mod._bare_quota_error('{"code":1113,"msg":"no resource package"}')
    assert bare is not None and bare.status_code == 429
    # 非流式 200 响应体：_parse_anthropic_response_body 抛 QuotaExhausted
    mod.QuotaExhausted = QuotaExhausted
    mod.CredentialInvalid = __import__("providers.base", fromlist=["CredentialInvalid"]).CredentialInvalid
    mod.TemporaryFreeze = __import__("providers.base", fromlist=["TemporaryFreeze"]).TemporaryFreeze
    mod.UpstreamTransient = __import__("providers.base", fromlist=["UpstreamTransient"]).UpstreamTransient
    out = mod._chat_error(HTTPException(status_code=200,
                                        detail='{"code":1113,"msg":"no resource package"}'))
    assert isinstance(out, QuotaExhausted)
    # 1005 仍然认（不回归）
    assert mod._bare_quota_error('{"code":1005,"msg":"exceed quota limit"}') is not None


def test_rate_hold_429_on_touch_blocks_next_checkin(channel_cls):
    """0.1.52（#503）：喂食 429 → 账号级限流挂起，挂起期内签到不再发请求。"""
    mod = _module()
    p = _make_provider(channel_cls, password=_make_jwt({"sub": "hold-1"}))
    mod._RATE_LIMIT_HOLD.clear()
    calls = []

    class _Ctx:
        def __init__(self, resp):
            self._resp = resp

        async def __aenter__(self):
            return self._resp

        async def __aexit__(self, *a):
            return False

    class _Resp:
        status = 429
        headers = {"Retry-After": "1800"}

        async def json(self):
            return {}

    class _Sess:
        def get(self, url, **kw):
            calls.append(url)
            return _Ctx(_Resp())

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    orig = mod._billing_session
    mod._billing_session = lambda _p: _Sess()
    try:
        first = asyncio.run(mod._touch_plans_for(p))
        assert first == []
        assert mod._rate_hold_active(p), "喂食 429 后应进入挂起"
        # 挂起期内：_auto_claim_plans 一个请求都不发
        second = asyncio.run(mod._auto_claim_plans(p))
        assert len(calls) == 1, f"挂起期内不该再打喂食（calls={calls}）"
        assert second and second[0]["ok"] is False
        assert "限流挂起中" in second[0]["message"]
        assert second[0]["next_at"]  # 带恢复时刻，供 _next_run_at 到点补跑
    finally:
        mod._billing_session = orig
        mod._RATE_LIMIT_HOLD.clear()


def test_rate_hold_doubles_without_retry_after_and_caps():
    """0.1.52：无 Retry-After 时从 30min 起指数倍增；上限 6h。"""
    mod = _module()
    key = "acct-double"
    mod._RATE_LIMIT_HOLD.clear()
    try:
        t0 = time.time()
        first = mod._note_rate_limit(key, 0, "x")
        # 第一次：30min 等待
        assert 29 * 60 * 1000 <= first - int(t0 * 1000) <= 31 * 60 * 1000
        # 第二次：从上次的 30min 倍增到 60min（比较剩余等待，不是比较 until 的差）
        second = mod._note_rate_limit(key, 0, "x")
        assert 59 * 60 * 1000 <= second - int(time.time() * 1000) <= 61 * 60 * 1000
        # Retry-After 给的秒数照收（覆盖倍增）
        third = mod._note_rate_limit(key, 120 * 1000, "x")
        assert 119 * 1000 <= third - int(time.time() * 1000) <= 121 * 1000
        # 上限 6h（说 100h 也压到 6h）
        fourth = mod._note_rate_limit(key, 100 * 3600 * 1000, "x")
        assert fourth - int(time.time() * 1000) <= 6 * 3600 * 1000 + 5000
    finally:
        mod._RATE_LIMIT_HOLD.clear()


def test_rate_hold_cleared_by_clean_read(channel_cls):
    """0.1.52：一次畅通的读取（无任何限流）忘记挂起。"""
    mod = _module()
    p = _make_provider(channel_cls, password=_make_jwt({"sub": "hold-clear"}))
    mod._RATE_LIMIT_HOLD.clear()
    try:
        mod._note_rate_limit(mod._rate_hold_key(p), 0, "old")
        assert mod._rate_hold_active(p)
        # 畅通读取：清挂起
        mod._clear_rate_hold(p)
        assert not mod._rate_hold_active(p)
    finally:
        mod._RATE_LIMIT_HOLD.clear()


def test_claim_3002_sets_rate_hold(channel_cls):
    """0.1.52：领取 body code 3002（请求过于频繁）→ 挂起，并带 next_at。"""
    mod = _module()
    p = _make_provider(channel_cls, password=_make_jwt({"sub": "claim-3002"}))
    mod._RATE_LIMIT_HOLD.clear()

    async def fake_captcha_get(p_):
        return "param-1", "cn"

    async def fake_config(p_):
        return {"enabled": True, "region": "cn"}

    async def fake_billing(p_, method, path, **kw):
        return {"code": 3002, "msg": "请求过于频繁"}

    mod._captcha_get = fake_captcha_get
    mod._captcha_config = fake_config
    mod._billing_request = fake_billing
    try:
        result = asyncio.run(mod._claim_one_plan(p, {"plan_id": "p1", "name": "A"}))
        assert result["ok"] is False
        assert result["next_at"]  # 到点补跑
        assert "限流" in result["message"]
        assert mod._rate_hold_active(p)
    finally:
        mod._RATE_LIMIT_HOLD.clear()


def test_query_id_is_per_turn_and_stable_within_turn(channel_cls):
    """0.1.55/0.1.56：x-query-id 每用户轮一枚——同轮工具结果复用、下一用户消息换新。

    官方 3.17.2 createModelRequestAttributionHeaders 实证；旧实现每请求全新 UUID
    与官方形态矛盾（同轮 query-id 每请求换被风控读成非客户端）。
    """
    mod = _module()
    sid = "6f1c2b1e-8f0a-4a2b-9c3d-1e2f3a4b5c6d"
    turn1 = {"messages": [{"role": "user", "content": "hi"}]}
    q1 = mod._query_id_of(turn1, sid)
    assert q1 and q1 != "", "有用户消息必须给 query-id"
    # 同一轮（工具结果回传，计数不变）→ 同一枚
    turn1_tool = {"messages": [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": [{"type": "tool_use", "id": "t"}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t", "content": "x"}]},
    ]}
    assert mod._query_id_of(turn1_tool, sid) == q1
    # 下一轮用户消息（计数 +1）→ 新一枚
    turn2 = {"messages": [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "ok"},
        {"role": "user", "content": "again"},
    ]}
    q2 = mod._query_id_of(turn2, sid)
    assert q2 and q2 != q1
    # 无 user 消息 / 读不了 body → 不发
    assert mod._query_id_of({"messages": []}, sid) == ""
    assert mod._query_id_of(None, sid) == ""
    # 不同会话同轮次 → 不同（会话参与派生）
    assert mod._query_id_of(turn1, "other-session") != q1


def test_trace_headers_accepts_per_turn_query_id():
    """_trace_headers 的 x-query-id 可注入按轮值；不给则回落每请求全新。"""
    mod = _module()
    sid = "6f1c2b1e-8f0a-4a2b-9c3d-1e2f3a4b5c6d"
    q = "11111111-2222-3333-4444-555555555555"
    h = mod._trace_headers(sid, q)
    assert h["x-query-id"] == q
    # 同轮两次同样注入 → 同一枚（客户端/工具往返稳定）
    assert mod._trace_headers(sid, q)["x-query-id"] == q
    # 不给 → 每请求全新（旧语义保底）
    a, b = mod._trace_headers(sid), mod._trace_headers(sid)
    assert a["x-query-id"] != b["x-query-id"]


def test_claim_skips_solver_when_captcha_disabled(channel_cls):
    """0.1.55：client/configs 的 captcha.enabled=false → 无头直领（不浪费求解 token）。"""
    mod = _module()
    p = _make_provider(channel_cls, password=_make_jwt({"sub": "nocap"}))
    solver_calls = []
    seen_headers = {}

    async def fake_captcha_get(p_):
        solver_calls.append(1)
        return "param-x", "cn"

    async def fake_config(p_):
        return {"enabled": False, "region": "cn"}

    async def fake_billing(p_, method, path, **kw):
        seen_headers.update(kw.get("headers") or {})
        return {"code": 0}

    mod._captcha_get = fake_captcha_get
    mod._captcha_config = fake_config
    mod._billing_request = fake_billing
    result = asyncio.run(mod._claim_one_plan(p, {"plan_id": "p1", "name": "A"}))
    assert result["ok"] is True
    assert solver_calls == [], "captcha 关闭时不该求解验证码"
    assert mod.CAPTCHA_HEADER not in seen_headers, "无检查时不该发验证码头"


def test_claim_uses_solver_when_captcha_required(channel_cls):
    """0.1.55：captcha.enabled !== false（默认）→ 带求解器与验证码头照领。"""
    mod = _module()
    p = _make_provider(channel_cls, password=_make_jwt({"sub": "cap"}))
    solver_calls = []
    seen_headers = {}

    async def fake_captcha_get(p_):
        solver_calls.append(1)
        return "param-y", "cn"

    async def fake_config(p_):
        return {"enabled": True, "region": "cn"}

    async def fake_billing(p_, method, path, **kw):
        seen_headers.update(kw.get("headers") or {})
        return {"code": 0}

    mod._captcha_get = fake_captcha_get
    mod._captcha_config = fake_config
    mod._billing_request = fake_billing
    result = asyncio.run(mod._claim_one_plan(p, {"plan_id": "p1", "name": "A"}))
    assert result["ok"] is True
    assert solver_calls == [1]
    assert seen_headers.get(mod.CAPTCHA_HEADER) == "param-y"


def test_claim_headers_omit_captcha_when_no_param(channel_cls):
    """_claim_headers 在 verify_param 为空时不发验证码头族（captcha 关闭路径）。"""
    mod = _module()
    p = _make_provider(channel_cls, password=_make_jwt({"sub": "u"}),
                       device_mid="m", fp_platform="win32", fp_arch="x64")
    headers = mod._claim_headers(p, "", "cn")
    assert mod.CAPTCHA_HEADER not in headers
    assert mod.CAPTCHA_REGION_HEADER not in headers
    # 有 param 时仍带（不回归）
    headers2 = mod._claim_headers(p, "p", "cn")
    assert headers2[mod.CAPTCHA_HEADER] == "p"


def test_step_claim_hold_keeps_pending_and_sets_next_run(channel_cls):
    """限流挂起轮：pending_claim 保持旧值、last_claim 不写、_next_run_at 到点补跑。"""
    mod = _module()
    p = _make_provider(channel_cls, password=_make_jwt({"sub": "hold-step"}))
    mod._RATE_LIMIT_HOLD.clear()
    until_ms = int((time.time() + 1200) * 1000)

    async def fake_auto(p_):
        return [{"plan_id": "", "plan_name": "", "grants": [], "ok": False, "hold": True,
                 "message": "限流挂起中（x）", "next_at": until_ms}]

    mod._auto_claim_plans = fake_auto
    try:
        fields: dict = {"pending_claim": "旧活动清单"}
        asyncio.run(mod.ZcodeChannel._step_claim(p, fields))
        assert fields["pending_claim"] == "旧活动清单", "挂起轮没读上游，不该清空可领清单"
        assert "last_claim" not in fields, "挂起不是领取结果，不写历史"
        assert fields["_next_run_at"] == until_ms
    finally:
        mod._RATE_LIMIT_HOLD.clear()


def test_title_is_desktop_electron():
    """0.1.55：X-Title 桌面端形态 "Z Code@electron"（不是 "Z Code@cli"）。"""
    mod = _module()
    assert mod.IDENTITY_TITLE == "Z Code@electron"
    assert mod.BILLING_TITLE == "Z Code@electron"


def test_busy_hold_arms_after_sustained_caps():
    """0.1.54/0.1.56：一分钟内 5 次持续并发上限 → 挂起 3 分钟（保出口 IP 不被 405）。"""
    mod = _module()
    mod._BUSY_HOLD["hits"] = []
    mod._BUSY_HOLD["until"] = 0.0
    try:
        # 4 次不触发（N=5）
        for _ in range(4):
            mod._busy_note_cap()
        assert not mod._busy_held()
        # 第 5 次触发
        mod._busy_note_cap()
        assert mod._busy_held()
        # 剩余时长 ≈ 3 分钟
        wait = mod._BUSY_HOLD["until"] - time.time()
        assert 170 <= wait <= 181
        # 挂起期内的计数不累积（不回灌）
        before = len(mod._BUSY_HOLD["hits"])
        mod._busy_note_cap()
        assert len(mod._BUSY_HOLD["hits"]) == before
        # 本地 429（不是 405 页），带恢复说明
        err = mod._busy_hold_error()
        assert err.status_code == 429
        assert "熔断" in str(err.detail)
    finally:
        mod._BUSY_HOLD["hits"] = []
        mod._BUSY_HOLD["until"] = 0.0


def test_busy_hold_window_expires_old_hits():
    """超过 60 秒的旧命中滑出窗口，不会凑成 5 次（避免慢速持续也被误挂起）。"""
    mod = _module()
    mod._BUSY_HOLD["hits"] = []
    mod._BUSY_HOLD["until"] = 0.0
    try:
        # 塞入 4 条 61 秒前的旧命中（超出窗口）
        now = time.time()
        mod._BUSY_HOLD["hits"] = [now - 61, now - 62, now - 63, now - 64]
        mod._busy_note_cap()  # 新命中 +1，滑掉旧的 → 只剩 1 条
        assert not mod._busy_held()
        assert len(mod._BUSY_HOLD["hits"]) == 1
    finally:
        mod._BUSY_HOLD["hits"] = []
        mod._BUSY_HOLD["until"] = 0.0


def test_busy_hold_gates_gift_route_locally(channel_cls, monkeypatch):
    """挂起期内 Start Plan 请求本地 429，一个字节都不出站（apiKey/coding 不受影响）。"""
    _force_aiohttp_outbound(channel_cls, monkeypatch)
    mod = _module()
    ns = channel_cls._spec_hooks["stream_chat"].__globals__
    ns["_BUSY_HOLD"]["until"] = time.time() + 60  # 武装挂起
    ns["_BUSY_HOLD"]["hits"] = []
    sent = []

    async def _fake_send(*a, **kw):
        sent.append(1)
        yield _sse_line({"type": "message_stop"})

    try:
        p = _make_provider(channel_cls, password=_make_jwt({"sub": "u"}))
        p.send_sse_request = _fake_send
        with pytest.raises(HTTPException) as excinfo:
            asyncio.run(_collect(channel_cls, p,
                                 {"model": "glm-5.3", "messages": [{"role": "user", "content": "hi"}]}))
        assert excinfo.value.status_code == 429
        assert "熔断" in str(excinfo.value.detail)
        assert sent == [], "挂起期内不该出站"
        # apiKey 账号不受影响（走 api.z.ai，不同主机）
        p_ak = _make_provider(channel_cls, password="sk.x")
        p_ak.send_sse_request = _fake_send
        asyncio.run(_collect(channel_cls, p_ak,
                             {"model": "glm-5.3", "messages": [{"role": "user", "content": "hi"}]}))
        assert sent == [1], "apiKey 账号（api.z.ai）不受 Start Plan 熔断影响"
    finally:
        ns["_BUSY_HOLD"]["until"] = 0.0
        ns["_BUSY_HOLD"]["hits"] = []


# ==================== 0.1.64 Start Plan 并发闸 + requeue ====================

def test_gate_limit_and_narrow_semantics():
    """0.1.64：闸默认 3；被收窄（同号还有别的请求在途）→ 降到「在途-1」且至少 1，
    5 分钟后自愈；独个被拒（busy<2）不收窄。"""
    mod = _module()
    mod._START_GATE["lanes"].clear()
    mod._START_GATE["narrow"].clear()
    try:
        assert mod._gate_limit("k") == mod.START_GATE_INFLIGHT == 3
        # 在途 1 个：收窄拒绝（不是本机挤的）
        mod._START_GATE["lanes"]["k"] = {"busy": 1, "queue": []}
        assert mod._gate_narrowed("k") is False
        assert mod._gate_limit("k") == 3
        # 在途 2 个：收窄到 1（在途-1），持续 5 分钟
        mod._START_GATE["lanes"]["k"] = {"busy": 2, "queue": []}
        assert mod._gate_narrowed("k") is True
        n = mod._START_GATE["narrow"]["k"]
        assert n["limit"] == 1
        assert mod.NARROW_FOR_S - 60 <= n["until"] - time.time() <= mod.NARROW_FOR_S
        assert mod._gate_limit("k") == 1
        # 在途 4 个：收窄到 3（inflight 上限内的 在途-1）
        mod._START_GATE["narrow"].clear()
        mod._START_GATE["lanes"]["k"] = {"busy": 4, "queue": []}
        assert mod._gate_narrowed("k") is True
        assert mod._START_GATE["narrow"]["k"]["limit"] == 3
    finally:
        mod._START_GATE["lanes"].clear()
        mod._START_GATE["narrow"].clear()


def test_gate_acquire_queues_and_releases():
    """闸满时等位；槽位归还后先到者得；front=True 的 requeue 请求优先于普通排队者。"""
    mod = _module()
    mod._START_GATE["lanes"].clear()
    mod._START_GATE["narrow"].clear()

    async def scenario():
        s1 = await mod._gate_acquire("k")
        s2 = await mod._gate_acquire("k")
        s3 = await mod._gate_acquire("k")
        assert s1 and s2 and s3
        # 闸满：排队者等位，不出队、不超时（wait_s 足够长）
        waiter = asyncio.ensure_future(mod._gate_acquire("k", wait_s=5.0))
        await asyncio.sleep(0.02)
        assert not waiter.done()
        # 归还一个槽位 → 排队者（普通队尾）得到它
        mod._gate_release(s1)
        got = await waiter
        assert got is not None, "槽位归还后排队者应得到槽位"
        # front=True 排队者优先于普通排队者（requeue 的队首语义）
        back = asyncio.ensure_future(mod._gate_acquire("k", wait_s=5.0))
        front = asyncio.ensure_future(mod._gate_acquire("k", wait_s=5.0, front=True))
        await asyncio.sleep(0.02)
        mod._gate_release(got)
        front_got = await front
        assert front_got is not None, "requeue 的请求应排在队首先得"
        assert not back.done(), "队首被 front 拿走，队尾还没轮到"
        back.cancel()
        try:
            await back
        except asyncio.CancelledError:
            pass
        mod._gate_release(front_got)
        mod._gate_release(s2)
        mod._gate_release(s3)

    try:
        asyncio.run(scenario())
    finally:
        mod._START_GATE["lanes"].clear()
        mod._START_GATE["narrow"].clear()


def test_gate_acquire_timeout_returns_none_and_dequeues():
    """等满预算回 None 且出队（不堵后面的排队者）。"""
    mod = _module()
    mod._START_GATE["lanes"].clear()
    mod._START_GATE["narrow"].clear()
    try:
        s1 = asyncio.run(mod._gate_acquire("k"))
        mod._START_GATE["lanes"]["k"]["busy"] = mod.START_GATE_INFLIGHT  # 占满
        assert asyncio.run(mod._gate_acquire("k", wait_s=0.01)) is None
        assert mod._START_GATE["lanes"]["k"]["queue"] == [], "超时的请求要出队"
        mod._gate_release(s1)
    finally:
        mod._START_GATE["lanes"].clear()
        mod._START_GATE["narrow"].clear()


def test_busy_cap_narrowed_does_not_count_hold():
    """0.1.64 核心分流：本机挤出来的上限（_gate_narrowed=True）→ _busy_cap 回 True 且
    **不计熔断**；独个被拒 → 回 False 且照旧计熔断。"""
    mod = _module()
    mod._START_GATE["lanes"].clear()
    mod._START_GATE["narrow"].clear()
    mod._BUSY_HOLD["hits"] = []
    mod._BUSY_HOLD["until"] = 0.0
    try:
        mod._START_GATE["lanes"]["k"] = {"busy": 2, "queue": []}
        assert mod._busy_cap("k") is True, "同号还有别的请求在途 → requeue"
        assert mod._BUSY_HOLD["hits"] == [], "挤占来的上限不计熔断"
        assert not mod._busy_held()
        # 独个被拒：照旧计熔断
        mod._START_GATE["lanes"]["k"] = {"busy": 1, "queue": []}
        assert mod._busy_cap("k") is False
        assert len(mod._BUSY_HOLD["hits"]) == 1
    finally:
        mod._START_GATE["lanes"].clear()
        mod._START_GATE["narrow"].clear()
        mod._BUSY_HOLD["hits"] = []
        mod._BUSY_HOLD["until"] = 0.0


def test_start_queue_error_shape():
    """排队等满预算的本地 429：429 状态 + 说明「排了多久、没有发出」。"""
    mod = _module()
    err = mod._start_queue_error("k")
    assert err.status_code == 429
    assert "没有发出" in str(err.detail)
    assert "Start Plan" in str(err.detail)


# ==================== 0.1.68 地址级并发闸（startGate.address）====================

def test_gate_address_lane_limit_and_not_narrowed():
    """0.1.68：地址 lane 上限 6（START_GATE_ADDRESS）；永不收窄（_gate_narrowed 对
    地址键不生效）；_gate_limit 对地址键恒回 6、对账号键仍是 3。"""
    mod = _module()
    mod._START_GATE["lanes"].clear()
    mod._START_GATE["narrow"].clear()
    try:
        assert mod.START_GATE_ADDRESS == 6
        assert mod._gate_limit(mod._ADDRESS_KEY) == 6
        # 地址 lane 永不收窄：即便「在途」很多
        mod._START_GATE["lanes"][mod._ADDRESS_KEY] = {"busy": 6, "queue": []}
        assert mod._gate_narrowed(mod._ADDRESS_KEY) is False
        assert mod._gate_limit(mod._ADDRESS_KEY) == 6
        assert mod._gate_address_full() is True
        # 账号闸语义不变
        assert mod._gate_limit("k") == mod.START_GATE_INFLIGHT == 3
        mod._START_GATE["lanes"]["k"] = {"busy": 2, "queue": []}
        assert mod._gate_narrowed("k") is True
        assert mod._gate_limit("k") == 1
    finally:
        mod._START_GATE["lanes"].clear()
        mod._START_GATE["narrow"].clear()


def test_gate_acquire_both_takes_account_then_address():
    """先拿账号槽、再拿地址槽：账号槽满 → 回 (None, 账号键)；地址槽满 → 回
    (None, 地址键) 且**账号槽已归还**（lanes 里不留忙槽）。"""
    mod = _module()
    mod._START_GATE["lanes"].clear()
    mod._START_GATE["narrow"].clear()
    mod.START_GATE_ADDRESS = 6

    async def scenario():
        # 账号槽满：地址 lane 没动
        mod._START_GATE["lanes"]["k"] = {"busy": 3, "queue": []}
        slot, failed = await mod._gate_acquire_both("k", wait_s=0.05)
        assert slot is None and failed == "k"
        assert int((mod._START_GATE["lanes"].get(mod._ADDRESS_KEY) or {}).get("busy") or 0) == 0
        # 地址槽满（地址=1）：账号槽拿到后又要归还
        mod._START_GATE["lanes"].clear()
        mod.START_GATE_ADDRESS = 1
        first, f1 = await mod._gate_acquire_both("k", wait_s=0.05)
        assert first is not None and f1 is None
        second, f2 = await mod._gate_acquire_both("k2", wait_s=0.05)
        assert second is None and f2 == mod._ADDRESS_KEY
        # 账号槽已随地址槽失败归还：两条 lane 都不占
        lane_k = mod._START_GATE["lanes"].get("k2") or {}
        lane_a = mod._START_GATE["lanes"].get(mod._ADDRESS_KEY) or {}
        assert int(lane_k.get("busy") or 0) == 0, "地址槽等满要归还账号槽"
        assert int(lane_a.get("busy") or 0) == 1, "地址 lane 只剩第一个请求占着"
        mod._gate_release(first)
        assert int((mod._START_GATE["lanes"].get(mod._ADDRESS_KEY) or {}).get("busy") or 0) == 0

    try:
        asyncio.run(scenario())
    finally:
        mod._START_GATE["lanes"].clear()
        mod._START_GATE["narrow"].clear()
        mod.START_GATE_ADDRESS = 6


def test_gate_acquire_both_release_lets_both_lanes_go():
    """双槽合一的 release 一次放两个 lane（账号 + 地址各 -1），再拿可用。"""
    mod = _module()
    mod._START_GATE["lanes"].clear()
    mod._START_GATE["narrow"].clear()

    async def scenario():
        s1, _ = await mod._gate_acquire_both("k")
        assert s1 is not None
        lane_a = mod._START_GATE["lanes"][mod._ADDRESS_KEY]
        lane_k = mod._START_GATE["lanes"]["k"]
        assert int(lane_a["busy"]) == 1 and int(lane_k["busy"]) == 1
        mod._gate_release(s1)
        assert int((mod._START_GATE["lanes"].get(mod._ADDRESS_KEY) or {}).get("busy") or 0) == 0
        assert int((mod._START_GATE["lanes"].get("k") or {}).get("busy") or 0) == 0
        # 释放后立刻可用（不用排队）
        s2, failed = await mod._gate_acquire_both("k", wait_s=0.05)
        assert s2 is not None and failed is None
        mod._gate_release(s2)

    try:
        asyncio.run(scenario())
    finally:
        mod._START_GATE["lanes"].clear()
        mod._START_GATE["narrow"].clear()


def test_gate_acquire_both_shares_address_lane_across_accounts():
    """地址 lane 是**所有账号共享**的一条：4 个账号各拿 2 个 = 8 > 6，后 2 个等满
    回 (None, 地址键)；报文点名地址级上限（「所有账号共享」）。"""
    mod = _module()
    mod._START_GATE["lanes"].clear()
    mod._START_GATE["narrow"].clear()
    mod.START_GATE_WAIT_S = 0.1

    async def scenario():
        got = []
        for i in range(4):
            for _ in range(2):
                slot, failed = await mod._gate_acquire_both(f"acct{i}")
                got.append((slot, failed))
        held = [s for s, _ in got if s is not None]
        failed_keys = [f for _, f in got if f is not None]
        assert len(held) == 6, f"地址 lane 6 槽：6 个拿到、2 个等满，实际 {len(held)}"
        assert len(failed_keys) == 2
        assert all(f == mod._ADDRESS_KEY for f in failed_keys), "账号槽有余而地址槽满 = 地址键"
        err = mod._start_queue_error(mod._ADDRESS_KEY)
        assert err.status_code == 429
        assert "所有账号共享" in str(err.detail)
        assert str(mod.START_GATE_ADDRESS) in str(err.detail)
        for s in held:
            mod._gate_release(s)

    try:
        asyncio.run(scenario())
    finally:
        mod._START_GATE["lanes"].clear()
        mod._START_GATE["narrow"].clear()
        mod.START_GATE_WAIT_S = 120.0


def test_stream_chat_address_lane_holds_six_in_flight(channel_cls, monkeypatch):
    """端到端（流式）：4 个 JWT 账号各发 5 个并发 = 20 个请求，出站在途峰值 = 地址 lane
    的 6；每账号自己的闸仍 ≤3；全部成功返回。"""
    _force_aiohttp_outbound(channel_cls, monkeypatch)
    ns = channel_cls._spec_hooks["stream_chat"].__globals__
    ns["_START_GATE"]["lanes"].clear()
    ns["_START_GATE"]["narrow"].clear()
    ns["_BUSY_HOLD"]["hits"] = []
    ns["_BUSY_HOLD"]["until"] = 0.0
    ns["_ALONE_SEEN"].clear()
    ns["_UNCLAIMED_SEEN"].clear()
    mod = _module()

    flight = {"n": 0, "peak": 0}

    async def fake_send(method, url, headers, **kw):
        flight["n"] += 1
        flight["peak"] = max(flight["peak"], flight["n"])
        await asyncio.sleep(0.05)
        flight["n"] -= 1
        for e in [
            _sse_line({"type": "message_start", "message": {"id": "m", "usage": {"input_tokens": 1}}}),
            _sse_line({"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 1}}),
            _sse_line({"type": "message_stop"}),
        ]:
            yield e

    async def run_one(user):
        p = _make_provider(channel_cls, password=_make_jwt({"sub": user}))
        p.send_sse_request = fake_send
        frames = [f for f in await _collect(channel_cls, p,
                                            {"model": "glm-5.3", "messages": [{"role": "user", "content": "hi"}]})
                  if isinstance(f, dict)]
        return any(f.get("done") for f in frames)

    try:
        async def all_run():
            jobs = []
            for i in range(4):
                for _ in range(5):
                    jobs.append(asyncio.ensure_future(run_one(f"u{i}")))
            return await asyncio.gather(*jobs)

        results = asyncio.run(all_run())
        assert all(results), "20 个请求都应成功（排队等位而不是拒绝）"
        assert flight["peak"] == mod.START_GATE_ADDRESS, \
            f"在途峰值应恰好是地址 lane 的 {mod.START_GATE_ADDRESS}，实际 {flight['peak']}"
        assert ns["_START_GATE"]["lanes"].get(mod._ADDRESS_KEY) is None or \
            int((ns["_START_GATE"]["lanes"].get(mod._ADDRESS_KEY) or {}).get("busy") or 0) == 0, \
            "全部结束后地址 lane 不留忙槽"
    finally:
        ns["_START_GATE"]["lanes"].clear()
        ns["_START_GATE"]["narrow"].clear()
        ns["_BUSY_HOLD"]["hits"] = []
        ns["_BUSY_HOLD"]["until"] = 0.0
        ns["_ALONE_SEEN"].clear()
        ns["_UNCLAIMED_SEEN"].clear()


def test_stream_chat_address_lane_timeout_returns_429_nothing_sent(channel_cls, monkeypatch):
    """端到端：地址 lane 打到 1 槽，第二个账号的请求等满短预算 → 本地 429（报文点名
    「所有账号共享」的地址级上限）、一个字节没发，账号槽随失败归还。"""
    _force_aiohttp_outbound(channel_cls, monkeypatch)
    ns = channel_cls._spec_hooks["stream_chat"].__globals__
    ns["_START_GATE"]["lanes"].clear()
    ns["_START_GATE"]["narrow"].clear()
    ns["_BUSY_HOLD"]["hits"] = []
    ns["_BUSY_HOLD"]["until"] = 0.0
    ns["_ALONE_SEEN"].clear()
    ns["_UNCLAIMED_SEEN"].clear()
    mod = _module()

    calls = []
    ok_events = [
        _sse_line({"type": "message_start", "message": {"id": "m", "usage": {"input_tokens": 1}}}),
        _sse_line({"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 1}}),
        _sse_line({"type": "message_stop"}),
    ]

    async def fake_send(method, url, headers, **kw):
        calls.append(url)
        await asyncio.sleep(0.25)
        for e in ok_events:
            yield e

    async def run_one(user):
        p = _make_provider(channel_cls, password=_make_jwt({"sub": user}))
        p.send_sse_request = fake_send
        frames = []
        error = None
        try:
            frames = [f for f in await _collect(channel_cls, p,
                                                {"model": "glm-5.3", "messages": [{"role": "user", "content": "hi"}]})
                      if isinstance(f, dict)]
        except HTTPException as exc:
            error = exc
        return frames, error

    try:
        async def scenario():
            monkeypatch.setitem(ns, "START_GATE_ADDRESS", 1)
            monkeypatch.setitem(ns, "START_GATE_WAIT_S", 0.05)
            first = asyncio.ensure_future(run_one("u1"))
            await asyncio.sleep(0.02)          # 第一个已占住唯一的地址槽
            second = await run_one("u2")
            return await first, second

        (first_frames, first_err), (second_frames, second_err) = asyncio.run(scenario())
        assert first_err is None and any(f.get("done") for f in first_frames)
        assert second_err is not None and second_err.status_code == 429, \
            f"地址槽等满应本地 429，实际 {second_err}"
        assert "所有账号共享" in str(second_err.detail), "报文要点名地址级（所有账号共享）上限"
        assert len(calls) == 1, f"第二个请求一个字节都不该发，实际出站 {len(calls)} 次"
    finally:
        ns["_START_GATE"]["lanes"].clear()
        ns["_START_GATE"]["narrow"].clear()
        ns["_BUSY_HOLD"]["hits"] = []
        ns["_BUSY_HOLD"]["until"] = 0.0
        ns["_ALONE_SEEN"].clear()
        ns["_UNCLAIMED_SEEN"].clear()


def test_stream_chat_coding_route_bypasses_address_lane(channel_cls, monkeypatch):
    """coding 直连（api.z.ai，另一台主机）不受地址 lane 管：地址 lane 打满到 1 槽时
    双池账号的 coding 请求照样并发发 4 个（magpie 0.1.68 的 plan 不设闸）。"""
    _force_aiohttp_outbound(channel_cls, monkeypatch)
    ns = channel_cls._spec_hooks["stream_chat"].__globals__
    _reset_gift_state(ns)
    ns["_BUSY_HOLD"]["hits"] = []
    ns["_BUSY_HOLD"]["until"] = 0.0
    mod = _module()

    flight = {"n": 0, "peak": 0}
    ok_events = [
        _sse_line({"type": "message_start", "message": {"id": "m", "usage": {"input_tokens": 1}}}),
        _sse_line({"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 1}}),
        _sse_line({"type": "message_stop"}),
    ]

    async def fake_send(method, url, headers, **kw):
        assert "api.z.ai" in url, "coding 直连走 api.z.ai"
        flight["n"] += 1
        flight["peak"] = max(flight["peak"], flight["n"])
        await asyncio.sleep(0.05)
        flight["n"] -= 1
        for e in ok_events:
            yield e

    async def run_one():
        p = _make_provider(channel_cls, password=_make_jwt({"sub": "u"}), coding_key="kid.secret",
                           quota_by_model={}, quota_synced_at=int(time.time()))
        p.send_sse_request = fake_send
        frames = [f for f in await _collect(channel_cls, p,
                                            {"model": "glm-5.3", "messages": [{"role": "user", "content": "hi"}]})
                  if isinstance(f, dict)]
        return any(f.get("done") for f in frames)

    try:
        async def scenario():
            monkeypatch.setitem(ns, "START_GATE_ADDRESS", 1)
            # 地址 lane 预置为满（busy=1）：coding 请求不该被它挡
            ns["_START_GATE"]["lanes"][mod._ADDRESS_KEY] = {"busy": 1, "queue": []}
            jobs = [asyncio.ensure_future(run_one()) for _ in range(4)]
            return await asyncio.gather(*jobs)

        results = asyncio.run(scenario())
        assert all(results)
        assert flight["peak"] == 4, f"coding 直连不吃地址闸，4 个应同飞，实际峰值 {flight['peak']}"
        assert int(ns["_START_GATE"]["lanes"][mod._ADDRESS_KEY]["busy"]) == 1, \
            "coding 请求不占也不动地址 lane 的槽"
    finally:
        _reset_gift_state(ns)
        ns["_BUSY_HOLD"]["hits"] = []
        ns["_BUSY_HOLD"]["until"] = 0.0


def test_stream_chat_requeues_when_narrowed(channel_cls, monkeypatch):
    """0.1.64 端到端（流式）：同号被收窄后 1s 重问仍被拒 → 让出槽位重排队首、等
    「另一个请求」结束后重发——不再当 429 冻结（JJLIN070414 两会话场景）。"""
    _force_aiohttp_outbound(channel_cls, monkeypatch)
    mod = _module()
    ns = channel_cls._spec_hooks["stream_chat"].__globals__
    ns["_START_GATE"]["lanes"].clear()
    ns["_START_GATE"]["narrow"].clear()
    ns["_BUSY_HOLD"]["hits"] = []
    ns["_BUSY_HOLD"]["until"] = 0.0
    ns["_ALONE_SEEN"].clear()
    ns["_UNCLAIMED_SEEN"].clear()
    p = _make_provider(channel_cls, password=_make_jwt({"sub": "u"}))
    key = mod._gate_key(p)
    # 同号预先放一个「另一个会话」的在途槽位（busy≥2 才触发收窄判定）
    ns["_START_GATE"]["lanes"][key] = {"busy": 1, "queue": []}
    monkeypatch.setitem(ns, "BUSY_WAITS_MS", (1, 1))
    calls = []
    MAX_SEEN = {}

    async def _other_finishes():
        # 模拟「另一个会话」在本请求排到队首时结束、让出槽位
        await asyncio.sleep(0.05)
        lane = ns["_START_GATE"]["lanes"].get(key)
        if lane:
            lane["busy"] = max(0, int(lane.get("busy") or 0) - 1)

    async def fake_send(method, url, headers, **kw):
        calls.append(url)
        lane = ns["_START_GATE"]["lanes"].get(key) or {}
        MAX_SEEN["busy"] = max(MAX_SEEN.get("busy", 0), int(lane.get("busy") or 0))
        if len(calls) <= 2:
            if len(calls) == 2:
                asyncio.ensure_future(_other_finishes())
            raise HTTPException(status_code=429, detail='{"code":3008,"msg":"user concurrency limit exceeded"}')
        yield _sse_line({"type": "message_start", "message": {"id": "m", "usage": {"input_tokens": 1}}})
        yield _sse_line({"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 1}})
        yield _sse_line({"type": "message_stop"})

    try:
        p.send_sse_request = fake_send
        frames = [f for f in asyncio.run(_collect(channel_cls, p,
                                                  {"model": "glm-5.3", "messages": [{"role": "user", "content": "hi"}]}))
                  if isinstance(f, dict)]
        assert any(f.get("done") for f in frames), "重排队首后重发应成功，不再 429"
        assert len(calls) == 3, f"首拒 + 1s 重问拒（收窄）+ 重排队首后重发，实际 {len(calls)} 次"
        # 收窄记录（5 分钟）且不占槽位了
        assert key in ns["_START_GATE"]["narrow"]
        assert ns["_START_GATE"]["narrow"][key]["limit"] == max(1, min(3, MAX_SEEN["busy"] - 1))
        assert not (ns["_START_GATE"]["lanes"].get(key) or {}).get("busy")
    finally:
        ns["_START_GATE"]["lanes"].clear()
        ns["_START_GATE"]["narrow"].clear()
        ns["_BUSY_HOLD"]["hits"] = []
        ns["_BUSY_HOLD"]["until"] = 0.0
        ns["_ALONE_SEEN"].clear()
        ns["_UNCLAIMED_SEEN"].clear()


def test_stream_chat_gate_waits_when_full(channel_cls, monkeypatch):
    """同号 3 槽位全被占（3 个在途会话）：第 4 个请求排队等位、不出站；等满极短预算
    回 429 排队错误（一个字节没发），且放弃的请求出队不堵后面。"""
    _force_aiohttp_outbound(channel_cls, monkeypatch)
    mod = _module()
    ns = channel_cls._spec_hooks["stream_chat"].__globals__
    ns["_START_GATE"]["lanes"].clear()
    ns["_START_GATE"]["narrow"].clear()

    async def _fail_send(*a, **kw):
        raise AssertionError("闸满排队期内不该出站")

    try:
        p = _make_provider(channel_cls, password=_make_jwt({"sub": "u"}))
        p.send_sse_request = _fail_send
        key = mod._gate_key(p)
        ns["_START_GATE"]["lanes"][key] = {"busy": 3, "queue": []}
        monkeypatch.setitem(ns, "START_GATE_WAIT_S", 0.05)
        with pytest.raises(HTTPException) as excinfo:
            asyncio.run(_collect(channel_cls, p,
                                 {"model": "glm-5.3", "messages": [{"role": "user", "content": "hi"}]}))
        assert excinfo.value.status_code == 429
        assert "没有发出" in str(excinfo.value.detail)
        assert ns["_START_GATE"]["lanes"][key]["queue"] == [], "放弃的请求要出队，不堵后面"
    finally:
        ns["_START_GATE"]["lanes"].clear()
        ns["_START_GATE"]["narrow"].clear()


def test_stream_chat_queue_error_scope(channel_cls, monkeypatch):
    """排队 429 的作用域：只有纯礼包号（gift-only）会等满排队；双池账号闸满直接让位
    coding（gift 不是用户选的，上游 free-first 的 !startFull 同款）。排队错误本身不是
    busy（不该原地退避）、不是礼包耗尽（不该记冷却）。"""
    _force_aiohttp_outbound(channel_cls, monkeypatch)
    mod = _module()
    ns = channel_cls._spec_hooks["stream_chat"].__globals__
    _reset_gift_state(ns)
    err = mod._start_queue_error("k")
    assert not mod._is_busy(err), "排队错误不是 busy（不该原地退避）"
    assert not mod._is_captcha_challenge(err)
    # 双池账号：闸满 → 直接 coding，不排队
    sent = []

    async def fake_send(method, url, headers, **kw):
        sent.append(url)
        yield _sse_line({"type": "message_start", "message": {"id": "m", "usage": {"input_tokens": 1}}})
        yield _sse_line({"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 1}})
        yield _sse_line({"type": "message_stop"})

    try:
        p = _make_provider(channel_cls, password=_make_jwt({"sub": "u"}), coding_key="kid.secret",
                           quota_by_model={}, quota_synced_at=int(time.time()))
        p.send_sse_request = fake_send
        key = mod._gate_key(p)
        ns["_START_GATE"]["lanes"][key] = {"busy": 3, "queue": []}
        frames = [f for f in asyncio.run(_collect(channel_cls, p,
                                                  {"model": "glm-5.3", "messages": [{"role": "user", "content": "hi"}]}))
                  if isinstance(f, dict)]
        assert any(f.get("done") for f in frames), "闸满的双池账号让位 coding，成功返回"
        assert "/api/anthropic" in sent[0], "闸满时双池不排队，直连 coding"
        assert ns["_START_GATE"]["lanes"][key]["busy"] == 3, "双池请求不占 Start Plan 槽位"
    finally:
        _reset_gift_state(ns)


# ==================== 0.1.65 -Trial 无礼包点名未领取套餐 ====================

def _reset_gift_state(ns):
    for k in ("_ALONE_SEEN", "_UNCLAIMED_SEEN", "_START_GATE", "_BUSY_HOLD", "_GIFT_ROUTE_BLOCKED", "_GIFT_BLOCKED"):
        v = ns.get(k)
        if isinstance(v, dict):
            if k == "_START_GATE":
                v["lanes"].clear()
                v["narrow"].clear()
            elif k == "_BUSY_HOLD":
                v["hits"] = []
                v["until"] = 0.0
            else:
                v.clear()


def test_trial_no_gift_names_unclaimed_weekend_plan(channel_cls, monkeypatch):
    """0.1.65：-Trial 选择确知无此礼包、且喂食里有未领取的套餐 → 400 报文点明
    「ZCode 持有未领取的礼包套餐（…），需在 App 内领取」；不发出站、不代领。"""
    _force_aiohttp_outbound(channel_cls, monkeypatch)
    ns = channel_cls._spec_hooks["stream_chat"].__globals__
    _reset_gift_state(ns)
    sent = []

    async def _fail_send(*a, **kw):
        sent.append(1)
        yield _sse_line({"type": "message_stop"})

    async def fake_balance(_p):
        return {"plans": [], "balances": []}

    touch_calls = []

    async def fake_touch(_p):
        touch_calls.append(1)
        return [{"plan_id": "wk", "name": "ZCODE WEEKEND BUILD"}]

    try:
        p = _make_provider(channel_cls, password=_make_jwt({"sub": "u"}))
        p.send_sse_request = _fail_send
        orig_bal = ns["_fetch_balance_data"]
        orig_touch = ns["_touch_plans_for"]
        ns["_fetch_balance_data"] = fake_balance
        ns["_touch_plans_for"] = fake_touch
        # 余额读数确知空（缓存空清单 = 确知没点名任何模型）
        ns["_alone_note"](p, [])
        try:
            with pytest.raises(HTTPException) as excinfo:
                asyncio.run(_collect(channel_cls, p,
                                     {"model": "GLM-5.3-Flash-Trial", "messages": [{"role": "user", "content": "hi"}]},
                                     model_id="GLM-5.3-Flash-Trial"))
        finally:
            ns["_fetch_balance_data"] = orig_bal
            ns["_touch_plans_for"] = orig_touch
        assert excinfo.value.status_code == 400
        detail = str(excinfo.value.detail)
        assert "ZCODE WEEKEND BUILD" in detail
        assert "App" in detail and "领取" in detail
        assert sent == [], "只报文，不发模型请求也不代领"
        assert len(touch_calls) == 1
    finally:
        _reset_gift_state(ns)


def test_trial_no_gift_nothing_held_says_so(channel_cls, monkeypatch):
    """0.1.65 对照：喂食也没有可领的 → 400 只说没有，不点名任何套餐。"""
    _force_aiohttp_outbound(channel_cls, monkeypatch)
    ns = channel_cls._spec_hooks["stream_chat"].__globals__
    _reset_gift_state(ns)

    async def fake_balance(_p):
        return {"plans": [], "balances": []}

    async def no_touch(_p):
        return []

    try:
        p = _make_provider(channel_cls, password=_make_jwt({"sub": "u"}))

        async def _fail_send(*a, **kw):
            raise AssertionError("不该出站")

        p.send_sse_request = _fail_send
        orig_bal = ns["_fetch_balance_data"]
        orig_touch = ns["_touch_plans_for"]
        ns["_fetch_balance_data"] = fake_balance
        ns["_touch_plans_for"] = no_touch
        try:
            with pytest.raises(HTTPException) as excinfo:
                asyncio.run(_collect(channel_cls, p,
                                     {"model": "GLM-5.3-Flash-Trial", "messages": [{"role": "user", "content": "hi"}]},
                                     model_id="GLM-5.3-Flash-Trial"))
        finally:
            ns["_fetch_balance_data"] = orig_bal
            ns["_touch_plans_for"] = orig_touch
        assert excinfo.value.status_code == 400
        assert "WEEKEND" not in str(excinfo.value.detail)
    finally:
        _reset_gift_state(ns)


def test_unclaimed_cache_per_account():
    """0.1.65：喂食读数每账号缓存（同账号 10 分钟内不重复打喂食；跨账号分开）。"""
    mod = _module()
    mod._UNCLAIMED_SEEN.clear()
    calls = []

    async def fake_touch(p_):
        calls.append(1)
        return [{"plan_id": "wk", "name": "ZCODE WEEKEND BUILD"}]

    orig = mod._touch_plans_for
    mod._touch_plans_for = fake_touch
    try:
        p1 = SimpleNamespace(api_key="h1.a.sig", password="", username="u1")
        p2 = SimpleNamespace(api_key="h1.b.sig", password="", username="u2")
        assert asyncio.run(mod._unclaimed_plan_names(p1)) == ["ZCODE WEEKEND BUILD"]
        asyncio.run(mod._unclaimed_plan_names(p1))  # 第二次走缓存
        assert len(calls) == 1, "10 分钟内的重试不重复打喂食"
        asyncio.run(mod._unclaimed_plan_names(p2))
        assert len(calls) == 2, "缓存按账号分开"
    finally:
        mod._touch_plans_for = orig
        mod._UNCLAIMED_SEEN.clear()


# ==================== 0.1.66 gift-only 计费防误判 ====================

def test_gift_only_model_not_named_by_balance_is_refused(channel_cls, monkeypatch):
    """0.1.66 核心守卫：纯礼包号发余额没点名的普通模型 → 本地 400 拒发（不空发上游
    花 pay-as-you-go），报文点名余额服务的模型；缓存不点名 → 重读一次（aloneGift）。"""
    _force_aiohttp_outbound(channel_cls, monkeypatch)
    ns = channel_cls._spec_hooks["stream_chat"].__globals__
    _reset_gift_state(ns)
    rereads = []

    async def fake_balance(_p):
        rereads.append(1)
        return {"plans": [], "balances": [{"show_name": "GLM-5.3-Flash", "remaining_units": 100}]}

    try:
        p = _make_provider(channel_cls, password=_make_jwt({"sub": "u"}))

        async def _fail_send(*a, **kw):
            raise AssertionError("余额没点名的模型不该发出去计费")

        p.send_sse_request = _fail_send
        ns["_alone_note"](p, ["GLM-5.3-Flash"])  # fetch_models 喂入的旧读数
        orig_bal = ns["_fetch_balance_data"]
        ns["_fetch_balance_data"] = fake_balance
        try:
            with pytest.raises(HTTPException) as excinfo:
                asyncio.run(_collect(channel_cls, p,
                                     {"model": "GLM-5.2", "messages": [{"role": "user", "content": "hi"}]},
                                     model_id="GLM-5.2"))
        finally:
            ns["_fetch_balance_data"] = orig_bal
        assert excinfo.value.status_code == 400
        detail = str(excinfo.value.detail)
        assert "GLM-5.3-Flash" in detail
        assert "GLM-5.2" in detail
        assert len(rereads) == 1, "旧读数没点名该模型 → 重读一次再拒（防刚领取被误拒）"
    finally:
        _reset_gift_state(ns)


def test_gift_only_claimed_since_reread_is_sent(channel_cls, monkeypatch):
    """0.1.66：旧缓存不点名、重读点names了 → 放行（刚领取的礼包不被旧读数拒）。"""
    _force_aiohttp_outbound(channel_cls, monkeypatch)
    ns = channel_cls._spec_hooks["stream_chat"].__globals__
    _reset_gift_state(ns)
    sent = []

    async def fake_send(method, url, headers, **kw):
        sent.append(url)
        yield _sse_line({"type": "message_start", "message": {"id": "m", "usage": {"input_tokens": 1}}})
        yield _sse_line({"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 1}})
        yield _sse_line({"type": "message_stop"})

    async def fake_balance(_p):
        return {"plans": [], "balances": [{"show_name": "GLM-5.3-Flash", "remaining_units": 100},
                                          {"show_name": "GLM-5.2", "remaining_units": 50}]}

    try:
        p = _make_provider(channel_cls, password=_make_jwt({"sub": "u"}))
        p.send_sse_request = fake_send
        ns["_alone_note"](p, ["GLM-5.3-Flash"])  # 旧读数没有 GLM-5.2
        orig_bal = ns["_fetch_balance_data"]
        ns["_fetch_balance_data"] = fake_balance  # 重读拿到了刚领取的 GLM-5.2
        try:
            frames = [f for f in asyncio.run(_collect(channel_cls, p,
                                                      {"model": "GLM-5.2", "messages": [{"role": "user", "content": "hi"}]},
                                                      model_id="GLM-5.2")) if isinstance(f, dict)]
        finally:
            ns["_fetch_balance_data"] = orig_bal
        assert any(f.get("done") for f in frames)
        assert len(sent) == 1
        # 重读结果回填缓存：后续请求以新读数为准
        assert any("GLM-5.2" in x for x in ns["_alone_names"](p))
    finally:
        _reset_gift_state(ns)


def test_gift_only_unknown_balance_passes_through(channel_cls, monkeypatch):
    """0.1.66：余额没读过/读失败 → 照旧放行（未知不是拒绝）；读失败不污染缓存。"""
    _force_aiohttp_outbound(channel_cls, monkeypatch)
    ns = channel_cls._spec_hooks["stream_chat"].__globals__
    _reset_gift_state(ns)
    sent = []

    async def fake_send(method, url, headers, **kw):
        sent.append(url)
        yield _sse_line({"type": "message_start", "message": {"id": "m", "usage": {"input_tokens": 1}}})
        yield _sse_line({"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 1}})
        yield _sse_line({"type": "message_stop"})

    async def failing_balance(_p):
        return None  # 读失败

    try:
        # ① 没读过（缓存空）→ 放行
        p = _make_provider(channel_cls, password=_make_jwt({"sub": "u"}))
        p.send_sse_request = fake_send
        frames = [f for f in asyncio.run(_collect(channel_cls, p,
                                                  {"model": "GLM-5.2", "messages": [{"role": "user", "content": "hi"}]},
                                                  model_id="GLM-5.2")) if isinstance(f, dict)]
        assert any(f.get("done") for f in frames)
        assert len(sent) == 1
        # ② 缓存不点名 + 重读失败 → 仍放行
        ns["_alone_note"](p, ["GLM-5.3-Flash"])
        orig_bal = ns["_fetch_balance_data"]
        ns["_fetch_balance_data"] = failing_balance
        try:
            frames = [f for f in asyncio.run(_collect(channel_cls, p,
                                                      {"model": "GLM-5.2", "messages": [{"role": "user", "content": "hi"}]},
                                                      model_id="GLM-5.2")) if isinstance(f, dict)]
        finally:
            ns["_fetch_balance_data"] = orig_bal
        assert any(f.get("done") for f in frames), "读失败不是拒绝"
        assert len(sent) == 2
        # ③ 读失败不覆盖缓存（旧读数保留）
        assert ns["_alone_names"](p) == ["GLM-5.3-Flash"]
    finally:
        _reset_gift_state(ns)


def test_fetch_models_feeds_alone_cache(channel_cls, monkeypatch):
    """fetch_models 的余额读数喂入 aloneSeen 缓存（0.1.66：请求自身不读余额）。"""
    mod = _module()
    mod._ALONE_SEEN.clear()
    p = _make_provider(channel_cls, password=_make_jwt({"sub": "u"}))

    async def fake_balance_data(_p):
        return {"plans": [], "balances": [{"show_name": "GLM-5.3-Flash", "remaining_units": 8000}]}

    orig = mod._fetch_balance_data
    mod._fetch_balance_data = fake_balance_data
    try:
        asyncio.run(mod.ZcodeChannel.fetch_models(p))
    finally:
        mod._fetch_balance_data = orig
    assert mod._alone_names(p) == ["GLM-5.3-Flash"]
    mod._ALONE_SEEN.clear()


def test_dual_account_not_guarded_by_gift_only(channel_cls, monkeypatch):
    """0.1.66 守卫只管纯礼包号：双池账号（有 coding key）余额没点名的模型照走
    gift/coding 路由判定，不本地 400。"""
    _force_aiohttp_outbound(channel_cls, monkeypatch)
    ns = channel_cls._spec_hooks["stream_chat"].__globals__
    _reset_gift_state(ns)
    sent = []

    async def fake_send(method, url, headers, **kw):
        sent.append(url)
        yield _sse_line({"type": "message_start", "message": {"id": "m", "usage": {"input_tokens": 1}}})
        yield _sse_line({"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 1}})
        yield _sse_line({"type": "message_stop"})

    try:
        p = _make_provider(channel_cls, password=_make_jwt({"sub": "u"}), coding_key="kid.secret",
                           quota_by_model={}, quota_synced_at=int(time.time()))
        p.send_sse_request = fake_send
        ns["_alone_note"](p, ["GLM-5.3-Flash"])
        # 双池：礼包账本没 GLM-5.2 → _gift_preferred False → coding 直连（不 400）
        frames = [f for f in asyncio.run(_collect(channel_cls, p,
                                                  {"model": "GLM-5.2", "messages": [{"role": "user", "content": "hi"}]},
                                                  model_id="GLM-5.2")) if isinstance(f, dict)]
        assert any(f.get("done") for f in frames)
        assert len(sent) == 1
        assert "/api/anthropic" in sent[0], "双池账号不走 400 守卫，正常落 coding 直连"
    finally:
        _reset_gift_state(ns)


def test_non_stream_chat_requeues_when_narrowed(channel_cls, monkeypatch):
    """0.1.64 端到端（非流式，第二调用点）：同号收窄后重问仍拒 → 让位重排队首重发。"""
    _force_aiohttp_outbound(channel_cls, monkeypatch)
    mod = _module()
    ns = channel_cls._spec_hooks["non_stream_chat"].__globals__
    ns["_START_GATE"]["lanes"].clear()
    ns["_START_GATE"]["narrow"].clear()
    ns["_BUSY_HOLD"]["hits"] = []
    ns["_BUSY_HOLD"]["until"] = 0.0
    ns["_ALONE_SEEN"].clear()
    ns["_UNCLAIMED_SEEN"].clear()
    p = _make_provider(channel_cls, password=_make_jwt({"sub": "u"}))
    key = mod._gate_key(p)
    ns["_START_GATE"]["lanes"][key] = {"busy": 1, "queue": []}
    monkeypatch.setitem(ns, "BUSY_WAITS_MS", (1, 1))
    calls = []
    ok_body = {"id": "m2", "model": "GLM-5.3", "stop_reason": "end_turn",
               "content": [{"type": "text", "text": "hi"}], "usage": {"input_tokens": 1, "output_tokens": 1}}

    async def _other_finishes():
        await asyncio.sleep(0.05)
        lane = ns["_START_GATE"]["lanes"].get(key)
        if lane:
            lane["busy"] = max(0, int(lane.get("busy") or 0) - 1)

    async def fake_post(_p, url, headers, body, kwargs):
        calls.append(url)
        if len(calls) <= 2:
            if len(calls) == 2:
                asyncio.ensure_future(_other_finishes())
            return 429, '{"code":3008,"msg":"user concurrency limit exceeded"}'
        return 200, json.dumps(ok_body)

    try:
        orig_post = ns["_post_messages_request"]
        ns["_post_messages_request"] = fake_post
        try:
            resp = asyncio.run(channel_cls._do_non_stream_chat(
                p, "glm-5.3", [], _raw_anthropic_body={"model": "glm-5.3", "messages": [{"role": "user", "content": "hi"}]}))
        finally:
            ns["_post_messages_request"] = orig_post
        assert resp["choices"][0]["message"]["content"] == "hi", "重排队首后重发应成功"
        assert len(calls) == 3, f"首拒 + 1s 重问拒（收窄）+ 重发，实际 {len(calls)} 次"
        assert key in ns["_START_GATE"]["narrow"], "收窄记录落闸"
    finally:
        ns["_START_GATE"]["lanes"].clear()
        ns["_START_GATE"]["narrow"].clear()
        ns["_BUSY_HOLD"]["hits"] = []
        ns["_BUSY_HOLD"]["until"] = 0.0
        ns["_ALONE_SEEN"].clear()
        ns["_UNCLAIMED_SEEN"].clear()


# ---------------- 领取链：不做当日结算（0.1.69 的 +30min 复查保留，去重不跟）----------------

def _claim_stub(mod, plans, ok=True):
    """把领取链的发现/上报/claim 换成记录版：返回 posted 列表（被 POST 的 plan_id）。"""
    posted: list = []

    async def touch(p_):
        return [dict(pl) for pl in plans]

    async def report(p_):
        return None

    async def claim(p_, plan):
        posted.append(plan["plan_id"])
        return {"plan_id": plan["plan_id"], "plan_name": plan.get("name") or plan["plan_id"],
                "grants": [], "ok": ok, "message": "领取成功" if ok else "拒码"}

    mod._touch_plans_for = touch
    mod._report_activation_events = report
    mod._claim_one_plan = claim
    return posted


def test_auto_claim_reposts_feed_every_round(channel_cls):
    """不做当日结算：每轮对 feed 里全部 plan 各发一次 claim，领过/拒码都照发。"""
    mod = _module()
    p = _make_provider(channel_cls, password=_make_jwt({"user_id": "u-repost"}))
    plans = [{"plan_id": "p1", "name": "A"}, {"plan_id": "p2", "name": "B"}]
    posted = _claim_stub(mod, plans)

    out1 = asyncio.run(mod._auto_claim_plans(p))
    assert posted == ["p1", "p2"]
    marker = [o for o in out1 if o.get("settled")]
    assert marker and marker[0]["next_at"] >= int(time.time() * 1000)   # 复查链

    # 第二轮：feed 仍推同样两个 plan → 仍然各发一次（1003 幂等，不去重）
    out2 = asyncio.run(mod._auto_claim_plans(p))
    assert posted == ["p1", "p2", "p1", "p2"]
    assert all(o.get("ok") for o in out2 if o.get("plan_id"))

    # 当天晚些再投放的新 plan → 同样照领
    plans.append({"plan_id": "p3", "name": "C"})
    asyncio.run(mod._auto_claim_plans(p))
    assert posted == ["p1", "p2", "p1", "p2", "p1", "p2", "p3"]


def test_auto_claim_captcha_plan_retried_next_round(channel_cls):
    """3007 拒码不再当日封锁：下一轮对同一 plan 重发 claim（换新验证码）。"""
    mod = _module()
    p = _make_provider(channel_cls, password=_make_jwt({"user_id": "u-captcha"}))
    posted = _claim_stub(mod, [{"plan_id": "p1", "name": "A"}], ok=False)
    out1 = asyncio.run(mod._auto_claim_plans(p))
    assert posted == ["p1"]
    assert out1[0]["ok"] is False and out1[0]["message"] == "拒码"
    assert not any(o.get("settled") for o in out1)   # 不封锁：无「当日不再」标记
    # 下一轮照发（无结算表拦截）
    asyncio.run(mod._auto_claim_plans(p))
    assert posted == ["p1", "p1"]


def test_claim_one_plan_captcha_no_daily_marker(channel_cls, monkeypatch):
    """_claim_one_plan 对 3007：只回失败 + 作废验证码，不带任何当日封锁字段。"""
    mod = _module()
    p = _make_provider(channel_cls, password=_make_jwt({"sub": "u-retry"}))

    async def fake_captcha_get(p_):
        return "param", "cn"

    async def fake_config(p_):
        return {"region": "cn"}

    async def fake_billing(p_, method, path, **kw):
        return {"code": 3007, "msg": "verify failed"}

    mod._captcha_get = fake_captcha_get
    mod._captcha_config = fake_config
    mod._billing_request = fake_billing
    result = asyncio.run(mod._claim_one_plan(p, {"plan_id": "p1", "name": "A"}))
    assert result["ok"] is False
    assert "settled_outcome" not in result and "settled" not in result   # 无按日封锁标记


def test_step_claim_settled_keeps_last_claim_and_shows_message(channel_cls):
    """带文案的 settled 标记轮次：pending_claim 显示该文案，last_claim 保持上次成功记录。
    （生产侧 0.1.69 的结算文案已删除，本测试守的是 _step_claim 的标记展示兜底逻辑。）"""
    mod = _module()
    p = _make_provider(channel_cls, password=_make_jwt({"user_id": "u-step"}))

    async def fake_auto(p_):
        return [{"plan_id": "", "plan_name": "", "grants": [], "ok": False,
                 "settled": True, "message": "already claimed: A（3 亿）",
                 "next_at": int(time.time() * 1000) + mod.DAY_RECHECK_MS}]

    mod._auto_claim_plans = fake_auto
    fields = {"last_claim": "11-23 10:00 领取 1 个：A（3 亿）"}
    asyncio.run(mod.ZcodeChannel._step_claim(p, fields))
    assert fields["last_claim"] == "11-23 10:00 领取 1 个：A（3 亿）"
    assert fields["pending_claim"] == "already claimed: A（3 亿）"
    assert fields["_next_run_at"] > int(time.time() * 1000)


def test_step_claim_failure_round_records_zero_success(channel_cls):
    """全失败的轮次（无任何领到）：last_claim 记「领取 0/N：无成功」——真实失败要可见；
    新 plan 的失败原因同时进 pending_claim。"""
    mod = _module()
    p = _make_provider(channel_cls, password=_make_jwt({"user_id": "u-step2"}))

    async def fake_auto(p_):
        return [{"plan_id": "p9", "plan_name": "D", "grants": [], "ok": False,
                 "message": "暂无领取资格", "next_at": int(time.time() * 1000) + 1800000}]

    mod._auto_claim_plans = fake_auto
    fields = {"last_claim": "11-23 10:00 领取 1 个：A"}
    asyncio.run(mod.ZcodeChannel._step_claim(p, fields))
    assert "无成功" in fields["last_claim"]
    assert "D" in fields["pending_claim"]      # 新 plan 的失败原因仍可见


def test_step_claim_all_already_shows_yilingguo(channel_cls):
    """整轮全是 1003 已领过：last_claim 显示「已领过 N 个」（幂等成功可见，不冒充新领）。"""
    mod = _module()
    p = _make_provider(channel_cls, password=_make_jwt({"user_id": "u-step3"}))

    async def fake_auto(p_):
        return [{"plan_id": "p1", "plan_name": "A", "grants": [], "ok": True,
                 "already": True, "message": "该套餐已领取过"}]

    mod._auto_claim_plans = fake_auto
    fields = {}
    asyncio.run(mod.ZcodeChannel._step_claim(p, fields))
    assert "已领过" in fields["last_claim"]


def test_auto_claim_empty_feed_still_rechecks(channel_cls):
    """feed 读到但零活动（upstream inactive）：带 +30min 复查，不写 last_claim/pending。"""
    mod = _module()
    p = _make_provider(channel_cls, password=_make_jwt({"user_id": "u-empty"}))

    async def touch_empty(p_):
        return []

    async def report(p_):
        return None

    async def no_claim(p_, plan):
        raise AssertionError("空 feed 不该 POST claim")

    mod._touch_plans_for = touch_empty
    mod._preview_plans = touch_empty
    mod._report_activation_events = report
    mod._claim_one_plan = no_claim
    out = asyncio.run(mod._auto_claim_plans(p))
    assert len(out) == 1 and out[0].get("inactive") is True
    assert out[0]["next_at"] > int(time.time() * 1000)
    # 不进摘要：pending_claim 清空、last_claim 不动
    fields = {"pending_claim": "旧投放", "last_claim": "11-24 10:00 领取 1 个：A"}
    via_step = [{"plan_id": "", "plan_name": "", "grants": [], "ok": False,
                 "settled": True, "inactive": True, "message": "",
                 "next_at": int(time.time() * 1000) + mod.DAY_RECHECK_MS}]
    async def fake_auto(p_):
        return via_step
    mod._auto_claim_plans = fake_auto
    asyncio.run(mod.ZcodeChannel._step_claim(p, fields))
    assert fields["last_claim"] == "11-24 10:00 领取 1 个：A"
    assert fields["pending_claim"] == ""


# ==================== 官方 provider 配置目录（magpie modelsOf 同源）====================

_CFG_FAKE = {
    "revision": 48,
    "config": {
        "providerConfigRules": {"providerRules": [
            {"providerId": "account:zai-individual-coding-plan", "builtinModelIds": None},
        ]},
        "modelConfigRules": {
            "builtinProviderModelRules": [
                {"providerId": "account:zai-individual-coding-plan", "modelId": "GLM-5.4",
                 "config": {"enabled": True}},
                {"providerId": "account:zai-individual-coding-plan", "modelId": "GLM-5.3",
                 "config": {"enabled": True}},
                {"providerId": "account:zai-individual-coding-plan", "modelId": "GLM-5.3-Flash",
                 "config": {"enabled": True}},
                {"providerId": "account:zai-start-plan", "modelId": "GLM-5.4",
                 "config": {"enabled": True}},
                {"providerId": "account:zai-start-plan", "modelId": "GLM-5.3-Flash",
                 "config": {"enabled": True}},
                {"providerId": "account:zai-individual-coding-plan", "modelId": "GLM-OLD",
                 "config": {"enabled": False}},
            ],
            "modelRules": [
                {"modelMatch": ".*", "config": {"properties": {"contextWindow": 1000000}}},
                {"modelMatch": ".*glm-5\.4.*", "config": {"optionSpecs": {"maxOutputTokens": {"max": 128000},
                                                                          "reasoningLevel": {"values": ["low", "high", "max"]}}}},
            ],
        },
    },
}


def test_plan_models_reads_official_config():
    """官方配置解析：按 plan 取 builtinProviderModelRules，enabled=false 剔除，
    modelRules 正则补上下文/输出/推理档位（magpie modelsOf 同款）。"""
    mod = _module()
    rows = mod._plan_models(_CFG_FAKE, "account:zai-individual-coding-plan")
    ids = [m["id"] for m in rows]
    assert "GLM-5.4" in ids and "GLM-5.3" in ids
    assert "GLM-OLD" not in ids                      # enabled=false 剔除
    flash = next(m for m in rows if m["id"] == "GLM-5.3-Flash")
    assert flash["context"] == 1000000 and flash["output"] == 0
    g54 = next(m for m in rows if m["id"] == "GLM-5.4")
    assert g54["output"] == 128000 and g54["efforts"] == ["low", "high", "max"]
    # start plan 只有自己的规则集（没有 GLM-5.3）
    start_ids = [m["id"] for m in mod._plan_models(_CFG_FAKE, "account:zai-start-plan")]
    assert "GLM-5.3" not in start_ids and "GLM-5.4" in start_ids


def test_plan_id_by_account_kind(channel_cls):
    """plan 选择：纯礼包号 start-plan / coding key 号 individual / 团队席位 team。"""
    mod = _module()
    jwt_p = _make_provider(channel_cls, password=_make_jwt({"user_id": "u"}))
    assert mod._plan_id(jwt_p) == "account:zai-start-plan"
    key_p = _make_provider(channel_cls, password=_make_jwt({"user_id": "u"}))
    key_p.coding_key = "k.s"
    assert mod._plan_id(key_p) == "account:zai-individual-coding-plan"
    team_p = _make_provider(channel_cls, password=_make_jwt({"user_id": "u"}),
                            team_org="org", team_project="proj")
    assert mod._plan_id(team_p) == "account:zai-team-coding-plan"
    bm_p = _make_provider(channel_cls, password=_make_jwt({"user_id": "u"}),
                          login_provider="bigmodel")
    assert mod._plan_id(bm_p) == "account:bigmodel-start-plan"


def test_fetch_models_uses_official_config_catalog(channel_cls):
    """fetch_models 以官方配置目录为准：GLM-5.4 只在配置里，静态表没有也能出。"""
    mod = _module()
    p = _make_provider(channel_cls, password=_make_jwt({"user_id": "u-cfg"}))

    async def fake_cfg(_p):
        return _CFG_FAKE

    async def fake_balance(_p):
        return {"plans": [], "balances": [{"show_name": "GLM-5.4", "remaining_units": 5}]}

    mod._provider_config = fake_cfg
    mod._fetch_balance_data = fake_balance
    out = asyncio.run(mod.ZcodeChannel.fetch_models(p))
    ids = [m["id"] for m in out]
    assert "GLM-5.4" in ids
    g54 = next(m for m in out if m["id"] == "GLM-5.4")
    assert g54.get("context_window_tokens") == 1000000
    assert g54.get("max_output_tokens") == 128000
    # 纯礼包号：目录收窄到 balance 点名的模型（5.3 没点名不出现）
    assert "GLM-5.3" not in ids
    assert "GLM-5.4-Trial" in ids          # live 窗口才有 -Trial


def test_resolve_model_name_uses_known_catalog():
    """小写别名还原官方名：GLM-5.4 这类新模型在目录里见过即可映射。"""
    mod = _module()
    assert mod._resolve_model_name("glm-5.4") == "GLM-5.4"
    assert mod._resolve_model_name("GLM-5.4") == "GLM-5.4"
    assert mod._resolve_model_name("glm-5.3-flash") == "GLM-5.3-Flash"


# ==================== 签到 = 激活上报 + 领当日礼包（magpie auth.checkin 口径）====================

def test_perform_action_checkin_claims_gift_plans(channel_cls):
    """签到动作执行领取链：领到礼包 → _checkin_status=ok，detail 带领取摘要。"""
    mod = _module()
    p = _make_provider(channel_cls, password=_make_jwt({"user_id": "u-ck"}))

    async def fake_report(p_):
        return None

    async def fake_auto(p_):
        return [{"plan_id": "p1", "plan_name": "A", "grants": [], "ok": True,
                 "message": "领取成功"}]

    mod._report_activation_events = fake_report
    mod._auto_claim_plans = fake_auto
    fields = asyncio.run(mod.ZcodeChannel.perform_action(p, "checkin", {"password": p.password}))
    assert fields["_checkin_status"] == "ok"
    assert fields["_checkin_status"] == "ok" and fields["last_claim"].endswith("领取 1 个：A")


def test_perform_action_checkin_settled_is_pending_with_recheck(channel_cls):
    """只有 settled 复查标记、没有实际领取 → 当日待补领，保留补跑链。"""
    mod = _module()
    p = _make_provider(channel_cls, password=_make_jwt({"user_id": "u-ck2"}))

    async def fake_report(p_):
        return None

    async def fake_auto(p_):
        return [{"plan_id": "", "plan_name": "", "grants": [], "ok": False,
                 "settled": True, "message": "already claimed: A（3 亿）",
                 "next_at": int(time.time() * 1000) + mod.DAY_RECHECK_MS}]

    mod._report_activation_events = fake_report
    mod._auto_claim_plans = fake_auto
    fields = asyncio.run(mod.ZcodeChannel.perform_action(p, "checkin", {"password": p.password}))
    assert fields["_checkin_status"] == "skipped"
    assert fields["last_checkin_status"].endswith("|pending")
    assert "继续补领" in fields["_checkin_detail"]
    assert fields["_next_run_at"] > int(time.time() * 1000)   # 复查链由签到动作驱动


def test_refresh_auth_claims_once(channel_cls):
    """refresh_auth：签到(claim=False) → 额度 → 领取，领取链整轮只跑一次。"""
    mod = _module()
    p = _make_provider(channel_cls, password=_make_jwt({"user_id": "u-refresh"}))
    claim_calls = []

    async def fake_report(p_):
        return None

    async def fake_balance(p_):
        return {"plans": [{"name": "CodingPlan Pro", "status": "active"}],
                "balances": [{"show_name": "GLM-5.3", "remaining_units": 100}]}

    async def fake_auto(p_):
        claim_calls.append(1)
        return [{"plan_id": "p1", "plan_name": "A", "grants": [], "ok": True,
                 "message": "领取成功"}]

    mod._report_activation_events = fake_report
    mod._fetch_balance_data = fake_balance
    mod._auto_claim_plans = fake_auto
    fields = asyncio.run(mod.ZcodeChannel.refresh_auth(p, {"password": p.password, "credential_mode": "jwt"}))
    assert len(claim_calls) == 1, "refresh_auth 全刷链路里领取只跑一次"
    assert fields["plan_name"] == "CodingPlan Pro ‖ A"


# ==================== 2026-12-12 增量（magpie 0.1.80 → 0.1.82）====================

def test_reply_says_takes_upstream_words(channel_cls):
    """0.1.82 ``replySays``：信封没 ``msg`` 时，别只剩一句状态码。

    顺序对齐上游 ``[message, error_msg, error?.message ?? error?.msg]``：取第一个非空字符串。
    注意 error 对象里 ``message`` 为空串也算「有值」（JS 的 ``??`` 只跳 null/undefined），
    所以不会退到 ``msg``——照抄这个细节，别顺手写成 ``or``。
    """
    mod = _module()
    assert mod._reply_says({"message": "M"}, "ignored") == "M"
    assert mod._reply_says({"error_msg": "E"}, "ignored") == "E"
    assert mod._reply_says({"error": {"message": "EM"}}, "ignored") == "EM"
    assert mod._reply_says({"error": {"msg": "ES"}}, "ignored") == "ES"
    assert mod._reply_says({"error": "ESTR"}, "ignored") == "ESTR"
    # message 优先于 error_msg / error（上游同序）
    assert mod._reply_says({"message": "M", "error_msg": "E", "error": {"message": "X"}}, "ignored") == "M"
    # error.message 是空串 → 不再退回 error.msg，也不退回正文（上游 find 会跳过空串）
    assert mod._reply_says({"error": {"message": "", "msg": "ES"}}, "正文") == ""
    # 解析出的是对象但没有这些字段：不退回正文
    assert mod._reply_says({"code": 500, "logid": "x"}, "正文") == ""


def test_reply_says_strips_html_and_caps_at_200(channel_cls):
    """0.1.82：非 JSON 正文取开头；HTML 先剥 script/style 整块再剥标签，空白折叠，超 200 加 …。"""
    mod = _module()
    html = ("<html><head><style>.a{color:red}</style><script>var x=1;</script></head>"
            "<body>\n\n  <h1>Aliyun</h1>\n  <p>unusual   activity</p>\n</body></html>")
    said = mod._reply_says(None, html)
    assert said == "Aliyun unusual activity", said
    assert "<" not in said and "var x" not in said and "color:red" not in said
    # 纯文本照样折叠空白
    assert mod._reply_says(None, "  a\n\n  b  ") == "a b"
    # 200 字封顶 + 省略号
    long = mod._reply_says(None, "x" * 250)
    assert len(long) == 201 and long.endswith("…") and long[:200] == "x" * 200
    # 空正文 → 空串（调用方据此只留状态码）
    assert mod._reply_says(None, "   ") == ""
    assert mod._reply_says(None, None) == ""


def test_biz_call_error_carries_upstream_words(channel_cls):
    """0.1.82：``_biz_call`` 的 HTTP 失败/业务码失败都要带上游原话（HTML 剥标签）。"""
    mod = _module()
    p = _make_provider(channel_cls, password="ak")

    def _session(status, text):
        class _Resp:
            def __init__(self):
                self.status = status

            async def text(self):
                return text

        class _Ctx:
            async def __aenter__(self):
                return _Resp()

            async def __aexit__(self, *a):
                return False

        class _Sess:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            def request(self, *a, **kw):
                return _Ctx()

        return lambda _p: _Sess()

    orig = mod._billing_session
    try:
        mod._billing_session = _session(
            403, "<html><body>  <b>请求地址不允许访问</b>  </body></html>")
        with pytest.raises(HTTPException) as ei:
            asyncio.run(mod._biz_call(p, "GET", "https://x/y", "a"))
        detail = str(ei.value.detail)
        assert detail == "业务 API HTTP 403: 请求地址不允许访问", detail

        # 业务码失败且没有 msg：不能打出字面 None
        mod._billing_session = _session(200, '{"code":500,"message":"系统繁忙"}')
        with pytest.raises(HTTPException) as ei:
            asyncio.run(mod._biz_call(p, "GET", "https://x/y", "a"))
        assert str(ei.value.detail) == "业务 API code=500: 系统繁忙"
        assert "None" not in str(ei.value.detail)
    finally:
        mod._billing_session = orig


def test_billing_request_auth_error_carries_upstream_words(channel_cls):
    """0.1.82：``_billing_request`` 的 401/403 原来只有状态码（签到卡片只剩它），现在带原话。"""
    mod = _module()
    p = _make_provider(channel_cls, password=_make_jwt({"sub": "u"}))
    body = '{"code":0,"msg":"","message":"请求地址不允许访问"}'

    class _Resp:
        status = 403

        async def text(self):
            return body

    class _Ctx:
        async def __aenter__(self):
            return _Resp()

        async def __aexit__(self, *a):
            return False

    class _Sess:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        def request(self, *a, **kw):
            return _Ctx()

    orig = mod._billing_session
    mod._billing_session = lambda _p: _Sess()
    try:
        with pytest.raises(HTTPException) as ei:
            asyncio.run(mod._billing_request(p, "POST", "/billing/claim", headers={}, json={}))
        assert str(ei.value.detail) == "billing 鉴权失败 HTTP 403: 请求地址不允许访问"
    finally:
        mod._billing_session = orig


def test_stream_gift_refused_envelope_falls_back_to_coding(channel_cls):
    """0.1.81：双池账号 free-first 礼包侧回 200 空信封 → 旁置该模型 60s，本请求内改走 coding。

    对齐上游 ``restModel(false) + replayOnPlan``：礼包不是用户选的，别把整单判成版本问题；
    同时**不能**写 ``_GIFT_BLOCKED``（那是 -Trial 的拉黑表，会让明选的 -Trial 也被挡）。
    """
    mod = _module()
    ns = channel_cls._spec_hooks["stream_chat"].__globals__
    _reset_gift_state(ns)
    urls = []

    async def fake_stream(_p, url, headers, _body, _kwargs):
        urls.append(url)
        if "zcode-plan" in url:
            yield '{"code":0,"msg":"","logid":"abc"}'
            return
        yield _sse_line({"type": "message_start", "message": {"id": "m", "usage": {"input_tokens": 1}}})
        yield _sse_line({"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 1}})
        yield _sse_line({"type": "message_stop"})

    p = _make_provider(channel_cls, password=_make_jwt({"sub": "u"}), coding_key="ck.secret")
    orig = ns["_stream_messages_request"]
    ns["_stream_messages_request"] = fake_stream
    try:
        frames = [f for f in asyncio.run(_collect(channel_cls, p, {"model": "glm-5.3",
                                                                   "messages": [{"role": "user", "content": "hi"}]}))
                  if isinstance(f, dict)]
        assert len(urls) == 2, urls
        assert "/zcode-plan/" in urls[0] and "/api/anthropic" in urls[1]
        assert any(f.get("done") for f in frames), "重放后应拿到正常回复"
        assert "glm-5.3" in ns["_GIFT_ROUTE_BLOCKED"], "free-first 要旁置该模型 60s"
        assert not ns["_GIFT_BLOCKED"], "旁置不是拉黑：-Trial 明选仍要问 ZCode"
    finally:
        ns["_stream_messages_request"] = orig
        _reset_gift_state(ns)


def test_stream_trial_refused_envelope_is_400_without_blocking(channel_cls):
    """0.1.81：-Trial 明选礼包回 200 空信封 → 400 版本拒绝，且不拉黑模型（forcedGift 语义）。"""
    mod = _module()
    ns = channel_cls._spec_hooks["stream_chat"].__globals__
    _reset_gift_state(ns)
    urls = []

    async def fake_stream(_p, url, headers, _body, _kwargs):
        urls.append(url)
        yield '{"code":0,"msg":"","logid":"abc"}'

    async def fake_names(_p, _model):
        return ["GLM-5.3"]

    p = _make_provider(channel_cls, password=_make_jwt({"sub": "u"}), coding_key="ck.secret")
    orig_stream, orig_names = ns["_stream_messages_request"], ns["_gift_names_known"]
    ns["_stream_messages_request"], ns["_gift_names_known"] = fake_stream, fake_names
    try:
        with pytest.raises(HTTPException) as ei:
            asyncio.run(_collect(channel_cls, p, {"model": "glm-5.3-trial",
                                                  "messages": [{"role": "user", "content": "hi"}]},
                                 model_id="glm-5.3-trial"))
        assert ei.value.status_code == 400
        assert "空信封" in str(ei.value.detail)
        assert len(urls) == 1, "明选的 -Trial 不重放到 coding"
        assert not ns["_GIFT_ROUTE_BLOCKED"] and not ns["_GIFT_BLOCKED"], "不旁置也不拉黑"
    finally:
        ns["_stream_messages_request"], ns["_gift_names_known"] = orig_stream, orig_names
        _reset_gift_state(ns)


def test_non_stream_gift_refused_envelope_falls_back_to_coding(channel_cls):
    """0.1.81（非流式同款）：礼包侧 200 空信封 → 旁置该模型 60s，本请求内改走 coding。"""
    mod = _module()
    ns = channel_cls._spec_hooks["non_stream_chat"].__globals__
    _reset_gift_state(ns)
    urls = []
    ok_body = {"id": "m2", "model": "GLM-5.3", "stop_reason": "end_turn",
               "content": [{"type": "text", "text": "hi"}],
               "usage": {"input_tokens": 1, "output_tokens": 1}}

    async def fake_post(_p, url, headers, body, kwargs):
        urls.append(url)
        if "zcode-plan" in url:
            return 200, '{"code":0,"msg":"","logid":"x"}'
        return 200, json.dumps(ok_body)

    p = _make_provider(channel_cls, password=_make_jwt({"sub": "u"}), coding_key="ck.secret")
    orig = ns["_post_messages_request"]
    ns["_post_messages_request"] = fake_post
    try:
        resp = asyncio.run(channel_cls._do_non_stream_chat(
            p, "glm-5.3", [], _raw_anthropic_body={"model": "glm-5.3",
                                                   "messages": [{"role": "user", "content": "hi"}]}))
        assert resp["choices"][0]["message"]["content"] == "hi"
        assert len(urls) == 2, urls
        assert "/zcode-plan/" in urls[0] and "/api/anthropic" in urls[1]
        assert "glm-5.3" in ns["_GIFT_ROUTE_BLOCKED"]
        assert not ns["_GIFT_BLOCKED"]
    finally:
        ns["_post_messages_request"] = orig
        _reset_gift_state(ns)


def test_non_stream_trial_refused_envelope_is_400_without_blocking(channel_cls):
    """0.1.81（非流式）：-Trial 明选礼包 200 空信封 → 400，不写任何拉黑表。"""
    mod = _module()
    ns = channel_cls._spec_hooks["non_stream_chat"].__globals__
    _reset_gift_state(ns)
    urls = []

    async def fake_post(_p, url, headers, body, kwargs):
        urls.append(url)
        return 200, '{"code":0,"msg":"","logid":"x"}'

    async def fake_names(_p, _model):
        return ["GLM-5.3"]

    p = _make_provider(channel_cls, password=_make_jwt({"sub": "u"}), coding_key="ck.secret")
    orig_post, orig_names = ns["_post_messages_request"], ns["_gift_names_known"]
    ns["_post_messages_request"], ns["_gift_names_known"] = fake_post, fake_names
    try:
        with pytest.raises(HTTPException) as ei:
            asyncio.run(channel_cls._do_non_stream_chat(
                p, "glm-5.3-trial", [], _raw_anthropic_body={"model": "glm-5.3-trial",
                                                            "messages": [{"role": "user", "content": "hi"}]}))
        assert ei.value.status_code == 400
        assert len(urls) == 1
        assert not ns["_GIFT_ROUTE_BLOCKED"] and not ns["_GIFT_BLOCKED"]
    finally:
        ns["_post_messages_request"], ns["_gift_names_known"] = orig_post, orig_names
        _reset_gift_state(ns)


def test_computer_rejects_incoherent_os_version(channel_cls):
    """平台与 OS 号段矛盾（linux + 25.6.0）的档案一律判非法，不发给上游。

    2026-12-13 现网实锤：ch-39 的身份头是 X-Platform linux-x64 配
    X-Os-Version 25.6.0（Darwin 号段）——真机绝不会这样。
    """
    mod = _module()

    class P:
        pass

    p = P()
    p.fp_platform = "linux"
    p.fp_arch = "x64"
    p.fp_os_version = "25.6.0"
    p.fp_language = "en-US"
    p.fp_timezone = "Asia/Shanghai"
    assert mod._computer(p) is None  # linux 配 Darwin 号段 = 矛盾

    p.fp_os_version = "6.8.0-1014-aws"
    assert mod._computer(p) is not None  # Linux 内核号段自洽

    p.fp_platform = "darwin"
    p.fp_arch = "arm64"
    p.fp_os_version = "25.6.0"
    assert mod._computer(p) is not None  # darwin 配 25.x 自洽

    p.fp_platform = "win32"
    p.fp_os_version = "25.6.0"
    assert mod._computer(p) is None  # win32 只有 6.x / 10.x
    p.fp_os_version = "10.0.26200"
    assert mod._computer(p) is not None
