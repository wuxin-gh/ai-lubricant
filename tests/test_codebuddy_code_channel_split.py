"""CodeBuddy 代码渠道国内/国际版拆分契约（specs/codebuddy_code_channel_cn.py / _intl.py）。

拆分自原 CN/Intl 双路由单文件 spec（2026-09-12）。本测试锁住拆分后的行为契约：

1. 两份 spec 都能被 code_loader 加载（普通类 + 可识别钩子）；
2. 接入域名**不写死在代码里**——全部出站路径从渠道配置 p.base_url 拼派，
   X-Domain 头默认取渠道地址 host，账号 domain 字段可覆盖（文档站
   code-channel-ai.md 硬性规则 4：域名写死=骗用户，填了不生效）；
3. 设备码流返回形态符合框架扫描器契约：begin 必带 task_type="device_code"
   （admin._invoke_begin_device_flow 缺失直接 500），poll 只认
   {"status": "pending"/"authorized"/"expired"} + account_data；
4. 11128 风控脱敏核心行为（workbuddy2api 逆向对齐，2026-09-12 实测修复）：
   SDK 变体身份句（逗号续接）按核心片段改写、键值整段剥离、developer→system、
   tool_choice any→required、幂等、不污染原对象。

specs/ 在 .gitignore 内、由使用者自持，文件不存在时整个模块跳过。
"""
from __future__ import annotations

import asyncio
import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest

from providers.code_loader import load_code_provider_class, invalidate_cache

_SPECS_DIR = Path(__file__).resolve().parent.parent / "specs"
_VARIANTS = {
    "cn": {
        "path": _SPECS_DIR / "codebuddy_code_channel_cn.py",
        "channel": "codebuddy-cn-test",
        # 2026-09-30：CN 文件已对齐现网 codebuddy-tencent 实际在跑的源码（intl_v2 血统
        # + CN 域名），类名/域名/UA 全部随之变化（旧独立 CodeBuddyCNChannel 血统弃用）。
        "cls_name": "CodeBuddyIntlChannel",
        "display_name": "CodeBuddy / WorkBuddy（国际版 v2）",
        # 写死常量期望（现网 CN 单域名全家桶）：
        "chat_base": "https://www.codebuddy.cn",         # 聊天/授权/刷新/模型/签到/余额
        "billing_base": "https://www.codebuddy.cn",
        "x_domain": "www.codebuddy.cn",
    },
    "intl": {
        "path": _SPECS_DIR / "codebuddy_code_channel_intl.py",
        "channel": "codebuddy-intl-test",
        "cls_name": "CodeBuddyIntlChannel",
        "display_name": "CodeBuddy / WorkBuddy（国际版）",
        # 写死常量期望（workbuddy.ai 全家桶单域名）：
        "chat_base": "https://www.workbuddy.ai",
        "billing_base": "https://www.workbuddy.ai",
        "x_domain": "www.workbuddy.ai",
    },
}

_missing = [v["channel"] for v in _VARIANTS.values() if not v["path"].exists()]
if _missing:
    pytest.skip(f"specs/codebuddy_code_channel_{{cn,intl}}.py 不存在（使用者自持）: {_missing}", allow_module_level=True)

for _v in _VARIANTS.values():
    _v["source"] = _v["path"].read_text(encoding="utf-8")


@pytest.fixture(params=list(_VARIANTS), ids=list(_VARIANTS), scope="module")
def variant(request):
    """参数化夹具：逐版本跑同一套契约断言（variant 与 channel_cls 用同一实例，避免笛卡尔积）。"""
    return _VARIANTS[request.param]


@pytest.fixture(scope="module")
def channel_cls(variant):
    """当前 variant 的适配器类（同一 variant 配对，不独立参数化）。"""
    cls = load_code_provider_class(variant["channel"], variant["source"])
    yield cls
    invalidate_cache(variant["channel"])


def _module(v):
    """加载 spec 模块本身（拿模块级 helper；与 code_loader 的 exec 命名空间同一套定义）。"""
    spec = importlib.util.spec_from_file_location(v["path"].stem + "_module", v["path"])
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _stub(v, **extra):
    """池外实例 stub：模块级 helper 与静态钩子首参 p 都是鸭子类型。extra 覆盖默认值。

    base_url 默认塞一个**配错的地址**：接入点写死设计下它不该参与寻址。"""
    values = dict(
        base_url="https://misconfigured.example/v2", api_key="tok", username="tester",
        user_id="uid-1", enterprise_id="", domain="", proxy=None)
    values.update(extra)
    return SimpleNamespace(**values)


class _FakeResp:
    """最小响应 stub：async with 兼容（begin/poll 里 `async with session.get/post(...)`）。"""
    status = 200

    def __init__(self, env):
        import json as _json
        self._env = _json.dumps(env)

    async def text(self):
        return self._env

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _FakeSessionCtx:
    """p._make_session() 的替身：post/get 按 URL 分发返回预置 env（对齐 workbuddy2api
    真实流程的三端点：auth/state、auth/token、login/account）。routes=GET 路由，
    routes_post=POST 路由；未命中的路径返回 404 信封。"""

    def __init__(self, routes: dict | None = None, routes_post: dict | None = None):
        self._routes = routes or {}
        self._routes_post = routes_post or {}

    async def __aenter__(self):
        routes, routes_post = self._routes, self._routes_post

        class _S:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            def get(self, url, **kw):
                for frag, env in routes.items():
                    if frag in url:
                        return _FakeResp(env)
                return _FakeResp({"code": 404, "msg": "no route"})

            def post(self, url, **kw):
                for frag, env in routes_post.items():
                    if frag in url:
                        return _FakeResp(env)
                return _FakeResp({"code": 404, "msg": "no route"})

        return _S()

    async def __aexit__(self, *exc):
        return False


# ==================== 加载与声明 ====================

def test_spec_loads_with_expected_hooks(channel_cls):
    assert {
        "account_schema", "headers", "payload", "init_auth",
        "begin_device_flow", "poll_device_flow", "refresh_auth", "fetch_models",
        "stream_chat",
    }.issubset(channel_cls._spec_hooks)
    # 接入点写死：base_url（框架全部出站路径）+ build_url（聊天 URL）覆盖钩子必须在。
    assert "base_url" in channel_cls._spec_hooks
    assert "build_url" in channel_cls._spec_hooks


def test_class_flags(channel_cls):
    assert channel_cls.SUPPORTS_MULTI_MESSAGES is True
    # token 自愈 + 签到挂 init_auth 检测链路 + 账号动作 refresh_auth 兜底。
    assert channel_cls.SUPPORTS_TOKEN_AUTO_REFRESH is True
    assert channel_cls.SCHEDULED_REFRESH is True
    # 上游按自家 CLI 校验请求头，必须关掉框架伪装头。
    assert channel_cls.APPLY_CLIENT_PRESET is False
    # 接入点写死在常量里：渠道地址表单可留空（豁免必填校验）。
    assert channel_cls.REQUIRES_BASE_URL is False
    # 区域不再进账号字段——选国内/国际由「贴哪个 spec 的渠道」决定。
    assert "region" not in channel_cls.ACCOUNT_FIELDS


def test_account_schema_no_region(variant, channel_cls):
    schema = channel_cls.account_schema()
    keys = {f["key"] for f in schema["fields"]}
    base_keys = {"password", "user_id", "enterprise_id", "domain", "refresh_token"}
    if variant["channel"] == "codebuddy-cn-test":
        # CN 账号信息展示：设备码授权回填 uin/account_type（旧 intl 版未做，保持不动）。
        assert keys == base_keys | {"uin", "account_type"}
    else:
        assert keys == base_keys
    assert schema["display_name"] == variant["display_name"]
    assert schema["auth_start"]["mode"] == "device_code"
    assert "last_checkin" in schema["metadata_badges"]
    # 签到 / 余额是独立账号动作（不寄生 refresh_auth），各配各的调度与手动按钮。
    actions = {a["id"]: a for a in schema["account_actions"]}
    assert set(actions) == {"checkin", "sync_balance"}
    assert actions["checkin"]["display"]["badge_field"] == "last_checkin"
    assert actions["sync_balance"]["display"]["value_field"] == "credit_remain"
    assert "perform_action" in channel_cls._spec_hooks


# ==================== 账号信息展示（CN：uin/account_type 落库 + 存量回填）====================

def test_cn_poll_captures_uin_and_account_type(variant):
    """CN 设备码授权完成时从 login/account 落 uin / account_type（账号信息展示用）。

    仅 CN 版做（旧 intl 版未加，不回归它）。"""
    if variant["channel"] != "codebuddy-cn-test":
        pytest.skip("账号信息回填仅 CN 版")
    mod = _module(variant)
    p = _stub(variant)
    p._make_session = lambda **kw: _FakeSessionCtx({
        "/v2/plugin/auth/token": {"code": 0, "msg": "",
                                  "data": {"accessToken": "tok-x", "refreshToken": "rt-x",
                                           "domain": "copilot.tencent.com"}},
        "/v2/plugin/login/account": {"code": 0, "msg": "",
                                     "data": {"uid": "u-x", "nickname": "nick-x",
                                              "uin": "450701700171", "type": "personal"}},
    })
    r = asyncio.run(getattr(mod, variant["cls_name"]).poll_device_flow(p, {"state": "s"}))
    ad = r["account_data"]
    assert ad["uin"] == "450701700171"
    assert ad["account_type"] == "personal"
    assert ad["user_id"] == "u-x"


def test_cn_fetch_profile_adopts_sole_entry(variant):
    """_fetch_profile：唯一条目才采纳（防串号），返回非空 uin/account_type/user_id。"""
    if variant["channel"] != "codebuddy-cn-test":
        pytest.skip("_fetch_profile 仅 CN 版")
    mod = _module(variant)
    p = _stub(variant, user_id="")
    p._make_session = lambda **kw: _FakeSessionCtx({
        "/v2/plugin/accounts": {"code": 0, "msg": "", "data": {"accounts": [
            {"uid": "u-only", "uin": "999", "type": "enterprise"}]}}})
    got = asyncio.run(mod._fetch_profile(p))
    assert got == {"uin": "999", "account_type": "enterprise", "user_id": "u-only"}


def test_cn_fetch_profile_uid_match_over_multiple(variant):
    """多条条目时按 uid 命中采纳；无命中且多条 → 返回 {}（宁缺勿错）。"""
    if variant["channel"] != "codebuddy-cn-test":
        pytest.skip("_fetch_profile 仅 CN 版")
    mod = _module(variant)
    entries = {"code": 0, "msg": "", "data": {"accounts": [
        {"uid": "u-other", "uin": "111", "type": "personal"},
        {"uid": "u-me", "uin": "222", "type": "enterprise"}]}}
    p = _stub(variant, user_id="u-me")
    p._make_session = lambda **kw: _FakeSessionCtx({"/v2/plugin/accounts": entries})
    assert asyncio.run(mod._fetch_profile(p))["uin"] == "222"

    p2 = _stub(variant, user_id="u-nomatch")
    p2._make_session = lambda **kw: _FakeSessionCtx({"/v2/plugin/accounts": entries})
    assert asyncio.run(mod._fetch_profile(p2)) == {}


def test_cn_init_auth_backfills_profile(variant):
    """init_auth：当日已签 + 缺 uin → 仍查 plugin/accounts 回填账号信息并持久化。"""
    if variant["channel"] != "codebuddy-cn-test":
        pytest.skip("账号信息回填仅 CN 版")
    mod = _module(variant)
    cls = getattr(mod, variant["cls_name"])
    p = _stub(variant, api_key="tok", user_id="u-me")
    # 当日已签（避免触发签到链路），uin 为空 → 走回填。
    p.last_checkin_status = f"{mod._today_key()}|ok|+100"
    p.uin = ""
    persisted: dict = {}

    async def _persist(fields):
        persisted.update(fields)

    p.persist_account_fields = _persist
    p._make_session = lambda **kw: _FakeSessionCtx({
        "/v2/plugin/accounts": {"code": 0, "msg": "", "data": {"accounts": [
            {"uid": "u-me", "uin": "4507", "type": "personal"}]}}})
    ok = asyncio.run(cls.init_auth(p, True))
    assert ok is True
    assert persisted.get("uin") == "4507"
    assert persisted.get("account_type") == "personal"


# ==================== 模型列表（console 动态目录，仅 CN 版）====================

def test_cn_fetch_models_dynamic_cli_whitelist(variant):
    """fetch_models 走 console 企业端点：按 agents[cli].models 白名单顺序输出，
    从 models[] 查字段（max_input_tokens / supports_xxx / reasoning 档位）。"""
    if variant["channel"] != "codebuddy-cn-test":
        pytest.skip("动态模型列表仅 CN 版（现网 intl_v2 血统）")
    mod = _module(variant)
    cls = getattr(mod, variant["cls_name"])
    p = _stub(variant, api_key="tok")
    # p.PROVIDER_NAME 是适配器属性，stub 上补一个
    p.PROVIDER_NAME = "codebuddy-cn-test"
    p._make_session = lambda **kw: _FakeSessionCtx({
        "/console/enterprises/personal/models": {
            "code": 0, "msg": "OK",
            "data": {
                "models": [
                    {"id": "hy3", "name": "hy3", "maxInputTokens": 192000,
                     "maxOutputTokens": 64000, "supportsImages": False,
                     "reasoning": {"defaultEffort": "high", "supportedEfforts": ["high"]}},
                    {"id": "glm-5.3", "name": "GLM-5.3", "maxInputTokens": 1000000,
                     "maxOutputTokens": 131072, "supportsReasoning": True,
                     "reasoning": {"defaultEffort": "medium",
                                   "supportedEfforts": ["low", "medium", "high"]}},
                    {"id": "nes-x", "name": "embed", "maxInputTokens": 8000,
                     "maxOutputTokens": 100},          # 非对话（前缀 + tiny 输出）→ 剔
                    {"id": "img-gen", "name": "img", "tags": ["text-to-image"],
                     "maxInputTokens": 8000, "maxOutputTokens": 1000},  # 图片生成 → 剔
                    {"id": "dead-m", "name": "dead", "disabled": True,
                     "maxInputTokens": 8000, "maxOutputTokens": 1000},  # disabled → 剔
                ],
                "agents": [
                    {"name": "cli", "description": "cli agent",
                     "models": ["hy3", "glm-5.3", "nes-x", "img-gen", "dead-m", "hy3"]},
                ],
            },
        }})
    models = asyncio.run(cls.fetch_models(p))
    ids = [m["id"] for m in models]
    # 白名单顺序 + 去重 + disabled/非对话剔除
    assert ids == ["hy3", "glm-5.3"], ids
    hy3 = models[0]
    assert hy3["max_input_tokens"] == 192000 and hy3["max_output_tokens"] == 64000
    assert hy3["default_effort"] == "high" and hy3["supported_efforts"] == ["high"]
    assert hy3["upstream_id"] == "hy3" and hy3["object"] == "model"


def test_cn_fetch_models_failure_sets_error(variant):
    """HTTP 非 200 / 业务码非 0 → 写 _last_fetch_models_error 返回空（不静态兜底）。"""
    if variant["channel"] != "codebuddy-cn-test":
        pytest.skip("动态模型列表仅 CN 版")
    mod = _module(variant)
    cls = getattr(mod, variant["cls_name"])

    class _BadResp:
        status = 401
        async def text(self):
            return "unauthorized"
        async def __aenter__(self):
            return self
        async def __aexit__(self, *a):
            return False

    class _BadSession:
        async def __aenter__(self):
            return self
        async def __aexit__(self, *a):
            return False
        def get(self, url, **kw):
            return _BadResp()

    p = _stub(variant, api_key="tok")
    p.PROVIDER_NAME = "codebuddy-cn-test"
    p._make_session = lambda **kw: _BadSession()
    models = asyncio.run(cls.fetch_models(p))
    assert models == []
    assert "401" in p._last_fetch_models_error

    # 业务码非 0
    p2 = _stub(variant, api_key="tok")
    p2.PROVIDER_NAME = "codebuddy-cn-test"
    p2._make_session = lambda **kw: _FakeSessionCtx({
        "/console/enterprises/personal/models": {"code": 11217, "msg": "no"}})
    assert asyncio.run(cls.fetch_models(p2)) == []
    assert "11217" in p2._last_fetch_models_error


def test_cn_parse_console_models_fallback_all_models(variant):
    """无 agents[cli] 声明 → 退回全量 models[]（panel v3 面同口径，不空手而归）。"""
    if variant["channel"] != "codebuddy-cn-test":
        pytest.skip("动态模型列表仅 CN 版")
    mod = _module(variant)
    env = {"code": 0, "data": {"models": [
        {"id": "hy3", "name": "hy3", "maxInputTokens": 192000, "maxOutputTokens": 64000},
        {"id": "glm-5.3", "name": "GLM-5.3", "maxInputTokens": 1000000,
         "maxOutputTokens": 131072},
    ]}}
    out = mod._parse_console_models(env, "prov")
    assert [m["id"] for m in out] == ["hy3", "glm-5.3"]


def test_cn_parse_console_models_agents_only_shape(variant):
    """实测响应形态（2026-09-30 用户提供）：只有 data.agents、agent 无 name 字段
    （按 description「cli agent」命中）、无 data.models → 按白名单 id 建最小条目。"""
    if variant["channel"] != "codebuddy-cn-test":
        pytest.skip("动态模型列表仅 CN 版")
    mod = _module(variant)
    env = {"code": 0, "msg": "OK", "requestId": "116f5a86", "data": {"agents": [
        {"commands": ["init", "compact", "statusline", "insights"],
         "description": "cli agent", "instructions": "cli-agent-prompt",
         "models": ["auto", "hy4-preview", "hy3", "hy3-x", "deepseek-v4.1-flash",
                    "glm-5.3", "glm-5.3-flash", "glm-5.2", "glm-5.1", "glm-5v-turbo",
                    "kimi-k3-1", "kimi-k2.8-preview", "kimi-k2.7", "kimi-k2.6",
                    "minimax-m3", "deepseek-v4-pro"]}]}}
    out = mod._parse_console_models(env, "prov")
    ids = [m["id"] for m in out]
    assert ids == ["auto", "hy4-preview", "hy3", "hy3-x", "deepseek-v4.1-flash",
                   "glm-5.3", "glm-5.3-flash", "glm-5.2", "glm-5.1", "glm-5v-turbo",
                   "kimi-k3-1", "kimi-k2.8-preview", "kimi-k2.7", "kimi-k2.6",
                   "minimax-m3", "deepseek-v4-pro"], ids
    assert out[0]["upstream_id"] == "auto" and out[0]["name"] == "auto"


# ==================== 接入点写死（无视渠道配置，运营决策 2026-09-12）====================

def test_base_hardcoded_ignores_channel_config(variant):
    """接入点写死在常量里：渠道配置的 base_url 无论填什么都参与不了寻址。"""
    mod = _module(variant)
    p_bad = _stub(variant, base_url="https://garbage.example/v2/")  # 配错也不会引起 404
    assert mod._base(p_bad) == variant["chat_base"]
    assert mod._base(p_bad, "billing") == variant["billing_base"]


def test_x_domain_defaults_to_spec_constant(variant):
    mod = _module(variant)
    p = _stub(variant, base_url="https://garbage.example/v2/")
    # X-Domain 默认 = spec 常量（不是渠道地址 host）；Origin = 产品官网（billing 域）。
    assert mod._billing_headers(p)["X-Domain"] == variant["x_domain"]
    h = getattr(mod, variant["cls_name"]).headers(p, {}, None)
    assert h["X-Domain"] == variant["x_domain"]
    assert h["Origin"] == variant["billing_base"]
    # UA 按 variant：CN（现网 intl_v2 血统）三段式带版本；旧 intl 两段式。
    if variant["channel"] == "codebuddy-cn-test":
        assert h["User-Agent"] == "WorkBuddy/5.5.4 WorkBuddy AI/5.5.4 CLI/2.137.1"
    else:
        assert h["User-Agent"] == "CLI/2.63.2 CodeBuddy/2.63.2"
    # 账号 domain 字段仍可覆盖
    p.domain = "my.proxy.example"
    assert mod._billing_headers(p)["X-Domain"] == "my.proxy.example"


def test_addressing_hooks_hardcoded(variant):
    """base_url/build_url 覆盖钩子返回写死常量——协议行 path 与渠道地址全不参与。"""
    mod = _module(variant)
    cls = getattr(mod, variant["cls_name"])
    p = _stub(variant, base_url="https://garbage.example/v2/")
    assert cls.base_url(p) == variant["chat_base"]
    assert cls.build_url(p, {}) == variant["chat_base"] + "/v2/chat/completions"


# ==================== 强制流式（上游只认流式，11101 防护）====================

def test_stream_chat_forces_upstream_stream(variant):
    """出站前把渠道态 upstream_stream 钉成 True：协议行配 auto/固定关也不发非流式
    请求（非流式 400 code=11101「Non-stream chat request is currently not supported」）。"""
    mod = _module(variant)

    async def fake_stream(p, model_id, messages, **kw):
        yield {"content": "ok", "thinking": "", "tool_calls": []}

    mod.CustomProvider = SimpleNamespace(_do_stream_chat=fake_stream)

    # 渠道态上游流式 = auto → 出站后必须被钉成 True
    state = SimpleNamespace(upstream_stream="auto")
    p = _stub(variant)
    p._channel = SimpleNamespace(_state=state)

    async def collect():
        frames = []
        async for f in getattr(mod, variant["cls_name"]).stream_chat(p, "m1", []):
            frames.append(f)
        return frames

    frames = asyncio.run(collect())
    assert frames and frames[0]["content"] == "ok"
    assert state.upstream_stream is True

    # 渠道态 = False（固定关）→ 同样被钉住
    state2 = SimpleNamespace(upstream_stream=False)
    p2 = _stub(variant)
    p2._channel = SimpleNamespace(_state=state2)

    async def collect2():
        async for f in getattr(mod, variant["cls_name"]).stream_chat(p2, "m1", []):
            pass

    asyncio.run(collect2())
    assert state2.upstream_stream is True

    # 池外实例（无渠道挂载）不炸、照常走流式
    p3 = _stub(variant)
    p3._channel = None

    async def collect3():
        frames = []
        async for f in getattr(mod, variant["cls_name"]).stream_chat(p3, "m1", []):
            frames.append(f)
        return frames

    assert asyncio.run(collect3())[0]["content"] == "ok"


# ==================== 设备码流形态（对齐 workbuddy2api cmd/login + admin 扫描器契约）====================

def test_begin_device_flow_shape(variant):
    """POST auth/state → 上游签发 {state, authUrl}，直接打开上游登录页（不自己拼 URL）。"""
    mod = _module(variant)
    upstream_url = ("https://www.workbuddy.cn/login/?platform=workbuddy"
                    "&state=s-uuid&version=5.3.14&loginSessionId=l-uuid")
    p = _stub(variant)
    p._make_session = lambda **kw: _FakeSessionCtx(
        routes_post={"/v2/plugin/auth/state": {"code": 0, "msg": "",
                                               "data": {"state": "s-uuid", "authUrl": upstream_url}}})
    result = asyncio.run(getattr(mod, variant["cls_name"]).begin_device_flow(p))
    # admin._invoke_begin_device_flow 强校验 task_type，缺失直接 500。
    assert result["task_type"] == "device_code"
    # authUrl 原样透传上游签发的登录页（workbuddy.cn 域，不重写成 base_url）。
    assert result["auth_url"] == upstream_url
    assert result["verification_uri"] == upstream_url
    assert result["poll_params"].get("state") == "s-uuid"
    assert int(result["expires_in"]) > 0 and int(result["interval"]) > 0


def test_begin_device_flow_requires_state_and_authurl(variant):
    mod = _module(variant)
    from fastapi import HTTPException
    for bad in ({"code": 0, "data": {"state": "s"}},                # 缺 authUrl
                {"code": 0, "data": {"authUrl": "https://x"}},      # 缺 state
                {"code": 11217, "msg": "no"}):                      # 业务码非 0
        p = _stub(variant)

        def _mk_session(bad=bad, **kw):
            return _FakeSessionCtx(routes_post={"/v2/plugin/auth/state": bad})

        p._make_session = _mk_session
        with pytest.raises(HTTPException):
            asyncio.run(getattr(mod, variant["cls_name"]).begin_device_flow(p))


def test_poll_device_flow_shapes(variant):
    """GET auth/token → 登录中=业务码≠0 / HTTP 非 200；完成=code0+token，再取 login/account。"""
    mod = _module(variant)

    def _p(routes):
        p = _stub(variant)
        p._make_session = lambda **kw: _FakeSessionCtx(routes)
        return p

    # 登录中：HTTP 200 + 业务码≠0（"login ing..."）→ pending
    r = asyncio.run(getattr(mod, variant["cls_name"]).poll_device_flow(
        _p({"/v2/plugin/auth/token": {"code": 11217, "msg": "login ing..."}}), {"state": "s1"}))
    assert r == {"status": "pending"}

    # HTTP 非 200（4xx/5xx）→ 抛出（扫描器当 pending 下轮重试）
    from fastapi import HTTPException
    p_503 = _stub(variant)

    class _BadResp:
        status = 503
        async def text(self):
            return "unavailable"
        async def __aenter__(self):
            return self
        async def __aexit__(self, *a):
            return False

    class _BadSession:
        async def __aenter__(self):
            return self
        async def __aexit__(self, *a):
            return False
        def get(self, url, **kw):
            return _BadResp()

    p_503._make_session = lambda **kw: _BadSession()
    with pytest.raises(HTTPException):
        asyncio.run(getattr(mod, variant["cls_name"]).poll_device_flow(p_503, {"state": "s2"}))

    # 完成：code0 + accessToken/refreshToken/domain → authorized；
    # login/account 补 uid/enterpriseId（补不齐时 plugin/accounts 兜底）；
    # account_data key ⊆ schema ∪ {原生字段 username, access_token} ∪ ACCOUNT_FIELDS
    r = asyncio.run(getattr(mod, variant["cls_name"]).poll_device_flow(
        _p({"/v2/plugin/auth/token": {"code": 0, "msg": "",
                                      "data": {"accessToken": "tok-x", "refreshToken": "rt-x",
                                               "domain": "copilot.tencent.com"}},
            "/v2/plugin/login/account": {"code": 0, "msg": "",
                                         "data": {"uid": "u-x", "enterpriseId": "ent-x"}}}),
        {"state": "s3"}))
    assert r["status"] == "authorized"
    ad = r["account_data"]
    assert ad["password"] == "tok-x" and ad["access_token"] == "tok-x"
    assert ad["refresh_token"] == "rt-x" and ad["user_id"] == "u-x" and ad["enterprise_id"] == "ent-x"
    assert ad["domain"] == "copilot.tencent.com"
    # username 有真实值（此处 login/account 只给 uid，按链回退到 uid）——不再是服务端占位名
    assert ad["username"] == "u-x"
    cls = getattr(mod, variant["cls_name"])
    schema_keys = {f["key"] for f in cls.account_schema()["fields"]}
    assert set(ad) <= schema_keys | {"access_token", "username"} | set(cls.ACCOUNT_FIELDS)

    # login/account + plugin/accounts 双路：login/account 给 uid，accounts 按 uid 命中补 username
    r = asyncio.run(getattr(mod, variant["cls_name"]).poll_device_flow(
        _p({"/v2/plugin/auth/token": {"code": 0, "msg": "",
                                      "data": {"accessToken": "tok-z", "refreshToken": "rt-z"}},
            "/v2/plugin/login/account": {"code": 0, "msg": "", "data": {"uid": "u-z"}},
            "/v2/plugin/accounts": {"code": 0, "msg": "",
                                    "data": {"accounts": [{"uid": "u-z", "username": "buddy@qq.com",
                                                           "nickname": "Buddy", "enterpriseId": "ent-z"}]}}}),
        {"state": "s5"}))
    ad = r["account_data"]
    assert ad["username"] == "buddy@qq.com" and ad["user_id"] == "u-z"
    assert ad["enterprise_id"] == "ent-z"

    # accounts 多条且 uid 无法命中 → **不盲取第一条**（串号源头：落库按 username 合并，
    # 拿错的 username 会把凭据覆盖进另一行已存在账号——2026-09-12 用户实测踩到）
    r = asyncio.run(getattr(mod, variant["cls_name"]).poll_device_flow(
        _p({"/v2/plugin/auth/token": {"code": 0, "msg": "",
                                      "data": {"accessToken": "tok-w", "refreshToken": "rt-w"}},
            "/v2/plugin/login/account": {"code": 0, "msg": "", "data": {"nickname": "Partial"}},
            "/v2/plugin/accounts": {"code": 0, "msg": "",
                                    "data": {"accounts": [{"uid": "u-a", "username": "a@qq.com"},
                                                           {"uid": "u-b", "username": "b@qq.com"}]}}}),
        {"state": "s6"}))
    ad = r["account_data"]
    assert "user_id" not in ad          # uid 无参照 + 多条 → 宁缺勿错
    assert ad["username"] == "Partial"  # login/account 自己给的信息保留

    # accounts 恰好唯一条目（无 uid 参照）→ 采纳
    r = asyncio.run(getattr(mod, variant["cls_name"]).poll_device_flow(
        _p({"/v2/plugin/auth/token": {"code": 0, "msg": "",
                                      "data": {"accessToken": "tok-v", "refreshToken": "rt-v"}},
            "/v2/plugin/login/account": {"code": 404, "msg": "", "data": {}},
            "/v2/plugin/accounts": {"code": 0, "msg": "",
                                    "data": {"accounts": [{"uid": "u-solo", "username": "solo@qq.com"}]}}}),
        {"state": "s7"}))
    ad = r["account_data"]
    assert ad["username"] == "solo@qq.com" and ad["user_id"] == "u-solo"

    # login/account 挂了且 accounts 也拿不到：token 照常落号，不写空字段
    r = asyncio.run(getattr(mod, variant["cls_name"]).poll_device_flow(
        _p({"/v2/plugin/auth/token": {"code": 0, "msg": "",
                                      "data": {"accessToken": "tok-y", "refreshToken": "rt-y"}}}),
        {"state": "s4"}))
    assert r["status"] == "authorized" and "user_id" not in r["account_data"] and "username" not in r["account_data"]


# ==================== 11128 风控脱敏（2026-09-12 实测修复核心）====================

def test_user_info_extraction(variant):
    """用户信息提取：单/双层 data、account/user 子对象、int uid 多形态并集，先到先得。"""
    mod = _module(variant)
    env = {"code": 0, "data": {"account": {"uid": 12345, "username": "buddy@qq.com",
                                           "nickname": "Nick", "enterpriseId": "e1"},
                               "user": {"email": "buddy@qq.com"}}}
    info = mod._unwrap_acct_info(env)
    assert mod._pick_field(info, "uid", "id") == "12345"
    assert mod._pick_field(info, "username", "login", "nickname") == "buddy@qq.com"
    assert mod._pick_field(info, "email", "mail") == "buddy@qq.com"
    assert mod._pick_field(info, "enterpriseId", "eid") == "e1"
    # 双层 data + 顶层扁平形态
    info2 = mod._unwrap_acct_info({"code": 0, "data": {"data": {"uid": "u9", "login": "u9name"}}})
    assert mod._pick_field(info2, "uid", "id") == "u9"
    assert mod._pick_field(info2, "username", "login", "nickname") == "u9name"
    # accounts 列表双形态
    assert mod._accounts_entries([{"uid": "a"}]) == [{"uid": "a"}]
    assert mod._accounts_entries({"accounts": [{"uid": "b"}]}) == [{"uid": "b"}]


def test_sanitize_rewrites_sdk_variant_identity(variant):
    """身份句改写按核心片段（不带句读）——CLI 句号版与 Agent SDK 逗号续接版都要命中。"""
    mod = _module(variant)
    sdk = "You are Claude Code, Anthropic's official CLI for Claude, running within the Claude Agent SDK."
    out = mod._sanitize_outbound_body({"system": sdk})
    if variant["channel"] == "codebuddy-cn-test":
        # 现网 intl_v2 血统：09-14 整词替换。SDK 整句被第 1 条规则删空（只剩句读），
        # CLI 句里 Claude Code/Claude 命中即替换成 workbuddy。
        assert "Claude" not in out["system"] and "Claude Code" not in out["system"]
        cli = "You are Claude Code, Anthropic's official CLI for Claude."
        assert mod._sanitize_text(cli) == "You are workbuddy, Anthropic's official CLI for workbuddy."
    else:
        assert "official CLI tool for Claude" in out["system"]
        assert "You are Claude Code" in out["system"]  # 只改黑名单核心片段，身份语义保留
        cli = "You are Claude Code, Anthropic's official CLI for Claude."
        assert "official CLI tool for Claude" in mod._sanitize_text(cli)


def test_sanitize_rewrites_are_idempotent(variant):
    """改写新串不得包含旧串（重试/重入滚雪球回归，2026-09-12 对照 workbuddy2api 抓到）。"""
    mod = _module(variant)
    for old, new in mod._SANITIZE_REWRITES:
        assert old not in new, (old, new)
    if variant["channel"] == "codebuddy-cn-test":
        # 现网 intl_v2 血统：09-14 整词替换（Codex→workbuddy）。身份词命中即改，
        # 二次过钩子幂等（workbuddy 不含 Codex，重入不滚雪球）。
        for sent in ("You are a coding agent running in the Codex CLI, a terminal-based coding assistant.",
                     "You are a coding agent running in the Codex CLI, a terminal-based coding assistant. "
                     "Codex CLI is an open source project led by OpenAI."):
            once = mod._sanitize_text(sent)
            assert once != sent and "workbuddy" in once, sent
            assert "Codex" not in once, once
            twice = mod._sanitize_text(once)
            assert twice == once, (once, twice)
        body = {"messages": [{"role": "user", "content": "You are a coding agent running in the Codex CLI, a terminal-based coding assistant."}]}
        b1 = mod._sanitize_outbound_body(body)
        b2 = mod._sanitize_outbound_body(b1)
        b3 = mod._sanitize_outbound_body(b2)
        assert b3["messages"][0]["content"] == b2["messages"][0]["content"] == b1["messages"][0]["content"]
        return
    # 旧 intl 版：模板句只改一词（保留身份词，改「inside the Codex CLI」等片段）。
    for sent in ("You are a coding agent running in the Codex CLI, a terminal-based coding assistant.",
                 "You are a coding agent running in the Codex CLI, a terminal-based coding assistant. "
                 "Codex CLI is an open source project led by OpenAI."):
        once = mod._sanitize_text(sent)
        assert once != sent and "inside the Codex CLI" in once, sent
        twice = mod._sanitize_text(once)
        assert twice == once, (once, twice)
    # 三连过钩子也不长毛刺
    body = {"messages": [{"role": "user", "content": "You are a coding agent running in the Codex CLI, a terminal-based coding assistant."}]}
    b1 = mod._sanitize_outbound_body(body)
    b2 = mod._sanitize_outbound_body(b1)
    b3 = mod._sanitize_outbound_body(b2)
    assert b3["messages"][0]["content"] == b2["messages"][0]["content"] == b1["messages"][0]["content"]
    assert "tool tool" not in b3["messages"][0]["content"] and "inside inside" not in b3["messages"][0]["content"]


def test_sanitize_strips_kv_and_normalizes(variant):
    mod = _module(variant)
    body = {
        "model": "opus",
        "messages": [
            {"role": "developer", "content": "Main branch (you will usually use this for PRs)"},
            {"role": "user", "content": "hello x-anthropic-billing-header: fake; cc_version=1.2;"},
        ],
        "tool_choice": {"type": "any"},
    }
    snapshot = {"system": None, "m0": dict(body["messages"][0])}
    out = mod._sanitize_outbound_body(body)
    assert out["messages"][0]["role"] == "system"
    assert "Default branch" in out["messages"][0]["content"]
    assert "x-anthropic-billing-header" not in out["messages"][1]["content"]
    assert "cc_version=" not in out["messages"][1]["content"]
    assert out["tool_choice"] == "required"
    # 幂等：重试二次过钩子不再变化
    out2 = mod._sanitize_outbound_body(out)
    assert out2["messages"] == out["messages"]
    # 不污染原对象（与请求日志/客户端共享的 dict 不动）
    assert body["messages"][0] == snapshot["m0"]
    # tool_choice 指定函数名 → 函数名 string
    out3 = mod._sanitize_outbound_body({"tool_choice": {"type": "function", "function": {"name": "grep"}}})
    assert out3["tool_choice"] == "grep"
    # none + tools → 整组删除（上游对 none+tools 组合报错）
    out4 = mod._sanitize_outbound_body({"tool_choice": "none", "tools": [{"x": 1}]})
    assert "tool_choice" not in out4 and "tools" not in out4
    # 首条已是 system 且无指纹 → 原对象直返（零拷贝）
    clean = {"model": "m", "messages": [{"role": "system", "content": "hi"}], "tool_choice": "auto"}
    assert mod._sanitize_outbound_body(clean) is clean


def test_payload_injects_fallback_system_e2e(channel_cls):
    """真实 code_loader 加载的适配器类 payload 钩子端到端：无 system 的 openai body
    出站前被注入兜底 system，且首条是 "You are CodeBuddy Code."。"""
    hook = channel_cls._spec_hooks["payload"]
    p = _stub(next(iter(_VARIANTS.values())))
    p._channel = None
    base = {"model": "m", "messages": [{"role": "user", "content": "hi"}], "stream": True}
    out = hook(p, "openai", "m", base["messages"], True, {"_base_payload": base})
    assert out["messages"][0] == {"role": "system", "content": "You are CodeBuddy Code."}
    assert out["messages"][1]["content"] == "hi"


def test_ensure_head_system_injected_when_missing(variant):
    """首条非 system 时前置兜底 system（对齐 workbuddy2api ensureConsoleSystem）。

    上游 console 域要求 messages 首条为 system，纯 user/assistant 的请求
    （标题生成、探测等）会被判非法调用（11128）。
    """
    mod = _module(variant)
    assert mod._FALLBACK_SYSTEM == "You are CodeBuddy Code."

    body = {"model": "m", "messages": [{"role": "user", "content": "hi"}]}
    out = mod._sanitize_outbound_body(body)
    assert len(out["messages"]) == 2
    assert out["messages"][0] == {"role": "system", "content": "You are CodeBuddy Code."}
    assert out["messages"][1]["role"] == "user" and out["messages"][1]["content"] == "hi"
    # 不污染原对象（与请求日志/客户端共享的 messages 列表不动）
    assert len(body["messages"]) == 1 and body["messages"][0]["role"] == "user"

    # 幂等：重试二次过钩子不再注入（不滚雪球）
    out2 = mod._sanitize_outbound_body(out)
    assert out2["messages"] == out["messages"]

    # 首条已是 system：不重复注入
    has = {"messages": [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}]}
    assert len(mod._sanitize_outbound_body(has)["messages"]) == 2

    # developer 归一后首条即 system：不再额外注入
    dev = {"messages": [{"role": "developer", "content": "d"}, {"role": "user", "content": "u"}]}
    outd = mod._sanitize_outbound_body(dev)
    assert len(outd["messages"]) == 2 and outd["messages"][0]["role"] == "system"

    # 空 messages / 非列表 / 无 messages → 不注入（防御）
    for empty in ({"messages": []}, {"messages": None}, {}, {"messages": "x"}):
        oute = mod._sanitize_outbound_body(empty)
        assert "messages" not in oute or oute.get("messages") == empty.get("messages"), empty


def test_cn_fetch_models_extracts_desc_and_multiplier(variant):
    """console 模型项的 descriptionZh/descriptionEn 与 credits（"x0.29"/"x0.00 credits"）
    要提成行顶层 _model_desc/_cost_multiplier（管理端「其他信息」列）；
    auto 这类无固定倍率的模型 credits 缺失 → 只塞说明。"""
    if variant["channel"] != "codebuddy-cn-test":
        pytest.skip("动态模型列表仅 CN 版（现网 intl_v2 血统）")
    mod = _module(variant)
    cls = getattr(mod, variant["cls_name"])
    p = _stub(variant, api_key="tok")
    p.PROVIDER_NAME = "codebuddy-cn-test"
    p._make_session = lambda **kw: _FakeSessionCtx({
        "/console/enterprises/personal/models": {
            "code": 0, "msg": "OK",
            "data": {
                "models": [
                    {"id": "hy4-preview", "name": "Hy4 preview",
                     "credits": "x0.29", "maxInputTokens": 192000,
                     "maxOutputTokens": 64000,
                     "descriptionZh": "混元思考模型，具有增强的推理能力",
                     "descriptionEn": "Hunyuan's thinking model"},
                    {"id": "auto", "name": "Auto",
                     "descriptionZh": "平衡效果与速度。自动为每个任务匹配最优模型",
                     "reasoning": {"defaultEffort": "high"}},
                ],
                "agents": [{"name": "cli", "description": "cli agent",
                            "models": ["hy4-preview", "auto"]}],
            },
        }})
    models = asyncio.run(cls.fetch_models(p))
    by_id = {m["id"]: m for m in models}
    assert by_id["hy4-preview"]["_model_desc"] == "混元思考模型，具有增强的推理能力"
    assert by_id["hy4-preview"]["_cost_multiplier"] == 0.29
    assert by_id["auto"]["_model_desc"] == "平衡效果与速度。自动为每个任务匹配最优模型"
    assert "_cost_multiplier" not in by_id["auto"]


def test_cn_declares_model_info_columns(variant):
    """account_schema 必须声明说明/倍率两列，管理端模型 tab 才渲染「其他信息」。"""
    if variant["channel"] != "codebuddy-cn-test":
        pytest.skip("动态模型列表仅 CN 版")
    mod = _module(variant)
    cls = getattr(mod, variant["cls_name"])
    schema = cls.account_schema()
    cols = {c["key"]: c for c in schema.get("model_info_columns", [])}
    assert "_model_desc" in cols
    assert cols["_cost_multiplier"]["format"] == "multiplier"
