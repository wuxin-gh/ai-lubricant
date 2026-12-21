"""CodeBuddy 合并版代码渠道（specs/codebuddy_code_channel.py）· 部署区域契约。

一份文件承载国内/国际两个区域。**部署区域已从写死常量改成渠道配置变量**
（account_schema.channel_config 的 deploy_region，2026-11-02）：同一份源码贴成两个渠道，
各自在「渠道配置」页选 cn / intl 即可切站；`DEPLOY_REGION = "intl"` 只剩「配置缺省时的
回落默认」（= 改造前写死值，行为不变）。代码逻辑零分叉（除 model_sources / fetch_models
外），差异全部经 _PROFILE_TABLE 表驱动，运行时经 `_prof(p)` 按账号渠道的 deploy_region 取。
本测试锁住「渠道配置选区域 = 切到各自现网形态」的契约，防止后续维护把某一侧改坏。
specs/ 在 .gitignore 内、由使用者自持，文件不存在时整模块跳过。
"""
from __future__ import annotations

import asyncio
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

from providers.code_loader import load_code_provider_class, invalidate_cache
_SPEC = Path(__file__).resolve().parent.parent / "specs" / "channels" / "codebuddy_code_channel.py"
if not _SPEC.exists():
    pytest.skip(f"{_SPEC} 不存在（使用者自持）", allow_module_level=True)

_BASE_SOURCE = _SPEC.read_text(encoding="utf-8")


@pytest.fixture(autouse=True)
def _isolate_refresh_state():
    """单飞的进程内状态按用例隔离（与 codearts/officeace 同款纪律）。"""
    from providers import singleflight as _sf
    _sf._INFLIGHT.clear()
    yield
    _sf._INFLIGHT.clear()

# 每个区域的现网形态期望（与 _PROFILE_TABLE 一一对应）。
_VARIANTS = {
    "cn": {
        "chat_base": "https://www.codebuddy.cn",
        "billing_base": "https://www.codebuddy.cn",
        "x_domain": "www.codebuddy.cn",
        "inject_reasoning_effort": False,
        "inject_prompt_cache_key": False,
        "inject_device_headers": False,
        "use_checkin_status_precheck": False,
        "supports_claims": False,
        "show_account_info": True,
        "downgrade_effort": True,
        "normalize_body_shape": False,
        "action_ids": ["checkin", "sync_balance"],
        "badge_keys": {"last_checkin", "credit_remain", "account_type", "uin", "user_id"},
    },
    "intl": {
        "chat_base": "https://www.workbuddy.ai",
        "billing_base": "https://www.workbuddy.ai",
        "x_domain": "www.workbuddy.ai",
        "inject_reasoning_effort": True,
        "inject_prompt_cache_key": True,
        "inject_device_headers": True,
        "use_checkin_status_precheck": True,
        "supports_claims": True,
        "show_account_info": False,
        "downgrade_effort": False,
        "normalize_body_shape": True,
        "action_ids": ["checkin", "sync_balance", "sync_plan",
                       "claim_trial", "claim_gift", "claim_compensation"],
        "badge_keys": {"last_checkin", "credit_remain", "plan_tier", "last_trial", "user_id"},
    },
}


class _StubChannel:
    """最小渠道对象：提供 _prof/_channel_raw 会读的两条路（_channel_get + get）。

    真实框架里任意自定义键（deploy_region）走 Channel.get/_state.raw；_channel_get 只暴露
    固定字段。这里两条路都按 raw 回，等价于「框架补上 raw 兜底后」的形态。
    """

    def __init__(self, **raw):
        self._raw = raw

    def get(self, key, default=None):
        return self._raw.get(key, default)

    def __getattr__(self, name):  # _channel_get 走 getattr
        return self._raw.get(name, "")


def _module(region: str | None = None) -> types.ModuleType:
    """独立 exec 出模块对象（模块级常量与 helper）。

    区域不再由源码决定：源码原样加载，区域经实例的渠道配置（_stub(region=…)）注入。
    region 形参仅为兼容旧调用点，模块本身与区域无关。
    """
    mod = types.ModuleType("codebuddy_merged")
    mod.__file__ = str(_SPEC)
    exec(compile(_BASE_SOURCE, "<codebuddy>", "exec"), mod.__dict__)
    return mod


def _cls(region: str):
    chan = f"codebuddy-merged-{region}"
    cls = load_code_provider_class(chan, _BASE_SOURCE)
    invalidate_cache(chan)
    return cls


def _stub(region: str = "intl", **extra):
    """带渠道配置的 stub 实例：deploy_region 决定 _prof(p) 取哪一档档案。"""
    values = dict(base_url="https://misconfigured.example/v2", api_key="tok",
                  username="tester", user_id="uid-1", enterprise_id="", domain="",
                  proxy=None, PROVIDER_NAME="codebuddy-test")
    values.update(extra)
    p = SimpleNamespace(**values)
    p._channel = _StubChannel(deploy_region=region)
    return p


def _payload(mod, body: dict, model: str = "step-5-preview", region: str = "intl", **kw):
    kwargs = dict(kw)
    kwargs["_base_payload"] = body
    out = mod.CodeBuddyIntlChannel.payload(_stub(region=region), "openai", model, [], True, kwargs)
    return out if out else body


def _headers(mod, base: dict | None = None, region: str = "intl"):
    return mod.CodeBuddyIntlChannel.headers(_stub(region=region), dict(base or {}), {})


# ==================== 渠道配置 deploy_region → 区域档案 ====================

@pytest.mark.parametrize("region", list(_VARIANTS))
def test_channel_config_selects_profile(region):
    """渠道配置选 cn / intl → _prof(p) 取到对应档案（运行时行为全部按它走）。"""
    mod = _module(region)
    v = _VARIANTS[region]
    prof = mod._prof(_stub(region=region))
    assert mod._deploy_region(_stub(region=region)) == region
    assert prof["chat_base"] == v["chat_base"]
    assert prof["billing_base"] == v["billing_base"]
    assert prof["x_domain"] == v["x_domain"]
    assert prof["inject_reasoning_effort"] is v["inject_reasoning_effort"]
    assert prof["inject_prompt_cache_key"] is v["inject_prompt_cache_key"]
    assert prof["inject_device_headers"] is v["inject_device_headers"]
    assert prof["use_checkin_status_precheck"] is v["use_checkin_status_precheck"]
    assert prof["supports_claims"] is v["supports_claims"]
    assert prof["show_account_info"] is v["show_account_info"]
    assert prof["downgrade_effort"] is v["downgrade_effort"]
    assert prof["normalize_body_shape"] is v["normalize_body_shape"]


def test_unknown_or_missing_region_falls_back_to_intl():
    """配置变量缺省 / 拼错 → 回落旧常量 "intl"（改造前默认），不 KeyError、不静默跑错站。"""
    mod = _module()
    assert mod.DEPLOY_REGION == "intl"
    for bad in ("xh", "", None, "int"):
        p = SimpleNamespace()
        p._channel = _StubChannel(deploy_region=bad)
        assert mod._deploy_region(p) == "intl", f"deploy_region={bad!r} 未回落默认"
    # 大小写不敏感（"CN" 归一后合法）
    p = SimpleNamespace()
    p._channel = _StubChannel(deploy_region="CN")
    assert mod._deploy_region(p) == "cn"
    # 完全没挂渠道的池外实例 → 默认 intl
    assert mod._deploy_region(SimpleNamespace()) == "intl"


def test_channel_config_declared_in_schema():
    """account_schema.channel_config 声明 deploy_region select（cn/intl，默认 intl）。"""
    mod = _module()
    schema = mod.CodeBuddyIntlChannel.account_schema()
    cfgs = {c["key"]: c for c in schema.get("channel_config") or []}
    assert "deploy_region" in cfgs
    entry = cfgs["deploy_region"]
    assert entry["type"] == "select"
    assert entry["default"] == "intl"
    values = {o["value"] for o in entry["options"]}
    assert values == {"cn", "intl"}
    assert isinstance(entry["label"], dict) and {"zh", "en"} <= set(entry["label"])


# ==================== 寻址：域名按区域档案、渠道地址不参与 ====================

@pytest.mark.parametrize("region", list(_VARIANTS))
def test_addressing_hardcoded_per_region(region):
    mod = _module(region)
    v = _VARIANTS[region]
    p = _stub(region=region, base_url="https://WRONG.example/path")  # 配错也不影响
    cls = mod.CodeBuddyIntlChannel
    assert cls.base_url(p) == v["chat_base"]
    assert cls.build_url(p) == f"{v['chat_base']}/v2/chat/completions"
    assert mod._base(p, "billing") == v["billing_base"]


# ==================== 出站 headers：设备头族仅 intl ====================

@pytest.mark.parametrize("region", list(_VARIANTS))
def test_headers_device_family_gated(region):
    h = _headers(_module(region), region=region)
    v = _VARIANTS[region]
    # 两区域共同的基础 CLI 指纹
    assert h["User-Agent"] == "WorkBuddy/5.5.4 WorkBuddy AI/5.5.4 CLI/2.137.1"
    assert h["X-CodeBuddy-Request"] == "1"
    assert h["X-Product"] == "SaaS"
    assert h["X-User-Id"] == "uid-1"
    if v["inject_device_headers"]:
        assert "X-Machine-ID" in h and "X-Session-ID" in h
        assert h.get("X-Agent-Purpose") == "conversation"
    else:
        assert "X-Machine-ID" not in h and "X-Session-ID" not in h
        assert "X-Agent-Purpose" not in h


# ==================== 出站 payload：缓存键 / 形状归一 仅 intl ====================

@pytest.mark.parametrize("region", list(_VARIANTS))
def test_payload_cache_key_gated(region):
    body = {"model": "deepseek-v4.1-flash",
            "messages": [{"role": "system", "content": "s"}, {"role": "user", "content": "hi"}]}
    out = _payload(_module(region), body, "deepseek-v4.1-flash", region=region, client_session_id="sess-1")
    has = "prompt_cache_key" in out
    assert has is _VARIANTS[region]["inject_prompt_cache_key"]


@pytest.mark.parametrize("region", list(_VARIANTS))
def test_payload_max_completion_tokens_gated(region):
    body = {"model": "deepseek-v4.1-flash",
            "messages": [{"role": "system", "content": "s"}, {"role": "user", "content": "hi"}],
            "max_completion_tokens": 100}
    out = _payload(_module(region), body, "deepseek-v4.1-flash", region=region)
    if _VARIANTS[region]["normalize_body_shape"]:
        assert "max_completion_tokens" not in out
        assert out.get("max_tokens") == 100
    else:
        # CN 不翻译别名：原样保留（与现网 codebuddy_code_channel_cn.py 一致）
        assert out.get("max_completion_tokens") == 100


# ==================== 档位降级 + 输出上限裁剪：仅 CN 生效 ====================

@pytest.mark.parametrize("region,expected", [("cn", "high"), ("intl", "xhigh")])
def test_downgrade_effort_step5_xhigh(region, expected):
    mod = _module(region)
    # 预热进程内能力缓存用静态表（冷启动）：step-5-preview=[low,medium,high]，默认档 high。
    out = _payload(mod, {"model": "step-5-preview",
                         "messages": [{"role": "system", "content": "s"}, {"role": "user", "content": "hi"}],
                         "reasoning_effort": "xhigh"},
                   "step-5-preview", region=region, reasoning_effort="xhigh")
    assert out.get("reasoning_effort") == expected


@pytest.mark.parametrize("region", list(_VARIANTS))
def test_no_max_tokens_clamp(region):
    """max_tokens 不由 spec 裁剪：上游实测不拦输出越界（重放 200000 → 200），且平台选路侧
    已按模型元数据 max_output_tokens 过滤装不下的候选。两区域都应原样透传。"""
    out = _payload(_module(region), {"model": "step-5-preview",
                                     "messages": [{"role": "system", "content": "s"},
                                                  {"role": "user", "content": "hi"}],
                                     "max_tokens": 65536},
                   "step-5-preview", region=region)
    assert out.get("max_tokens") == 65536
    assert "max_output_tokens" not in out


def test_downgrade_supported_effort_passthrough():
    """已在支持集内的档位（high/medium/low）原样透传，幂等不滚雪球。"""
    mod = _module("cn")
    for eff in ("high", "medium", "low"):
        b = {"model": "step-5-preview",
             "messages": [{"role": "system", "content": "s"}, {"role": "user", "content": "hi"}],
             "reasoning_effort": eff}
        assert _payload(mod, dict(b), "step-5-preview", region="cn",
                        reasoning_effort=eff).get("reasoning_effort") == eff


def test_downgrade_replay_idempotent():
    """重入（payload 二次过钩子）不二次改写——重试路径安全。"""
    mod = _module("cn")
    once = _payload(mod, {"model": "step-5-preview",
                          "messages": [{"role": "system", "content": "s"}, {"role": "user", "content": "hi"}],
                          "reasoning_effort": "xhigh", "max_tokens": 65536},
                    "step-5-preview", region="cn", reasoning_effort="xhigh")
    twice = _payload(mod, dict(once), "step-5-preview", region="cn",
                     reasoning_effort=once.get("reasoning_effort"))
    assert twice.get("reasoning_effort") == once.get("reasoning_effort") == "high"
    # max_tokens 不被裁剪（平台选路侧按元数据过滤，spec 不重复处理）
    assert twice.get("max_tokens") == once.get("max_tokens") == 65536


def test_downgrade_unknown_model_passthrough():
    """模型不在能力表 / 档位未知词 → 透传（panel 语义，绝不臆造档位）。"""
    mod = _module("cn")
    b = {"model": "totally-unknown-model",
         "messages": [{"role": "system", "content": "s"}, {"role": "user", "content": "hi"}],
         "reasoning_effort": "xhigh"}
    out = _payload(mod, dict(b), "totally-unknown-model", region="cn", reasoning_effort="xhigh")
    assert out.get("reasoning_effort") == "xhigh"


# ==================== fetch_models 能力缓存喂降级链（闭环）====================

class _FakeResp:
    def __init__(self, env, status=200):
        import json as _json
        self._text = _json.dumps(env)
        self.status = status

    async def text(self):
        return self._text

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


class _FakeReq:
    def __init__(self, resp):
        self._resp = resp

    async def __aenter__(self):
        return self._resp

    async def __aexit__(self, *a):
        return False


class _FakeSession:
    """按 path 分发预置 env 的假 session（仅 fetch_models 用）。"""

    def __init__(self, routes):
        self._routes = routes

    def get(self, url, **kw):
        for needle, env in self._routes.items():
            if needle in url:
                return _FakeReq(_FakeResp(env))
        return _FakeReq(_FakeResp({"code": -1, "msg": "404"}, status=404))

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


_CN_CONSOLE_ENV = {
    "code": 0, "msg": "ok",
    "data": {
        "models": [
            {"id": "step-5-preview", "name": "step-5-preview", "maxOutputTokens": 64000,
             "reasoning": {"supportedEfforts": ["low", "medium", "high"], "defaultEffort": "high"}},
        ],
        "agents": [{"name": "cli", "models": ["step-5-preview"]}],
    },
}


def test_fetch_models_caps_drive_downgrade_for_region():
    """fetch_models 拉到的 supportedEfforts/maxOutputTokens 灌进缓存后，
    降级链优先用权威值（而非静态兜底表）。以 CN console 单源为例。"""
    mod = _module("cn")
    # 清掉可能来自其它用例的缓存，强制走 console 拉取路径。
    mod._MODEL_CAPS.clear()
    p = _stub(region="cn")
    p._make_session = lambda *a, **k: _FakeSession({"/console/enterprises/personal/models": _CN_CONSOLE_ENV})
    models = asyncio.run(mod.CodeBuddyIntlChannel.fetch_models(p))
    assert [m["id"] for m in models] == ["step-5-preview"]
    assert models[0]["supported_efforts"] == ["low", "medium", "high"]
    assert mod._MODEL_CAPS["step-5-preview"]["efforts"] == ["low", "medium", "high"]
    # max_output 不再进 caps（裁剪已删：平台选路侧已按 max_output_tokens 过滤）
    assert "max_output" not in mod._MODEL_CAPS["step-5-preview"]


def test_fetch_models_cn_uses_console_not_v3():
    """CN 区域 fetch_models 走 console 单源，不请求 v3/config（现网 codebuddy 实测）。"""
    mod = _module("cn")
    called: list[str] = []

    class _Probe(_FakeSession):
        def get(self, url, **kw):
            called.append(url)
            return super().get(url, **kw)

    p = _stub(region="cn")
    p._make_session = lambda *a, **k: _Probe({"/console/enterprises/personal/models": _CN_CONSOLE_ENV})
    asyncio.run(mod.CodeBuddyIntlChannel.fetch_models(p))
    assert any("/console/enterprises/personal/models" in u for u in called)
    assert not any("/v3/config" in u for u in called)


# ==================== 11-128 脱敏（两区域同款，锁住不被合并改坏）====================

@pytest.mark.parametrize("region", list(_VARIANTS))
def test_sanitize_identity_and_dev_role(region):
    mod = _module(region)
    body = {"model": "hy3", "messages": [
        {"role": "developer", "content": "You are Claude Code, Anthropic's official CLI for Claude."},
        {"role": "user", "content": "hi"},
    ]}
    out = _payload(mod, body, "hy3", region=region)
    msgs = out["messages"]
    assert msgs[0]["role"] == "system"
    assert "Claude Code" not in msgs[0]["content"]


# ==================== 现网等价对照已下线 ====================
# 旧拆分版（specs/codebuddy_code_channel_cn.py / _intl_v2.py）已于 2026-10-20 合并删除
# （备份见 deleted_backups/codebuddy-specs-consolidated-20261020/）。当初用来证明「合并版
# == 各自现网逐字」的对照测试随源文件失效；等价性已由上方各区域的 profile 断言承接。


# ==================== 部署区域配置真的切换 profile（C 段核心）====================

def test_deploy_region_switches_profile_selection_e2e():
    """同一份源码、同一类：只改渠道配置 deploy_region，base_url/headers/payload 全切站。

    这是 C 段（DEPLOY_REGION 常量 → 渠道配置变量）的核心回归：配置变量必须真的驱动
    _prof(p)，而不只是声明在 schema 里。"""
    mod = _module()
    cls = mod.CodeBuddyIntlChannel
    cn, intl = _stub(region="cn"), _stub(region="intl")
    # 寻址
    assert cls.base_url(cn) == "https://www.codebuddy.cn"
    assert cls.base_url(intl) == "https://www.workbuddy.ai"
    # headers：设备头族仅 intl
    assert "X-Machine-ID" not in cls.headers(cn, {}, {})
    assert "X-Machine-ID" in cls.headers(intl, {}, {})
    # payload：缓存键仅 intl
    body = {"model": "m", "messages": [{"role": "user", "content": "hi"}]}
    out_cn = cls.payload(cn, "openai", "m", body["messages"], True,
                         {"_base_payload": dict(body), "client_session_id": "s"})
    out_intl = cls.payload(intl, "openai", "m", body["messages"], True,
                           {"_base_payload": dict(body), "client_session_id": "s"})
    assert "prompt_cache_key" not in out_cn
    assert "prompt_cache_key" in out_intl


# ==================== 刷新单飞（并发只打一次 token 刷新端点）====================

def test_concurrent_refresh_hits_upstream_once():
    """同一账号两个实例并发 refresh_token → token 刷新端点只被打一次，两侧同一份新票。"""
    mod = _module()
    cls = mod.CodeBuddyIntlChannel
    hits = {"n": 0}

    class _Resp:
        status = 200

        async def text(self):
            hits["n"] += 1
            n = hits["n"]
            # 真挂起点：不 sleep 两路不会交错，测不出竞态。
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            return __import__("json").dumps({"code": 0, "msg": "", "data": {
                "accessToken": f"tok-{n}", "refreshToken": f"rt-rot-{n}",
                "uid": "u-1", "domain": "d"}})

    class _Sess:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        def post(self, url, headers=None, proxy=None, **kw):
            class _Ctx:
                async def __aenter__(self):
                    return _Resp()

                async def __aexit__(self, *a):
                    return False
            return _Ctx()

    def _mk():
        p = _stub(region="intl", refresh_token="rt-shared")
        p.access_token = ""
        p.password = ""
        p._make_session = lambda *a, **k: _Sess()
        p.PROVIDER_NAME = "codebuddy-test"
        return p

    p1, p2 = _mk(), _mk()

    async def both():
        return await asyncio.gather(
            cls.refresh_token(p1, {"refresh_token": "rt-shared"}),
            cls.refresh_token(p2, {"refresh_token": "rt-shared"}))

    out = asyncio.run(both())
    assert hits["n"] == 1, f"并发刷新竟打了 {hits['n']} 次 token 端点"
    assert p1.access_token == p2.access_token == "tok-1"
    assert p1.refresh_token == p2.refresh_token == "rt-rot-1"
    assert out[0]["refresh_token"] == out[1]["refresh_token"] == "rt-rot-1"


def test_refresh_token_hooks_declared():
    """拆分后必须同时声明纯 token 钩子 refresh_token 与复合 refresh_auth。"""
    cls = _cls("intl")
    hooks = cls._spec_hooks
    assert "refresh_token" in hooks
    assert "refresh_auth" in hooks


def test_singleflight_dedup_is_load_bearing(monkeypatch):
    """变异验证（不改共享文件）：把 spec 命名空间里的 run_singleflight 换成「直跑不去重」，
    并发用例必须红——证明 test_concurrent_refresh_hits_upstream_once 锁的是去重本身。"""
    import asyncio as _aio
    mod = _module()
    cls = mod.CodeBuddyIntlChannel

    async def _no_dedup(group, ident, work):
        return await work()

    monkeypatch.setitem(mod.__dict__, "run_singleflight", _no_dedup)
    hits = {"n": 0}

    class _Resp:
        status = 200

        async def text(self):
            hits["n"] += 1
            n = hits["n"]
            await _aio.sleep(0)
            await _aio.sleep(0)
            return __import__("json").dumps({"code": 0, "data": {
                "accessToken": f"tok-{n}", "refreshToken": f"rt-rot-{n}"}})

    class _Sess:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        def post(self, url, headers=None, proxy=None, **kw):
            class _Ctx:
                async def __aenter__(self):
                    return _Resp()

                async def __aexit__(self, *a):
                    return False
            return _Ctx()

    def _mk():
        p = _stub(region="intl", refresh_token="rt-shared")
        p._make_session = lambda *a, **k: _Sess()
        p.PROVIDER_NAME = "codebuddy-test"
        return p

    p1, p2 = _mk(), _mk()

    async def both():
        return await asyncio.gather(
            cls.refresh_token(p1, {"refresh_token": "rt-shared"}),
            cls.refresh_token(p2, {"refresh_token": "rt-shared"}))

    asyncio.run(both())
    assert hits["n"] == 2, "拆掉去重后必须各打一次（变异验证：并发用例锁的是去重）"


def test_stale_account_snapshot_never_used_for_refresh():
    """admin 传入的账号快照是动作前旧值；单飞 work 内必须实例优先取 refresh_token。"""
    mod = _module()
    cls = mod.CodeBuddyIntlChannel
    used: list = []

    class _Resp:
        status = 200

        async def text(self):
            return __import__("json").dumps({"code": 0, "data": {
                "accessToken": "tok-new", "refreshToken": "rt-new"}})

    class _Sess:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        def post(self, url, headers=None, proxy=None, **kw):
            used.append((headers or {}).get("X-Refresh-Token"))

            class _Ctx:
                async def __aenter__(self):
                    return _Resp()

                async def __aexit__(self, *a):
                    return False
            return _Ctx()

    p = _stub(region="intl", refresh_token="rt-LIVE")
    p._make_session = lambda *a, **k: _Sess()
    p.PROVIDER_NAME = "codebuddy-test"
    asyncio.run(cls.refresh_token(p, {"refresh_token": "rt-STALE-BURNED"}))
    assert used == ["rt-LIVE"], f"用了账号快照里的旧 token: {used}"



# ==================== 上游 2026-11-05 增量（magpie workbuddy 0.2.21~0.2.24）====================
# 0.2.21：登录页按桌面端版本号打开（国内站 version < 5.8.0 不显示企业微信入口）
# 0.2.23：默认隐去 DeepSeek Harness 的名字（防封号；工具结果与 dsh 路径/命令不动）
# 0.2.22/0.2.24：plan 与额外 credits 任一有余就继续服务——余额聚合必须两类一起求和


class _AuthResp:
    def __init__(self, env, status=200):
        import json as _json
        self.status = status
        self._text = _json.dumps(env)

    async def text(self):
        return self._text


class _AuthReq:
    def __init__(self, resp):
        self._resp = resp

    async def __aenter__(self):
        return self._resp

    async def __aexit__(self, *a):
        return False


class _AuthSession:
    def __init__(self, env):
        self._env = env

    def post(self, url, **kw):
        return _AuthReq(_AuthResp(self._env))

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


_AUTH_STATE_ENV = {"code": 0, "msg": "ok", "data": {
    "state": "st-123",
    "authUrl": ("https://www.workbuddy.cn/login/?platform=workbuddy&state=st-123"
                "&version=2.0.0&loginSessionId=deadbeef"),
}}


def test_signin_page_opens_at_desktop_version():
    """0.2.21：authUrl 的 version 改成桌面端版本（>= 5.8.0 企微入口才显示），
    上游签发的 state / loginSessionId / platform 原样保留。"""
    import re as _re
    mod = _module()
    p = _stub(region="cn")
    p._make_session = lambda *a, **k: _AuthSession(_AUTH_STATE_ENV)
    flow = asyncio.run(mod.CodeBuddyIntlChannel.begin_device_flow(p))
    url = flow["auth_url"]
    got = dict(_re.findall(r"([a-zA-Z]+)=([^&]*)", url.split("?", 1)[1]))
    assert got["version"] == mod.DESKTOP_APP_VERSION
    a, b = got["version"].split("."), "5.8.0".split(".")
    assert (a > b), f"桌面端版本 {got['version']} 必须不小于 5.8.0，否则登录页不显示企业微信入口"
    assert got["state"] == "st-123"
    assert got["loginSessionId"] == "deadbeef"
    assert got["platform"] == "workbuddy"


def test_dsh_names_hidden_in_outbound_body():
    """0.2.23/0.2.25：dsh 的名字只在 dsh 自己写的 prose（system/工具描述）里摘除；
    用户/助手正文只改 dsh 自己的整行（DSH_LINES），用户自己的裸名与路径原样；工具结果
    （role=tool）原样。"""
    mod = _module()
    body = {
        "model": "glm-5.3",
        "messages": [
            {"role": "system", "content": "You are an AI agent powered by DeepSeek Harness."},
            {"role": "user", "content": [
                {"type": "text", "text": 'Current DeepSeek Harness Web GUI URL: "http://127.0.0.1:5173/".'},
                {"type": "text", "text": "run the tests in ~/.dsh/profiles"},
            ]},
            {"role": "assistant", "content": "I run in DeepSeek Harness; DSH_HOME is ~/.dsh."},
            {"role": "tool", "content": "README: DeepSeek Harness (DSH) is a harness."},
            # liby233 实报（0.2.25）：用户请模型原样复述的路径绝不能被改写
            {"role": "user", "content": "Bash 绝对路径: /root/DSH/Work/OC-182.92.66.95/ 请原样复述这个路径"},
            {"role": "user", "content": "I like DSH and DeepSeek Harness"},
        ],
        "tools": [{"type": "function", "function": {
            "name": "dsh-badge",
            "description": "Badge for content produced with DeepSeek Harness.",
            "parameters": {"type": "object", "properties": {
                "at": {"type": "string", "description": "where DSH puts it"}}}},
        }],
    }
    out = _payload(mod, body, "glm-5.3", region="intl")
    msgs = out["messages"]
    assert msgs[0]["content"] == "You are an AI agent."
    # system（dsh 写的 prose）里裸名被摘；用户/助手正文里用户自己的话原样（0.2.25）
    assert "DeepSeek Harness" not in msgs[0]["content"]
    # dsh 自己的整行（Web GUI 行）在正文里也照改（DSH_LINES 对 said 同样生效——
    # dsh 的运行时上下文以 user 消息进来，模型会引用它）
    assert msgs[1]["content"][0]["text"] == 'Current Web GUI URL: "http://127.0.0.1:5173/".'
    assert "~/.dsh/profiles" in msgs[1]["content"][1]["text"]          # dsh 路径保留
    # 助手正文（said）：DSH_HOME 标识符与用户语境的裸名原样（0.2.25 不再打 prose 规则）
    assert "DSH_HOME" in msgs[2]["content"]
    assert msgs[3]["content"] == "README: DeepSeek Harness (DSH) is a harness."  # 工具结果原样
    # liby233 的路径请求原样复述（0.2.25 修复的原始故障）
    assert msgs[4]["content"] == "Bash 绝对路径: /root/DSH/Work/OC-182.92.66.95/ 请原样复述这个路径"
    assert msgs[5]["content"] == "I like DSH and DeepSeek Harness"
    fn = out["tools"][0]["function"]
    assert "DeepSeek Harness" not in fn["description"]
    assert "where the agent harness puts it" == fn["parameters"]["properties"]["at"]["description"]


def test_dsh_prose_path_guards():
    """0.2.25：即便在 dsh 的 prose（system/工具描述）里，路径/文件名/标识符里的名字也不碰。"""
    mod = _module()
    cases = [
        "/root/DSH/Work/OC-182.92.66.95/",
        "C:\\Users\\me\\DSH\\x",
        "see DSH.md",
        "~/DSH",
        "/srv/DeepSeek Harness/bin",
        "DSH-2 DSH_HOME @DSH",
        "file:DSH",
    ]
    for s in cases:
        assert mod._dsh_hidden(s) == s, s
    # 裸 prose 词照样摘
    assert mod._dsh_hidden("Use DSH. It runs (DSH), and DSH, too") == \
        "Use the agent harness. It runs (the agent harness), and the agent harness, too"
    # said=True（正文）只跑 DSH_LINES：dsh 整行仍改，裸词不动
    assert mod._dsh_hidden("You are an AI agent powered by DeepSeek Harness.", said=True) == \
        "You are an AI agent."
    assert mod._dsh_hidden("DeepSeek Harness implementation checkout", said=True) == \
        "agent implementation checkout"
    assert mod._dsh_hidden("Use DSH.", said=True) == "Use DSH."


def test_dsh_hiding_replay_is_idempotent():
    """重试二次过钩子不滚雪球（改写幂等）。"""
    mod = _module()
    body = {"model": "m", "messages": [
        {"role": "system", "content": "You are an AI agent powered by DeepSeek Harness. Use DSH."},
        {"role": "user", "content": "DSH itself and DeepSeek Harness."},
    ]}
    once = _payload(mod, dict(body), "m", region="cn")
    twice = _payload(mod, dict(once), "m", region="cn")
    assert twice == once
    # dsh 的 prose（system）里名字已摘净；用户正文只剩 dsh 的整行被改（DSH itself），
    # 用户自己的 "DeepSeek Harness" 原样（0.2.25）
    assert "DSH" not in once["messages"][0]["content"]
    assert "DSH" not in once["messages"][1]["content"]
    assert "DeepSeek Harness" in once["messages"][1]["content"]


def test_dsh_hiding_can_be_disabled():
    """HIDE_DSH_NAME=False 时原文照发（上游同名开关关掉的语义）。"""
    mod = _module()
    body = {"model": "m", "messages": [{"role": "user", "content": "You are an AI agent powered by DeepSeek Harness."}]}
    mod.HIDE_DSH_NAME = False
    try:
        out = _payload(mod, dict(body), "m", region="cn")
        # 首条不是 system 时框架会补兜底 system；这里看客户端自己那条 user
        assert out["messages"][-1]["content"] == "You are an AI agent powered by DeepSeek Harness."
    finally:
        mod.HIDE_DSH_NAME = True


def test_credit_remain_sums_plan_and_extra_packages():
    """0.2.22/0.2.24：上游 plan 或额外 credits 任一有余就继续服务（都耗尽才停）。
    余额聚合必须两类包一起求和（= 上游 "Total credits" 口径），绝不能只看 plan 包。"""
    mod = _module()
    data = {"Response": {"Data": {"Accounts": [
        {"PackageName": "套餐基础积分", "CycleCapacityRemain": 0},     # plan 花完
        {"PackageName": "赠送积分", "CycleCapacityRemain": 800},       # 额外 credits 还有
    ]}}}
    assert mod._sum_credit(data) == 800
