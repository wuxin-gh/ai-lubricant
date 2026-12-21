"""AutoClaw spec（specs/channels/autoclaw.py）的翻译契约。

spec 协议来源：magpie 社区插件 @magpie-community/opencode-autoclaw-auth v0.2.14
（官方桌面客户端直连形态）。本测试覆盖：

1. spec 能被 code_loader 加载（普通类 + 可识别钩子）；
2. 会话体整形（身份行改写 / 系统首句前缀 / max_tokens 删除 / 历史轮清洗）；
3. 官方客户端指纹头（global 2.0.3 / cn 2.1.0）；
4. 直连聊天：URL、双 host 回退、原生 tools 透传、错误分诊（配额/封禁/406）；
5. token 刷新（JWT exp / agent-refresh 回退 / 单飞）；
6. 登录：短信、本地 OAuth 服务器、凭证补投；
7. 模型目录、签到、积分。

specs/ 可能不存在（使用者自持），文件缺失时整个模块跳过。
"""
import asyncio
import base64
import json
import socket
import time
from pathlib import Path

import pytest
from fastapi import HTTPException

from providers.code_loader import load_code_provider_class, invalidate_cache

_SPEC_PATH = Path(__file__).resolve().parent.parent / "specs" / "channels" / "autoclaw.py"

if not _SPEC_PATH.exists():
    pytest.skip("specs/channels/autoclaw.py 不存在（使用者自持）", allow_module_level=True)

_SOURCE = _SPEC_PATH.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def channel_cls():
    cls = load_code_provider_class("autoclaw-test", _SOURCE)
    yield cls
    invalidate_cache("autoclaw-test")


@pytest.fixture(autouse=True)
def _isolate_refresh_state(channel_cls):
    """单飞与刷新冷却缓存按用例隔离（表在 providers.singleflight / spec 模块级存活）。"""
    from providers import singleflight as _sf
    _sf._INFLIGHT.clear()
    cache = _namespace(channel_cls).get("_REFRESH_CACHE")
    if cache is not None:
        cache.clear()
    yield
    _sf._INFLIGHT.clear()
    if cache is not None:
        cache.clear()


def _make_provider(channel_cls, *, password: str = "", **extra):
    return channel_cls(username="test", password=password, _api_key=password, **extra)


def _module():
    import importlib.util
    spec = importlib.util.spec_from_file_location("autoclaw_spec_module", _SPEC_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _run(coro):
    return asyncio.run(coro)


def _namespace(channel_cls):
    """钩子共享的 exec 命名空间（模块级 helper 都在里面）。"""
    return channel_cls._spec_hooks["stream_chat"].__globals__


def _patch_namespace(channel_cls, **overrides):
    ns = _namespace(channel_cls)
    for name, fn in overrides.items():
        ns[name] = fn


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _jwt(fields: dict) -> str:
    part = base64.urlsafe_b64encode(json.dumps(fields).encode()).decode().rstrip("=")
    return "eyJhbGciOiJIUzI1NiJ9." + part + ".sig"


def _ready_provider(channel_cls, *, region="global", password="Bearer at-1"):
    p = _make_provider(channel_cls, password=password)
    p.region = region
    p.expires_at = str(int(time.time()) + 7200)   # token 新鲜，不触发 refresh
    p.refresh_token = "rt-1"
    p.device_id = "dev-1"
    return p


def _collect_stream(channel_cls, p, model="zai_auto", messages=None, **kw):
    out = []

    async def _run_it():
        async for f in channel_cls._spec_hooks["stream_chat"](
                p, model, messages or [{"role": "user", "content": "hi"}], **kw):
            out.append(f)

    asyncio.run(_run_it())
    return out


_SSE_OK = (
    'data: {"id":"c1","choices":[{"index":0,"delta":{"content":"he"},"finish_reason":null}]}\n\n'
    'data: {"id":"c1","choices":[{"index":0,"delta":{"content":"llo"},"finish_reason":null}]}\n\n'
    'data: {"id":"c1","choices":[{"index":0,"delta":{},"finish_reason":"stop"}],'
    '"usage":{"prompt_tokens":5,"completion_tokens":2,"total_tokens":7}}\n\n'
    "data: [DONE]\n\n"
)


# ==================== 加载与声明 ====================

def test_spec_loads_with_expected_hooks(channel_cls):
    hooks = channel_cls._spec_hooks
    assert {
        "account_schema", "is_init", "init_auth", "check_auth", "health_check",
        "refresh_token", "refresh_auth", "perform_action", "fetch_models", "stream_chat",
        "begin_device_flow", "poll_device_flow", "handle_loopback_callback",
        "begin_step_auth", "submit_step_auth",
    }.issubset(hooks)


def test_class_flags(channel_cls):
    assert channel_cls.SUPPORTS_MULTI_MESSAGES is True
    assert channel_cls.SUPPORTS_TOKEN_AUTO_REFRESH is True
    assert channel_cls.SCHEDULED_REFRESH is True
    # 聊天要带官方客户端指纹，不能套 opencode 那套伪装头。
    assert channel_cls.APPLY_CLIENT_PRESET is False
    # userapi 基址按 region 官方域名兜底，渠道地址可留空。
    assert channel_cls.REQUIRES_BASE_URL is False


def test_account_schema_declares_device_code_loopback(channel_cls):
    schema = channel_cls.account_schema()
    assert schema["provider_name"] == "autoclaw-test"
    assert {"device_code", "steps"} <= set(schema["add_methods"])
    # 登录方式选择走步骤认证（新增「网页滑块登录」方式）；device_code 保留兼容
    assert schema["auth_start"]["mode"] == "steps"
    assert schema["auth_start"]["completion"] == "loopback"
    keys = {f["key"] for f in schema["fields"]}
    # 区域已上移到渠道配置变量（加账号时不再选）；账号字段只剩凭据与状态。
    assert {"password", "refresh_token", "phone", "device_id", "quota_text"} <= keys
    assert "region" not in keys
    # 沙箱字段已退役
    assert not ({"sandbox_id", "sandbox_endpoint", "sandbox_end_ts"} & keys)


def test_account_fields_cover_runtime_state(channel_cls):
    fields = set(channel_cls.ACCOUNT_FIELDS)
    assert {"refresh_token", "expires_at", "device_id", "region", "quota_text",
            "last_checkin", "last_checkin_status"} <= fields
    assert not ({"sandbox_id", "sandbox_endpoint"} & fields)


def test_region_is_channel_level_not_account_field(channel_cls):
    """区域是渠道配置变量（channel_config），账号字段里不再出现——加账号时无需再选。"""
    fields = channel_cls.account_schema()["fields"]
    assert "region" not in {f["key"] for f in fields}
    cfgs = {c["key"]: c for c in channel_cls.account_schema().get("channel_config") or []}
    assert "region" in cfgs
    entry = cfgs["region"]
    assert entry["type"] == "select"
    assert entry["default"] == "global"
    assert {o["value"] for o in entry["options"]} == {"cn", "global"}
    assert isinstance(entry["label"], dict) and {"zh", "en"} <= set(entry["label"])


def _stub_channel(name="autoclaw-test", **raw):
    """真 ``Channel`` 对象（嵌套 channel_config 按框架现行落库形态给）。

    ⚠️ 渠道配置变量存在嵌套的 ``channel_config`` 对象里（admin PUT custom 落
    cfg["channel_config"]，不展平到顶层）；spec 的 _channel_value 必须能读到它。
    """
    from channel import Channel
    return Channel(name, raw)


def test_region_reads_nested_channel_config(channel_cls):
    """渠道配置变量走嵌套 channel_config 也要读到（框架就是这么落库的）。"""
    g = _namespace(channel_cls)
    p = _make_provider(channel_cls, password="Bearer at")
    p._channel = _stub_channel(channel_config={"region": "global"})
    assert g["_region"](p) == "global"
    p._channel = _stub_channel(channel_config={"region": "cn"})
    assert g["_region"](p) == "cn"
    # 扁平顶层键同样认（历史形态）
    p._channel = _stub_channel(region="global")
    assert g["_region"](p) == "global"


def test_region_channel_wins_over_account_field(channel_cls):
    """优先级：渠道变量 > 账号字段 > DEFAULT_REGION（一渠道一站，渠道说了算）。"""
    g = _namespace(channel_cls)
    p = _make_provider(channel_cls, password="Bearer at")
    # 渠道选 global，账号旧字段残留 cn → 渠道赢
    p._channel = _stub_channel(channel_config={"region": "global"})
    p.region = "cn"
    assert g["_region"](p) == "global"
    # 渠道没配 → 账号字段兜底（存量账号 / 池外实例）
    p._channel = None
    assert g["_region"](p) == "cn"
    # 都没有 → DEFAULT_REGION（与 channel_config 默认一致）
    p.region = ""
    assert g["_region"](p) == g["DEFAULT_REGION"] == "global"


def test_region_channel_drives_endpoints(channel_cls):
    """渠道变量选 global → 聊天/userapi 全走海外域名（账号没填 region 也生效）。"""
    p = _make_provider(channel_cls, password="Bearer at-1")
    p._channel = _stub_channel(channel_config={"region": "global"})
    p.region = ""
    p.expires_at = str(int(time.time()) + 7200)
    sent = {}
    _fake_sse(p, record=sent)
    _collect_stream(channel_cls, p)
    assert sent["url"].startswith("https://autoglm-api.autoglm.ai/")
    assert sent["headers"]["X-Channel"] == "official"


def test_account_schema_declares_actions(channel_cls):
    actions = {a["id"]: a for a in channel_cls.account_schema()["account_actions"]}
    assert {"checkin", "sync_quota"} <= set(actions)
    assert actions["checkin"]["manual"] is True
    assert actions["sync_quota"]["display"]["value_field"] == "quota_text"


def test_step_auth_lists_login_methods(channel_cls):
    """海外区第一步**直接进内联滑块**（z.ai 默认，不再先选方式）；大陆区仍列方式。

    2026-11-08 定版：global 只剩 z.ai 一种现行可用方式，选择项对运营是噪音——
    begin_step_auth 直接返回 web_captcha 步（等价于选了 web_zai）。Google / 粘贴
    凭证仍可经设备码兼容入口或补投分支走。
    """
    # global 渠道：第一步即滑块步，无 method 选择
    p = _make_provider(channel_cls, password="")
    p._channel = _stub_channel(channel_config={"region": "global"})
    step = _run(channel_cls._spec_hooks["begin_step_auth"](p))
    fields = {f["key"] for f in step["step"]["fields"]}
    assert "region" not in fields
    assert "method" not in fields
    assert step["step"]["id"] == "web_captcha"
    assert {f["key"] for f in step["step"]["fields"]} == {"captcha_receipt"}
    assert step["step_state"].get("vendor") == "zai"
    assert step["step_state"].get("method") == "web_zai"
    # cn 渠道：短信验证码 / 粘贴凭证（手机号字段按选择显隐）
    p._channel = _stub_channel(channel_config={"region": "cn"})
    step = _run(channel_cls._spec_hooks["begin_step_auth"](p))
    fields = {f["key"] for f in step["step"]["fields"]}
    assert "region" not in fields
    method = next(f for f in step["step"]["fields"] if f["key"] == "method")
    assert {o["value"] for o in method["options"]} == {"sms", "credential"}
    phone = next(f for f in step["step"]["fields"] if f["key"] == "phone")
    assert phone["visible_when"] == "values.method == 'sms'"


def test_submit_step_auth_web_method_returns_inline_captcha(channel_cls):
    """选「网页登录」→ 返回**带内联滑块字段**的步骤（type=captcha，不开新窗口）。"""
    async def fake_userapi(p, method, path, *, json_body=None, params=None, base="",
                           headers=None, timeout=None):
        if path.endswith("oauth-captcha-config"):
            return {"enabled": True, "region": "ga", "prefix": "sq51tr", "scene_id": "18vhnjxl"}
        return {}

    _patch_namespace(channel_cls, _userapi_json=fake_userapi)
    p = _make_provider(channel_cls, password="")
    p._channel = _stub_channel(channel_config={"region": "global"})
    result = _run(channel_cls._spec_hooks["submit_step_auth"](
        p, "entry", {"method": "web_zai"}, {}))
    assert result["status"] == "next"
    step = result["step"]
    assert step["id"] == "web_captcha"
    assert not step.get("auth_url")          # 不打开任何页面
    # 内联滑块字段：type=captcha + scene 配置（scene_id 透传上游）
    fields = step["fields"]
    assert len(fields) == 1 and fields[0]["type"] == "captcha"
    assert fields[0]["key"] == "captcha_receipt"
    assert fields[0]["captcha_scene"]["scene_id"] == "18vhnjxl"
    assert fields[0]["captcha_scene"]["region"] == "ga"
    assert result["step_state"]["vendor"] == "zai"


def test_submit_step_auth_web_captcha_exchanges_authorize_url(channel_cls):
    """第二步：拿到滑块回执 → 带回执换授权页 → 返回「粘回调 URL」等待步。

    navigate_uri 固定白名单形态 http://localhost:18432/auth/callback-<vendor>
    （2026-11-08 实测平台自身端口被上游「Redirect URI not registered」拒）；
    回调页打不开 → 用户把地址栏 URL 粘回第三步（handle_loopback_callback 认领）。
    """
    g = _namespace(channel_cls)
    calls = []

    async def fake_userapi(p, method, path, *, json_body=None, params=None, base="",
                           headers=None, timeout=None):
        calls.append({"path": path, "body": json_body})
        if path.endswith("oauth-url"):
            return {"oauth_url": "https://accounts.google.com/o/oauth2/v2/auth?state=HANDED-1"}
        return {}

    _patch_namespace(channel_cls, _userapi_json=fake_userapi)
    p = _make_provider(channel_cls, password="")
    result = _run(channel_cls._spec_hooks["submit_step_auth"](
        p, "web_captcha", {"captcha_receipt": "RECEIPT-1"}, {"vendor": "zai"}))
    assert result["status"] == "next"
    oauth_call = next(c for c in calls if c["path"].endswith("oauth-url"))
    assert oauth_call["body"]["ali_captcha_verify_param"] == "RECEIPT-1"
    assert oauth_call["body"]["navigate_uri"] == "http://localhost:18432/auth/callback-zai"
    step = result["step"]
    assert step["id"] == "oauth_authorize"
    assert step["auth_url"].startswith("https://accounts.google.com/")
    assert "国内站" in step["description"]            # z.ai 地域弹窗提示（点否留国际站）
    cb_field = next(f for f in step["fields"] if f["key"] == "callback_url")
    assert cb_field["type"] == "textarea"
    st_state = result["step_state"]
    assert st_state["expected_state"] == "HANDED-1"
    assert st_state["vendor"] == "zai"
    assert st_state["navigate_uri"] == "http://localhost:18432/auth/callback-zai"
    # 第三步：面板内粘回调 URL → submit_step_auth（oauth_authorize 分支）换 token
    calls.clear()

    async def fake_userapi2(pp, m, path, **kw):
        calls.append(path)
        if path.endswith("user-profile"):
            return {"user_name": "zai-user"}
        if "wallets" in path:
            return {"total_balance": 500}
        return {"access_token": _fake_token(device_id="dev-z"),
                "refresh_token": "rt-z", "user_id": "U-z"}

    _patch_namespace(channel_cls, _userapi_json=fake_userapi2)
    p2 = _make_provider(channel_cls, password="")
    done = _run(channel_cls._spec_hooks["submit_step_auth"](
        p2, "oauth_authorize",
        {"callback_url": "http://localhost:18432/auth/callback-zai?code=CODE-1&state=HANDED-1"},
        st_state))
    assert done["status"] == "authorized"
    assert done["account_data"]["refresh_token"] == "rt-z"
    assert calls[0].endswith("zai-oauth-login")


def test_submit_step_auth_oauth_authorize_no_code_hint(channel_cls):
    """回调里没有 code（z.ai 统一账号提示页）→ 给可行动的错误提示。"""
    p = _make_provider(channel_cls, password="")
    result = _run(channel_cls._spec_hooks["submit_step_auth"](
        p, "oauth_authorize",
        {"callback_url": "https://chat.z.ai/upgrade?plan=unified"},
        {"vendor": "zai", "device_id": "d", "navigate_uri": "http://localhost:18432/auth/callback-zai",
         "expected_state": "S1"}))
    assert result["status"] == "error"
    assert "autoclaw.z.ai" in result["error"]


def test_submit_step_auth_web_captcha_requires_receipt(channel_cls):
    """没拖滑块就点下一步 → 明确报错，不打上游。"""
    p = _make_provider(channel_cls, password="")
    result = _run(channel_cls._spec_hooks["submit_step_auth"](
        p, "web_captcha", {"captcha_receipt": ""}, {"vendor": "google"}))
    assert result["status"] == "error"
    assert "安全验证" in result["error"]


def test_submit_step_auth_dispatches_credential_method(channel_cls):
    """选「粘贴凭证」→ 等待步（补投框粘凭证 JSON），无 auth_url。"""
    p = _make_provider(channel_cls, password="")
    p._channel = _stub_channel(channel_config={"region": "global"})
    result = _run(channel_cls._spec_hooks["submit_step_auth"](
        p, "entry", {"method": "credential"}, {}))
    assert result["status"] == "next"
    assert result["step_state"]["poll_params"]["login"] == "credential"
    assert result["replay_label"] == "提交凭证"
    assert not result["step"]["auth_url"]


def test_submit_step_auth_sms_requires_phone(channel_cls):
    """cn 渠道选短信但没填手机号 → 明确报错。"""
    p = _make_provider(channel_cls, password="")
    p._channel = _stub_channel(channel_config={"region": "cn"})
    result = _run(channel_cls._spec_hooks["submit_step_auth"](
        p, "entry", {"method": "sms", "phone": ""}, {}))
    assert result["status"] == "error"
    assert "手机号" in result["error"]


# ==================== 纯函数：身份行 / 会话体整形 ====================

def test_unflag_identity_lines(channel_cls):
    g = _namespace(channel_cls)
    cases = {
        "You are Claude Code, a CLI.": "You are the Claude Code CLI",
        "You are a Claude agent, built on Anthropic's Claude Agent SDK.": "You are a coding assistant.",
        "Claude Agent SDK": "the agent framework",
        "You are Codex": "You are the Codex agent",
        "You are opencode": "You are the opencode agent",
        "You are Cursor": "You are the Cursor agent",
        "You are Qwen Code": "You are the Qwen Code agent",
        "You are ZCode": "You are the ZCode agent",
        "This conversation is powered by GLM-5.3":
            "This conversation is powered by the GLM-5.3 model",
        "You are CodeBuddy Code": "You are the CodeBuddy Code CLI",
        "You are Hermes Agent": "You are the agent Hermes",
        "You are Gemini CLI": "You are the Gemini CLI agent",
        "You are goose": "You are the goose agent",
    }
    for raw, needle in cases.items():
        assert needle in g["_unflag_text"](raw), raw
    assert g["_unflag_text"]("You are AutoClaw.") == "You are AutoClaw."


def test_unflag_identity_lines_0216(channel_cls):
    """magpie 0.2.16 的两条新改写行（11-03~11-05 十份 406 dump 的实证形态）。"""
    g = _namespace(channel_cls)
    # 子代理开头："You are an agent for Claude Code, …" → 补 the + CLI
    assert g["_unflag_text"]("You are an agent for Claude Code, an expert") == \
        "You are an agent for the Claude Code CLI, an expert"
    # (?! CLI)：已经带 CLI 的行不再吃第二次改写
    assert g["_unflag_text"]("an agent for the Claude Code CLI") == \
        "an agent for the Claude Code CLI"
    # Fable harness："You are powered by the model glm-5.3-flash[1m]." → GLM 化 + 档位括号一起去掉
    out = g["_unflag_text"]("You are powered by the model glm-5.3-flash[1m].")
    assert "the model GLM" not in out and "the GLM-5.3-flash model" in out and "[1m]" not in out
    # 带冠词 the 的形态同样命中
    assert "the GLM-5.3 model" in g["_unflag_text"]("powered by the model GLM-5.3")
    # 裸模型名（不带 GLM）不动
    assert g["_unflag_text"]("powered by the model 4.6-turbo") == "powered by the model 4.6-turbo"

def test_unflag_trae_cn_and_dsh_glm_lines(channel_cls):
    """0.2.31 / #1703 与 0.2.37 / #1867 的两条新身份行形态。"""
    g = _namespace(channel_cls)
    # Trae CN 3.4.25：产品名随句式一起换掉（"in the Trae app"），只碰这一行
    out = g["_unflag_text"](
        "You are an interactive agent in TraeCode that helps the USER with "
        "software engineering tasks.")
    assert out == ("You are an interactive agent in the Trae app that helps the USER with "
                   "software engineering tasks.")
    assert g["_unflag_text"]("You are an interactive agent in TraeCodeX.") == \
        "You are an interactive agent in TraeCodeX."
    # dsh 的 coding-agent 行：裸 GLM id 不指模型；带 provider 前缀的原样
    assert g["_unflag_text"]("You are a coding agent powered by the glm-5.4 model.") == \
        "You are a coding agent powered by a local model."
    assert g["_unflag_text"]("You are a coding agent powered by the GLM-5.4 model.") == \
        "You are a coding agent powered by a local model."
    kept = "You are a coding agent powered by the zcode/GLM-5.4 model."
    assert g["_unflag_text"](kept) == kept
    # 用户消息里的这两句从不改（只动 system/developer）
    msgs = [{"role": "system", "content": "hello"},
            {"role": "user", "content": "You are a coding agent powered by the glm-5.4 model."}]
    g["_unflag_messages"](msgs)
    assert msgs[1]["content"] == "You are a coding agent powered by the glm-5.4 model."


def test_unflag_only_touches_system_roles(channel_cls):
    g = _namespace(channel_cls)
    messages = [
        {"role": "system", "content": "You are Claude Code"},
        {"role": "user", "content": "You are Claude Code"},
    ]
    g["_unflag_messages"](messages)
    assert messages[0]["content"] == "You are the Claude Code CLI"
    assert messages[1]["content"] == "You are Claude Code"


def test_tidy_messages(channel_cls):
    g = _namespace(channel_cls)
    payload = {
        "messages": [
            {"role": "assistant", "content": None, "reasoning_content": "thinking",
             "tool_calls": [{"function": {"name": "go", "arguments": {"a": 1}}}]},
            {"role": "tool", "content": [{"type": "text", "text": "ok"}]},
        ],
        "tools": [],
        "tool_choice": "auto",
        "max_tokens": 99,
    }
    g["_tidy_messages"](payload)
    m0 = payload["messages"][0]
    assert m0["content"] == ""
    assert "reasoning_content" not in m0
    assert m0["tool_calls"][0]["function"]["arguments"] == '{"a": 1}'
    assert "tools" not in payload and "tool_choice" not in payload
    # max_tokens 在 _build_chat_body 里删；_tidy_messages 不动它
    assert payload["max_tokens"] == 99


def test_inject_system_prompt_global_merges_existing(channel_cls):
    g = _namespace(channel_cls)
    payload = {"messages": [
        {"role": "user", "content": "hi"},
        {"role": "system", "content": "custom"},
    ]}
    g["_inject_system_prompt"](payload, "global")
    assert payload["messages"][1]["content"].startswith("You are AutoClaw.")
    assert payload["messages"][1]["content"].endswith("custom")
    assert payload["messages"][0]["role"] == "user"


def test_inject_system_prompt_cn_prepends_when_no_system(channel_cls):
    g = _namespace(channel_cls)
    payload = {"messages": [{"role": "user", "content": "hi"}]}
    g["_inject_system_prompt"](payload, "cn")
    assert payload["messages"][0] == {
        "role": "system",
        "content": "You are AutoClaw. Answer the user directly and concisely.",
    }


def test_inject_system_prompt_no_duplicate(channel_cls):
    g = _namespace(channel_cls)
    prompt = "You are AutoClaw. Answer the user directly and concisely."
    payload = {"messages": [{"role": "system", "content": prompt + "\n\nx"}]}
    g["_inject_system_prompt"](payload, "global")
    assert payload["messages"][0]["content"].count("You are AutoClaw.") == 1


def test_conversation_session_id_stable_uuid(channel_cls):
    g = _namespace(channel_cls)
    payload = {"messages": [{"role": "system", "content": "s"},
                            {"role": "user", "content": "hello"}]}
    a = g["_conversation_session_id"](payload)
    b = g["_conversation_session_id"](payload)
    assert a == b
    parts = a.split("-")
    assert [len(x) for x in parts] == [8, 4, 4, 4, 12]
    assert parts[2].startswith("4")
    other = g["_conversation_session_id"]({"messages": [{"role": "user", "content": "other"}]})
    assert other != a


def test_model_alias_maps_legacy_names(channel_cls):
    g = _namespace(channel_cls)
    p = _make_provider(channel_cls)
    assert g["_upstream_model"](p, "glm-5.3-flash") == "zai_glm-5.3-flash"
    assert g["_upstream_model"](p, "openclaw") == "zai_auto"
    assert g["_upstream_model"](p, "zai_auto-fast") == "zai_auto-fast"


# ==================== 错误分诊 ====================

def _status_of(exc):
    return int(getattr(exc, "status_code", 0) or 0)


def test_classify_upstream_error_vectors(channel_cls):
    g = _namespace(channel_cls)
    from providers.base import CredentialInvalid, QuotaExhausted, RateLimited, UpstreamTransient
    assert isinstance(g["_classify_upstream_error"](200, 410000, "Not logged in"), CredentialInvalid)
    assert isinstance(g["_classify_upstream_error"](200, 0, "Unauthorized web bridge request"),
                      CredentialInvalid)
    assert isinstance(g["_classify_upstream_error"](402, 0, "insufficient credit"), QuotaExhausted)
    assert isinstance(g["_classify_upstream_error"](403, 810000, "GLM-5.3 免费额度已用完"),
                      QuotaExhausted)
    assert isinstance(g["_classify_upstream_error"](200, 0, "积分不足"), QuotaExhausted)
    assert isinstance(g["_classify_upstream_error"](429, 0, "rate limit"), RateLimited)
    assert isinstance(g["_classify_upstream_error"](500, 0, "boom"), UpstreamTransient)


def test_classify_banned_keeps_sign_in(channel_cls):
    g = _namespace(channel_cls)
    exc = g["_classify_upstream_error"](403, 410004, "The account has been banned")
    assert type(exc) is HTTPException and _status_of(exc) == 403
    exc2 = g["_classify_upstream_error"](401, 0, "账号已封禁")
    assert type(exc2) is HTTPException and _status_of(exc2) == 403


def test_classify_high_demand_is_rate_limited(channel_cls):
    """上游容量/排队态（810001 / "high demand…try again shortly"）是**临时**故障：

    不是凭证失效、也不是额度耗尽。旧行为落兜底裸透传，聊天链路再按 401/403 收口成
    CredentialInvalid，把健康号永久冻到重新授权——这里必须归 RateLimited（不冻号）。
    """
    g = _namespace(channel_cls)
    from providers.base import RateLimited
    body = ('{"action":{"kind":"pay-view"},"code":810001,"image_url":"https://x/y.png",'
            '"message":"We\'re experiencing high demand right now. Please try again '
            'shortly, or upgrade to a monthly subscription for priority access."}')
    for status in (401, 403):
        exc = g["_classify_upstream_error"](status, 810001, body)
        assert isinstance(exc, RateLimited) and _status_of(exc) == 429
        assert exc.freeze is False
    # 只有文案、没有 code 的同义形态同样归临时态
    plain = g["_classify_upstream_error"](
        403, 0, "We're experiencing high demand right now. Please try again shortly.")
    assert isinstance(plain, RateLimited) and plain.freeze is False


def test_classify_high_demand_not_account_level(channel_cls):
    """高负载不是账号级结论：换 host 可能就过了，不能被 _is_account_level_refusal 拦下。"""
    g = _namespace(channel_cls)
    body = '{"code":810001,"message":"We\'re experiencing high demand right now."}'
    assert g["_is_account_level_refusal"](403, body) is False


def test_classify_406_includes_refused_hint(channel_cls):
    """0.2.34 / #1867：身份行只是已知成因之一，上游不给原因。"""
    g = _namespace(channel_cls)
    exc = g["_classify_upstream_error"](406, 0, "not acceptable")
    assert _status_of(exc) == 406
    assert "身份行" in str(exc.detail)
    assert "已知成因之一" in str(exc.detail)
    assert "Trae" in str(exc.detail)


def test_classify_406_carries_the_request_shape(channel_cls):
    """给出站 body 时附请求形状（尺寸与计数），没有就只给说明。"""
    import hashlib
    g = _namespace(channel_cls)
    body = json.dumps({"model": "zai_glm-5.4",
                       "messages": [{"role": "system", "content": "x" * 7},
                                    {"role": "user", "content": [
                                        {"type": "text", "text": "secret"},
                                        {"type": "image_url", "image_url": {"url": "data:,"}}]}],
                       "tools": [{"type": "function", "function": {"name": "t"}}]})
    exc = g["_classify_upstream_error"](406, 0, "", sent_body=body)
    said = str(exc.detail)
    assert "实际发出" in said and "system 7 字符" in said
    assert "2 条消息" in said and "1 个工具" in said and "1 张图片" in said
    assert hashlib.sha256(body.encode("utf-8")).hexdigest()[:12] in said
    assert "secret" not in said


def test_classify_passthrough_other_4xx(channel_cls):
    g = _namespace(channel_cls)
    exc = g["_classify_upstream_error"](400, 0, "bad request")
    assert type(exc) is HTTPException and _status_of(exc) == 400


def test_classify_free_quota_is_model_scoped(channel_cls):
    """海外版免费额度 403（"free quota used up. Subscribe to a membership…"）：

    是模型级额度（订阅会员才恢复），旧关键词表认不出曾裸 403 透传。现在 → QuotaExhausted；
    带模型上下文时只冻「账号×模型」，不带时保持账号级（userapi/签到等旧口径不变）。
    """
    g = _namespace(channel_cls)
    from providers.base import QuotaExhausted
    body = "GLM-5.3 free quota used up. Subscribe to a membership to continue."
    exc = g["_classify_upstream_error"](403, 0, body, model_id="zai_auto")
    assert isinstance(exc, QuotaExhausted) and _status_of(exc) == 402
    assert exc.freeze == {"seconds": None, "model_id": "zai_auto", "category": "model_quota"}
    plain = g["_classify_upstream_error"](403, 0, body)
    assert isinstance(plain, QuotaExhausted) and plain.freeze == {"seconds": None}
    # cn 同义话术（810000 + 「免费额度已用完」）有模型上下文时同样按模型级处理
    cn = g["_classify_upstream_error"](403, 810000, "GLM-5.3 免费额度已用完",
                                       model_id="zaicoding_glm-5.3")
    assert isinstance(cn, QuotaExhausted)
    assert cn.freeze == {"seconds": None, "model_id": "zaicoding_glm-5.3",
                         "category": "model_quota"}


def test_is_account_level_refusal_covers_free_quota(channel_cls):
    """免费额度 403 与积分型一样换 host 答案一致：不再打第二个 host。"""
    g = _namespace(channel_cls)
    body = "GLM-5.3 free quota used up. Subscribe to a membership to continue."
    assert g["_is_account_level_refusal"](403, body) is True


# ==================== 请求头 ====================

def test_official_chat_headers(channel_cls):
    g = _namespace(channel_cls)
    h = g["_official_chat_headers"]("Bearer at-1", "zai_auto", "sess-1")
    assert h["X-Authorization"] == "Bearer at-1"
    assert "Authorization" not in h
    assert h["X-Request-Model"] == "zai_auto"
    assert h["X-Session-Id"] == "sess-1"
    assert h["X-Channel"] == "official"
    assert h["X-Version"] == "2.0.3"
    assert h["User-Agent"].startswith("OpenAI/JS")
    assert h["X-Stainless-Package-Version"] == "6.26.0"
    assert h["X-Auth-Sign"] == __import__("hashlib").md5(
        f"100003&{h['X-Auth-TimeStamp']}&38d2391985e2369a5fb8227d8e6cd5e5".encode()).hexdigest()


def test_managed_chat_headers(channel_cls):
    g = _namespace(channel_cls)
    h = g["_managed_chat_headers"]("Bearer at-1", "zai_auto-fast")
    assert h["X-Authorization"] == "Bearer at-1"
    assert h["X-Channel"] == "AutoClaw26"
    assert h["X-Version"] == "2.1.0"
    assert h["X-Agent-Id"] == "main"
    assert h["X-Request-Model"] == "zai_auto-fast"
    assert h["User-Agent"].startswith("AutoClaw/2.1.0")


def test_token_helpers_idempotent(channel_cls):
    g = _namespace(channel_cls)
    assert g["_bearer_value"]("Bearer x") == "Bearer x"
    assert g["_bearer_value"]("x") == "Bearer x"
    assert g["_strip_bearer"]("Bearer x") == "x"
    assert g["_strip_bearer"]("bearer x") == "x"


# ==================== 聊天：直连 ====================

def _fake_sse(p, frames=_SSE_OK, record=None):
    async def fake_send(method, url, headers, **kw):
        if record is not None:
            record.update({"method": method, "url": url, "headers": headers, "body": kw.get("json")})
        for chunk in frames.split("\n\n"):
            if chunk:
                yield chunk + "\n\n"
    p.send_sse_request = fake_send


def test_stream_chat_global_direct_path(channel_cls):
    p = _ready_provider(channel_cls, region="global")
    sent = {}
    _fake_sse(p, record=sent)

    frames = [f for f in _collect_stream(channel_cls, p) if isinstance(f, dict)]
    assert sent["url"] == ("https://autoglm-api.autoglm.ai"
                           "/autoclaw-proxy/proxy/autoclaw/v1/chat/completions")
    assert sent["headers"]["X-Authorization"] == "Bearer at-1"
    assert sent["headers"]["X-Channel"] == "official"
    assert sent["body"]["model"] == "zai_auto"
    assert sent["body"]["stream"] is True
    assert sent["body"]["messages"][0]["role"] == "system"
    assert sent["body"]["messages"][0]["content"].startswith("You are AutoClaw.")
    contents = "".join(f.get("content") or "" for f in frames)
    assert contents == "hello"
    usage_frame = next(f for f in frames if isinstance(f.get("usage"), dict))
    assert usage_frame["usage"] == {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7}
    assert any(f.get("finish_reason") == "stop" for f in frames)


def test_stream_chat_cn_direct_path(channel_cls):
    p = _ready_provider(channel_cls, region="cn")
    sent = {}
    _fake_sse(p, record=sent)

    _collect_stream(channel_cls, p, model="zai_glm-5.3-flash")
    assert sent["url"] == ("https://autoglm-acceleration-api.zhipuai.cn"
                           "/autoclaw-proxy/proxy/autoclaw/chat/completions")
    assert sent["headers"]["X-Channel"] == "AutoClaw26"
    assert sent["headers"]["X-Authorization"] == "Bearer at-1"
    assert sent["body"]["model"] == "zai_glm-5.3-flash"


def test_stream_chat_passes_tools_natively(channel_cls):
    p = _ready_provider(channel_cls, region="global")
    sent = {}
    _fake_sse(p, record=sent)
    tools = [{"type": "function", "function": {"name": "get_weather", "parameters": {}}}]
    _collect_stream(channel_cls, p, tools=tools)
    assert sent["body"]["tools"] == tools
    # 不再是文本转工具：没有把工具说明塞进 system
    assert "tool_function" not in json.dumps(sent["body"], ensure_ascii=False)


def test_stream_chat_drops_empty_tools(channel_cls):
    p = _ready_provider(channel_cls, region="global")
    sent = {}
    _fake_sse(p, record=sent)
    _collect_stream(channel_cls, p, tools=[])
    assert "tools" not in sent["body"]


def test_stream_chat_global_falls_back_to_second_host_on_401(channel_cls):
    p = _ready_provider(channel_cls, region="global")
    urls = []

    async def fake_send(method, url, headers, **kw):
        urls.append(url)
        if len(urls) == 1:
            raise HTTPException(401, "not logged in")
        yield 'data: {"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}]}\n\n'

    p.send_sse_request = fake_send
    frames = _collect_stream(channel_cls, p)
    assert len(urls) == 2
    assert urls[0].startswith("https://autoglm-api.autoglm.ai/")
    assert urls[1].startswith("https://autoglm-api.zhipuai.cn/")
    assert "".join(f.get("content") or "" for f in frames) == "ok"


def test_stream_chat_terminal_401_is_credential_invalid(channel_cls):
    from providers.base import CredentialInvalid
    p = _ready_provider(channel_cls, region="global")
    urls = []

    async def fake_send(method, url, headers, **kw):
        urls.append(url)
        raise HTTPException(401, "unauthorized")
        yield  # pragma: no cover

    p.send_sse_request = fake_send
    with pytest.raises(CredentialInvalid):
        _collect_stream(channel_cls, p)
    assert len(urls) == 2


def test_stream_chat_quota_does_not_retry_host(channel_cls):
    from providers.base import QuotaExhausted
    p = _ready_provider(channel_cls, region="global")
    urls = []

    async def fake_send(method, url, headers, **kw):
        urls.append(url)
        raise HTTPException(403, '{"code":810000,"message":"GLM-5.3 免费额度已用完"}')
        yield  # pragma: no cover

    p.send_sse_request = fake_send
    with pytest.raises(QuotaExhausted):
        _collect_stream(channel_cls, p)
    assert len(urls) == 1


def test_stream_chat_free_quota_403_model_scoped(channel_cls):
    """海外版实网 403 "GLM-5.3 free quota used up. Subscribe to a membership…"：

    ① 不换 host（额度型结论两 host 一致）；② 收口成 QuotaExhausted 且只冻本次请求的
    「账号×模型」——不再裸 403 透传、也不把整号按状态码冻结规则冻掉。
    """
    from providers.base import QuotaExhausted
    p = _ready_provider(channel_cls, region="global")
    urls = []

    async def fake_send(method, url, headers, **kw):
        urls.append(url)
        raise HTTPException(
            403, "GLM-5.3 free quota used up. Subscribe to a membership to continue.")
        yield  # pragma: no cover

    p.send_sse_request = fake_send
    with pytest.raises(QuotaExhausted) as exc:
        _collect_stream(channel_cls, p, model="zai_auto")
    assert len(urls) == 1
    assert exc.value.freeze == {"seconds": None, "model_id": "zai_auto", "category": "model_quota"}


def test_stream_chat_free_quota_keys_by_system_model_id(channel_cls):
    """框架调 stream_chat 传的是 **upstream id**（如 zaicoding_glm-5.3），而选路
    is_model_frozen(routed_model) 查的是**系统 id**（glm-5.3）。免费额度冻结必须按
    系统 id（kwargs['public_model_id']）落键，否则选路永远查不到、反复选中又 403。
    """
    from providers.base import QuotaExhausted
    p = _ready_provider(channel_cls, region="global")

    async def fake_send(method, url, headers, **kw):
        raise HTTPException(
            403, "GLM-5.3 free quota used up. Subscribe to a membership to continue.")
        yield  # pragma: no cover

    p.send_sse_request = fake_send
    with pytest.raises(QuotaExhausted) as exc:
        # model= 是 upstream id；public_model_id 是系统 id（框架下发）
        _collect_stream(channel_cls, p, model="zaicoding_glm-5.3",
                        public_model_id="glm-5.3")
    assert exc.value.freeze == {"seconds": None, "model_id": "glm-5.3",
                                "category": "model_quota"}


def test_stream_chat_banned_does_not_retry_host(channel_cls):
    p = _ready_provider(channel_cls, region="global")
    urls = []

    async def fake_send(method, url, headers, **kw):
        urls.append(url)
        raise HTTPException(403, '{"code":410004,"message":"The account has been banned"}')
        yield  # pragma: no cover

    p.send_sse_request = fake_send
    with pytest.raises(HTTPException) as ei:
        _collect_stream(channel_cls, p)
    assert ei.value.status_code == 403
    assert len(urls) == 1


def test_stream_chat_high_demand_is_not_credential_invalid(channel_cls):
    """上游 810001 高负载（403）→ RateLimited，绝不冻号。

    旧行为：裸 403 透传后按 401/403 收口成 CredentialInvalid（永久冻到重登）。现在要：
    ① 归 RateLimited（freeze=False，不改账号状态）；② 作为 429 临时态收口，不按
    账号级结论处理、也不误判凭证失效。
    """
    from providers.base import RateLimited
    p = _ready_provider(channel_cls, region="global")
    urls = []
    body = ('{"action":{"kind":"pay-view"},"code":810001,"message":"We\'re experiencing '
            'high demand right now. Please try again shortly."}')

    async def fake_send(method, url, headers, **kw):
        urls.append(url)
        raise HTTPException(403, body)
        yield  # pragma: no cover

    p.send_sse_request = fake_send
    with pytest.raises(RateLimited) as ei:
        _collect_stream(channel_cls, p)
    assert ei.value.freeze is False
    # 429 不是 401/指纹拒绝，不触发换 host：本区一次即收口
    assert len(urls) == 1


def test_stream_chat_requires_credential(channel_cls):
    from providers.base import CredentialInvalid
    p = _make_provider(channel_cls, password="")
    p.region = "global"
    with pytest.raises(CredentialInvalid):
        _collect_stream(channel_cls, p)


def test_stream_chat_full_completion_json(channel_cls):
    """上游不按 SSE、直接回完整 chat.completion JSON → 拆单帧收尾。"""
    p = _ready_provider(channel_cls, region="cn")

    async def fake_send(method, url, headers, **kw):
        yield json.dumps({
            "choices": [{"message": {"content": "full", "reasoning_content": "r"},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 2},
        })

    p.send_sse_request = fake_send
    frames = [f for f in _collect_stream(channel_cls, p) if isinstance(f, dict)]
    body = next(f for f in frames if f.get("content"))
    assert body["content"] == "full"
    assert body["thinking"] == "r"
    assert body["usage"]["total_tokens"] == 3


# ==================== 模型目录 ====================

def test_fetch_models_per_region(channel_cls):
    p = _make_provider(channel_cls)
    p.region = "global"
    ids = [m["id"] for m in _run(channel_cls._spec_hooks["fetch_models"](p))]
    assert ids == ["zai_auto", "zai_auto-fast", "zaicoding_glm-5.3", "zai_glm-5.3-flash"]
    p.region = "cn"
    cn_models = _run(channel_cls._spec_hooks["fetch_models"](p))
    assert [m["id"] for m in cn_models] == ids
    assert cn_models[0]["metadata"]["context_window"] == 1048576


def test_catalog_text_rejects_control_chars(channel_cls):
    """`_catalog_text` 控制字符分支——曾误用未定义的 `_CTRL_CHARS` 导致实时目录拉取
    NameError → 管理端「获取模型」500。控制字符应返回 None，正常串原样返回。"""
    g = _namespace(channel_cls)
    assert g["_catalog_text"]("ok-name", 256) == "ok-name"
    assert g["_catalog_text"]("bad\x01name", 256) is None   # 控制字符 → 拒
    assert g["_catalog_text"]("x" * 300, 256) is None        # 超长 → 拒
    assert g["_catalog_text"](123, 256) is None             # 非字符串 → 拒


# ==================== token 刷新 ====================

def _fake_token(exp_offset=3600, **claims):
    return "Bearer " + _jwt({"exp": int(time.time()) + exp_offset, **claims})


def test_refresh_token_hook_is_pure(channel_cls):
    calls = []

    async def fake_userapi(p, method, path, *, json_body=None, params=None, base="",
                           headers=None, timeout=None):
        calls.append((path, base, json_body))
        return {"access_token": _fake_token(device_id="jwt-dev"),
                "refresh_token": "rt-new"}

    _patch_namespace(channel_cls, _userapi_json=fake_userapi)
    p = _make_provider(channel_cls, password="Bearer at-old")
    fields = _run(channel_cls._spec_hooks["refresh_token"](
        p, {"password": "Bearer at-old", "refresh_token": "rt-old", "region": "global"}))
    assert fields["password"] == _fake_token(device_id="jwt-dev").replace("Bearer ", "")
    assert fields["refresh_token"] == "rt-new"
    assert int(fields["expires_at"]) > time.time() + 3000
    # 只打 refresh，不碰签到/积分
    assert [c[0] for c in calls] == ["/userapi/v1/refresh"]


def test_refresh_uses_jwt_device_id_and_host_order(channel_cls):
    calls = []

    async def fake_userapi(p, method, path, *, json_body=None, params=None, base="",
                           headers=None, timeout=None):
        calls.append({"path": path, "base": base, "body": json_body})
        return {"access_token": _fake_token(), "refresh_token": "rt-2"}

    _patch_namespace(channel_cls, _userapi_json=fake_userapi)
    rt = _jwt({"device_id": "jwt-device", "source_id": "agent-sms"})
    p = _make_provider(channel_cls, password="Bearer at")
    _run(channel_cls._spec_hooks["refresh_token"](
        p, {"password": "Bearer at", "refresh_token": rt, "region": "cn"}))
    assert calls[0]["body"]["device_id"] == "jwt-device"
    # 短信号先走 CN 域名
    assert calls[0]["base"] == "https://autoglm-acceleration-api.zhipuai.cn"


def test_refresh_agent_refresh_fallback(channel_cls):
    calls = []

    async def fake_userapi(p, method, path, *, json_body=None, params=None, base="",
                           headers=None, timeout=None):
        calls.append(path)
        if path == "/userapi/v1/refresh":
            raise HTTPException(400, "code 400002 invalid")
        return {"access_token": _fake_token(), "refresh_token": "rt-2"}

    _patch_namespace(channel_cls, _userapi_json=fake_userapi)
    p = _make_provider(channel_cls, password="Bearer at")
    fields = _run(channel_cls._spec_hooks["refresh_token"](
        p, {"password": "Bearer at", "refresh_token": "rt-1", "region": "global"}))
    assert calls == ["/userapi/v1/refresh", "/userapi/v1/agent-refresh"]
    assert fields["refresh_token"] == "rt-2"


def test_concurrent_refresh_hits_upstream_once(channel_cls):
    calls = []

    async def fake_userapi(p, method, path, *, json_body=None, params=None, base="",
                           headers=None, timeout=None):
        await asyncio.sleep(0.05)
        calls.append(path)
        return {"access_token": _fake_token(), "refresh_token": "rt-shared"}

    _patch_namespace(channel_cls, _userapi_json=fake_userapi)
    p = _make_provider(channel_cls, password="Bearer at")

    async def run_many():
        return await asyncio.gather(*[
            channel_cls._spec_hooks["refresh_token"](
                p, {"password": "Bearer at", "refresh_token": "rt-x", "region": "global"})
            for _ in range(4)
        ])

    results = _run(run_many())
    assert len(calls) == 1
    assert all(r["refresh_token"] == "rt-shared" for r in results)


def test_refresh_dead_token_is_credential_invalid(channel_cls):
    from providers.base import CredentialInvalid

    async def fake_userapi(p, method, path, *, json_body=None, params=None, base="",
                           headers=None, timeout=None):
        raise HTTPException(401, "invalid grant")

    _patch_namespace(channel_cls, _userapi_json=fake_userapi)
    p = _make_provider(channel_cls, password="Bearer at")
    with pytest.raises(CredentialInvalid):
        _run(channel_cls._spec_hooks["refresh_token"](
            p, {"password": "Bearer at", "refresh_token": "rt-dead", "region": "global"}))


def test_refresh_refusal_uses_a_newer_renewal_from_elsewhere(channel_cls):
    """0.2.36 / #1909：被判 invalid_grant 时先复读实例，别的进程刚写回的新票照样用。"""
    from providers.base import CredentialInvalid

    ns = _namespace(channel_cls)
    was_settle, was_upstream = ns["_SETTLE_MS"], ns["_refresh_upstream"]
    p = _make_provider(channel_cls, password="Bearer at-old")
    p.region = "global"
    p.refresh_token = "rt-spent"

    async def refused(_p, _rt):
        async def theirs():
            await asyncio.sleep(0.01)
            p.password = "at-theirs"
            p.refresh_token = "rt-theirs"
            p.expires_at = str(int(time.time()) + 7200)
        asyncio.get_running_loop().create_task(theirs())
        raise CredentialInvalid("AutoClaw 会话失效: 400002 invalid_grant")

    try:
        _patch_namespace(channel_cls, _SETTLE_MS=(0, 10, 20, 30), _refresh_upstream=refused)
        fields = _run(channel_cls._spec_hooks["refresh_token"](
            p, {"password": "Bearer at-old", "refresh_token": "rt-spent", "region": "global"}))
    finally:
        _patch_namespace(channel_cls, _SETTLE_MS=was_settle, _refresh_upstream=was_upstream)
    assert fields["password"] == "at-theirs"
    assert fields["refresh_token"] == "rt-theirs"

def test_token_expiry_from_jwt(channel_cls):
    g = _namespace(channel_cls)
    tok = _fake_token(exp_offset=7200)
    assert g["_jwt_expires_at"](tok) == int(g["_jwt_expires_at"](tok))
    assert g["_jwt_expires_at"](tok) > time.time() + 7000
    assert g["_jwt_expires_at"]("not-a-jwt") == 0


# ==================== 凭证解析 ====================

def test_credential_payload_from_localstorage_json(channel_cls):
    g = _namespace(channel_cls)
    dump = {
        "autoclaw.web.authToken": "Bearer at-1",
        "autoclaw.web.refreshToken": "rt-1",
        "autoclaw.web.deviceId": "dev-1",
        "autoclaw.web.userId": "u-1",
        "autoclaw.web.loginInfo": json.dumps({"access_token": "Bearer at-old",
                                              "refresh_token": "rt-old"}),
    }
    doc = g["_credential_doc_from_payload"](json.dumps(dump))
    assert doc["accessToken"] == "Bearer at-1"
    assert doc["refreshToken"] == "rt-1"
    assert doc["deviceId"] == "dev-1"
    assert doc["userId"] == "u-1"


def test_auth_token_wins_regardless_of_key_order(channel_cls):
    g = _namespace(channel_cls)
    dump = {
        "autoclaw.web.loginInfo": json.dumps({"access_token": "Bearer at-STALE"}),
        "autoclaw.web.authToken": "Bearer at-FRESH",
    }
    doc = g["_credential_doc_from_payload"](json.dumps(dump))
    assert doc["accessToken"] == "Bearer at-FRESH"


def test_credential_payload_from_js_object_literals(channel_cls):
    g = _namespace(channel_cls)
    text = ("{autoclaw.web.authToken: 'Bearer at-js', "
            "autoclaw.web.refreshToken: 'rt-js', autoclaw.web.deviceId: 'dev-js'}")
    doc = g["_credential_doc_from_payload"](text)
    assert doc["accessToken"] == "Bearer at-js"
    assert doc["refreshToken"] == "rt-js"


def test_credential_payload_bare_token(channel_cls):
    g = _namespace(channel_cls)
    assert g["_credential_doc_from_payload"]("eyJhbGciOiJIUzI1NiJ9.abcdefghijklmnop.sig")
    # URL 绝不误判成 token
    assert g["_credential_doc_from_payload"](
        "https://autoclaw.z.ai/web/?code=abc&state=def") == {}


def test_apply_credential_doc_writes_fields(channel_cls):
    g = _namespace(channel_cls)
    p = _make_provider(channel_cls, password="")
    assert g["_apply_credential_doc"](p, {
        "accessToken": "Bearer at-9", "refreshToken": "Bearer rt-9",
        "deviceId": "dev-9", "userId": "u-9", "userName": "nick",
    })
    assert p.password == "Bearer at-9"
    assert p.refresh_token == "rt-9"      # Bearer 被剥掉
    assert p.device_id == "dev-9"
    assert p.user_id == "u-9"


def test_hardcoded_credential_used_when_account_blank(channel_cls):
    g = _namespace(channel_cls)
    saved = json.loads(json.dumps(g["HARDCODED_CREDENTIALS"]))
    try:
        g["HARDCODED_CREDENTIALS"]["global"] = {
            "accessToken": "Bearer hc", "refreshToken": "rt-hc",
            "deviceId": "dev-hc", "region": "global",
        }
        p = _make_provider(channel_cls, password="")
        p.region = "global"
        assert g["_maybe_parse_credential_json"](p) is True
        assert p.password == "Bearer hc"
        assert p.device_id == "dev-hc"
    finally:
        g["HARDCODED_CREDENTIALS"].clear()
        g["HARDCODED_CREDENTIALS"].update(saved)


def test_pasted_credential_beats_hardcoded(channel_cls):
    g = _namespace(channel_cls)
    saved = json.loads(json.dumps(g["HARDCODED_CREDENTIALS"]))
    try:
        g["HARDCODED_CREDENTIALS"]["global"] = {"accessToken": "Bearer hc"}
        p = _make_provider(channel_cls, password="Bearer manual")
        p.region = "global"
        g["_maybe_parse_credential_json"](p)
        assert p.password == "Bearer manual"
    finally:
        g["HARDCODED_CREDENTIALS"].clear()
        g["HARDCODED_CREDENTIALS"].update(saved)


# ==================== 登录：短信 / 补投 ====================

def test_sms_login_body_shape(channel_cls):
    calls = []

    async def fake_userapi(p, method, path, *, json_body=None, params=None, base="",
                           headers=None, timeout=None):
        calls.append({"path": path, "body": json_body})
        if path.endswith("user-profile"):
            return {"user_name": "sms-nick"}
        if "wallets" in path:
            return {"total_balance": 4321}
        return {"access_token": _fake_token(), "refresh_token": "rt-s",
                "user_id": "U1"}

    _patch_namespace(channel_cls, _userapi_json=fake_userapi)
    p = _make_provider(channel_cls, password="")
    p.region = "cn"
    p.device_id = "dev-sms"
    account = _run(channel_cls._spec_hooks["handle_loopback_callback"](
        p, {"code": "123456"}, {"login": "sms", "phone": "13800001234"}))
    assert account["status"] == "authorized"
    assert calls[0]["path"] == "/userapi/v1/agent-login"
    body = calls[0]["body"]
    assert body["code"] == 123456            # **int**，字符串会被 400001 拒
    assert body["phone"] == "13800001234"
    assert account["account_data"]["refresh_token"] == "rt-s"
    # 登录顺手拉积分：账号列表「额度」立刻有值（不等 6 小时同步）
    assert account["account_data"]["quota_text"] == "积分 4,321"
    assert any("wallets" in c["path"] for c in calls)


def test_sms_login_rejects_non_numeric_code(channel_cls):
    p = _make_provider(channel_cls, password="")
    p.region = "cn"
    result = _run(channel_cls._spec_hooks["handle_loopback_callback"](
        p, {"code": "abc123"}, {"login": "sms", "phone": "13800001234"}))
    assert result["status"] == "error"
    assert "验证码" in result["error"]


def test_loopback_unknown_marker_not_claimed(channel_cls):
    p = _make_provider(channel_cls, password="")
    p.region = "cn"
    result = _run(channel_cls._spec_hooks["handle_loopback_callback"](
        p, {"code": "whatever"}, {"login": "something-else"}))
    assert result is None


def test_loopback_credential_paste_creates_account(channel_cls):
    g = _namespace(channel_cls)
    p = _make_provider(channel_cls, password="")
    p.region = "global"
    dump = json.dumps({
        "autoclaw.web.authToken": "Bearer at-paste",
        "autoclaw.web.refreshToken": "rt-paste",
        "autoclaw.web.deviceId": "dev-paste",
    })
    result = _run(channel_cls._spec_hooks["handle_loopback_callback"](
        p, {}, {"login": "credential", "region": "global"}, dump))
    assert result["status"] == "authorized"
    assert result["account_data"]["password"] == "Bearer at-paste"
    assert result["account_data"]["device_id"] == "dev-paste"
    assert result["account_data"]["region"] == "global"


def test_loopback_credential_session_rejects_unrecognized_paste(channel_cls):
    p = _make_provider(channel_cls, password="")
    p.region = "global"
    result = _run(channel_cls._spec_hooks["handle_loopback_callback"](
        p, {}, {"login": "credential", "region": "global"}, "just some random text"))
    assert result["status"] == "error"


def test_begin_device_flow_cn_requires_phone(channel_cls):
    p = _make_provider(channel_cls, password="")
    p.region = "cn"
    with pytest.raises(HTTPException) as ei:
        _run(channel_cls._spec_hooks["begin_device_flow"](p))
    assert ei.value.status_code == 400
    assert "手机号" in str(ei.value.detail)


def test_begin_device_flow_sms_sends_code(channel_cls):
    calls = []

    async def fake_userapi(p, method, path, *, json_body=None, params=None, base="",
                           headers=None, timeout=None):
        calls.append({"path": path, "body": json_body})
        return {}

    _patch_namespace(channel_cls, _userapi_json=fake_userapi)
    p = _make_provider(channel_cls, password="")
    p.region = "cn"
    p.phone = "13800001234"
    p.device_id = "dev-sms"
    flow = _run(channel_cls._spec_hooks["begin_device_flow"](p))
    assert calls[0]["path"] == "/userapi/v1/agent-send-code"
    assert flow["poll_params"] == {"login": "sms", "phone": "13800001234", "device_id": "dev-sms"}
    assert flow["replay_label"] == "提交验证码"
    assert "auth_url" not in flow or not flow.get("auth_url")


def test_begin_device_flow_global_returns_inline_captcha_step(channel_cls):
    """device_code 兼容入口（global）：返回带内联滑块字段的步骤（无 auth_url）。"""
    async def fake_userapi(p, method, path, *, json_body=None, params=None, base="",
                           headers=None, timeout=None):
        if path.endswith("oauth-captcha-config"):
            return {"enabled": True, "region": "ga", "prefix": "sq51tr", "scene_id": "18vhnjxl"}
        return {}

    _patch_namespace(channel_cls, _userapi_json=fake_userapi)
    p = _make_provider(channel_cls, password="")
    p.region = "global"
    p.device_id = "dev-g"
    flow = _run(channel_cls._spec_hooks["begin_device_flow"](p))
    assert flow["task_type"] == "steps"
    step = flow["step"]
    assert step["id"] == "web_captcha"
    assert not step.get("auth_url")
    assert step["fields"][0]["type"] == "captcha"
    assert step["fields"][0]["captcha_scene"]["scene_id"] == "18vhnjxl"
    assert flow["step_state"]["vendor"] == "google"


def test_poll_device_flow_web_oauth_pending_and_expired(channel_cls):
    """web_oauth 会话：轮询恒 pending（完成信号走补投粘 URL）；过期从表删除。"""
    g = _namespace(channel_cls)
    p = _make_provider(channel_cls, password="")
    p.region = "global"
    g["_WEB_OAUTH"]["sess-p"] = {
        "vendor": "zai", "device_id": "d", "navigate_uri": "http://localhost:18432/auth/callback-zai",
        "expected_state": "S1", "created": time.time(),
    }
    res = _run(channel_cls._spec_hooks["poll_device_flow"](
        p, {"login": "web_oauth", "session_id": "sess-p"}))
    assert res["status"] == "pending"
    g["_WEB_OAUTH"]["sess-p"]["created"] = time.time() - 3600
    res = _run(channel_cls._spec_hooks["poll_device_flow"](
        p, {"login": "web_oauth", "session_id": "sess-p"}))
    assert res["status"] == "expired"
    assert "sess-p" not in g["_WEB_OAUTH"]


def test_poll_device_flow_non_local_always_pending(channel_cls):
    p = _make_provider(channel_cls, password="")
    assert _run(channel_cls._spec_hooks["poll_device_flow"](p, {"login": "sms"})) == {
        "status": "pending"}


def test_loopback_web_oauth_paste_url_exchanges(channel_cls):
    """用户粘回调 URL：会话在 → 校验 state、用会话 navigate_uri 换 token；成功后清理会话。"""
    g = _namespace(channel_cls)
    calls = []

    async def fake_userapi(p, method, path, *, json_body=None, params=None, base="",
                           headers=None, timeout=None):
        calls.append({"path": path, "body": json_body, "base": base})
        if path.endswith("user-profile"):
            return {"user_name": "web-user"}
        if "wallets" in path:
            return {"total_balance": 8800}
        return {"access_token": _fake_token(device_id="dev-web"),
                "refresh_token": "rt-web", "user_id": "U-web"}

    _patch_namespace(channel_cls, _userapi_json=fake_userapi)
    g["_WEB_OAUTH"]["sess-1"] = {
        "vendor": "zai", "device_id": "dev-web",
        "navigate_uri": "http://localhost:18432/auth/callback-zai",
        "expected_state": "STATE-1", "authorize_url": "https://auth.example/authorize",
        "created": time.time(),
    }
    p = _make_provider(channel_cls, password="")
    p.region = "global"
    result = _run(channel_cls._spec_hooks["handle_loopback_callback"](
        p, {"code": "CODE-1", "state": "STATE-1"},
        {"login": "web_oauth", "session_id": "sess-1", "region": "global",
         "vendor": "zai", "navigate_uri": "http://localhost:18432/auth/callback-zai"},
        "http://localhost:18432/auth/callback-zai?code=CODE-1&state=STATE-1"))
    assert result["status"] == "authorized"
    assert calls[0]["path"] == "/userapi/overseasv1/zai-oauth-login"
    assert calls[0]["base"] == "https://autoglm-api.autoglm.ai"
    assert calls[0]["body"]["navigate_uri"] == "http://localhost:18432/auth/callback-zai"
    assert result["account_data"]["region"] == "global"
    # 登录顺手拉积分
    assert result["account_data"]["quota_text"] == "积分 8,800"
    assert "sess-1" not in g["_WEB_OAUTH"]


def test_loopback_web_oauth_paste_rejects_state_mismatch(channel_cls):
    """粘的回调 URL state 与会话下发的不一致 → 拒收（防伪造回调劫持登录）。"""
    g = _namespace(channel_cls)
    g["_WEB_OAUTH"]["sess-2"] = {
        "vendor": "google", "device_id": "dev-web",
        "navigate_uri": "http://localhost:18432/auth/callback-google",
        "expected_state": "STATE-RIGHT", "created": time.time(),
    }
    p = _make_provider(channel_cls, password="")
    p.region = "global"
    result = _run(channel_cls._spec_hooks["handle_loopback_callback"](
        p, {"code": "CODE-1", "state": "STATE-WRONG"},
        {"login": "web_oauth", "session_id": "sess-2", "region": "global", "vendor": "google"},
        "http://localhost:18432/auth/callback-google?code=CODE-1&state=STATE-WRONG"))
    assert result["status"] == "error"
    assert "state 不匹配" in result["error"]


def test_google_oauth_exchange_navigate_uri_follows_region(channel_cls):
    calls = []

    async def fake_userapi(p, method, path, *, json_body=None, params=None, base="",
                           headers=None, timeout=None):
        calls.append({"path": path, "body": json_body})
        return {"access_token": _fake_token(), "refresh_token": "rt-g"}

    _patch_namespace(channel_cls, _userapi_json=fake_userapi)
    p = _make_provider(channel_cls, password="")
    p.region = "global"
    p.device_id = "dev-g"
    _run(channel_cls._spec_hooks["handle_loopback_callback"](
        p, {"code": "c", "state": "s"}, {"login": "google", "region": "global"}))
    assert calls[0]["path"] == "/userapi/overseasv1/google-oauth-login"
    assert calls[0]["body"]["navigate_uri"].startswith("https://autoglm-api.autoglm.ai")
    assert calls[0]["body"]["code"] == "c"


# ==================== 签到 / 积分 ====================

def test_today_checkin_done(channel_cls):
    from datetime import datetime
    g = _namespace(channel_cls)
    p = _make_provider(channel_cls)
    today = datetime.now().strftime("%Y-%m-%d")
    p.last_checkin_status = f"{today}|ok"
    assert g["_today_checkin_done"](p)
    p.last_checkin_status = f"{today}|fail"
    assert not g["_today_checkin_done"](p)
    p.last_checkin_status = "2000-01-01|ok"
    assert not g["_today_checkin_done"](p)


def test_do_checkin_code_zero_is_done(channel_cls):
    calls = []

    async def fake_task(p, method, path, *, json_body=None, params=None, last=None):
        calls.append((method, path, json_body))
        if path.endswith("task-list"):
            return [{"task_id": "daily_signin", "client_triggered": True}]
        return {"reward_points": 400}

    async def fake_active(p):
        return True

    _patch_namespace(channel_cls, _task_json=fake_task, _report_user_active=fake_active)
    p = _make_provider(channel_cls, password="Bearer at")
    result = _run(_namespace(channel_cls)["_do_checkin"](p))
    assert result["done"] == 1 and result["reward"] == 400
    assert result["activity"] is True
    assert any(c[1].endswith("task-complete") for c in calls)


def test_do_checkin_task_list_drives_ids(channel_cls):
    posted = []

    async def fake_task(p, method, path, *, json_body=None, params=None, last=None):
        if path.endswith("task-list"):
            return [
                {"task_id": "daily_signin", "client_triggered": True},
                {"task_id": "invite_friends", "task_type": "count"},
            ]
        posted.append(json_body["task_id"])
        return {}

    async def fake_active(p):
        return True

    _patch_namespace(channel_cls, _task_json=fake_task, _report_user_active=fake_active)
    p = _make_provider(channel_cls, password="Bearer at")
    _run(_namespace(channel_cls)["_do_checkin"](p))
    assert posted == ["daily_signin"]


def test_do_checkin_401_refreshes_once_and_retries(channel_cls):
    """magpie 0.2.17：签到撞 401（当前 AT 被拒）→ refresh 一次、整轮重试一次。"""
    g = _namespace(channel_cls)
    calls = []
    refreshed = {"n": 0}

    async def fake_task(p, method, path, *, json_body=None, params=None, last=None):
        calls.append(method + " " + path)
        if path.endswith("task-list"):
            if calls.count("GET /userapi/proxy-task-list") == 1 or len(calls) == 1:
                raise g["CredentialInvalid"]("AutoClaw 会话失效", status_code=401)
            return [{"task_id": "daily_signin", "client_triggered": True}]
        return {"reward_points": 400}

    async def fake_active(p):
        return True

    async def fake_refresh(p, persist=True, refresh_token=""):
        refreshed["n"] += 1
        return {"password": "at-2"}

    _patch_namespace(channel_cls, _task_json=fake_task, _report_user_active=fake_active,
                     _refresh_and_persist=fake_refresh)
    p = _make_provider(channel_cls, password="Bearer at")
    result = _run(g["_do_checkin"](p))
    assert refreshed["n"] == 1            # 只刷新一次
    assert result["done"] == 1 and result["reward"] == 400  # 重试后签到成功
    assert len(calls) >= 3                # task-list(401) → task-list(ok) → task-complete


def test_do_checkin_post_renewal_401_degrades_to_failed(channel_cls):
    """magpie 0.2.17 红线：续期成功后签到仍被 401 拒是上游瞬时行为——绝不判凭证失效登出
    健康账号，降级成普通 failed（下一轮调度重试）。"""
    g = _namespace(channel_cls)
    refreshed = {"n": 0}

    async def fake_task(p, method, path, *, json_body=None, params=None, last=None):
        raise g["CredentialInvalid"]("AutoClaw 会话失效", status_code=401)

    async def fake_active(p):
        return True

    async def fake_refresh(p, persist=True, refresh_token=""):
        refreshed["n"] += 1
        return {"password": "at-2"}

    _patch_namespace(channel_cls, _task_json=fake_task, _report_user_active=fake_active,
                     _refresh_and_persist=fake_refresh)
    p = _make_provider(channel_cls, password="Bearer at")
    result = _run(g["_do_checkin"](p))
    assert refreshed["n"] == 1
    assert result["done"] == 0 and result["failed"] == 1
    assert "续期后" in result["details"]["_"]


def test_do_checkin_quota_403_does_not_freeze(channel_cls):
    """magpie 0.2.17：task-complete 撞额度耗尽 403（810000）是量用完了不是登录失效——
    签到路径记普通 failed，不抛 QuotaExhausted（不触发永久冻结死锁）。"""
    g = _namespace(channel_cls)

    async def fake_task(p, method, path, *, json_body=None, params=None, last=None):
        if path.endswith("task-list"):
            return [{"task_id": "daily_signin", "client_triggered": True}]
        raise g["QuotaExhausted"]("AutoClaw 积分不足: GLM-5.3 免费额度已用完", status_code=402)

    async def fake_active(p):
        return True

    _patch_namespace(channel_cls, _task_json=fake_task, _report_user_active=fake_active)
    p = _make_provider(channel_cls, password="Bearer at")
    result = _run(g["_do_checkin"](p))
    assert result["done"] == 0 and result["failed"] == 1
    assert "额度已用完" in result["details"]["daily_signin"]


def test_do_checkin_banned_still_raises(channel_cls):
    """封禁（410004/banned → 裸 403）是账号级结论：原样上抛，不吞不改登录态。"""
    g = _namespace(channel_cls)
    from fastapi import HTTPException

    async def fake_task(p, method, path, *, json_body=None, params=None, last=None):
        if path.endswith("task-list"):
            return [{"task_id": "daily_signin", "client_triggered": True}]
        raise HTTPException(status_code=403, detail="AutoClaw 账号被上游限制（banned）")

    async def fake_active(p):
        return True

    _patch_namespace(channel_cls, _task_json=fake_task, _report_user_active=fake_active)
    p = _make_provider(channel_cls, password="Bearer at")
    with pytest.raises(HTTPException) as exc:
        _run(g["_do_checkin"](p))
    assert exc.value.status_code == 403


def test_task_json_non_2xx_success_body_is_failure(channel_cls):
    """magpie 0.2.18 守卫：非 2xx 但 body 写 code:0/success:true 的怪响应是失败不是签到。

    _task_json 先查 HTTP 状态再认 body（与 dailySignin 的 ``if (!res.ok) return null`` 同语义）。
    这里的等价判据是 _classify_upstream_error：HTTP 500 → UpstreamTransient（重试），
    HTTP 403（body 却是 code:0）→ 裸 403——都不因 body 说 success 而当场算签到成功。
    """
    g = _namespace(channel_cls)
    from providers.base import UpstreamTransient
    body = '{"code":0,"data":{"success":true,"reward_points":400}}'
    assert isinstance(g["_classify_upstream_error"](500, 0, body), UpstreamTransient)
    exc = g["_classify_upstream_error"](403, 0, body)
    assert type(exc) is HTTPException and _status_of(exc) == 403


def test_do_checkin_500_success_body_records_failed_not_done(channel_cls):
    """端到端：task-complete 撞「500 但 body 写 success:true」→ 当天记 failed，绝不记已签。

    _task_json 会把这种怪响应按 HTTP 状态抛 UpstreamTransient；签到路径要把它当普通
    failed 收下（不签成功、不冻结）。"""
    g = _namespace(channel_cls)

    async def fake_task(p, method, path, *, json_body=None, params=None, last=None):
        if path.endswith("task-list"):
            return [{"task_id": "daily_signin", "client_triggered": True}]
        raise g["UpstreamTransient"](
            "AutoClaw HTTP 500: {\"code\":0,\"data\":{\"success\":true}}", status_code=502)

    async def fake_active(p):
        return True

    _patch_namespace(channel_cls, _task_json=fake_task, _report_user_active=fake_active)
    p = _make_provider(channel_cls, password="Bearer at")
    result = _run(g["_do_checkin"](p))
    assert result["done"] == 0 and result["failed"] == 1


# ==================== 活动积分（magpie 0.2.17）====================

def test_campaign_breakdown_per_wallet_instance(channel_cls):
    """活动流水按 wallet 实例对账：每实例 credit − debit − expire 截 0；
    服务端忽略 wallet_scope 过滤时本地再过滤；掉出窗口的旧实例失效额仍进「过期」。"""
    g = _namespace(channel_cls)
    entries = [
        # 活动甲：领 4000，用 1000 → 剩 3000
        {"wallet_id": "w1", "wallet_scope": "campaign", "mutation_type": "credit",
         "amount": 4000, "metadata": {"description": "AutoClaw Weekly Perks +4000 credits"}},
        {"wallet_id": "w1", "wallet_scope": "campaign", "mutation_type": "debit", "amount": -1000},
        # 活动乙：领 5000，全过期 → 剩 0，过期 5000
        {"wallet_id": "w2", "wallet_scope": "campaign", "mutation_type": "credit",
         "amount": 5000, "metadata": {"description": "AutoClaw 用户登录奖励 +5000 积分"}},
        {"wallet_id": "w2", "wallet_scope": "campaign", "mutation_type": "expire", "amount": -5000},
        # 非 campaign 流水（服务端忽略过滤参数混进来的）：必须被本地过滤掉
        {"wallet_id": "w9", "wallet_scope": "usage", "mutation_type": "credit", "amount": 999},
        # 未知 mutation_type：忽略
        {"wallet_id": "w1", "wallet_scope": "campaign", "mutation_type": "adjust", "amount": 1},
    ]
    camp = g["_campaign_breakdown"](entries)
    assert camp["claimed"] == 9000.0
    assert camp["expired"] == 5000.0
    assert camp["remaining"] == 3000.0
    # 标签只来自还有剩余的实例（对齐上游：left > 0 才收 label）——活动乙全过期，不出标签
    assert camp["labels"] == ["AutoClaw Weekly Perks"]
    assert g["_campaign_breakdown"]([]) is None
    assert g["_campaign_breakdown"](None) is None


def test_campaign_label_strips_amount_suffix(channel_cls):
    g = _namespace(channel_cls)
    assert g["_campaign_label"]({"metadata": {"description": "Weekly Perks +4000 credits"}}) == "Weekly Perks"
    assert g["_campaign_label"]({"description": "登录奖励 +5000 积分"}) == "登录奖励"
    assert g["_campaign_label"]({"description": "Plain name"}) == "Plain name"


def test_perform_action_sync_quota_carries_campaign_text(channel_cls):
    """sync_quota：活动积分有历史时带出 campaign_text（剩/已领/过期），无历史/读不到则省略。"""
    g = _namespace(channel_cls)

    async def fake_userapi(p, method, path, *, json_body=None, params=None, base="", headers=None, timeout=None):
        # _userapi_json 返回的是 env["data"]（信封已拆）
        if "ledgers_std" in path:
            assert params["wallet_scope"] == "campaign"
            return {"entries": [
                {"wallet_id": "w1", "wallet_scope": "campaign", "mutation_type": "credit",
                 "amount": 4000, "metadata": {"description": "AutoClaw Weekly Perks +4000 credits"}},
                {"wallet_id": "w1", "wallet_scope": "campaign", "mutation_type": "debit", "amount": -1000},
            ]}
        return {"total_balance": 12345}

    _patch_namespace(channel_cls, _userapi_json=fake_userapi)
    p = _make_provider(channel_cls, password="Bearer at")
    out = _run(g["AutoclawChannel"].perform_action(g["AutoclawChannel"], "sync_quota", {}, None))
    assert out["quota_text"] == "积分 12,345"
    assert "活动积分" in out["campaign_text"]
    assert "剩 3,000（AutoClaw Weekly Perks）" in out["campaign_text"]
    assert "已领 4,000" in out["campaign_text"]
    assert "过期 0" in out["campaign_text"]
    # 无活动历史 → campaign_text 省略
    async def empty_ledger(p, method, path, *, json_body=None, params=None, base="", headers=None, timeout=None):
        if "ledgers_std" in path:
            return {"entries": []}
        return {"total_balance": 1}
    _patch_namespace(channel_cls, _userapi_json=empty_ledger)
    out2 = _run(g["AutoclawChannel"].perform_action(g["AutoclawChannel"], "sync_quota", {}, None))
    assert "campaign_text" not in out2
    # 活动流水读失败 → 省略，不影响余额行
    async def broken_ledger(p, method, path, *, json_body=None, params=None, base="", headers=None, timeout=None):
        if "ledgers_std" in path:
            raise HTTPException(status_code=502, detail="boom")
        return {"total_balance": 1}
    _patch_namespace(channel_cls, _userapi_json=broken_ledger)
    out3 = _run(g["AutoclawChannel"].perform_action(g["AutoclawChannel"], "sync_quota", {}, None))
    assert out3["quota_text"] == "积分 1"
    assert "campaign_text" not in out3


def test_sync_quota_writes_wallet_breakdown(channel_cls):
    """sync_quota → quota_text + quota_breakdown（奖励/每日/… 各钱包明细）。

    真实 wallets.v2：reward 3552、daily/subscription/fuel_pack/other 全 0 且 display=false。
    只显示余额>0 或 display=true 的钱包 → 只列「奖励积分 3,552」，不刷一堆 0。
    `_points` 是内部整数、不得漏进返回字段。
    """
    g = _namespace(channel_cls)

    async def fake_userapi(p, method, path, *, json_body=None, params=None, base="", headers=None, timeout=None):
        if "ledgers_std" in path:
            return {"entries": []}
        return {"total_balance": 3552, "wallets": [
            {"public_wallet_type": "reward", "display_name": "Reward Points", "balance": 3552, "display": True},
            {"public_wallet_type": "daily", "display_name": "Daily Points", "balance": 0, "display": False},
            {"public_wallet_type": "subscription", "display_name": "Subscription Points", "balance": 0, "display": False},
        ]}

    _patch_namespace(channel_cls, _userapi_json=fake_userapi)
    p = _make_provider(channel_cls, password="Bearer at")
    out = _run(g["AutoclawChannel"].perform_action(g["AutoclawChannel"], "sync_quota", {}, None))
    assert out["quota_text"] == "积分 3,552"
    assert out["quota_breakdown"] == "奖励积分 3,552"
    assert "_points" not in out


def test_wallet_breakdown_all_zero_lists_all(channel_cls):
    """全 0 钱包列全部（便于看出确实没有），用中文名兜底。"""
    g = _namespace(channel_cls)
    bd = g["_wallet_breakdown"]({"total_balance": 0, "wallets": [
        {"public_wallet_type": "reward", "balance": 0, "display": False},
        {"public_wallet_type": "subscription", "balance": 0, "display": False},
    ]})
    assert bd == "奖励积分 0 · 订阅积分 0"
    # 没有 wallets 数组 → 空串（quota_breakdown 省略）
    assert g["_wallet_breakdown"]({"total_balance": 5}) == ""


def test_campaign_text_in_schema_and_fields(channel_cls):
    """campaign_text 必须进 account_schema fields + ACCOUNT_FIELDS + metadata_badges
    （派生字段不声明 =「存了没生效」，BRIEF 红线）。"""
    schema = channel_cls.account_schema()
    keys = {f["key"] for f in schema["fields"]}
    assert "campaign_text" in keys
    assert "campaign_text" in channel_cls.ACCOUNT_FIELDS
    assert "campaign_text" in schema["metadata_badges"]


def test_do_checkin_user_active_before_task_complete(channel_cls):
    order = []

    async def fake_active(p):
        order.append("user-info")
        return True

    async def fake_task(p, method, path, *, json_body=None, params=None, last=None):
        order.append("task-list" if path.endswith("task-list") else "task-complete")
        if path.endswith("task-list"):
            return [{"task_id": "daily_signin", "client_triggered": True}]
        return {}

    _patch_namespace(channel_cls, _task_json=fake_task, _report_user_active=fake_active)
    p = _make_provider(channel_cls, password="Bearer at")
    _run(_namespace(channel_cls)["_do_checkin"](p))
    assert order[0] == "user-info"
    assert "task-complete" in order


def test_report_user_active_hits_desktop_fingerprint_and_all_hosts(channel_cls):
    """user-info 活动上报：整套桌面端业务头 + 双 host 依次尝试；非 0/网络错都算未触发。"""
    g = _namespace(channel_cls)
    calls = []

    class _Resp:
        def __init__(self, status=200, body='{"code":0}'):
            self.status = status
            self._body = body
        async def text(self):
            return self._body

    class _Ctx:
        def __init__(self, resp):
            self._resp = resp
        async def __aenter__(self):
            return self._resp
        async def __aexit__(self, *a):
            return False

    class _Sess:
        async def __aenter__(self):
            return self
        async def __aexit__(self, *a):
            return False
        def post(self, url, headers=None, json=None, timeout=None):
            calls.append({"url": url, "headers": headers, "json": json, "timeout": timeout})
            return _Ctx(_Resp())

    p = _make_provider(channel_cls, password="Bearer at", refresh_token=_jwt(
        {"source_id": "autoclaw", "device_id": "dev-claim"}))
    p.device_id = "dev-account"
    p._make_session = lambda: _Sess()

    assert _run(g["_post_user_info"](p, "Bearer at", "dev-account",
                                     "https://autoglm-api.autoglm.ai")) is True
    req = calls[0]
    assert req["url"] == "https://autoglm-api.autoglm.ai/userapi/v1/user-info"
    h = req["headers"]
    # 整套桌面端指纹：极简头 code=0 但不发奖励，缺一件都白打
    assert h["X-Channel"] == "AutoClaw20"
    assert h["X-Version"] == "2.2.0"
    assert h["X-Tm"] == "win-x64"
    assert h["User-Agent"] == "AutoClaw/2.2.0 (win-x64)"
    assert h["X-Product"] == "autoclaw"
    assert h["X-Auth-Appid"] == "100003"
    assert h["X-Auth-Sign"] == g["_md5_hex"](
        f"100003&{h['X-Auth-TimeStamp']}&38d2391985e2369a5fb8227d8e6cd5e5")
    assert h["Authorization"] == "Bearer at"
    assert len(h["X-Trace-Id"]) == 32   # 上游 randomHex(16)
    assert req["json"] == {"source_id": "autoclaw", "device_id": "dev-account"}
    assert req["timeout"] == 15

    # 上游非 0 → False；HTTP 400 → False；网络异常 → False（绝不抛）
    class _Bad(_Sess):
        def post(self, url, headers=None, json=None, timeout=None):
            return _Ctx(_Resp(body='{"code":410000,"msg":"未登录"}'))
    p._make_session = lambda: _Bad()
    assert _run(g["_post_user_info"](p, "Bearer at", "dev-account",
                                     "https://autoglm-api.autoglm.ai")) is False

    class _Dead(_Sess):
        def post(self, url, headers=None, json=None, timeout=None):
            raise RuntimeError("conn refused")
    p._make_session = lambda: _Dead()
    assert _run(g["_post_user_info"](p, "Bearer at", "dev-account",
                                     "https://autoglm-api.autoglm.ai")) is False


def test_report_user_active_device_id_prefers_account_then_jwt(channel_cls):
    """device_id 取值：账号字段 > access token JWT claim > refresh token JWT claim。"""
    # 用独立模块实例：exec 命名空间的 `_report_user_active` 会被前面的用例 patch 成桩且不还原
    mod = _module()
    seen = []

    async def fake_post(p, at, device_id, base):
        seen.append(device_id)
        return True

    mod._post_user_info = fake_post
    p = _make_provider(channel_cls, password="Bearer " + _jwt({"device_id": "dev-from-at"}),
                       refresh_token=_jwt({"device_id": "dev-from-rt"}))
    p.device_id = "dev-account"
    _run(mod._report_user_active(p))
    assert seen == ["dev-account"]

    p2 = _make_provider(channel_cls, password="Bearer " + _jwt({"device_id": "dev-from-at"}),
                        refresh_token=_jwt({"device_id": "dev-from-rt"}))
    _run(mod._report_user_active(p2))
    assert seen[1] == "dev-from-at"

    p3 = _make_provider(channel_cls, password="Bearer at-plain",
                        refresh_token=_jwt({"device_id": "dev-from-rt"}))
    _run(mod._report_user_active(p3))
    assert seen[2] == "dev-from-rt"

    # 双 host：第一台没接受换第二台（对齐 magpie hosts 循环）
    hosts = []

    async def fake_post_two(p, at, device_id, base):
        hosts.append(base)
        return len(hosts) == 2

    mod._post_user_info = fake_post_two
    p4 = _make_provider(channel_cls, password="Bearer at",
                        refresh_token=_jwt({"source_id": "autoclaw"}))
    assert _run(mod._report_user_active(p4)) is True
    assert len(hosts) == 2


def test_checkin_fields_badge(channel_cls):
    g = _namespace(channel_cls)

    async def fake_do(p):
        return {"reward": 400, "done": 1, "failed": 0, "details": {"daily_signin": "+400"},
                "activity": True}

    _patch_namespace(channel_cls, _do_checkin=fake_do)
    p = _make_provider(channel_cls)
    fields = _run(g["_checkin_fields"](p))
    assert fields["last_checkin"] == "已签到 +400"
    assert fields["last_checkin_status"].endswith("|ok|+400")


def test_checkin_fields_badge_notes_missing_activity(channel_cls):
    """user-info 未被接受（activity=False）→ 徽标如实附注「登录活动奖励未触发」，状态不变。"""
    g = _namespace(channel_cls)

    async def fake_do(p):
        return {"reward": 400, "done": 1, "failed": 0, "details": {"daily_signin": "+400"},
                "activity": False}

    _patch_namespace(channel_cls, _do_checkin=fake_do)
    p = _make_provider(channel_cls)
    fields = _run(g["_checkin_fields"](p))
    assert fields["last_checkin"] == "已签到 +400（登录活动奖励未触发）"
    assert fields["last_checkin_status"].endswith("|ok|+400")   # 签到状态不受活动奖励影响


def test_perform_action_sync_quota(channel_cls):
    async def fake_points(p):
        return {"quota_text": "积分 1,234", "_points": 1234}

    _patch_namespace(channel_cls, _fetch_points_detail=fake_points)
    p = _make_provider(channel_cls, password="Bearer at")
    p.expires_at = str(int(time.time()) + 7200)
    fields = _run(channel_cls._spec_hooks["perform_action"](
        p, "sync_quota", {"password": "Bearer at", "region": "global"}))
    assert fields == {"quota_text": "积分 1,234"}


def test_perform_action_sync_quota_funded_clears_condition(channel_cls, monkeypatch):
    """sync_quota 读到正积分 → 清「额度耗尽」条件态（6 小时周期的恢复出口）。"""
    async def fake_points(p):
        return {"quota_text": "积分 4,321", "_points": 4321}

    cleared: list = []
    _patch_namespace(channel_cls, _fetch_points_detail=fake_points)
    _patch_pool(monkeypatch, cleared)
    p = _make_provider(channel_cls, password="Bearer at")
    p.expires_at = str(int(time.time()) + 7200)
    fields = _run(channel_cls._spec_hooks["perform_action"](
        p, "sync_quota", {"password": "Bearer at", "region": "global"}))
    assert fields["quota_text"] == "积分 4,321"
    assert cleared == ["test"]


def test_perform_action_sync_quota_zero_points_no_clear(channel_cls, monkeypatch):
    """积分 0 不解冻。"""
    async def fake_points(p):
        return {"quota_text": "积分 0", "_points": 0}

    cleared: list = []
    _patch_namespace(channel_cls, _fetch_points_detail=fake_points)
    _patch_pool(monkeypatch, cleared)
    p = _make_provider(channel_cls, password="Bearer at")
    p.expires_at = str(int(time.time()) + 7200)
    _run(channel_cls._spec_hooks["perform_action"](
        p, "sync_quota", {"password": "Bearer at", "region": "global"}))
    assert cleared == []


def test_perform_action_checkin_skipped_when_done(channel_cls):
    from datetime import datetime
    today = datetime.now().strftime("%Y-%m-%d")
    p = _make_provider(channel_cls, password="Bearer at")

    async def fail_points(p):
        raise HTTPException(status_code=502, detail="wallets 不可达")

    _patch_namespace(channel_cls, _fetch_points_detail=fail_points)
    fields = _run(channel_cls._spec_hooks["perform_action"](
        p, "checkin", {"password": "Bearer at", "last_checkin_status": f"{today}|ok"}))
    assert fields == {}


def _patch_pool(monkeypatch, cleared: list):
    """把框架解冻入口换成记账桩（helper 内部延迟 import rate_limiter）。"""

    class _Pool:
        def clear_runtime_freeze_on_success(self, username):
            cleared.append(username)
            return True

    import rate_limiter as _rl
    monkeypatch.setattr(_rl.ModelClientPool, "get_provider_pool",
                        classmethod(lambda cls, name: _Pool()))


def test_perform_action_checkin_already_signed_funded_clears_condition(channel_cls, monkeypatch):
    """当日已签 + 积分 > 0 → 就地清「额度耗尽」条件态（已签拿不到框架 ok 解冻，这里是
    额度耗尽账号当日唯一的恢复出口）。"""
    from datetime import datetime
    today = datetime.now().strftime("%Y-%m-%d")
    p = _make_provider(channel_cls, password="Bearer at")

    async def fake_points(p):
        return {"quota_text": "积分 500", "_points": 500}

    cleared: list = []
    _patch_namespace(channel_cls, _fetch_points_detail=fake_points)
    _patch_pool(monkeypatch, cleared)
    fields = _run(channel_cls._spec_hooks["perform_action"](
        p, "checkin", {"password": "Bearer at", "last_checkin_status": f"{today}|ok"}))
    assert fields == {"quota_text": "积分 500"}
    assert cleared == ["test"]


def test_perform_action_checkin_already_signed_zero_points_no_clear(channel_cls, monkeypatch):
    """积分 0 不得解冻（读到 0 只证明仍无额度）。"""
    from datetime import datetime
    today = datetime.now().strftime("%Y-%m-%d")
    p = _make_provider(channel_cls, password="Bearer at")

    async def fake_points(p):
        return {"quota_text": "积分 0", "_points": 0}

    cleared: list = []
    _patch_namespace(channel_cls, _fetch_points_detail=fake_points)
    _patch_pool(monkeypatch, cleared)
    fields = _run(channel_cls._spec_hooks["perform_action"](
        p, "checkin", {"password": "Bearer at", "last_checkin_status": f"{today}|ok"}))
    assert fields == {"quota_text": "积分 0"}
    assert cleared == []


def test_perform_action_checkin_quota_failed_but_funded_clears_condition(channel_cls, monkeypatch):
    """签到撞额度 403（failed，框架不解冻）但积分已回正 → 签到后拉积分就地解冻。"""
    today = time.strftime("%Y-%m-%d")

    async def fake_checkin(p):
        return {"last_checkin": "签到失败",
                "last_checkin_status": f"{today}|fail"}

    async def fake_points(p):
        return {"quota_text": "积分 800", "_points": 800}

    cleared: list = []
    _patch_namespace(channel_cls, _checkin_fields=fake_checkin, _fetch_points_detail=fake_points)
    _patch_pool(monkeypatch, cleared)
    p = _make_provider(channel_cls, password="Bearer at")
    p.expires_at = str(int(time.time()) + 7200)
    fields = _run(channel_cls._spec_hooks["perform_action"](
        p, "checkin", {"password": "Bearer at", "last_checkin_status": "2000-01-01|fail"}))
    assert fields["_error"] == "签到未完成（一个任务都没签成）"
    assert fields["quota_text"] == "积分 800"
    assert cleared == ["test"]


def test_perform_action_checkin_refreshes_quota(channel_cls):
    """签到赚的分到账后顺手回刷积分——手动「立即签到」后账号列表立刻显示新余额。"""
    calls = []

    async def fake_checkin(p):
        calls.append("checkin")
        return {"last_checkin": "已签到 +400",
                "last_checkin_status": f"{time.strftime('%Y-%m-%d')}|ok|+400"}

    async def fake_points(p):
        calls.append("points")
        return {"quota_text": "积分 400", "_points": 400}

    _patch_namespace(channel_cls, _checkin_fields=fake_checkin, _fetch_points_detail=fake_points)
    p = _make_provider(channel_cls, password="Bearer at")
    p.expires_at = str(int(time.time()) + 7200)
    fields = _run(channel_cls._spec_hooks["perform_action"](
        p, "checkin", {"password": "Bearer at", "last_checkin_status": "2000-01-01|fail"}))
    assert fields["last_checkin"] == "已签到 +400"
    assert fields["quota_text"] == "积分 400"
    # 先签到后拉积分（顺序不能反，否则积分是签到前的值）
    assert calls == ["checkin", "points"]


def test_perform_action_unknown_raises(channel_cls):
    p = _make_provider(channel_cls, password="Bearer at")
    p.expires_at = str(int(time.time()) + 7200)
    with pytest.raises(ValueError):
        _run(channel_cls._spec_hooks["perform_action"](
            p, "nope", {"password": "Bearer at"}))


def test_refresh_auth_composite_best_effort(channel_cls):
    async def fake_points(p):
        return {"quota_text": "积分 9", "_points": 9}

    async def fake_checkin(p):
        return {"last_checkin": "已签到", "last_checkin_status": "2026-01-01|ok"}

    _patch_namespace(channel_cls, _fetch_points_detail=fake_points, _checkin_fields=fake_checkin)
    p = _make_provider(channel_cls, password="Bearer at")
    p.expires_at = str(int(time.time()) + 7200)
    p.refresh_token = "rt"
    fields = _run(channel_cls._spec_hooks["refresh_auth"](
        p, {"password": "Bearer at", "refresh_token": "rt", "region": "global"}))
    assert fields["quota_text"] == "积分 9"
    assert fields["last_checkin"] == "已签到"


def test_is_init_and_check_auth(channel_cls):
    p = _make_provider(channel_cls, password="")
    assert channel_cls._spec_hooks["is_init"](p) is False
    p.password = "Bearer at"
    assert channel_cls._spec_hooks["is_init"](p) is True
    assert _run(channel_cls._spec_hooks["check_auth"](p)) is True
    p.password = '{"accessToken":"x"}'
    assert _run(channel_cls._spec_hooks["check_auth"](p)) is True
