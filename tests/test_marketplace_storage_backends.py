"""P1 非 GitHub 存储后端（local / webdav / s3）与注册表路由的行为回归。

- local 端到端（tmp_path 真文件）：JSON / 二进制读写删、不存在语义、
  ReleaseBackend ensure_release + upload_asset → 落盘与 storage_key 返回；
- webdav / s3 不联网：假 proxy_manager 断言动词 / 头 / 路径 / 签名要素
  （AWS4-HMAC-SHA256 前缀、UNSIGNED-PAYLOAD、path-style vs virtual-host）；
- 注册表路由：zone 绑 s3-main → S3Storage 实例；未配置 id → 显式 StorageError；
  "github" 与空 → GitHub 实例（行为零变化）；
- storage_config：凭据脱敏（__set__/""），未知 zone 拒绝，凭据留空不抹旧值。
"""
from __future__ import annotations

import asyncio
import json
import sys

import pytest

sys.path.insert(0, "server")

from user_platform.marketplace import storage  # noqa: E402
from user_platform.marketplace import storage_config  # noqa: E402
from user_platform.marketplace.storage import StorageError  # noqa: E402
from user_platform.marketplace.storage_local import (  # noqa: E402
    LocalDirReleaseBackend,
    LocalDirStorage,
)
from user_platform.marketplace.storage_s3 import S3ReleaseBackend, S3Storage  # noqa: E402
from user_platform.marketplace.storage_webdav import (  # noqa: E402
    WebDavReleaseBackend,
    WebDavStorage,
)


# ── local：端到端 ─────────────────────────────────────────────────────────────


def _local_cfg(tmp_path, public_base: str = ""):
    return {"root_dir": str(tmp_path), "public_base": public_base}


def test_local_storage_json_roundtrip(tmp_path):
    s = LocalDirStorage(_local_cfg(tmp_path))
    asyncio.run(s.write_json("modules/mcp/index.json", {"items": ["a.b"], "n": 1}, "t"))
    data, sha = asyncio.run(s.read_json("modules/mcp/index.json"))
    assert data == {"items": ["a.b"], "n": 1}
    # 产物形态与 github.write_json 一致：indent=2 + 尾换行 + 非 ASCII 不转义。
    raw = (tmp_path / "modules/mcp/index.json").read_text(encoding="utf-8")
    assert raw.endswith("\n") and json.loads(raw) == data
    # 不存在语义：404 抛 / or_none 返回 None。
    with pytest.raises(StorageError, match="404"):
        asyncio.run(s.read_json("no/such.json"))
    assert asyncio.run(s.read_json_or_none("no/such.json")) is None


def test_local_storage_bytes_delete_and_key_guard(tmp_path):
    s = LocalDirStorage(_local_cfg(tmp_path))
    asyncio.run(s.write_bytes("blob/x.bin", b"\x00\x01", "t"))
    assert (tmp_path / "blob/x.bin").read_bytes() == b"\x00\x01"
    assert asyncio.run(s.delete_file("blob/x.bin", "t")) is True
    assert asyncio.run(s.delete_file("blob/x.bin", "t")) is False
    # .. 逃逸与空键拒绝。
    for bad in ("../escape", "a/../../b", ""):
        with pytest.raises(StorageError):
            asyncio.run(s.write_bytes(bad, b"x", "t"))


def test_local_release_backend_end_to_end(tmp_path):
    rb = LocalDirReleaseBackend("node", _local_cfg(tmp_path, "https://cdn.example.com/files"))
    assert rb.enabled is True
    assert rb.release_tag("1.0.0") == "node-v1.0.0"
    # 未 ensure 前不存在。
    assert asyncio.run(rb.get_release_by_tag("node-v1.0.0")) is None
    info = asyncio.run(rb.ensure_release("1.0.0", body="notes", prerelease=False))
    assert info["html_url"] == "node-v1.0.0"
    # 复用：再次 ensure 不新建（幂等）。
    assert asyncio.run(rb.ensure_release("1.0.0", "", False))["html_url"] == "node-v1.0.0"
    asset = asyncio.run(rb.upload_asset(info, "node-exec", b"ELF"))
    assert asset["storage_key"] == "node-releases/1.0.0/files/node-exec"
    assert asset["size"] == 3 and asset["name"] == "node-exec"
    assert asset["browser_download_url"] == "https://cdn.example.com/files/node-releases/1.0.0/files/node-exec"
    assert (tmp_path / "node-releases/1.0.0/files/node-exec").read_bytes() == b"ELF"
    # 无 public_base：直链留空（回落平台中转）。
    rb2 = LocalDirReleaseBackend("mobile", _local_cfg(tmp_path))
    info2 = asyncio.run(rb2.ensure_release("260608", "", False))
    asset2 = asyncio.run(rb2.upload_asset(info2, "a.apk", b"PK"))
    assert asset2["browser_download_url"] == "" and asset2["storage_key"].startswith("mobile-releases/")


# ── webdav / s3：假 proxy_manager ─────────────────────────────────────────────


class _FakeResp:
    def __init__(self, status=200, body=b""):
        self.status = status
        self._body = body
        self.headers: dict = {}

    async def read(self):
        return self._body


_S3_LIST_XML = (
    '<?xml version="1.0"?><ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
    "<IsTruncated>false</IsTruncated>"
    "<Contents><Key>node-releases/v1/files/a</Key></Contents>"
    "<Contents><Key>node-releases/v1/</Key></Contents>"
    "</ListBucketResult>"
)


@pytest.fixture()
def fake_outbound(monkeypatch):
    """替换 proxy_manager 出口，记录请求并按路径规则回假响应。"""
    import providers.proxy_manager as pm

    calls: list[dict] = []

    def fake_request(**kw):
        calls.append(kw)

        async def _run(*_a, **_k):
            url = str(kw.get("url") or "")
            if "list-type=2" in url:
                return _FakeResp(200, _S3_LIST_XML.encode())
            return _FakeResp(200, b'{"ok": true}')

        return _run()

    monkeypatch.setattr(pm, "get_proxy_manager", lambda: type("M", (), {"request": staticmethod(fake_request)})())
    return calls


def test_webdav_storage_verbs_and_paths(fake_outbound):
    w = WebDavStorage({"base_url": "https://dav.example.com/dav", "username": "u", "password": "p"})
    data, _ = asyncio.run(w.read_json("modules/mcp/index.json"))
    assert data == {"ok": True}
    assert fake_outbound[-1]["url"] == "https://dav.example.com/dav/modules/mcp/index.json"
    assert fake_outbound[-1]["headers"]["Authorization"].startswith("Basic ")
    asyncio.run(w.write_bytes("a/b/c.json", b"{}", "t"))
    methods = [c["method"] for c in fake_outbound if c["method"] != "GET"]
    # PUT 前逐级 MKCOL（a、a/b），缓存后不重复。
    assert methods == ["MKCOL", "MKCOL", "PUT"]
    assert fake_outbound[-1]["url"] == "https://dav.example.com/dav/a/b/c.json"
    # 读 404 → or_none 走 None（与 github 实现同口径）。
    fake_outbound.clear()

    def fake_404(**kw):
        calls_404 = fake_outbound
        calls_404.append(kw)

        async def _run(*_a, **_k):
            return _FakeResp(404)

        return _run()

    import providers.proxy_manager as pm

    monkey = fake_outbound  # 保持引用
    pm.get_proxy_manager = lambda: type("M", (), {"request": staticmethod(fake_404)})()
    w2 = WebDavStorage({"base_url": "https://dav.example.com/dav"})
    assert asyncio.run(w2.read_json_or_none("nope.json")) is None


def test_webdav_release_backend_marker_flow(fake_outbound):
    rb = WebDavReleaseBackend(
        "node", {"base_url": "https://dav.example.com/dav", "username": "u", "password": "p"}
    )
    assert rb.enabled is True
    assert rb.release_tag("1.0.0") == "node-v1.0.0"
    # 假响应恒 200：首次 ensure 时 PROPFIND 视为「marker 已存在」→ 不再 PUT marker；
    # 但 asset 的 PUT 必发生。此处断言 happy path 的完整链路。
    info = asyncio.run(rb.ensure_release("1.0.0", body="n", prerelease=False))
    assert info["html_url"] == "node-v1.0.0"
    asset = asyncio.run(rb.upload_asset(info, "node-exec", b"ELF"))
    assert asset["storage_key"] == "node-releases/1.0.0/files/node-exec"
    put_urls = [c["url"] for c in fake_outbound if c["method"] == "PUT"]
    assert "https://dav.example.com/dav/node-releases/1.0.0/files/node-exec" in put_urls
    # 存在性探测（marker / asset 校验）走 PROPFIND。
    assert any(c["method"] == "PROPFIND" for c in fake_outbound)


_S3_CFG = {
    "endpoint_url": "https://s3.example.com",
    "bucket": "bkt",
    "access_key_id": "AKIATEST",
    "secret_access_key": "secret",
    "path_style": True,
}


def test_s3_storage_signature_elements(fake_outbound):
    s = S3Storage(dict(_S3_CFG))
    data, _ = asyncio.run(s.read_json("modules/mcp/index.json"))
    assert data == {"ok": True}
    last = fake_outbound[-1]
    # path-style URL + SigV4 要素。
    assert last["url"] == "https://s3.example.com/bkt/modules/mcp/index.json"
    auth = last["headers"]["Authorization"]
    assert auth.startswith("AWS4-HMAC-SHA256 Credential=AKIATEST/")
    assert "SignedHeaders=" in auth and "Signature=" in auth
    assert last["headers"]["X-Amz-Content-Sha256"] == "UNSIGNED-PAYLOAD"
    assert last["headers"]["X-Amz-Date"]
    # 凭据绝不进 URL。
    assert "secret" not in last["url"]


def test_s3_storage_addressing_modes(fake_outbound):
    vhost = S3Storage({**_S3_CFG, "path_style": False})
    url, _ = vhost._signed_request_plan("PUT", "x/y.json")
    assert url == "https://s3.example.com/x/y.json"
    path = S3Storage({**_S3_CFG, "path_style": True})
    url2, _ = path._signed_request_plan("PUT", "x/y.json")
    assert url2 == "https://s3.example.com/bkt/x/y.json"


def test_s3_storage_list_parses_and_keeps_prefix_slash(fake_outbound):
    s = S3Storage(dict(_S3_CFG))
    keys = asyncio.run(s.list("node-releases/"))
    # 目录占位对象（尾 /）剔除。
    assert keys == ["node-releases/v1/files/a"]
    # prefix 保留尾斜杠（node-releases/ 不误配 node-releases-x/），SigV4 严格编码 %2F。
    assert "prefix=node-releases%2F" in fake_outbound[-1]["url"]


def test_s3_release_backend_flow(fake_outbound):
    rb = S3ReleaseBackend("node", dict(_S3_CFG))
    assert rb.enabled is True
    info = asyncio.run(rb.ensure_release("2.0.0", body="", prerelease=False))
    assert info["html_url"] == "node-v2.0.0"
    asset = asyncio.run(rb.upload_asset(info, "node-exec", b"ELF"))
    assert asset["storage_key"] == "node-releases/2.0.0/files/node-exec"
    assert asset["browser_download_url"] == ""  # 未配 public_base，回落中转
    methods = [c["method"] for c in fake_outbound]
    assert "PUT" in methods  # marker + asset
    assert "HEAD" in methods  # exists 探测


# ── 注册表路由 ────────────────────────────────────────────────────────────────


def test_registry_routes_to_configured_backend(config_store, monkeypatch):
    asyncio.run(storage_config.upsert_backend({"id": "s3-main", "type": "s3", **_S3_CFG}))
    monkeypatch.setattr(storage, "_zone_binding", lambda zone: "s3-main" if zone == "meta" else "github")
    assert isinstance(storage.meta_storage(), S3Storage)
    # 其余 zone 仍 github。
    assert isinstance(storage.content_storage(), storage.GitHubContentsStorage)
    assert isinstance(storage.release_backend("node"), storage.GitHubReleaseBackend)


def test_registry_control_zone_routes_release_backend(config_store, monkeypatch):
    asyncio.run(storage_config.upsert_backend({"id": "local-main", "type": "local", "root_dir": "/tmp/x"}))
    monkeypatch.setattr(storage, "_zone_binding", lambda zone: "local-main" if zone == "control" else "github")
    backend = storage.release_backend("server")
    assert isinstance(backend, LocalDirReleaseBackend)
    assert backend.kind == "server"


def test_registry_unknown_backend_id_fails_loud(config_store, monkeypatch):
    monkeypatch.setattr(storage, "_zone_binding", lambda zone: "ghost")
    with pytest.raises(StorageError, match="not configured"):
        storage.meta_storage()
    with pytest.raises(StorageError, match="not configured"):
        storage.release_backend("node")


def test_registry_github_and_empty_fall_back(config_store, monkeypatch):
    monkeypatch.setattr(storage, "_zone_binding", lambda zone: "github")
    assert isinstance(storage.meta_storage(), storage.GitHubContentsStorage)
    monkeypatch.setattr(storage, "_zone_binding", lambda zone: "")
    assert isinstance(storage.release_backend("node"), storage.GitHubReleaseBackend)


def test_registry_unknown_kind_and_type_rejected(config_store, monkeypatch):
    with pytest.raises(StorageError):
        storage.release_backend("web")
    # 未知 type 的条目在 upsert 校验就拒绝——构造绕过：直接写 blob。
    _FakeConfigStore.blob = {
        "marketplace_storage": {
            "backends": [{"id": "bad", "type": "ftp"}],
            "zones": {"meta": "bad", "mcp-skill": "github", "control": "github"},
        }
    }
    monkeypatch.setattr(storage, "_zone_binding", lambda zone: "bad")
    with pytest.raises(StorageError):
        storage.meta_storage()


# ── storage_config：归一化 / 脱敏 / 校验 ──────────────────────────────────────


class _FakeConfigStore:
    """CONFIG_STORE 替身：进程内 blob。"""

    blob: dict = {}

    def read_main(self):
        return dict(self.blob)

    async def read_main_async(self):
        return dict(self.blob)

    async def write_main_async(self, blob):
        _FakeConfigStore.blob = dict(blob)

    def write_main(self, blob):
        _FakeConfigStore.blob = dict(blob)


@pytest.fixture()
def config_store(monkeypatch):
    _FakeConfigStore.blob = {}
    import config as root_config

    monkeypatch.setattr(root_config, "CONFIG_STORE", _FakeConfigStore(), raising=False)
    # storage_config 经 `from config import CONFIG_STORE` 导入——模块已加载的话
    # 需要打模块属性；两种形态都打稳。
    import config as _c  # noqa: F401
    import sys

    if "config" in sys.modules:
        monkeypatch.setattr(sys.modules["config"], "CONFIG_STORE", _FakeConfigStore(), raising=False)
    return _FakeConfigStore


def test_storage_config_upsert_and_sanitize(config_store):
    asyncio.run(storage_config.upsert_backend({
        "id": "s3-main", "type": "s3", "endpoint_url": "https://s3.example.com",
        "bucket": "bkt", "access_key_id": "AKIA", "secret_access_key": "supersecret",
    }))
    entry = asyncio.run(storage_config.get_backend_config("s3-main"))
    assert entry["secret_access_key"] == "supersecret"  # 内部形态明文
    # 直链优先是缺省语义（设计 §5）：未配置 = True，显式 False 才恒中转。
    assert entry["direct_link_prefer"] is True
    pub = asyncio.run(storage_config.get_backend_config_public("s3-main"))
    assert pub["secret_access_key"] == "__set__"  # 对外形态脱敏
    view = asyncio.run(storage_config.public_view())
    assert all("supersecret" not in json.dumps(b) for b in view["backends"])
    assert view["zones"]["meta"] == "github"  # 未配置回落
    # 编辑时凭据留空 → 保留旧凭据（脱敏回显不抹真实值）。
    asyncio.run(storage_config.upsert_backend({
        "id": "s3-main", "type": "s3", "endpoint_url": "https://s3.example.com",
        "bucket": "bkt2", "access_key_id": "AKIA", "secret_access_key": "",
    }))
    entry2 = asyncio.run(storage_config.get_backend_config("s3-main"))
    assert entry2["secret_access_key"] == "supersecret"
    assert entry2["bucket"] == "bkt2"


def test_storage_config_zone_validation_and_removal(config_store):
    asyncio.run(storage_config.upsert_backend({
        "id": "local-main", "type": "local", "root_dir": "/tmp/x",
    }))
    asyncio.run(storage_config.set_zone("control", "local-main"))
    view = asyncio.run(storage_config.public_view())
    assert view["zones"]["control"] == "local-main"
    # 未知 zone / 未知 backend 拒绝。
    with pytest.raises(StorageError):
        asyncio.run(storage_config.set_zone("nope", "local-main"))
    with pytest.raises(StorageError):
        asyncio.run(storage_config.set_zone("meta", "ghost"))
    # 被绑定的 backend 不可删；解绑后可删。
    with pytest.raises(StorageError):
        asyncio.run(storage_config.remove_backend("local-main"))
    asyncio.run(storage_config.set_zone("control", "github"))
    asyncio.run(storage_config.remove_backend("local-main"))
    assert asyncio.run(storage_config.get_backend_config("local-main")) is None


def test_storage_config_backend_field_validation(config_store):
    # 未知类型 / 缺必填字段拒绝。
    with pytest.raises(StorageError):
        asyncio.run(storage_config.upsert_backend({"id": "x", "type": "ftp"}))
    with pytest.raises(StorageError):
        asyncio.run(storage_config.upsert_backend({"id": "x", "type": "s3", "bucket": "b"}))
    with pytest.raises(StorageError):
        asyncio.run(storage_config.upsert_backend({"type": "local", "root_dir": "/tmp"}))
