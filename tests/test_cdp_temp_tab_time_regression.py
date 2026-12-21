"""非常驻浏览器门的未定义名回归单测（2026-12-20）。

回归背景：``_adapter_site_run_js`` / ``_adapter_site_get_cookies`` 的非常驻分支用了
``time.time()``，但 ``code_spec.py`` 顶部没有 ``import time``（只有函数内的
``import time as _time``）。结果：**所有非常驻 CDP 渠道的第二次浏览器调用**都炸
``NameError: name 'time' is not defined``——表现为 dumate「网页登录授权」轮询报
「登录浏览器会话异常（CDP cookie jar 读取失败: NameError: name 'time' is not defined）」，
以及验证码 / 取 cookie 类渠道的静默失败。第一次调用不炸是因为临时 tab 表还空着。

用例走真实的非常驻分支（复用表里有条目且 opened_at 在宽限期内），不碰网络：
浏览器门整体替换成记录调用的桩。
"""
import asyncio
import time

import pytest

from providers import code_spec
from providers.code_spec import (
    _OPEN_TEMP_TABS,
    _adapter_site_get_cookies,
    _adapter_site_run_js,
    _temp_tab_key,
)


def _run(coro):
    return asyncio.run(coro)


class _Stub:
    """最小 provider 桩：非常驻渠道 + 调用记录器（_cdp_door 被替换）。"""

    def __init__(self):
        self.username = "u1"
        self.cdp_client_id = "cc_a"
        self._channel = {"provider_name": "stub-channel", "cdp_resident": False}
        self.calls: list[tuple[str, dict]] = []

    def _channel_get(self, name, default=None):
        return self._channel.get(name, default)


@pytest.fixture()
def stub(monkeypatch):
    """装桩：浏览器门只记录调用；临时 tab 表清空后预置一条「刚开」的条目。"""
    p = _Stub()

    async def _fake_cdp_door(self, verb, **kwargs):
        self.calls.append((verb, kwargs))
        if verb == "list_tabs":
            return set()  # 扩展还没登记，但 opened_at 在宽限期内 → 仍复用
        if verb == "run_js":
            return {"ok": True}
        if verb == "browser_batch":
            return {"cookies": [{"name": "BDUSS", "value": "x", "domain": ".baidu.com"}]}
        return ""

    monkeypatch.setattr(code_spec, "_cdp_door", _fake_cdp_door)
    _OPEN_TEMP_TABS.clear()
    _OPEN_TEMP_TABS[_temp_tab_key(p, "cc_a")] = {
        "session_key": "cc_a:tab-1",
        "opened_at": time.time(),  # 刚开 → 落在复用宽限期内
    }
    try:
        yield p
    finally:
        _OPEN_TEMP_TABS.clear()


def test_run_js_non_resident_reuses_fresh_temp_tab(stub):
    """run_js 非常驻 + 临时 tab 在宽限期内：复用该 tab，不再开新页，也不炸 NameError。"""
    result = _run(_adapter_site_run_js(stub, "cc_a", "return 1", tab_id=""))
    assert result == {"ok": True}
    verbs = [verb for verb, _ in stub.calls]
    assert "open_tab" not in verbs and "default_tab" not in verbs
    run_calls = [kw for verb, kw in stub.calls if verb == "run_js"]
    assert run_calls and run_calls[-1]["tab_id"] == "cc_a:tab-1"


def test_get_cookies_non_resident_reuses_fresh_temp_tab(stub):
    """get_cookies 非常驻同款分支：宽限期内复用临时 tab（同一条 NameError 回归面）。"""
    cookies = _run(_adapter_site_get_cookies(stub, "baidu.com", client_id="cc_a"))
    assert cookies == {"BDUSS": "x"}
    verbs = [verb for verb, _ in stub.calls]
    assert "list_tabs" in verbs and "browser_batch" in verbs
    assert "open_tab" not in verbs and "default_tab" not in verbs


def test_expired_temp_tab_reopens_without_nameerror(stub):
    """宽限期外 + 扩展未登记 → 判定过期并重开：同样不许炸（同一条 time 引用）。"""
    _OPEN_TEMP_TABS[_temp_tab_key(stub, "cc_a")]["opened_at"] = time.time() - 10_000
    stub._channel["cdp_resident_url"] = "https://example.com/"

    async def _door(self, verb, **kwargs):
        self.calls.append((verb, kwargs))
        if verb == "list_tabs":
            return set()
        if verb == "open_tab":
            return "cc_a:tab-2"
        if verb == "run_js":
            return {"ok": True}
        return ""

    original = code_spec._cdp_door
    code_spec._cdp_door = _door
    try:
        result = _run(_adapter_site_run_js(stub, "cc_a", "return 1", tab_id=""))
    finally:
        code_spec._cdp_door = original
    assert result == {"ok": True}
    verbs = [verb for verb, _ in stub.calls]
    assert "open_tab" in verbs
