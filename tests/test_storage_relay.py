"""storage_relay（稳定平台 URL 中转端点）的行为回归。

覆盖四类行为：
1. 直链优先：direct_link_prefer=True 且 direct_url 命中 → 302；TTL 内缓存生效
   （第二次不再调 direct_url）；TTL 过期重新解析。
2. 回落流中转：direct_link_prefer=False / direct_url None → 透传上游流（假
   OutboundResponse 断言体/头/状态码）；local 型真文件端到端。
3. 错误映射：后端读 404 → 404 not found；其余 StorageError → 502；backend 未
   配置 → 404；unknown zone → 404；key 穿越/反斜杠 → 400。
4. HEAD：直链照常 302；远端走 HEAD 请求只出头不出体。

后端一律 monkeypatch ``storage._resolve_backend`` / ``storage._new_storage_for``
注入假实现（local 用例走真 LocalDirStorage）。
"""
from __future__ import annotations

import asyncio
import sys
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, "server")

from user_platform.marketplace import storage as mp_storage  # noqa: E402
from user_platform.marketplace import storage_relay as relay_mod  # noqa: E402
from user_platform.marketplace.storage_local import LocalDirStorage  # noqa: E402


class _FakeResp:
    """OutboundResponse 形态的最小替身：.status/.headers/.content.iter_any()。"""

    def __init__(self, status: int = 200, body: bytes = b"", headers: dict | None = None):
        self.status = status
        self.headers = headers or {}
        self._body = body

    @property
    def content(self):  # noqa: ANN201
        return self

    async def iter_any(self):  # noqa: ANN201
        if self._body:
            yield self._body

    async def __aexit__(self, *exc):  # noqa: ANN002
        self.closed = True
        return False


class _FakeDirectBackend:
    """direct_url 可命中（命中计数给缓存断言用）。"""

    def __init__(self, url: str):
        self.url = url
        self.calls = 0

    def direct_url(self, key: str):
        self.calls += 1
        return self.url


class _FakeNoneDirectBackend:
    def direct_url(self, key: str):
        return None

    async def read_bytes(self, key: str):
        return b"full-bytes"


class _FakeStreamBackend:
    """S3 形态：_object_request 出口；404/异常可注入。"""

    def __init__(self, resp: _FakeResp | None = None, exc: Exception | None = None):
        self.resp = resp or _FakeResp(200, b"stream-chunk", {"Content-Type": "application/gzip", "Content-Length": "12"})
        self.exc = exc
        self.requests: list[tuple[str, str]] = []

    def direct_url(self, key: str):
        return None

    async def _object_request(self, method: str, key: str, **kwargs):  # noqa: ANN001,ANN003
        self.requests.append((method, key))
        if self.exc is not None:
            raise self.exc
        return self.resp


@pytest.fixture()
def client(monkeypatch):
    app = FastAPI()
    app.include_router(relay_mod.router)
    relay_mod.invalidate_direct_cache()
    return TestClient(app)


def _bind(monkeypatch, backend: Any, entry: dict | None = None):
    """把解析出口钉到指定假后端（entry 未给时给 direct_link_prefer=True）。"""
    config = entry if entry is not None else {"id": "b1", "type": "local", "direct_link_prefer": True}

    def fake_resolve(backend_id: str):
        if backend_id != "b1":
            raise mp_storage.StorageError(f"storage backend not configured: {backend_id}")
        return config

    monkeypatch.setattr(mp_storage, "_resolve_backend", fake_resolve)
    monkeypatch.setattr(mp_storage, "_new_storage_for", lambda entry: backend)


# ── 直链优先 ──────────────────────────────────────────────────────────────────


class _FakeResolveBackend:
    """网盘形态：async resolve_direct_url（可注入 None/异常），无 direct_url。"""

    def __init__(self, url: str | None, exc: Exception | None = None, body: bytes = b"full-bytes"):
        self.url = url
        self.exc = exc
        self.body = body
        self.calls = 0

    async def resolve_direct_url(self, key: str):
        self.calls += 1
        if self.exc is not None:
            raise self.exc
        return self.url

    async def read_bytes(self, key: str):
        return self.body


class _FakeResolveThenStaticBackend:
    """resolve 恒 None → 应回落同步 direct_url（直链缓存来源区分的另一半）。"""

    def __init__(self, url: str):
        self.url = url
        self.static_calls = 0
        self.resolve_calls = 0

    async def resolve_direct_url(self, key: str):
        self.resolve_calls += 1
        return None

    def direct_url(self, key: str):
        self.static_calls += 1
        return self.url


def test_direct_link_hit_redirects(client, monkeypatch):
    backend = _FakeDirectBackend("https://cdn.example.com/a.bin")
    _bind(monkeypatch, backend)
    resp = client.get("/api/v1/public/storage/b1/control/node-v1/files/a.bin", follow_redirects=False)
    assert resp.status_code == 302
    assert resp.headers["location"] == "https://cdn.example.com/a.bin"
    assert backend.calls == 1


def test_direct_link_cache_within_ttl(client, monkeypatch):
    backend = _FakeDirectBackend("https://cdn.example.com/a.bin")
    _bind(monkeypatch, backend)
    for _ in range(2):
        resp = client.get("/api/v1/public/storage/b1/control/k/a.bin", follow_redirects=False)
        assert resp.status_code == 302
    assert backend.calls == 1, "TTL 内第二次命中必须走缓存，不再调 direct_url"


def test_direct_link_cache_expires(client, monkeypatch):
    backend = _FakeDirectBackend("https://cdn.example.com/a.bin")
    _bind(monkeypatch, backend)
    # 不依赖真实时钟前进（Windows monotonic 分辨率粗）：第一次解析后把时间拨快。
    fake_now = {"t": 1000.0}
    monkeypatch.setattr(relay_mod.time, "monotonic", lambda: fake_now["t"])
    resp = client.get("/api/v1/public/storage/b1/control/k/a.bin", follow_redirects=False)
    assert resp.status_code == 302
    fake_now["t"] += relay_mod._DIRECT_CACHE_TTL_STATIC_SECONDS + 1.0
    client.get("/api/v1/public/storage/b1/control/k/a.bin", follow_redirects=False)
    assert backend.calls == 2, "TTL 过期必须重新解析"


def test_direct_link_prefer_off_goes_relay(client, monkeypatch):
    """direct_link_prefer=False（storage_config 缺省口径）→ 恒走流中转。"""
    backend = _FakeStreamBackend()
    _bind(monkeypatch, backend, entry={"id": "b1", "type": "s3", "direct_link_prefer": False})
    resp = client.get("/api/v1/public/storage/b1/control/k/a.bin")
    assert resp.status_code == 200
    assert resp.content == b"stream-chunk"
    assert resp.headers["content-type"].startswith("application/gzip")
    assert 'filename="a.bin"' in resp.headers["content-disposition"]


# ── 异步实时解析直链（网盘类，P2）────────────────────────────────────────────


def test_resolve_direct_url_hit_redirects(client, monkeypatch):
    """resolve 命中 → 302，且走的是 resolve 而非静态 direct_url。"""
    backend = _FakeResolveBackend("https://pan.example.com/dl?s=signed")
    _bind(monkeypatch, backend)
    resp = client.get("/api/v1/public/storage/b1/control/node-v1/files/a.bin", follow_redirects=False)
    assert resp.status_code == 302
    assert resp.headers["location"] == "https://pan.example.com/dl?s=signed"
    assert backend.calls == 1


def test_resolve_none_falls_back_to_static_direct_url(client, monkeypatch):
    """resolve 返回 None → 回落同步 direct_url（public_base 拼接那步）。"""
    backend = _FakeResolveThenStaticBackend("https://cdn.example.com/a.bin")
    _bind(monkeypatch, backend)
    resp = client.get("/api/v1/public/storage/b1/control/k/a.bin", follow_redirects=False)
    assert resp.status_code == 302
    assert resp.headers["location"] == "https://cdn.example.com/a.bin"
    assert backend.resolve_calls == 1
    assert backend.static_calls == 1


def test_resolve_and_static_none_go_relay(client, monkeypatch):
    """两级解析都 None → 流中转（read_bytes 全量兜底），不 500。"""
    backend = _FakeResolveBackend(None)
    _bind(monkeypatch, backend, entry={"id": "b1", "type": "webdav", "direct_link_prefer": True})
    resp = client.get("/api/v1/public/storage/b1/meta/modules/x.json")
    assert resp.status_code == 200
    assert resp.content == b"full-bytes"


def test_resolve_storage_error_falls_back_to_relay(client, monkeypatch):
    """resolve 抛 StorageError → 当「无直链」回落中转，绝不 500。"""
    backend = _FakeResolveBackend(None, exc=mp_storage.StorageError("token expired"))
    _bind(monkeypatch, backend)
    resp = client.get("/api/v1/public/storage/b1/control/k/a.bin")
    assert resp.status_code == 200
    assert resp.content == b"full-bytes"


def test_resolve_unexpected_exception_falls_back_to_relay(client, monkeypatch):
    """resolve 抛非 StorageError（实现违约）→ 同样兜住回落中转。"""
    backend = _FakeResolveBackend(None, exc=RuntimeError("boom"))
    _bind(monkeypatch, backend)
    resp = client.get("/api/v1/public/storage/b1/control/k/a.bin")
    assert resp.status_code == 200
    assert resp.content == b"full-bytes"


def test_resolve_skipped_when_prefer_off(client, monkeypatch):
    """prefer=False → 两级解析全跳过（resolve 一次都不调）。"""
    backend = _FakeResolveBackend("https://pan.example.com/dl")
    _bind(monkeypatch, backend, entry={"id": "b1", "type": "local", "direct_link_prefer": False})
    resp = client.get("/api/v1/public/storage/b1/control/k/a.bin")
    assert resp.status_code == 200
    assert backend.calls == 0


def test_resolve_cache_within_ttl_and_expires(client, monkeypatch):
    """resolve 直链缓存：60s TTL 内不重解析，过期重解析（拨时钟）。"""
    backend = _FakeResolveBackend("https://pan.example.com/dl?s=signed")
    _bind(monkeypatch, backend)
    fake_now = {"t": 2000.0}
    monkeypatch.setattr(relay_mod.time, "monotonic", lambda: fake_now["t"])
    resp = client.get("/api/v1/public/storage/b1/control/k/a.bin", follow_redirects=False)
    assert resp.status_code == 302
    assert backend.calls == 1
    fake_now["t"] += relay_mod._DIRECT_CACHE_TTL_RESOLVE_SECONDS + 1.0
    client.get("/api/v1/public/storage/b1/control/k/a.bin", follow_redirects=False)
    assert backend.calls == 2, "resolve 来源 TTL(60s) 过期必须重新解析"


def test_resolve_cache_ttl_shorter_than_static(client, monkeypatch):
    """来源 TTL 区分：resolve 命中的条目 60s 过期重解析；过期后 resolve 不再给
    URL（网盘签名失效）→ 回落 static（此时才首次调 direct_url）。"""
    backend = _FakeResolveThenStaticBackend("https://cdn.example.com/a.bin")

    async def resolve_once_then_none(key: str):
        backend.resolve_calls += 1
        return "https://pan.example.com/dl?s=signed" if backend.resolve_calls == 1 else None

    backend.resolve_direct_url = resolve_once_then_none  # type: ignore[method-assign]
    _bind(monkeypatch, backend)
    fake_now = {"t": 3000.0}
    monkeypatch.setattr(relay_mod.time, "monotonic", lambda: fake_now["t"])
    first = client.get("/api/v1/public/storage/b1/control/k/a.bin", follow_redirects=False)
    assert first.status_code == 302
    assert first.headers["location"] == "https://pan.example.com/dl?s=signed"
    # 61s：resolve 条目（60s）已过期，static 条目（120s）从未写入——重新解析。
    fake_now["t"] += relay_mod._DIRECT_CACHE_TTL_RESOLVE_SECONDS + 1.0
    second = client.get("/api/v1/public/storage/b1/control/k/a.bin", follow_redirects=False)
    assert second.status_code == 302
    assert second.headers["location"] == "https://cdn.example.com/a.bin"
    assert backend.resolve_calls == 2
    assert backend.static_calls == 1


# ── 回落流中转 ────────────────────────────────────────────────────────────────


def test_relay_stream_when_direct_url_none(client, monkeypatch):
    backend = _FakeStreamBackend()
    _bind(monkeypatch, backend)  # entry direct_link_prefer=True 但 direct_url 恒 None
    resp = client.get("/api/v1/public/storage/b1/control/k/a.tar.gz")
    assert resp.status_code == 200
    assert resp.content == b"stream-chunk"
    assert ("GET", "k/a.tar.gz") in backend.requests


def test_relay_head_remote_no_body(client, monkeypatch):
    backend = _FakeStreamBackend()
    _bind(monkeypatch, backend)
    resp = client.head("/api/v1/public/storage/b1/control/k/a.bin")
    assert resp.status_code == 200
    assert ("HEAD", "k/a.bin") in backend.requests
    assert resp.content == b""


def test_relay_full_bytes_fallback(client, monkeypatch):
    """没有远端流出口的后端 → read_bytes 全量兜底。"""
    backend = _FakeNoneDirectBackend()
    _bind(monkeypatch, backend, entry={"id": "b1", "type": "webdav", "direct_link_prefer": False})
    resp = client.get("/api/v1/public/storage/b1/meta/modules/x.json")
    assert resp.status_code == 200
    assert resp.content == b"full-bytes"
    assert resp.headers["content-length"] == "10"


def test_relay_local_file_end_to_end(client, monkeypatch, tmp_path):
    """local 型真后端端到端：先写文件再经中转读回，Content-Length 正确。"""
    entry = {"id": "b1", "type": "local", "root_dir": str(tmp_path), "direct_link_prefer": False}

    def fake_resolve(backend_id: str):
        if backend_id != "b1":
            raise mp_storage.StorageError("not configured")
        return entry

    monkeypatch.setattr(mp_storage, "_resolve_backend", fake_resolve)
    monkeypatch.setattr(mp_storage, "_new_storage_for", lambda e: LocalDirStorage(e))

    backend = LocalDirStorage(entry)
    asyncio.run(backend.write_bytes("node-releases/v1/files/node-bin", b"ELF-BYTES", "test"))

    resp = client.get("/api/v1/public/storage/b1/control/node-releases/v1/files/node-bin")
    assert resp.status_code == 200
    assert resp.content == b"ELF-BYTES"
    assert resp.headers["content-length"] == "9"
    assert 'filename="node-bin"' in resp.headers["content-disposition"]

    missing = client.get("/api/v1/public/storage/b1/control/node-releases/v1/files/none")
    assert missing.status_code == 404


# ── 错误映射 ──────────────────────────────────────────────────────────────────


def test_upstream_404_maps_to_404(client, monkeypatch):
    backend = _FakeStreamBackend(resp=_FakeResp(404))
    _bind(monkeypatch, backend, entry={"id": "b1", "type": "s3", "direct_link_prefer": False})
    resp = client.get("/api/v1/public/storage/b1/control/k/none")
    assert resp.status_code == 404
    assert resp.json() == {"detail": "not found"}


def test_upstream_error_maps_to_502(client, monkeypatch):
    backend = _FakeStreamBackend(resp=_FakeResp(503))
    _bind(monkeypatch, backend, entry={"id": "b1", "type": "s3", "direct_link_prefer": False})
    resp = client.get("/api/v1/public/storage/b1/control/k/x")
    assert resp.status_code == 502


def test_backend_storage_error_maps_to_502(client, monkeypatch):
    backend = _FakeStreamBackend(exc=mp_storage.StorageError("boom"))
    _bind(monkeypatch, backend, entry={"id": "b1", "type": "s3", "direct_link_prefer": False})
    resp = client.get("/api/v1/public/storage/b1/control/k/x")
    assert resp.status_code == 502


def test_unknown_backend_maps_to_404(client, monkeypatch):
    backend = _FakeStreamBackend()
    _bind(monkeypatch, backend)  # fake_resolve 只认 b1
    resp = client.get("/api/v1/public/storage/ghost/control/k/x")
    assert resp.status_code == 404
    assert resp.json() == {"detail": "storage backend not found"}


def test_unknown_zone_maps_to_404(client, monkeypatch):
    backend = _FakeStreamBackend()
    _bind(monkeypatch, backend)
    resp = client.get("/api/v1/public/storage/b1/nope/k/x")
    assert resp.status_code == 404


@pytest.mark.parametrize(
    "path",
    [
        "/api/v1/public/storage/b1/control/%2e%2e/escape",
        "/api/v1/public/storage/b1/control/a%5C..%5Cb",
        "/api/v1/public/storage/b1/control/%2e%2e%2fx",
    ],
)
def test_path_traversal_rejected(client, monkeypatch, path):
    backend = _FakeStreamBackend()
    _bind(monkeypatch, backend)
    resp = client.get(path)
    assert resp.status_code == 400


# ── 缓存工具 ──────────────────────────────────────────────────────────────────


def test_invalidate_direct_cache_clears(client, monkeypatch):
    backend = _FakeDirectBackend("https://cdn.example.com/a.bin")
    _bind(monkeypatch, backend)
    client.get("/api/v1/public/storage/b1/control/k/a.bin", follow_redirects=False)
    assert backend.calls == 1
    relay_mod.invalidate_direct_cache()
    client.get("/api/v1/public/storage/b1/control/k/a.bin", follow_redirects=False)
    assert backend.calls == 2


# ── 直链健康度：失败率降级 → 恒中转 + 冷却恢复 ───────────────────────────────


@pytest.fixture()
def _health_reset(monkeypatch):
    """每个用例清空健康度统计，避免跨用例污染。"""
    relay_mod.reset_direct_health()
    yield
    relay_mod.reset_direct_health()


class _FakeRaiseResolveBackend:
    """resolve 恒抛异常（网盘接口炸）；read_bytes 供中转兜底。"""

    def __init__(self, body: bytes = b"full-bytes"):
        self.body = body
        self.calls = 0

    async def resolve_direct_url(self, key: str):
        self.calls += 1
        raise RuntimeError("upstream down")

    async def read_bytes(self, key: str):
        return self.body


def test_health_degrade_after_repeated_resolve_failures(client, monkeypatch, _health_reset):
    """resolve 连续失败达最小样本且失败率超阈值 → 第 6 次起跳过直链恒中转（不再调 resolve）。"""
    backend = _FakeRaiseResolveBackend()
    _bind(monkeypatch, backend, entry={"id": "b1", "type": "webdav", "direct_link_prefer": True})
    # 前 5 次：每次 resolve 抛异常 → 记失败 → 回落中转（仍调 resolve）。
    for _ in range(5):
        resp = client.get("/api/v1/public/storage/b1/control/k/a.bin")
        assert resp.status_code == 200
        assert resp.content == b"full-bytes"
    assert backend.calls == 5
    # 第 6 次起：降级中 → 直接跳中转，不再调 resolve。
    for _ in range(3):
        resp = client.get("/api/v1/public/storage/b1/control/k/a.bin")
        assert resp.status_code == 200
    assert backend.calls == 5, "降级中必须跳过直链解析"


def test_health_cooldown_recovers(client, monkeypatch, _health_reset):
    """冷却期结束自动恢复直链探测（重新调 resolve）。"""
    backend = _FakeRaiseResolveBackend()
    _bind(monkeypatch, backend, entry={"id": "b1", "type": "webdav", "direct_link_prefer": True})
    fake_now = {"t": 4000.0}
    monkeypatch.setattr(relay_mod.time, "monotonic", lambda: fake_now["t"])
    for _ in range(5):
        client.get("/api/v1/public/storage/b1/control/k/a.bin")
    assert relay_mod.direct_health_snapshot()["b1"]["degraded"] is True
    # 拨过冷却期：恢复探测。
    fake_now["t"] += relay_mod._HEALTH_COOLDOWN_SECONDS + 1.0
    client.get("/api/v1/public/storage/b1/control/k/a.bin")
    assert backend.calls == 6, "冷却结束必须恢复直链解析"


def test_health_success_does_not_degrade(client, monkeypatch, _health_reset):
    """resolve 命中不记失败：连续成功不出降级。"""
    backend = _FakeResolveBackend("https://pan.example.com/dl?s=signed")
    _bind(monkeypatch, backend, entry={"id": "b1", "type": "webdav", "direct_link_prefer": True})
    for _ in range(8):
        resp = client.get("/api/v1/public/storage/b1/control/k/a.bin", follow_redirects=False)
        assert resp.status_code == 302
    snap = relay_mod.direct_health_snapshot()
    assert snap["b1"]["degraded"] is False
    assert snap["b1"]["failure_rate"] == 0.0


def test_health_probe_403_counts_failure(client, monkeypatch, _health_reset):
    """direct_link_probe=True + 直链 HEAD 403 → 记失败（重复达阈值 → 降级恒中转）。"""
    import providers.proxy_manager as pm

    backend = _FakeResolveBackend("https://pan.example.com/dl?s=signed")
    _bind(monkeypatch, backend, entry={"id": "b1", "type": "webdav", "direct_link_prefer": True, "direct_link_probe": True})

    class _FakeProbeResp:
        status = 403
        headers = {}

        async def __aexit__(self, *exc):
            return False

    async def fake_request(**kw):
        return _FakeProbeResp()

    monkeypatch.setattr(pm, "get_proxy_manager", lambda: type("M", (), {"request": staticmethod(fake_request)})())
    for _ in range(5):
        client.get("/api/v1/public/storage/b1/control/k/a.bin")
    assert relay_mod.direct_health_snapshot()["b1"]["degraded"] is True


def test_health_probe_off_no_head_request(client, monkeypatch, _health_reset):
    """direct_link_probe 默认关：302 前不发 HEAD 预检。"""
    import providers.proxy_manager as pm

    backend = _FakeResolveBackend("https://pan.example.com/dl?s=signed")
    _bind(monkeypatch, backend, entry={"id": "b1", "type": "webdav", "direct_link_prefer": True})
    head_calls = {"n": 0}

    async def fake_request(**kw):
        head_calls["n"] += 1
        return _FakeResp(200, b"", {})

    monkeypatch.setattr(pm, "get_proxy_manager", lambda: type("M", (), {"request": staticmethod(fake_request)})())
    resp = client.get("/api/v1/public/storage/b1/control/k/a.bin", follow_redirects=False)
    assert resp.status_code == 302
    assert head_calls["n"] == 0, "预检默认关，直链命中直接 302"


def test_health_probe_ok_redirects(client, monkeypatch, _health_reset):
    """direct_link_probe=True + 直链 HEAD 200 → 记成功并 302。"""
    import providers.proxy_manager as pm

    backend = _FakeResolveBackend("https://pan.example.com/dl?s=signed")
    _bind(monkeypatch, backend, entry={"id": "b1", "type": "webdav", "direct_link_prefer": True, "direct_link_probe": True})

    class _FakeOkResp:
        status = 200
        headers = {}

        async def __aexit__(self, *exc):
            return False

    async def fake_request(**kw):
        return _FakeOkResp()

    monkeypatch.setattr(pm, "get_proxy_manager", lambda: type("M", (), {"request": staticmethod(fake_request)})())
    resp = client.get("/api/v1/public/storage/b1/control/k/a.bin", follow_redirects=False)
    assert resp.status_code == 302
    assert resp.headers["location"] == "https://pan.example.com/dl?s=signed"
