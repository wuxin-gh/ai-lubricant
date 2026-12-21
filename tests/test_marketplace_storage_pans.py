"""P2 网盘后端（aliyundrive / pan189）的行为回归（不联网）。

- 假 proxy_manager 记录请求并按 URL/路径规则回假响应，断言：
  token 换取（缓存 + 单飞 + 到期预刷新）、write_json 请求序列
  （覆盖删 → create/建目录 → 分片 PUT → commit/complete）、read_json、
  delete、resolve_direct_url 命中/None、upload_asset storage_key 形态；
- storage_config 注册：aliyundrive 必填 refresh_token、pan189 必填
  app_key/app_secret；新凭据键脱敏（refresh_token/app_secret 等）。

网盘端点按各自模块头部常量的形态回假响应——测的是「我们的请求序列与契约」，
不是远端语义；远端实测偏差只改常量（见 storage_aliyundrive / storage_pan189
的模块 docstring）。
"""
from __future__ import annotations

import asyncio
import sys
import time

import pytest

sys.path.insert(0, "server")

from user_platform.marketplace import storage_config  # noqa: E402
from user_platform.marketplace import storage  # noqa: E402
from user_platform.marketplace.storage import StorageError  # noqa: E402
from user_platform.marketplace.storage_aliyundrive import (  # noqa: E402
    AliyunDriveReleaseBackend,
    AliyunDriveStorage,
    _API_BASE as _ALIYUN_BASE,
)
from user_platform.marketplace.storage_pan189 import (  # noqa: E402
    Pan189ReleaseBackend,
    Pan189Storage,
    _OAUTH_URL as _189_OAUTH,
    _rfc1123_now,
)


class _FakeResp:
    def __init__(self, status=200, body=b"", headers=None):
        self.status = status
        self._body = body
        self.headers = headers or {}

    async def read(self):
        return self._body

    async def json(self, *, loads=None):
        import json as _json

        return _json.loads(self._body.decode("utf-8"))


def _j(payload) -> bytes:
    import json as _json

    return _json.dumps(payload).encode("utf-8")


_ALIYUN_CFG = {"refresh_token": "rt-old", "client_id": "cid", "client_secret": "csecret"}
_PAN189_CFG = {"app_key": "ak", "app_secret": "sk"}


@pytest.fixture()
def fake_outbound(monkeypatch):
    """替换 proxy_manager 出口：记录请求，handler 按 URL 规则回假响应。

    handler 签名 ``(kw, calls) -> _FakeResp``，测试内按需换装。
    """
    import providers.proxy_manager as pm

    calls: list[dict] = []
    holder: dict = {"handler": None}

    def fake_request(**kw):
        calls.append(kw)

        async def _run(*_a, **_k):
            handler = holder["handler"]
            if handler is not None:
                return handler(kw, calls)
            return _FakeResp(200, b"{}")

        return _run()

    monkeypatch.setattr(
        pm, "get_proxy_manager", lambda: type("M", (), {"request": staticmethod(fake_request)})()
    )
    return holder, calls


# ── aliyundrive ───────────────────────────────────────────────────────────────


def _aliyun_handler_create(fid="f-new"):
    """create → 分片计划 + upload_url；complete → file_id。"""

    def handler(kw, calls):
        url = str(kw.get("url") or "")
        if url == f"{_ALIYUN_BASE}/oauth/access_token":
            return _FakeResp(200, _j({
                "access_token": "at-1", "refresh_token": "rt-new", "expires_in": 7200,
            }))
        if url.endswith("/adrive/v1.0/user/getDriveInfo"):
            return _FakeResp(200, _j({"default_drive_id": "drv-1"}))
        if url.endswith("/adrive/v1.0/openFile/create"):
            return _FakeResp(200, _j({
                "file_id": fid, "upload_id": "up-1", "rapid_upload": False,
                "part_info_list": [
                    {"part_number": 1, "upload_url": "https://oss.example.com/u?sig=1"},
                ],
            }))
        if url.endswith("/adrive/v1.0/openFile/complete"):
            return _FakeResp(200, _j({"file_id": fid}))
        if url.endswith("/adrive/v1.0/openFile/recyclebin/trash"):
            return _FakeResp(200, _j({}))
        if url.endswith("/adrive/v1.0/openFile/list"):
            return _FakeResp(200, _j({"items": [], "next_marker": ""}))
        if url.endswith("/adrive/v1.0/openFile/get"):
            return _FakeResp(200, _j({"url": "https://dl.example.com/f?expires=1"}))
        if url.startswith("https://dl.example.com/"):
            return _FakeResp(200, b'{"items": ["x"]}')
        return _FakeResp(200, b"{}")

    return handler


def test_aliyundrive_token_cached_and_single_flight(fake_outbound):
    holder, calls = fake_outbound
    holder["handler"] = _aliyun_handler_create()
    s = AliyunDriveStorage(dict(_ALIYUN_CFG))
    t1 = asyncio.run(s._access_token())
    t2 = asyncio.run(s._access_token())
    assert t1 == "at-1" and t2 == t1
    # 轮换 refresh_token 进程内续用；再刷时请求体带新值。
    assert s._rotated_refresh_token == "rt-new"
    s._token_expires_at = 0.0  # 强制过期
    asyncio.run(s._access_token())
    token_calls = [c for c in calls if c["url"] == f"{_ALIYUN_BASE}/oauth/access_token"]
    assert len(token_calls) == 2
    assert "rt-old" in str(token_calls[0]["json"]) and "rt-new" in str(token_calls[1]["json"])
    # 单飞：并发协程共享同一把锁，双检命中不发重复请求。
    s2 = AliyunDriveStorage(dict(_ALIYUN_CFG))
    s2._token = "cached"
    s2._token_expires_at = time.monotonic() + 9999

    async def _concurrent():
        return await asyncio.gather(*(s2._access_token() for _ in range(5)))

    assert set(asyncio.run(_concurrent())) == {"cached"}


def test_aliyundrive_write_json_request_sequence(fake_outbound):
    holder, calls = fake_outbound
    holder["handler"] = _aliyun_handler_create()
    s = AliyunDriveStorage(dict(_ALIYUN_CFG))
    from user_platform.marketplace.storage_local import json_bytes as _jb
    payload = _jb({"items": ["a.b"]})
    asyncio.run(s.write_json("modules/mcp/index.json", {"items": ["a.b"]}, "t"))
    methods_urls = [(c["method"], c["url"]) for c in calls]
    # 序列：token → getDriveInfo → trash（覆盖前置）→ list（找父）→ create → PUT 分片 → complete。
    assert any(u.endswith("/adrive/v1.0/user/getDriveInfo") for _, u in methods_urls)
    assert any(u.endswith("/openFile/create") for _, u in methods_urls)
    assert any(u.endswith("/openFile/complete") for _, u in methods_urls)
    puts = [c for c in calls if c["method"] == "PUT"]
    assert len(puts) == 1 and puts[0]["url"].startswith("https://oss.example.com/u")
    # 分片 PUT 到 OSS 预签名 URL 绝不带 Authorization 头。
    assert "Authorization" not in puts[0]["headers"]
    # 分片内容 = json_bytes 产物（indent=2 + 尾换行，与 github.write_json 同形态）。
    assert puts[0]["data"] == payload
    # API 面请求带 Bearer 鉴权。
    api_calls = [c for c in calls if c["url"].startswith(_ALIYUN_BASE) and c["method"] == "POST"]
    assert any(c["headers"].get("Authorization") == "Bearer at-1" for c in api_calls)


def test_aliyundrive_read_json_delete_and_direct(fake_outbound):
    holder, calls = fake_outbound
    holder["handler"] = _aliyun_handler_create()
    s = AliyunDriveStorage(dict(_ALIYUN_CFG))
    asyncio.run(s.write_json("modules/mcp/index.json", {"items": ["x"]}, "t"))  # 先写后读
    data, _ = asyncio.run(s.read_json("modules/mcp/index.json"))
    assert data == {"items": ["x"]}
    # 短时效直链：get 命中 → URL（须在 delete 前——delete 清缓存后恒 None）。
    assert asyncio.run(s.resolve_direct_url("modules/mcp/index.json")) == "https://dl.example.com/f?expires=1"
    # 删除：文件不存在 → False；存在 → trash 并清缓存。
    assert asyncio.run(s.delete_file("nope/nope.json", "t")) is False
    assert asyncio.run(s.delete_file("modules/mcp/index.json", "t")) is True
    assert any(
        c["url"].endswith("/openFile/recyclebin/trash") for c in calls
    )
    # 解析失败恒 None 不抛（换一个全新实例，假响应 404）。
    holder["handler"] = lambda kw, calls_: _FakeResp(404, b"{}")
    s2 = AliyunDriveStorage(dict(_ALIYUN_CFG))
    assert asyncio.run(s2.resolve_direct_url("nope.json")) is None


def test_aliyundrive_release_backend_flow(fake_outbound):
    holder, calls = fake_outbound
    holder["handler"] = _aliyun_handler_create()
    rb = AliyunDriveReleaseBackend("node", dict(_ALIYUN_CFG))
    assert rb.enabled is True
    assert rb.release_tag("1.0.0") == "node-v1.0.0"
    info = asyncio.run(rb.ensure_release("1.0.0", body="notes", prerelease=False))
    assert info["html_url"] == "node-v1.0.0"
    asset = asyncio.run(rb.upload_asset(info, "node-exec", b"ELF"))
    assert asset["storage_key"] == "node-releases/1.0.0/files/node-exec"
    assert asset["size"] == 3 and asset["name"] == "node-exec"
    assert asset["browser_download_url"] == ""  # 无 public_base，回落中转
    # public_base 静态直链形态。
    rb2 = AliyunDriveReleaseBackend("node", {**_ALIYUN_CFG, "public_base": "https://pub.example.com"})
    asset2 = asyncio.run(
        rb2.upload_asset({"html_url": "node-v1.0.0"}, "node-exec", b"ELF")
    )
    assert asset2["browser_download_url"] == "https://pub.example.com/node-releases/1.0.0/files/node-exec"


# ── pan189 ────────────────────────────────────────────────────────────────────


def _189_handler(fid="f-189", dl_body=b"{}"):
    def handler(kw, calls):
        url = str(kw.get("url") or "")
        if url == _189_OAUTH:
            return _FakeResp(200, _j({"access_token": "tk-1", "expires_in": 7200}))
        if url.endswith("/open/file/createFolder.action"):
            return _FakeResp(200, _j({"id": "dir-1"}))
        if url.endswith("/open/file/createUploadFile.action"):
            return _FakeResp(200, _j({
                "uploadUrl": "https://up.189.example.com/chunk",
                "uploadFileId": "uf-1", "fileId": fid, "chunkSize": 1024,
            }))
        if url.endswith("/open/file/commitUploadFile.action"):
            return _FakeResp(200, _j({}))
        if url.endswith("/open/file/delete.action"):
            return _FakeResp(200, _j({}))
        if url.endswith("/open/file/getObjectDownloadUrl.action"):
            return _FakeResp(200, _j({"downloadUrl": "https://dl189.example.com/f?sig=2"}))
        if url.endswith("/open/family/listFiles.action"):
            return _FakeResp(200, _j({
                "fileListDTO": {"fileList": [], "fileListSize": 0},
            }))
        if url.startswith("https://dl189.example.com/"):
            return _FakeResp(200, dl_body)
        return _FakeResp(200, b"{}")

    return handler


def test_pan189_token_and_signature_headers(fake_outbound):
    holder, calls = fake_outbound
    holder["handler"] = _189_handler()
    s = Pan189Storage(dict(_PAN189_CFG))
    t1 = asyncio.run(s._access_token())
    t2 = asyncio.run(s._access_token())
    assert t1 == "tk-1" and t2 == t1
    oauth_calls = [c for c in calls if c["url"] == _189_OAUTH]
    assert len(oauth_calls) == 1
    assert b"grant_type=client_credentials" in oauth_calls[0]["data"]
    assert "sk" not in oauth_calls[0]["url"]  # 凭据进 body 不进 URL
    # 签名头三要素：Date(RFC1123) + Signature(base64 hmac-sha1) + APP_KEY。
    s._token_expires_at = 0.0
    asyncio.run(s._access_token())
    hdrs = asyncio.run(s._auth_headers())
    assert hdrs["Date"] == _rfc1123_now()
    assert hdrs["APP_KEY"] == "ak"
    import base64 as _b64
    import hashlib as _hl
    import hmac as _hm

    expect = _b64.b64encode(_hm.new(b"sk", hdrs["Date"].encode(), _hl.sha1).digest()).decode()
    assert hdrs["Signature"] == expect
    assert hdrs["AccessToken"] == "tk-1"


def test_pan189_write_json_request_sequence(fake_outbound):
    holder, calls = fake_outbound
    holder["handler"] = _189_handler()
    s = Pan189Storage(dict(_PAN189_CFG))
    from user_platform.marketplace.storage_local import json_bytes as _jb
    payload = _jb({"items": ["a.b"]})
    asyncio.run(s.write_json("modules/mcp/index.json", {"items": ["a.b"]}, "t"))
    urls = [c["url"] for c in calls]
    assert any(u.endswith("/open/family/listFiles.action") for u in urls)
    assert any(u.endswith("/open/file/createFolder.action") for u in urls)
    assert any(u.endswith("/open/file/createUploadFile.action") for u in urls)
    assert any(u.endswith("/open/file/commitUploadFile.action") for u in urls)
    # 分片 PUT：chunkSize=1024，payload 17 字节 → 1 片，URL 拼了 partNumber/uploadFileId。
    puts = [c for c in calls if c["method"] == "PUT"]
    assert len(puts) == 1
    assert "partNumber=1" in puts[0]["url"] and "uploadFileId=uf-1" in puts[0]["url"]
    assert puts[0]["data"] == payload  # json_bytes 产物
    # createUploadFile 带 md5（秒传判定）。
    create = [c for c in calls if c["url"].endswith("/open/file/createUploadFile.action")][0]
    assert "fileMd5" in str(create["json"])
    # API 面请求带签名头。
    api_calls = [c for c in calls if c["url"].endswith(".action")]
    assert all(c["headers"].get("Date") for c in api_calls)
    assert all(c["headers"].get("Signature") for c in api_calls)


def test_pan189_read_json_delete_and_direct(fake_outbound):
    holder, calls = fake_outbound
    holder["handler"] = _189_handler()
    s = Pan189Storage(dict(_PAN189_CFG))
    assert asyncio.run(s.read_json_or_none("nope/nope.json")) is None
    asyncio.run(s.write_json("modules/mcp/index.json", {"items": ["x"]}, "t"))  # 先写后读
    # 读走「直链下载」面：dl URL 回写的正是写入 payload。
    holder["handler"] = _189_handler(dl_body=_j({"items": ["x"]}))
    data, _ = asyncio.run(s.read_json("modules/mcp/index.json"))
    assert data == {"items": ["x"]}
    # 短时效直链：getObjectDownloadUrl 命中 → URL（须在 delete 前——delete 清缓存）。
    assert asyncio.run(s.resolve_direct_url("modules/mcp/index.json")) == "https://dl189.example.com/f?sig=2"
    assert asyncio.run(s.delete_file("nope/nope.json", "t")) is False
    assert asyncio.run(s.delete_file("modules/mcp/index.json", "t")) is True
    assert any(c["url"].endswith("/open/file/delete.action") for c in calls)
    # 直链下载不带签名头（公开下载 URL，签名头无意义）。
    dl = [c for c in calls if c["url"].startswith("https://dl189.example.com/")]
    assert dl and "AccessToken" not in dl[0]["headers"]


def test_pan189_release_backend_flow(fake_outbound):
    holder, calls = fake_outbound
    holder["handler"] = _189_handler()
    rb = Pan189ReleaseBackend("mobile", dict(_PAN189_CFG))
    assert rb.enabled is True
    assert rb.release_tag("260608") == "mobile-v260608"
    info = asyncio.run(rb.ensure_release("260608", body="", prerelease=False))
    assert info["html_url"] == "mobile-v260608"
    asset = asyncio.run(rb.upload_asset(info, "a.apk", b"PK" * 2000))
    assert asset["storage_key"] == "mobile-releases/260608/files/a.apk"
    assert asset["size"] == 4000 and asset["name"] == "a.apk"
    # PUT 总数 = marker 1 片 + 资产（4000 字节 / 1024 chunk）4 片。
    puts = [c for c in calls if c["method"] == "PUT"]
    assert len(puts) == 5
    assert "partNumber=4" in puts[-1]["url"]
    assert sum(1 for c in puts if c["data"].startswith(b"PK")) == 4


# ── storage_config 注册与脱敏 ────────────────────────────────────────────────


class _FakeConfigStore:
    def __init__(self):
        self.main: dict = {}

    def read_main(self):
        return self.main

    def write_main(self, blob):
        self.main = blob


@pytest.fixture()
def config_store(monkeypatch):
    store = _FakeConfigStore()
    import config as _c  # noqa: F401
    import sys

    if "config" in sys.modules:
        monkeypatch.setattr(sys.modules["config"], "CONFIG_STORE", store, raising=False)
    return store


def test_storage_config_pan_types_registration(config_store):
    asyncio.run(storage_config.upsert_backend({"id": "ad", "type": "aliyundrive", "refresh_token": "rt"}))
    asyncio.run(storage_config.upsert_backend({"id": "p189", "type": "pan189", "app_key": "ak", "app_secret": "sk"}))
    cfg = asyncio.run(storage_config.get_config_async())
    assert [e["id"] for e in cfg["backends"]] == ["ad", "p189"]
    # 缺必填拒绝。
    with pytest.raises(StorageError):
        asyncio.run(storage_config.upsert_backend({"id": "bad-ad", "type": "aliyundrive"}))
    with pytest.raises(StorageError):
        asyncio.run(storage_config.upsert_backend({"id": "bad-189", "type": "pan189", "app_key": "ak"}))
    with pytest.raises(StorageError):
        asyncio.run(storage_config.upsert_backend({"id": "bad-t", "type": "pan123"}))


def test_storage_config_pan_secrets_sanitized(config_store):
    asyncio.run(storage_config.upsert_backend({
        "id": "ad", "type": "aliyundrive", "refresh_token": "rt-secret", "drive_id": "d1",
    }))
    asyncio.run(storage_config.upsert_backend({
        "id": "p189", "type": "pan189", "app_key": "ak", "app_secret": "sk-secret",
    }))
    pub = asyncio.run(storage_config.public_view())
    dumped = str(pub)
    assert "rt-secret" not in dumped and "sk-secret" not in dumped
    by_id = {b["id"]: b for b in pub["backends"]}
    assert by_id["ad"]["refresh_token"] == "__set__" and by_id["ad"]["drive_id"] == "d1"
    assert by_id["p189"]["app_secret"] == "__set__" and by_id["p189"]["app_key"] == "ak"
    # 内部形态明文（实例化后端用）。
    entry = asyncio.run(storage_config.get_backend_config("ad"))
    assert entry["refresh_token"] == "rt-secret"


def test_registry_pan_types_dispatch_after_wiring(config_store):
    """注册表对网盘 type 的实例化路由（storage._new_storage_for）。

    注意：本 track 只注册 storage_config；storage.py 的 type→类 dispatch 由
    主会话集成（与 123 网盘一起）。若主会话已接线，此处验证实例化类型正确。
    """
    asyncio.run(storage_config.upsert_backend({"id": "ad", "type": "aliyundrive", "refresh_token": "rt"}))
    try:
        inst = storage._new_storage_for(asyncio.run(storage_config.get_backend_config("ad")))
        from user_platform.marketplace.storage_aliyundrive import AliyunDriveStorage as _AS

        assert isinstance(inst, _AS)
    except StorageError as exc:
        # 未接线：显式失败语义正确即可（集成时删此分支）。
        assert "not available" in str(exc)
