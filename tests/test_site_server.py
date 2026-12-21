"""mcp_builtin/site_server.py（SiteServer：静态方法类，浏览器操作原语）测试。

覆点：
- ContextVar 路由（current_token 设到 client_id）
- open_tab：开 tab → 等注册 → 返回 session_key；as_default 记常驻 tab
- default_tab：无则开、有则复用
- run_js：执行 JS → 解析 {status:success,data} → 返回值；非 success 抛 RuntimeError；
  用/建常驻 tab；可显式指定 tab_id
- list_tabs / close_tab（幂等）
- navigate：经 JS location.href
"""

from __future__ import annotations

import asyncio
import json
import sys
import types
from contextvars import ContextVar

import pytest


def _install_fake_cdp(monkeypatch, *, open_tab_id="100", exec_data="OK", exec_status="success",
                      known_tabs=None, calls=None):
    calls = calls if calls is not None else {}

    async def fake_open_tab(url="", new_window=False, active=True):
        calls.setdefault("opens", []).append({"url": url, "active": active})
        calls["open_url"] = url
        return json.dumps({"status": "success", "tab": {"id": int(open_tab_id)}})

    async def fake_get_tabs():
        tabs = known_tabs if known_tabs is not None else [{"id": str(open_tab_id)}]
        return json.dumps({"tabs": tabs})

    async def fake_exec_js(script, switch_tab_id="", no_monitor=False):
        calls["exec"] = {"script": script, "no_monitor": no_monitor}
        calls["exec_token"] = cdp_srv.current_token.get("")
        return json.dumps({"status": exec_status, "js_return": exec_data})

    async def fake_close_tab(tab_id=""):
        calls.setdefault("closes", []).append(tab_id)
        return json.dumps({"status": "success"})

    cdp_pkg = types.ModuleType("mcp_builtin.cdp_bridge")
    cdp_srv = types.ModuleType("mcp_builtin.cdp_bridge.server")
    cdp_srv.current_token = ContextVar("current_token", default="")
    cdp_srv.browser_open_tab = fake_open_tab
    cdp_srv.browser_get_tabs = fake_get_tabs
    cdp_srv.browser_execute_js = fake_exec_js
    cdp_srv.browser_close_tab = fake_close_tab
    cdp_pkg.server = cdp_srv
    tmd = types.ModuleType("mcp_builtin.cdp_bridge.TMWebDriver")
    tmd.current_session_id = ContextVar("current_session_id", default="")
    cdp_pkg.TMWebDriver = tmd

    monkeypatch.setitem(sys.modules, "mcp_builtin.cdp_bridge", cdp_pkg)
    monkeypatch.setitem(sys.modules, "mcp_builtin.cdp_bridge.server", cdp_srv)
    monkeypatch.setitem(sys.modules, "mcp_builtin.cdp_bridge.TMWebDriver", tmd)
    return calls


@pytest.fixture(autouse=True)
def _clear_default_tabs():
    from mcp_builtin.site_server import _DEFAULT_TABS, _DEFAULT_TABS_AT
    _DEFAULT_TABS.clear()
    _DEFAULT_TABS_AT.clear()
    yield
    _DEFAULT_TABS.clear()
    _DEFAULT_TABS_AT.clear()


def _seed_default(client_id, raw="100"):
    """预置一张「已登记」的常驻 tab（模拟 open_tab 真实页后的状态）。"""
    import time
    from mcp_builtin.site_server import _DEFAULT_TABS, _DEFAULT_TABS_AT
    _DEFAULT_TABS[client_id] = f"{client_id}:{raw}"
    _DEFAULT_TABS_AT[client_id] = time.time()


def test_open_tab_registers_and_returns_session_key(monkeypatch):
    from mcp_builtin.site_server import SiteServer, _DEFAULT_TABS
    calls = _install_fake_cdp(monkeypatch)
    sk = asyncio.run(SiteServer.open_tab("cdp-1", "https://x.example"))
    assert sk == "cdp-1:100"
    assert calls["open_url"] == "https://x.example"
    assert _DEFAULT_TABS["cdp-1"] == "cdp-1:100"   # as_default=True 记常驻


def test_open_tab_not_default(monkeypatch):
    from mcp_builtin.site_server import SiteServer, _DEFAULT_TABS
    _install_fake_cdp(monkeypatch)
    asyncio.run(SiteServer.open_tab("cdp-1", as_default=False))
    assert "cdp-1" not in _DEFAULT_TABS


def test_default_tab_never_opens_about_blank(monkeypatch):
    """没有已登记的常驻页 → 返回 ""，绝不 open_tab 开 about:blank 占位页。"""
    from mcp_builtin.site_server import SiteServer
    calls = _install_fake_cdp(monkeypatch)
    a = asyncio.run(SiteServer.default_tab("cdp-1"))
    assert a == ""
    assert "opens" not in calls            # 一张都不开（尤其没有 about:blank）


def test_default_tab_reuses_tracked_tab(monkeypatch):
    """已登记且存活的常驻 tab → 复用，不再 open_tab。"""
    from mcp_builtin.site_server import SiteServer
    calls = _install_fake_cdp(monkeypatch)   # fake get_tabs → [{"id":"100"}]
    _seed_default("cdp-1")
    a = asyncio.run(SiteServer.default_tab("cdp-1"))
    b = asyncio.run(SiteServer.default_tab("cdp-1"))
    assert a == b == "cdp-1:100"
    assert "opens" not in calls            # 只复用，不开新页


def test_run_js_returns_value_and_routes(monkeypatch):
    from mcp_builtin.site_server import SiteServer
    calls = _install_fake_cdp(monkeypatch, exec_data={"verify_param": "V" * 300})
    _seed_default("cdp-7")
    out = asyncio.run(SiteServer.run_js("cdp-7", "return solve()"))
    assert out == {"verify_param": "V" * 300}
    assert calls["exec"]["no_monitor"] is True
    assert calls["exec"]["script"] == "return solve()"
    assert calls["exec_token"] == "cdp-7"   # ContextVar 路由到 client_id


def test_run_js_without_any_tab_returns_none(monkeypatch):
    """没有 tab_id 也没有常驻页 → 告警降级返回 None（不打挂、也不偷偷开 about:blank）。"""
    from mcp_builtin.site_server import SiteServer
    calls = _install_fake_cdp(monkeypatch)
    out = asyncio.run(SiteServer.run_js("cdp-1", "return 1"))
    assert out is None
    assert "opens" not in calls            # 没开 about:blank
    assert "exec" not in calls             # 也没跑到 execute_js 串到别的 tab


def test_run_js_explicit_tab_skips_auto_open(monkeypatch):
    from mcp_builtin.site_server import SiteServer
    calls = _install_fake_cdp(monkeypatch)
    asyncio.run(SiteServer.run_js("cdp-1", "return 1", tab_id="cdp-1:999"))
    assert "opens" not in calls   # 显式 tab 不再开


def test_run_js_failure_raises(monkeypatch):
    from mcp_builtin.site_server import SiteServer
    _install_fake_cdp(monkeypatch, exec_status="error")
    _seed_default("cdp-1")
    with pytest.raises(RuntimeError, match="run_js 失败"):
        asyncio.run(SiteServer.run_js("cdp-1", "return 1"))


def test_list_tabs(monkeypatch):
    from mcp_builtin.site_server import SiteServer
    _install_fake_cdp(monkeypatch, known_tabs=[{"id": "100"}, {"id": "cdp-1:200"}])
    tabs = asyncio.run(SiteServer.list_tabs("cdp-1"))
    assert tabs == {"cdp-1:100", "cdp-1:200"}


def test_close_tab_default_and_idempotent(monkeypatch):
    from mcp_builtin.site_server import SiteServer, _DEFAULT_TABS
    calls = _install_fake_cdp(monkeypatch)
    asyncio.run(SiteServer.open_tab("cdp-1"))
    asyncio.run(SiteServer.close_tab("cdp-1"))
    assert calls["closes"] == ["cdp-1:100"]
    assert "cdp-1" not in _DEFAULT_TABS
    # 幂等：常驻已清，再 close 不再调
    calls.pop("closes", None)
    asyncio.run(SiteServer.close_tab("cdp-1"))
    assert "closes" not in calls


def test_navigate_via_js(monkeypatch):
    from mcp_builtin.site_server import SiteServer
    calls = _install_fake_cdp(monkeypatch)
    _seed_default("cdp-1")
    asyncio.run(SiteServer.navigate("cdp-1", "https://zcode.z.ai"))
    assert "location.href" in calls["exec"]["script"]
    assert "https://zcode.z.ai" in calls["exec"]["script"]


# ---- 常驻托管（providers.code_spec._ensure_resident_tab）：绝不开 about:blank ----

class _FakeSpec:
    def __init__(self, url):
        self._url = url
        self.username = "u"

    def _channel_get(self, key, default=None):
        return self._url if key == "cdp_resident_url" else default


def _patch_site_server(monkeypatch, *, existing_tab=""):
    """把 SiteServer 的静态方法换成记录桩，返回 calls。"""
    from mcp_builtin.site_server import SiteServer

    calls = {"opens": [], "run_js": [], "navigates": [], "set_default": []}
    # 浏览器门是双模（宿主本地 / 拆分部署走 MCP runtime）：测试里把门钉到「宿主本地」，
    # 让它落到上面这些 SiteServer 桩，避免走 HTTP。
    import providers.cdp_door_client as _door

    async def _fake_door_call(owner_user_id, verb, **kwargs):
        from mcp_runtime.cdp_door_host import dispatch
        res = await dispatch(owner_user_id, verb, kwargs)
        if not res.get("ok"):
            raise RuntimeError(res.get("message") or res.get("code") or "door failed")
        value = res.get("result")
        return set(value or []) if verb == "list_tabs" else value

    monkeypatch.setattr(_door, "call", _fake_door_call)


    async def fake_find_tab(cid, url_contains=""):
        calls["find"] = url_contains
        return existing_tab

    async def fake_open_tab(cid, url="", *, active=False, as_default=True,
                            wait_for_register=None):
        calls["opens"].append(url)
        return f"{cid}:100"

    async def fake_set_default_tab(cid, session_key):
        calls["set_default"].append(session_key)

    async def fake_run_js(cid, code, *, tab_id="", timeout=None):
        calls["run_js"].append(code)
        # 模拟 location.href 查询：真页返回自身 URL
        if "location.href" in code:
            return "https://resident.example/page"
        return None

    async def fake_navigate(cid, url, *, tab_id=""):
        calls["navigates"].append(url)

    monkeypatch.setattr(SiteServer, "find_tab", fake_find_tab)
    monkeypatch.setattr(SiteServer, "open_tab", fake_open_tab)
    monkeypatch.setattr(SiteServer, "set_default_tab", fake_set_default_tab)
    monkeypatch.setattr(SiteServer, "run_js", fake_run_js)
    monkeypatch.setattr(SiteServer, "navigate", fake_navigate)
    return calls


def test_resident_no_url_never_opens_about_blank(monkeypatch):
    """空 cdp_resident_url：直接返回 ""，绝不 open_tab（不开 about:blank 占位页）。"""
    from providers.code_spec import _ensure_resident_tab
    calls = _patch_site_server(monkeypatch)
    sk = asyncio.run(_ensure_resident_tab(_FakeSpec(""), "cdp-1"))
    assert sk == ""
    assert calls["opens"] == []           # 一张 tab 都不开
    assert "find" not in calls


def test_resident_url_opens_real_url_not_about_blank(monkeypatch):
    """有 cdp_resident_url：直接用真实 URL 开常驻 tab，全程不出现 about:blank。"""
    from providers.code_spec import _ensure_resident_tab
    url = "https://resident.example/"
    calls = _patch_site_server(monkeypatch, existing_tab="")
    sk = asyncio.run(_ensure_resident_tab(_FakeSpec(url), "cdp-1"))
    assert sk == "cdp-1:100"
    assert calls["opens"] == [url]        # 直接开真实 URL
    assert "about:blank" not in calls["opens"]
    assert "about:blank" not in calls["navigates"]


def test_resident_reuses_existing_tab_no_new_open(monkeypatch):
    """浏览器里已有停在 resident_url 的页：复用，不再 open_tab。"""
    from providers.code_spec import _ensure_resident_tab
    url = "https://resident.example/"
    calls = _patch_site_server(monkeypatch, existing_tab="cdp-1:200")
    sk = asyncio.run(_ensure_resident_tab(_FakeSpec(url), "cdp-1"))
    assert sk == "cdp-1:200"
    assert calls["opens"] == []           # 复用，不新开
    assert calls["set_default"] == ["cdp-1:200"]
