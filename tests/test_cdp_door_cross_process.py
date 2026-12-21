"""跨进程浏览器门（providers/cdp_door_client + mcp_runtime/cdp_door_host）测试。

覆点：
- 宿主本地 / 非宿主 HTTP 双模；
- 错误分类（no_available_browser / exec_failed / unavailable）；
- 宿主侧选路：显式 client_id、prefer（账号绑定）优先、allow 池过滤、无在线 → NO_BROWSER。
"""
from __future__ import annotations

import asyncio

import pytest

from providers.cdp_door_client import CdpDoorError, NoCdpBrowserError, call


def _run(coro):
    return asyncio.run(coro)


# ── 非宿主：HTTP 转发 ──────────────────────────────────────────────────────

def test_call_http_forward(monkeypatch):
    captured = {}

    async def fake_request_internal(method, path, *, json=None, timeout_s=None):
        captured["method"] = method
        captured["path"] = path
        captured["json"] = json
        assert timeout_s > 1
        return 200, {"ok": True, "result": "PARAM", "client_id": "cid-9"}

    monkeypatch.setattr("server.mcp_runtime_state.is_mcp_host", lambda: False)
    monkeypatch.setattr("server.mcp_runtime_state.request_internal", fake_request_internal)
    monkeypatch.setattr("service_flags.mcp_url", lambda: "http://mcp:8005")

    assert _run(call("42", "run_js", client_id="cid-9", code="return 1")) == "PARAM"
    assert captured["path"] == "/mcp/admin/cdp/rpc"
    assert captured["json"] == {
        "owner_user_id": "42", "verb": "run_js",
        "args": {"client_id": "cid-9", "code": "return 1"},
    }


def test_call_http_maps_no_browser(monkeypatch):
    async def fake_request_internal(*a, **k):
        return 200, {"ok": False, "code": "no_available_browser", "message": "池空"}

    monkeypatch.setattr("server.mcp_runtime_state.is_mcp_host", lambda: False)
    monkeypatch.setattr("server.mcp_runtime_state.request_internal", fake_request_internal)
    monkeypatch.setattr("service_flags.mcp_url", lambda: "http://mcp:8005")

    with pytest.raises(NoCdpBrowserError):
        _run(call("42", "run_js", code="x"))


def test_call_http_maps_exec_failed(monkeypatch):
    async def fake_request_internal(*a, **k):
        return 200, {"ok": False, "code": "exec_failed", "message": "run_js 失败"}

    monkeypatch.setattr("server.mcp_runtime_state.is_mcp_host", lambda: False)
    monkeypatch.setattr("server.mcp_runtime_state.request_internal", fake_request_internal)
    monkeypatch.setattr("service_flags.mcp_url", lambda: "http://mcp:8005")

    with pytest.raises(CdpDoorError) as exc:
        _run(call("42", "run_js", client_id="c", code="x"))
    assert exc.value.code == "exec_failed"


def test_call_unavailable_when_no_mcp_url(monkeypatch):
    monkeypatch.setattr("server.mcp_runtime_state.is_mcp_host", lambda: False)
    monkeypatch.setattr("service_flags.mcp_url", lambda: "")

    with pytest.raises(CdpDoorError) as exc:
        _run(call("42", "run_js", client_id="c", code="x"))
    assert exc.value.code == "unavailable"


# ── 宿主：本地 dispatch ─────────────────────────────────────────────────────

def test_call_host_local_dispatch(monkeypatch):
    monkeypatch.setattr("server.mcp_runtime_state.is_mcp_host", lambda: True)

    async def fake_dispatch(owner, verb, args):
        assert owner == "42" and verb == "run_js"
        return {"ok": True, "result": "LOCAL"}

    monkeypatch.setattr("mcp_runtime.cdp_door_host.dispatch", fake_dispatch)
    assert _run(call("42", "run_js", client_id="c", code="x")) == "LOCAL"


def test_dispatch_pick_prefers_and_falls_back(monkeypatch):
    from mcp_runtime.cdp_door_host import dispatch, _pick
    from mcp_builtin.site_server import SiteServer

    async def fake_list_clients(owner=""):
        return [
            {"client_id": "a", "connected": True},
            {"client_id": "b", "connected": True},
            {"client_id": "c", "connected": True},
        ]

    monkeypatch.setattr(SiteServer, "list_clients", fake_list_clients)
    # prefer 在线 → 命中 prefer
    assert _run(_pick("own", ["a", "b"], "b")) == "b"
    # allow 池过滤 + prefer 不在池 → 池内第一台在线
    assert _run(_pick("own", ["a", "c"], "b")) == "a"


def test_dispatch_no_online_browser(monkeypatch):
    from mcp_runtime.cdp_door_host import dispatch
    from mcp_builtin.site_server import SiteServer

    async def fake_list_clients(owner=""):
        return [{"client_id": "a", "connected": False}]

    monkeypatch.setattr(SiteServer, "list_clients", fake_list_clients)
    res = _run(dispatch("own", "run_js", {"code": "return 1"}))
    assert res["ok"] is False and res["code"] == "no_available_browser"


def test_dispatch_run_js_explicit_client(monkeypatch):
    from mcp_runtime.cdp_door_host import dispatch
    from mcp_builtin.site_server import SiteServer

    seen = {}

    async def fake_run_js(cid, code, *, tab_id="", timeout=None):
        seen["cid"] = cid
        seen["code"] = code
        return {"verify_param": "V" * 300}

    monkeypatch.setattr(SiteServer, "run_js", fake_run_js)
    res = _run(dispatch("own", "run_js", {"client_id": "c9", "code": "return solve()"}))
    assert res["ok"] is True and res["client_id"] == "c9"
    assert seen == {"cid": "c9", "code": "return solve()"}


def test_dispatch_exec_failed_semantics(monkeypatch):
    from mcp_runtime.cdp_door_host import dispatch
    from mcp_builtin.site_server import SiteServer

    async def fake_run_js(cid, code, *, tab_id="", timeout=None):
        raise RuntimeError("No browser tabs connected.")

    monkeypatch.setattr(SiteServer, "run_js", fake_run_js)
    res = _run(dispatch("own", "run_js", {"client_id": "c9", "code": "x"}))
    assert res["ok"] is False and res["code"] == "exec_failed"


# ── code_spec 渠道实例上的门：owner 透传 ─────────────────────────────────────

def test_cdp_door_passes_owner(monkeypatch):
    from providers import code_spec

    captured = {}

    async def fake_call(owner_user_id, verb, **kwargs):
        captured["owner"] = owner_user_id
        captured["verb"] = verb
        return []

    monkeypatch.setattr("providers.cdp_door_client.call", fake_call)

    class _P:
        _channel = {"owner_user_id": "u-7"}

    _run(code_spec._cdp_door(_P(), "list_clients"))
    assert captured == {"owner": "u-7", "verb": "list_clients"}


# ── 内部 token 校验 ────────────────────────────────────────────────────────

def test_verify_internal_token(monkeypatch):
    from mcp_runtime.cdp_door_host import verify_internal_token

    monkeypatch.setenv("AGENT_INTERNAL_TOKEN", "s3cret")
    verify_internal_token({"x-internal-token": "s3cret"})   # 通过
    with pytest.raises(PermissionError):
        verify_internal_token({"x-internal-token": "nope"})
    with pytest.raises(PermissionError):
        verify_internal_token({})

    # 未配置 token：放行（内网/单机，与既有内部端点一致）
    monkeypatch.delenv("AGENT_INTERNAL_TOKEN", raising=False)
    verify_internal_token({})
