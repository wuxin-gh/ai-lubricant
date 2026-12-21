"""端砚（duanyan）渠道 spec 的授权方式契约（2026-11-08 内联滑块三步版）。

覆盖：
1. 步骤授权第一步列登录方式（账号密码【默认，内联滑块】 / 粘贴 uaa-token）；
2. 选「账号密码」→ 第二步 ``web_captcha`` **滑块独占一步**（只含 type=captcha 字段，
   不带 auth_url/poll、不开新窗口）；前端契约：滑块回执即自动提交本步；
3. 提交 ``web_captcha`` → 回执存 step_state → 返回 ``web_login`` 步（账号+密码）；
4. 提交 ``web_login`` → 服务端 getPubKey→RSA→byAccount 换票 → 票写工作流同路径 Redis 键
   → 同步返回 authorized（无轮询、无平台路由页）；
5. SSO 换票链路：getPubKey → RSA PKCS#1 v1.5（明文 account||password+秒）→ byAccount
   （滑块三件套走请求头）→ Set-Cookie uaa-token。
"""
from __future__ import annotations

import asyncio
import base64
import time
from pathlib import Path

import pytest
from fastapi import HTTPException

from providers.code_loader import load_code_provider_class, invalidate_cache

_SPEC_PATH = Path(__file__).resolve().parent.parent / "specs" / "channels" / "duanyan_code_channel.py"

if not _SPEC_PATH.exists():
    pytest.skip("specs/duanyan_code_channel.py 不存在（使用者自持）", allow_module_level=True)

_SOURCE = _SPEC_PATH.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def channel_cls():
    cls = load_code_provider_class("duanyan-test", _SOURCE)
    yield cls
    invalidate_cache("duanyan-test")


def _make_provider(channel_cls, **extra):
    return channel_cls(username="duanyan-auth", password="", _api_key="", **extra)


def _namespace(channel_cls):
    return channel_cls._spec_hooks["stream_chat"].__globals__


def _run(coro):
    return asyncio.run(coro)


def _fake_sso(channel_cls, *, login_token="tok-web"):
    """伪造 SSO 上游（getPubKey/byAccount）；返回 calls 供断言。"""
    g = _namespace(channel_cls)
    calls = []

    async def fake_sso_post(p, path, *, json_body, extra_headers=None):
        calls.append({"path": path, "body": json_body, "headers": extra_headers or {}})
        if path.endswith("getPubKey"):
            from Crypto.PublicKey import RSA
            key = RSA.generate(1024)
            fake_sso_post.priv_key = key     # 留私钥供测试端解密验证明文结构
            fake_sso_post.pub_key = base64.b64encode(
                key.publickey().export_key(format="DER")).decode()
            return 200, {}, {"msgCode": "10000", "data": {"pubKey": fake_sso_post.pub_key}}
        if path.endswith("byAccount"):
            fake_sso_post.captcha_headers = extra_headers or {}
            fake_sso_post.marketing = json_body.get("marketing")
            fake_sso_post.account = json_body.get("account")
            fake_sso_post.password_cipher = json_body.get("password")
            cookies = {"uaa-token": type("M", (), {"value": login_token})()}
            return 200, cookies, {"msgCode": "10000", "msg": "ok"}
        return 200, {}, {}

    g["_sso_post"] = fake_sso_post
    return calls, fake_sso_post


def _fake_user_info(channel_cls, info=None):
    g = _namespace(channel_cls)

    async def fake_fetch(p, token):
        fake_fetch.token_used = token
        return info or {"sso_uid": "u-1", "nickname": "n1", "sso_phone": "13800001234"}

    g["_fetch_user_info"] = fake_fetch
    return fake_fetch


def _stub_redis_write(channel_cls):
    """拦 Redis 写（CI 无 Redis）；返回写入记录。"""
    g = _namespace(channel_cls)
    writes = {}

    async def fake_write(login, token, info):
        writes[login] = {"token": token, "sso_uid": (info or {}).get("sso_uid")}
        return True

    g["_write_login_token"] = fake_write
    return writes


def test_step_auth_lists_login_methods(channel_cls):
    """第一步列登录方式：账号密码（默认）/ 粘贴 uaa-token。"""
    step = _run(channel_cls._spec_hooks["begin_step_auth"](_make_provider(channel_cls)))
    fields = step["step"]["fields"]
    method = next(f for f in fields if f["key"] == "method")
    values = {o["value"] for o in method["options"]}
    assert values == {"web_account", "token_paste"}
    assert method["default_value"] == "web_account"
    token_field = next(f for f in fields if f["key"] == "token")
    assert token_field["visible_when"] == "values.method == 'token_paste'"


def test_web_account_returns_captcha_only_step(channel_cls):
    """选「账号密码」→ 第二步滑块独占一步（只含 type=captcha），不带 auth_url/不开新窗口。"""
    p = _make_provider(channel_cls)
    result = _run(channel_cls._spec_hooks["submit_step_auth"](
        p, "entry", {"method": "web_account"}, {}))
    assert result["status"] == "next"
    step = result["step"]
    assert step["id"] == "web_captcha"
    # 规范：滑块独占一步，不是平台路由页、不开新窗口
    assert "auth_url" not in step
    assert "poll" not in step
    keys = {f["key"] for f in step["fields"]}
    assert keys == {"captcha_receipt"}
    captcha_field = step["fields"][0]
    assert captcha_field["type"] == "captcha"
    scene = captcha_field["captcha_scene"]
    assert scene["enabled"] is True
    assert scene["scene_id"] == "8eq3rdkp"
    assert scene["prefix"] == "lvtb1n"
    assert scene["region"] == "cn"


def test_web_captcha_submit_advances_to_credentials_step(channel_cls):
    """滑块回执提交 → 回执存 step_state → 返回账号密码步。"""
    p = _make_provider(channel_cls)
    result = _run(channel_cls._spec_hooks["submit_step_auth"](
        p, "web_captcha", {"captcha_receipt": "CAP-1"}, {"method": "web_account"}))
    assert result["status"] == "next"
    step = result["step"]
    assert step["id"] == "web_login"
    keys = {f["key"] for f in step["fields"]}
    assert {"account", "password"} <= keys
    assert "captcha" not in {f["type"] for f in step["fields"]}   # 滑块已过，账密步不含滑块
    assert step["submit_label"] == "登录"
    assert result["step_state"]["captcha_receipt"] == "CAP-1"      # 回执随 step_state 递下去


def test_web_captcha_submit_requires_receipt(channel_cls):
    """缺回执 → error，不进账密步。"""
    p = _make_provider(channel_cls)
    result = _run(channel_cls._spec_hooks["submit_step_auth"](
        p, "web_captcha", {}, {"method": "web_account"}))
    assert result["status"] == "error"
    assert "滑块" in result["error"]


def test_web_login_submit_exchanges_token_and_writes_redis(channel_cls):
    """提交账密步（密码 + step_state 里的回执）→ 同步换票 → 写工作流同键 → authorized。"""
    _fake_sso(channel_cls)
    fake_info = _fake_user_info(channel_cls)
    writes = _stub_redis_write(channel_cls)
    p = _make_provider(channel_cls)
    result = _run(channel_cls._spec_hooks["submit_step_auth"](
        p, "web_login",
        {"account": "13800001234", "password": "secret-pw"},
        {"method": "web_account", "captcha_receipt": "CAP-1"}))
    assert result["status"] == "authorized"
    data = result["account_data"]
    assert data["token"] == "tok-web"
    assert data["username"] == "13800001234"       # 手机号优先（_display_username）
    assert data["token_source"] == "web_login"
    # 票写工作流同路径 Redis 键
    assert writes["13800001234"]["token"] == "tok-web"
    assert writes["13800001234"]["sso_uid"] == "u-1"
    assert fake_info.token_used == "tok-web"


def test_web_login_submit_requires_account_password(channel_cls):
    """缺账号/密码 → error（不带回执不发起 SSO；缺密码同判）。"""
    calls, _ = _fake_sso(channel_cls)
    p = _make_provider(channel_cls)
    r = _run(channel_cls._spec_hooks["submit_step_auth"](
        p, "web_login", {"password": "pw"}, {"method": "web_account", "captcha_receipt": "CAP-1"}))
    assert r["status"] == "error"
    assert "账号" in r["error"]
    r2 = _run(channel_cls._spec_hooks["submit_step_auth"](
        p, "web_login", {"account": "a@b.c"}, {"method": "web_account", "captcha_receipt": "CAP-1"}))
    assert r2["status"] == "error"
    assert "密码" in r2["error"]
    assert calls == []          # 没提交就没打上游


def test_web_login_without_receipt_goes_back_to_captcha(channel_cls):
    """step_state 丢了回执（会话丢失/刷新）→ 退回滑块步，别打必失败的上游。"""
    p = _make_provider(channel_cls)
    result = _run(channel_cls._spec_hooks["submit_step_auth"](
        p, "web_login", {"account": "a@b.c", "password": "pw"}, {"method": "web_account"}))
    assert result["status"] == "next"
    assert result["step"]["id"] == "web_captcha"


def test_sso_by_account_chain(channel_cls):
    """换票链路：getPubKey → RSA 加密（明文含 account||password+秒）→ byAccount
    （滑块三件套走请求头）→ Set-Cookie uaa-token。"""
    calls, fake_sso = _fake_sso(channel_cls)
    g = _namespace(channel_cls)
    p = _make_provider(channel_cls)
    token = _run(g["_sso_by_account"](p, "13800001234", "secret-pw", "CAP-1"))
    assert token == "tok-web"
    paths = [c["path"] for c in calls]
    assert paths[0].endswith("getPubKey")
    assert paths[1].endswith("byAccount")
    by = calls[1]
    assert by["headers"]["captchaVerifyParam"] == "CAP-1"
    assert by["headers"]["sceneId"] == "8eq3rdkp"
    assert by["headers"]["prefix"] == "lvtb1n"
    assert fake_sso.account == "13800001234"
    assert fake_sso.marketing is None
    from Crypto.Cipher import PKCS1_v1_5 as _PKCS1_v1_5
    dec = _PKCS1_v1_5.new(fake_sso.priv_key).decrypt(
        base64.b64decode(fake_sso.password_cipher), None)
    plain = dec.decode()
    assert plain.startswith("13800001234||secret-pw")
    tail = plain[len("13800001234||secret-pw"):]
    assert tail.isdigit() and abs(int(tail) - int(time.time())) < 5


def test_sso_by_account_login_failure_raises(channel_cls):
    """msgCode != 10000 → 400 带上游文案。"""
    g = _namespace(channel_cls)

    async def fake_sso_post(p, path, *, json_body, extra_headers=None):
        if path.endswith("getPubKey"):
            from Crypto.PublicKey import RSA
            key = RSA.generate(1024)
            import base64 as b64
            fake_sso_post.pub_key = b64.b64encode(key.publickey().export_key(format="DER")).decode()
            return 200, {}, {"msgCode": "10000", "data": {"pubKey": fake_sso_post.pub_key}}
        return 200, {}, {"msgCode": "B0017", "msg": "验证码错误"}

    g["_sso_post"] = fake_sso_post
    p = _make_provider(channel_cls)
    with pytest.raises(HTTPException) as ei:
        _run(g["_sso_by_account"](p, "a@b.c", "pw", "CAP-1"))
    assert ei.value.status_code == 400
    assert "验证码错误" in str(ei.value.detail)


def test_sso_by_account_missing_cookie_raises(channel_cls):
    """登录成功但响应未带 uaa-token → 502（不吞）。"""
    g = _namespace(channel_cls)

    async def fake_sso_post(p, path, *, json_body, extra_headers=None):
        if path.endswith("getPubKey"):
            from Crypto.PublicKey import RSA
            key = RSA.generate(1024)
            import base64 as b64
            fake_sso_post.pub_key = b64.b64encode(key.publickey().export_key(format="DER")).decode()
            return 200, {}, {"msgCode": "10000", "data": {"pubKey": fake_sso_post.pub_key}}
        return 200, {}, {"msgCode": "10000", "msg": "ok"}

    g["_sso_post"] = fake_sso_post
    p = _make_provider(channel_cls)
    with pytest.raises(HTTPException) as ei:
        _run(g["_sso_by_account"](p, "a@b.c", "pw", "CAP-1"))
    assert ei.value.status_code == 502
    assert "uaa-token" in str(ei.value.detail)


def test_no_platform_login_page_route(channel_cls):
    """回归锁：平台路由页形态已淘汰——不再有 /duanyan/login-page 与 window.open 承载页。"""
    g = _namespace(channel_cls)
    for name in ("_web_login_handler", "_register_web_login_route", "_begin_web_login",
                 "_LOGIN_PAGE_TEMPLATE", "WEB_LOGIN_PATH", "_WEB_LOGIN"):
        assert name not in g, f"{name} 应已删除（改用内联滑块）"
