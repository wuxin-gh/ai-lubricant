"""GSA 身份自适应 + 远程 anisette -45061 自动补办（2026-11-13 登录 503 修复）。

背景：Apple 对 X-Mme-Client-Info 的校验规则在翻转（10-12 拒 Mac 报 -80045；
11-13 实测 GsService2 反过来拒 Windows 回 WAF 403 HTML）。本文件锁住三件事：
1. GSA 请求遇 WAF HTML / -80045 自动换另一套身份重试一次并 sticky；
2. 远程 anisette 服务器回 -45061（not provisioned for this server）时自动清
   缓存 adi_pb 重新 provision——不再拿坏 blob 原样重试三连败（这就是登录 503
   的直接根因）；
3. mid provisioning 端点用 Mac 身份（Windows 被回 -29003 environment mismatch）。
"""
from __future__ import annotations

import base64
import hashlib
import plistlib
import uuid

import pytest

from user_platform.apple_signing import gsa, remote_anisette as ra


@pytest.fixture(autouse=True)
def _restore_identity():
    """身份 sticky / URL bag 都是模块级全局——每个用例跑完恢复原值。"""
    original_bag = gsa._url_bag
    gsa._url_bag = {"gsService": "https://gsa.apple.com/grandslam/GsService2"}
    yield
    gsa._url_bag = original_bag
    gsa._ACTIVE_IDENTITY = gsa.CLIENT_INFO_WINDOWS
    gsa._BASE_HEADERS["X-Mme-Client-Info"] = gsa.CLIENT_INFO_WINDOWS


def _plist_response(ec: int = 0) -> bytes:
    return plistlib.dumps({"Response": {"Status": {"ec": ec, "em": "ok" if ec == 0 else "err"}}})


def _fake_http_factory(calls: list, scripted: list[bytes]):
    """假 _http：GET（URL bag）永远成功；POST 按脚本出响应并记录所用身份。

    calls 记录 ``(method, client_info, full_headers)``——回归测试要断言 anisette
    头是否进了 HTTP 头（2026-11-23 WAF 新规：缺 X-Apple-I-MD-M 直接 503）。
    """

    def fake_http(method: str, url: str, headers: dict, body: bytes):
        calls.append((method, headers.get("X-Mme-Client-Info"), dict(headers)))
        if method == "GET":
            return 200, {}, plistlib.dumps(
                {"urls": {"gsService": "https://gsa.apple.com/grandslam/GsService2"}}
            )
        status, content = scripted.pop(0)
        return status, {}, content

    return fake_http


_ANI = {
    "X-Mme-Device-Id": "device-1",
    "X-Apple-I-MD": "otp-1",
    "X-Apple-I-MD-M": "machine-1",
    "X-Apple-I-MD-RINFO": "17106176",
}


def test_gs_request_puts_anisette_in_http_headers(monkeypatch):
    """Apple 边缘 WAF（2026-11 起）要求 anisette 三头出现在 HTTP 头里。

    只放 cpd body 会被 503 拦——这是 11-21/23 自动重登连败的根因。本测试锁住：
    gsService 的每次 POST 都必须带齐 anisette HTTP 头。
    """
    calls: list = []
    monkeypatch.setattr(
        gsa, "_http", _fake_http_factory(calls, [(200, _plist_response(0))])
    )
    gsa._gs_request({"o": "init"}, dict(_ANI))
    method, _ci, sent = calls[0]
    assert method == "POST"
    for key, value in _ANI.items():
        assert sent.get(key) == value, f"anisette 头 {key} 未进 HTTP 头"


def test_gs_request_anisette_headers_survive_identity_retry(monkeypatch):
    """身份切换重试后 anisette 头仍在（重试会重建 headers dict）。"""
    calls: list = []
    monkeypatch.setattr(
        gsa, "_http",
        _fake_http_factory(calls, [(403, b"<html>403</html>"), (200, _plist_response(0))]),
    )
    gsa._gs_request({"o": "init"}, dict(_ANI))
    posts = [h for m, _ci, h in calls if m == "POST"]
    assert len(posts) == 2
    for sent in posts:
        assert sent.get("X-Apple-I-MD-M") == "machine-1"


# ── GSA 身份自适应 ────────────────────────────────────────────────────────────


def test_switch_identity_flips_and_sticks():
    assert gsa._switch_identity(gsa.CLIENT_INFO_WINDOWS) is True
    assert gsa._ACTIVE_IDENTITY == gsa.CLIENT_INFO_MAC
    assert gsa._BASE_HEADERS["X-Mme-Client-Info"] == gsa.CLIENT_INFO_MAC
    assert gsa._base_request_headers()["X-Mme-Client-Info"] == gsa.CLIENT_INFO_MAC
    # 再切（现在用的是 Mac）→ 切回 Windows
    assert gsa._switch_identity(gsa.CLIENT_INFO_MAC) is True
    assert gsa._ACTIVE_IDENTITY == gsa.CLIENT_INFO_WINDOWS


def test_gs_request_retries_other_identity_on_waf_html(monkeypatch):
    """Windows 先行遇 WAF 403 HTML → 自动换 Mac 重试 → 成功，且身份 sticky。"""
    calls: list = []
    monkeypatch.setattr(
        gsa, "_http",
        _fake_http_factory(calls, [(403, b"<html><h1>403 Forbidden</h1></html>"),
                                  (200, _plist_response(0))]),
    )
    out = gsa._gs_request({"o": "init"}, {"X-Apple-I-MD": "x"})
    assert out["Status"]["ec"] == 0
    posts = [ci for m, ci, _h in calls if m == "POST"]
    assert posts == [gsa.CLIENT_INFO_WINDOWS, gsa.CLIENT_INFO_MAC]
    assert gsa._ACTIVE_IDENTITY == gsa.CLIENT_INFO_MAC


def test_gs_request_retries_on_minus80045(monkeypatch):
    """plist ec=-80045（身份被 GSA 拒）→ 换另一套重试。"""
    calls: list = []
    monkeypatch.setattr(
        gsa, "_http",
        _fake_http_factory(calls, [(200, _plist_response(-80045)),
                                  (200, _plist_response(-20970))]),
    )
    out = gsa._gs_request({"o": "init"}, {})
    assert out["Status"]["ec"] == -20970
    assert len([c for c in calls if c[0] == "POST"]) == 2
    assert gsa._ACTIVE_IDENTITY == gsa.CLIENT_INFO_MAC


def test_gs_request_no_retry_on_normal_gsa_error(monkeypatch):
    """普通 GSA 错误（-20970 账号不存在）不触发换身份——一次请求原样返回，
    由 _check 抛给调用方。"""
    calls: list = []
    monkeypatch.setattr(
        gsa, "_http", _fake_http_factory(calls, [(200, _plist_response(-20970))])
    )
    out = gsa._gs_request({"o": "init"}, {})
    assert out["Status"]["ec"] == -20970
    with pytest.raises(gsa.GsaError, match="-20970"):
        gsa._check(out)
    assert len([c for c in calls if c[0] == "POST"]) == 1
    assert gsa._ACTIVE_IDENTITY == gsa.CLIENT_INFO_WINDOWS


def test_gs_request_retries_once_then_raises_on_double_waf(monkeypatch):
    """两套身份都被 WAF 拒 → 只重试一次就抛瞬断（不无限双跑）。"""
    calls: list = []
    waf = b"<html><h1>503 Service Temporarily Unavailable</h1></html>"
    monkeypatch.setattr(
        gsa, "_http",
        _fake_http_factory(calls, [(503, waf), (503, waf)]),
    )
    # GsaTransientError 是 GsaError 子类：调用方既能按「登录失败」兜底捕获，
    # 又能按「瞬断可重试」分流（不标凭证死亡）。
    with pytest.raises(gsa.GsaTransientError, match="HTTP 503"):
        gsa._gs_request({"o": "init"}, {})
    assert len([c for c in calls if c[0] == "POST"]) == 2
    assert gsa._ACTIVE_IDENTITY == gsa.CLIENT_INFO_MAC  # sticky 停在换过去的那套


def test_waf_html_is_transient_but_gsa_plist_error_is_not(monkeypatch):
    """分类红线：WAF HTML（边缘拦截）→ 瞬断；GSA plist 错误码 → 账号问题。

    2026-11-23 事故：503 被当成「会话过期」，用户被引导去重登，而重登同样被
    WAF 拦（实测四种身份全被拒）。瞬断必须与凭证失败分开，否则自动重登的
    重试逻辑会误把「网络被拦」标成 session_expired。
    """
    waf = b"<html><h1>403 Forbidden</h1></html>"
    monkeypatch.setattr(
        gsa, "_http", _fake_http_factory([], [(403, waf), (403, waf)])
    )
    with pytest.raises(gsa.GsaTransientError):
        gsa._gs_request({"o": "init"}, {})

    # 正常 plist 应答里的 GSA 错误码（-201 密码错）仍是普通 GsaError，不重试。
    monkeypatch.setattr(
        gsa, "_http",
        _fake_http_factory([], [(200, _plist_response(-201))]),
    )
    out = gsa._gs_request({"o": "init"}, {})
    assert not isinstance(out, Exception)
    with pytest.raises(gsa.GsaError) as err:
        gsa._check(out)
    assert not isinstance(err.value, gsa.GsaTransientError)


def test_url_bag_waf_is_transient(monkeypatch):
    """URL bag 的 GET 被 WAF 拦（HTML）同样是瞬断，不当凭证问题。"""
    waf = b"<html><h1>503 Service Temporarily Unavailable</h1></html>"
    monkeypatch.setattr(gsa, "_url_bag", None)
    monkeypatch.setattr(
        gsa, "_http", lambda *a, **k: (503, {}, waf)
    )
    with pytest.raises(gsa.GsaTransientError, match="边缘拒绝"):
        gsa._fetch_url_bag()


def test_transport_error_is_transient(monkeypatch):
    """连接/超时（requests.RequestException）同样归瞬断，重登据此重试。"""
    import requests

    class _TimeoutSession:
        trust_env = True

        def request(self, *a, **k):
            raise requests.ConnectTimeout("connect timed out")

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(requests, "Session", _TimeoutSession)
    with pytest.raises(gsa.GsaTransientError, match="网络请求失败"):
        gsa._http("POST", "https://gsa.apple.com/x", {}, b"")


# ── 远程 anisette：-45061 自动补办 + provisioning Mac 身份 ────────────────────


class _FakeResp:
    def __init__(self, status_code: int, payload: dict):
        self.status_code = status_code
        self._payload = payload

    def json(self) -> dict:
        return self._payload

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class _FakeSession:
    def __init__(self, responses: list[dict]):
        self._responses = responses
        self.calls: list[str] = []

    def post(self, url: str, **_: object) -> _FakeResp:
        self.calls.append(url)
        return _FakeResp(200, self._responses.pop(0))


@pytest.fixture
def _fake_state(monkeypatch):
    saved: dict = {}

    monkeypatch.setattr(ra, "_load_state", lambda: {"keychain_identifier": b"\x01" * 16, "adi_pb": b"stale"})
    monkeypatch.setattr(ra, "_save_state", lambda s: saved.update(s))
    return saved


def test_get_headers_reprovisions_on_minus45061(monkeypatch, _fake_state):
    """缓存 adi_pb 被服务器拒（-45061）→ 清缓存重新 provision → 再取头成功。"""
    provisioned: list[str] = []

    def fake_provision(state: dict, server: str) -> dict:
        provisioned.append(server)
        state["adi_pb"] = b"fresh"
        ra._save_state(state)  # 真实现里落盘在 provision 内部
        return state

    monkeypatch.setattr(ra, "provision", fake_provision)
    session = _FakeSession([
        # 第一轮：stale blob → 服务器回 GetHeadersError -45061
        {"message": "not provisioned for this server (-45061); reprovision required",
         "result": "GetHeadersError"},
        # 补办后：正常出头
        {"X-Apple-I-MD": "otp", "X-Apple-I-MD-M": "M"},
    ])
    monkeypatch.setattr(ra, "_direct_session", lambda: session)

    out = ra.get_headers("mac-ani.jkcoxson.com")
    assert out["X-Apple-I-MD"] == "otp"
    assert provisioned == ["https://mac-ani.jkcoxson.com"]
    assert len(session.calls) == 2
    # 派生的 LU/Device-Id 必须来自本地 identifier（不能信服务器回的值）
    assert out["X-Apple-I-MD-LU"] == hashlib.sha256(b"\x01" * 16).hexdigest()
    assert out["X-Mme-Device-Id"] == str(uuid.UUID(bytes=b"\x01" * 16))
    # 新 adi_pb 落盘
    assert _fake_state["adi_pb"] == b"fresh"


def test_get_headers_does_not_reprovision_on_other_errors(monkeypatch, _fake_state):
    """非 -45061 的无效应答照旧按瞬断重试同一 blob（不误清缓存）。"""
    monkeypatch.setattr(ra, "provision", lambda s, srv: pytest.fail("must not reprovision"))
    session = _FakeSession([
        {"message": "boom", "result": "OtherError"},
        {"message": "boom", "result": "OtherError"},
        {"message": "boom", "result": "OtherError"},
    ])
    monkeypatch.setattr(ra, "_direct_session", lambda: session)
    with pytest.raises(ra.AnisetteError, match="取头失败"):
        ra.get_headers("mac-ani.jkcoxson.com")
    assert len(session.calls) == 3  # 同一 blob 重试 3 次，未补办


def test_provisioning_headers_use_mac_identity():
    """mid provisioning 端点必须发 Mac 身份（Windows 被 -29003 environment mismatch）。"""
    h = ra._base_request_headers()
    assert h["X-Mme-Client-Info"] == gsa.CLIENT_INFO_MAC
