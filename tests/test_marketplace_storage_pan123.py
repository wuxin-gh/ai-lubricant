"""pan123 后端（123云盘开放平台）的行为回归——不联网。

- 假 proxy_manager 按请求 URL 分发假响应：token 换取 + 单飞、分片上传
  create → get_upload_url → PUT → complete 序列、download_info 直链解析；
- token 缓存：第二次 API 调用不再发 access_token；并发单飞只发一次；
- MarketStorage 五方法语义（404 / or_none / delete / exists）；
- resolve_direct_url 失败一律 None（relay 回落中转），绝不抛；
- ReleaseBackend：ensure_release + upload_asset → storage_key 形态；
- storage_config 注册：pan123 类型校验、凭据脱敏。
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
from user_platform.marketplace.storage_pan123 import (  # noqa: E402
    Pan123ReleaseBackend,
    Pan123Storage,
)

_CFG = {"client_id": "cid", "client_secret": "csecret", "parent_folder_id": "0"}

# 网盘侧假文件树：路径 → 假 fileID / 目录类型。假 proxy_manager 据此回 fileList。
_TREE: dict[str, dict] = {}


def _reset_tree():
    _TREE.clear()


def _pan_envelope(data: dict) -> bytes:
    return json.dumps({"code": 0, "message": "ok", "data": data}).encode()


def _file_list_resp(parent_id: int) -> bytes:
    items = [
        {"fileId": meta["id"], "filename": path.rsplit("/", 1)[-1], "size": meta.get("size", 0),
         "type": meta["type"]}
        for path, meta in _TREE.items()
        if meta.get("parent") == parent_id
    ]
    return _pan_envelope({"fileList": items, "lastFileId": 0})


@pytest.fixture()
def fake_outbound(monkeypatch):
    """假 proxy_manager：按 123pan OpenAPI 路径分发响应，记录全部请求。"""
    import providers.proxy_manager as pm

    _reset_tree()
    calls: list[dict] = []
    # 上传会话状态：create → preuploadID；complete → 成品 fileID。
    state = {"next_id": 1000, "preupload": "", "file_id": 0}

    def fake_request(**kw):
        calls.append(kw)

        async def _run(*_a, **_k):
            url = str(kw.get("url") or "")
            body = kw.get("json") or {}
            if "/api/v1/access_token" in url:
                return _FakeResp(200, _pan_envelope({
                    "accessToken": "tok-1",
                    "expiredAt": "2099-01-01T00:00:00+08:00",
                }))
            if "/api/v2/file/list" in url:
                parent = int(dict(_query_of(url)).get("parentFileID") or 0)
                return _FakeResp(200, _file_list_resp(parent))
            if "/api/v1/file/mkdir" in url:
                state["next_id"] += 1
                return _FakeResp(200, _pan_envelope({"fileID": state["next_id"]}))
            if "/upload/v1/file/create" in url:
                state["preupload"] = f"pre-{state['next_id']}"
                state["file_id"] = state["next_id"] + 1
                return _FakeResp(200, _pan_envelope({
                    "preuploadID": state["preupload"], "sliceSize": 4,  # 测试用 4 字节分片
                    "reuse": False, "fileID": 0, "async": False,
                }))
            if "/upload/v1/file/get_upload_url" in url:
                return _FakeResp(200, _pan_envelope({
                    "presignedURL": f"https://oss.example.com/put?sliceNo={body.get('sliceNo')}",
                }))
            if "/upload/v1/file/upload_complete" in url:
                return _FakeResp(200, _pan_envelope({
                    "completed": True, "fileID": state["file_id"], "async": False,
                }))
            if "/api/v1/file/download_info" in url:
                ids = (body or {}).get("fileIDList") or []
                fid = int(ids[0]) if ids else 0
                if fid not in {m["id"] for m in _TREE.values()}:
                    return _FakeResp(200, _pan_envelope({"fileDownloadInfos": []}))
                return _FakeResp(200, _pan_envelope({"fileDownloadInfos": [
                    {"downloadUrl": f"https://dl.example.com/f/{fid}?sig=abc"},
                ]}))
            if "/api/v1/file/trash" in url:
                ids = (body or {}).get("fileIDs") or []
                fid = int(ids[0]) if ids else 0
                for path, meta in list(_TREE.items()):
                    if meta["id"] == fid:
                        _TREE.pop(path)
                return _FakeResp(200, _pan_envelope({}))
            if url.startswith("https://dl.example.com/"):
                return _FakeResp(200, b'{"ok": true}')  # 直链 GET 返回 JSON 内容
            if url.startswith("https://oss.example.com/put"):
                return _FakeResp(200, b"")               # OSS 预签名 PUT 分片
            return _FakeResp(200, b"{}")

        return _run()

    monkeypatch.setattr(pm, "get_proxy_manager", lambda: type("M", (), {"request": staticmethod(fake_request)})())
    return calls


class _FakeResp:
    def __init__(self, status=200, body=b""):
        self.status = status
        self._body = body
        self.headers: dict = {}

    async def read(self):
        return self._body

    async def json(self):
        return json.loads(self._body.decode())


def _query_of(url: str) -> list[tuple[str, str]]:
    from urllib.parse import parse_qsl, urlsplit

    return parse_qsl(urlsplit(url).query)


# ── token：缓存 + 单飞 ────────────────────────────────────────────────────────


def test_token_cached_across_calls(fake_outbound):
    s = Pan123Storage(dict(_CFG))
    asyncio.run(s.write_bytes("a/b.json", b"{}", "t"))
    n_after_first = sum(1 for c in fake_outbound if "access_token" in c["url"])
    assert n_after_first == 1
    asyncio.run(s.write_bytes("c/d.json", b"{}", "t"))
    n_total = sum(1 for c in fake_outbound if "access_token" in c["url"])
    assert n_total == 1  # token 缓存生效，第二次写不再换取
    # 请求头带平台标识与 Bearer。
    authed = [c for c in fake_outbound if "/api/v1/file/mkdir" in c["url"]]
    assert authed and authed[0]["headers"]["Platform"] == "open_platform"
    assert authed[0]["headers"]["Authorization"] == "Bearer tok-1"


def test_token_single_flight(fake_outbound):
    s = Pan123Storage(dict(_CFG))

    async def _two_writes():
        # 并发两次写：单飞保证只发一次 access_token。
        await asyncio.gather(
            s.write_bytes("x/1.json", b"{}", "t"),
            s.write_bytes("x/2.json", b"{}", "t"),
        )

    asyncio.run(_two_writes())
    assert sum(1 for c in fake_outbound if "access_token" in c["url"]) == 1


def test_missing_credentials_rejected():
    with pytest.raises(StorageError, match="client_id"):
        Pan123Storage({"client_id": "", "client_secret": "s"})
    with pytest.raises(StorageError, match="parent_folder_id"):
        Pan123Storage({"client_id": "i", "client_secret": "s", "parent_folder_id": "abc"})


# ── 上传序列：mkdir → create → 逐片 PUT → complete ───────────────────────────


def test_write_bytes_slice_sequence(fake_outbound):
    s = Pan123Storage(dict(_CFG))
    payload = b"abcdefgh"  # 8 字节、sliceSize=4 → 两片
    asyncio.run(s.write_bytes("rel/node-releases/v1/files/bin", payload, "t"))
    paths = [c["url"].replace("https://open-api.123pan.com", "") for c in fake_outbound]
    assert any("/api/v1/file/mkdir" in p for p in paths)          # 父目录逐级建
    assert any("/upload/v1/file/create" in p for p in paths)
    slice_puts = [c for c in fake_outbound if c["url"].startswith("https://oss.example.com/put")]
    assert len(slice_puts) == 2                                    # 8B / 4B 分片 = 2 片
    assert "sliceNo=1" in slice_puts[0]["url"] and "sliceNo=2" in slice_puts[1]["url"]
    assert any("/upload/v1/file/upload_complete" in p for p in paths)
    # 写后 file_cache 即时生效：exists 不再发列目录请求。
    n_before = len(fake_outbound)
    assert asyncio.run(s.exists("rel/node-releases/v1/files/bin")) is True
    assert len(fake_outbound) == n_before


def test_read_json_and_404_semantics(fake_outbound):
    s = Pan123Storage(dict(_CFG))
    # 预置网盘文件：rel/（目录 id 5）下 index.json（fileID 7，type 1 文件）。
    _TREE["rel"] = {"id": 5, "type": 2, "parent": 0}
    _TREE["rel/index.json"] = {"id": 7, "type": 1, "size": 13, "parent": 5}
    data, _sha = asyncio.run(s.read_json("rel/index.json"))
    assert data == {"ok": True}  # 列目录解析 → download_info → GET 直链 → JSON
    # 未配置的路径：列目录找不到 → 404 语义。
    with pytest.raises(StorageError, match="404"):
        asyncio.run(s.read_json("rel/missing.json"))
    assert asyncio.run(s.read_json_or_none("rel/missing.json")) is None


def test_delete_trash_and_cache_invalidation(fake_outbound):
    s = Pan123Storage(dict(_CFG))
    _TREE["gone.bin"] = {"id": 9, "type": 1, "size": 1, "parent": 0}
    assert asyncio.run(s.delete_file("gone.bin", "t")) is True
    assert any("/api/v1/file/trash" in c["url"] for c in fake_outbound)
    # 缓存已清：再删走列目录 → 找不到 → False。
    assert asyncio.run(s.delete_file("gone.bin", "t")) is False
    assert asyncio.run(s.delete_file("never.bin", "t")) is False


def test_resolve_direct_url_hit_and_miss(fake_outbound):
    s = Pan123Storage(dict(_CFG))
    _TREE["f.bin"] = {"id": 11, "type": 1, "size": 1, "parent": 0}
    url = asyncio.run(s.resolve_direct_url("f.bin"))
    assert url == "https://dl.example.com/f/11?sig=abc"
    # 失败（文件不存在）→ None，绝不抛。
    assert asyncio.run(s.resolve_direct_url("nope.bin")) is None
    # 静态拼接：public_base 配置才给。
    assert s.direct_url("f.bin") is None
    s2 = Pan123Storage({**_CFG, "public_base": "https://cdn.example.com"})
    assert s2.direct_url("f.bin") == "https://cdn.example.com/f.bin"


def test_relay_read_bytes_fallback(fake_outbound):
    """relay 兜底出口 read_bytes：下载 info → GET 直链 → 全量字节。"""
    s = Pan123Storage(dict(_CFG))
    _TREE["blob.bin"] = {"id": 13, "type": 1, "size": 9, "parent": 0}
    data = asyncio.run(s.read_bytes("blob.bin"))
    assert data == b'{"ok": true}'
    # 文件不存在 → 404 语义（relay 映射 404）。
    with pytest.raises(StorageError, match="404"):
        asyncio.run(s.read_bytes("nope.bin"))


# ── ReleaseBackend ───────────────────────────────────────────────────────────


def test_release_backend_flow(fake_outbound):
    rb = Pan123ReleaseBackend("node", dict(_CFG))
    assert rb.enabled is True
    assert rb.release_tag("1.0.0") == "node-v1.0.0"
    assert rb.release_name("1.0.0") == "node-v1.0.0"
    info = asyncio.run(rb.ensure_release("1.0.0", body="notes", prerelease=False))
    assert info["html_url"] == "node-v1.0.0"
    asset = asyncio.run(rb.upload_asset(info, "node-exec", b"ELF"))
    assert asset["storage_key"] == "node-releases/1.0.0/files/node-exec"
    assert asset["size"] == 3 and asset["name"] == "node-exec"
    assert asset["browser_download_url"] == ""  # 无 public_base → 回落平台中转
    # 上传真的发了完整分片序列（marker .release-ok + asset）。
    assert any("/upload/v1/file/create" in c["url"] for c in fake_outbound)
    # 复用：再次 ensure 命中 marker（列目录找到 .release-ok）→ 不重复建。
    info2 = asyncio.run(rb.ensure_release("1.0.0", "", False))
    assert info2["html_url"] == "node-v1.0.0"


# ── storage_config 注册 ──────────────────────────────────────────────────────


class _FakeConfigStore:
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
    if "config" in sys.modules:
        monkeypatch.setattr(sys.modules["config"], "CONFIG_STORE", _FakeConfigStore(), raising=False)
    return _FakeConfigStore


def test_storage_config_pan123_registration(config_store):
    assert "pan123" in asyncio.run(storage_config.public_view())["backend_types"]
    asyncio.run(storage_config.upsert_backend({"id": "pan-main", "type": "pan123", **_CFG}))
    entry = asyncio.run(storage_config.get_backend_config("pan-main"))
    assert entry["client_id"] == "cid"
    pub = asyncio.run(storage_config.get_backend_config_public("pan-main"))
    assert pub["client_secret"] == "__set__"  # 凭据脱敏
    view = asyncio.run(storage_config.public_view())
    assert all("csecret" not in json.dumps(b) for b in view["backends"])
    # 必填校验：缺 client_secret 拒绝。
    with pytest.raises(StorageError, match="client_secret"):
        asyncio.run(storage_config.upsert_backend({"id": "bad", "type": "pan123", "client_id": "i"}))


def test_registry_routes_pan123(config_store, monkeypatch):
    asyncio.run(storage_config.upsert_backend({"id": "pan-main", "type": "pan123", **_CFG}))
    monkeypatch.setattr(storage, "_zone_binding", lambda zone: "pan-main" if zone == "meta" else "github")
    s = storage.meta_storage()
    assert isinstance(s, Pan123Storage)
    monkeypatch.setattr(storage, "_zone_binding", lambda zone: "pan-main" if zone == "control" else "github")
    rb = storage.release_backend("node")
    assert isinstance(rb, Pan123ReleaseBackend)
    assert rb.backend_id == "pan-main"  # 注册表注入 backend_id
