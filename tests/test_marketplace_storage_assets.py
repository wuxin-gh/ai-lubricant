"""control zone 资产寻址与渲染（P1）：storage_backend/zone/storage_key 三字段。

覆盖四个 `_*_release_asset` helper 的字段形态（github 与 P0 逐字节一致、
非 github 记三字段 + 直链/中转取舍）、validator 对 storage_key 资产的放宽与
非法 key 拒绝、relay URL 渲染（env 绝对基址 / 相对路径），以及一条端到端
小回路（假非 github ReleaseBackend 跑 `_run_github_transfer` → manifest 落
store 且校验通过）。
"""
from __future__ import annotations

import asyncio
import copy
import os
import sys

sys.path.insert(0, "server")

from user_platform.marketplace import urls  # noqa: E402
from user_platform.marketplace import storage  # noqa: E402
from user_platform.marketplace.validator import (  # noqa: E402
    validate_node_assets,
    validate_mobile_assets,
    validate_device_control_assets,
    validate_server_assets,
    validate_storage_key,
    has_storage_key,
)

_SHA = "sha256:" + "a" * 64


def _storage_asset_resp(storage_key: str, browser_download_url: str = "") -> dict:
    return {
        "browser_download_url": browser_download_url,
        "size": 10,
        "name": os.path.basename(storage_key),
        "storage_key": storage_key,
    }


# ── 四个 helper：字段形态 ─────────────────────────────────────────────────────


def _f(filename="node-execution-linux-amd64", role="execution", platform="linux", arch="amd64", **over):
    base = {"filename": filename, "role": role, "platform": platform, "arch": arch, "size": 10}
    base.update(over)
    return base


def test_node_helper_github_form_unchanged():
    """github 路径（无 storage_key）：与 P0 逐字段一致，无新增字段。"""
    from user_platform.marketplace.routes import _node_release_asset

    asset = _node_release_asset(
        _f(), {"browser_download_url": "https://github.com/o/r/releases/download/x/bin", "size": 10},
        _SHA, 10,
    )
    assert asset == {
        "filename": "node-execution-linux-amd64", "component": "node",
        "role": "execution", "platform": "linux", "arch": "amd64",
        "format": "executable",
        "download_url": "https://github.com/o/r/releases/download/x/bin",
        "digest": _SHA, "size_bytes": 10,
    }
    assert "storage_backend" not in asset and "storage_key" not in asset and "zone" not in asset


def test_node_helper_storage_key_renders_relay_url(monkeypatch):
    """非 github（public_base 未配）：三字段 + 平台中转相对地址。"""
    from user_platform.marketplace import routes as mp_routes

    monkeypatch.delenv("MARKETPLACE_STORAGE_PUBLIC_URL", raising=False)
    monkeypatch.delenv("AI_LUBRICANT_GATEWAY_PUBLIC_URL", raising=False)
    asset = mp_routes._node_release_asset(
        _f(), _storage_asset_resp("node-releases/v1/files/node-execution-linux-amd64"),
        _SHA, 10, backend_id="s3-main",
    )
    assert asset["storage_backend"] == "s3-main"
    assert asset["zone"] == "control"
    assert asset["storage_key"] == "node-releases/v1/files/node-execution-linux-amd64"
    assert asset["download_url"] == (
        "/api/v1/public/storage/s3-main/control/node-releases/v1/files/node-execution-linux-amd64"
    )


def test_node_helper_prefers_public_base_direct_link(monkeypatch):
    """非 github 且后端 public_base 直链：download_url=直链，三字段仍在。"""
    from user_platform.marketplace import routes as mp_routes

    asset = mp_routes._node_release_asset(
        _f(),
        _storage_asset_resp("node-releases/v1/files/node-execution-linux-amd64",
                            "https://cdn.example.com/node-releases/v1/files/node-execution-linux-amd64"),
        _SHA, 10, backend_id="s3-main",
    )
    assert asset["download_url"] == "https://cdn.example.com/node-releases/v1/files/node-execution-linux-amd64"
    assert asset["storage_key"] == "node-releases/v1/files/node-execution-linux-amd64"
    assert asset["storage_backend"] == "s3-main"


def test_mobile_device_control_server_helpers_storage_form(monkeypatch):
    """mobile / device-control / server 三个 helper 同形态：三字段 + relay。"""
    from user_platform.marketplace.routes import (
        _mobile_release_asset,
        _device_control_release_asset,
        _server_release_asset,
    )

    resp = _storage_asset_resp("mobile-releases/260608/files/ai-lubricant-260608-android.apk")
    asset = _mobile_release_asset(
        {"filename": "ai-lubricant-260608-android.apk", "platform": "android",
         "format": "apk", "size": 10},
        resp, _SHA, 10, backend_id="webdav-main",
    )
    assert asset["storage_backend"] == "webdav-main"
    assert asset["zone"] == "control"
    assert asset["download_url"] == (
        "/api/v1/public/storage/webdav-main/control/mobile-releases/260608/files/ai-lubricant-260608-android.apk"
    )

    resp = _storage_asset_resp("device-control-releases/0.1.9/files/device-control-0.1.9-android.apk")
    asset = _device_control_release_asset(
        {"filename": "device-control-0.1.9-android.apk", "platform": "android",
         "format": "apk", "size": 10},
        resp, _SHA, 10, backend_id="local-main",
    )
    assert asset["storage_backend"] == "local-main" and asset["zone"] == "control"

    # server：URL 模式 asset_resp=None → 与 P0 一致，无新字段。
    url_asset = _server_release_asset(
        {"filename": "server.tar.gz", "download_url": "https://example.com/s.tar.gz"},
        None, _SHA, 10, backend_id="s3-main",
    )
    assert url_asset["download_url"] == "https://example.com/s.tar.gz"
    assert "storage_key" not in url_asset
    # 文件模式带 storage_key → relay。
    file_asset = _server_release_asset(
        {"filename": "server.tar.gz", "download_url": ""},
        _storage_asset_resp("server-releases/v1/files/server.tar.gz"),
        _SHA, 10, backend_id="s3-main",
    )
    assert file_asset["storage_key"] == "server-releases/v1/files/server.tar.gz"
    assert file_asset["download_url"].startswith("/api/v1/public/storage/s3-main/control/")


# ── validator：storage_key 资产放宽与非法 key ────────────────────────────────


def test_validator_storage_key_asset_skips_https_requirement():
    asset = {
        "filename": "node-execution-linux-amd64", "component": "node", "role": "execution",
        "platform": "linux", "arch": "amd64", "format": "executable",
        "download_url": "/api/v1/public/storage/s3-main/control/node-releases/v1/files/x",
        "digest": _SHA, "size_bytes": 10,
        "storage_backend": "s3-main", "zone": "control",
        "storage_key": "node-releases/v1/files/node-execution-linux-amd64",
    }
    assert validate_node_assets([asset]) == []


def test_validator_rejects_unsafe_storage_keys():
    for bad in ("../escape", "/abs/path", "back\\slash", "node-releases/../etc"):
        assert validate_storage_key({"storage_key": bad}), bad
    assert validate_storage_key({"storage_key": "node-releases/v1/files/bin"}) == ""


def test_validator_node_requires_https_when_no_repo_path_no_storage_key():
    """回归：无 repo_path 且无 storage_key 的旧资产仍要求 HTTPS download_url。"""
    asset = {
        "filename": "node-execution-linux-amd64", "component": "node", "role": "execution",
        "platform": "linux", "arch": "amd64", "format": "executable",
        "download_url": "not-a-url", "digest": _SHA, "size_bytes": 10,
    }
    errors = validate_node_assets([asset])
    assert any("download_url" in e for e in errors)


def test_validator_server_mobile_device_control_accept_storage_key():
    apk = {
        "filename": "ai-lubricant-260608-android.apk", "platform": "android", "format": "apk",
        "download_url": "/api/v1/public/storage/webdav-main/control/mobile-releases/260608/files/a.apk",
        "digest": _SHA, "size_bytes": 10,
        "storage_backend": "webdav-main", "zone": "control",
        "storage_key": "mobile-releases/260608/files/ai-lubricant-260608-android.apk",
    }
    assert validate_mobile_assets([apk]) == []

    dc = {
        "filename": "device-control-0.1.9-android.apk", "platform": "android", "format": "apk",
        "download_url": "", "digest": _SHA, "size_bytes": 10,
        "storage_backend": "local-main", "zone": "control",
        "storage_key": "device-control-releases/0.1.9/files/device-control-0.1.9-android.apk",
    }
    assert validate_device_control_assets([dc]) == []

    srv = {
        "filename": "server.tar.gz", "download_url": "", "digest": _SHA, "size_bytes": 10,
        "storage_backend": "s3-main", "zone": "control",
        "storage_key": "server-releases/v1/files/server.tar.gz",
    }
    assert validate_server_assets([srv]) == []


def test_has_storage_key_semantics():
    assert has_storage_key({"storage_key": "x"})
    assert not has_storage_key({"storage_key": "  "})
    assert not has_storage_key({})
    assert not has_storage_key(None)


# ── relay URL 渲染 ────────────────────────────────────────────────────────────


def test_storage_relay_url_absolute_when_env_set(monkeypatch):
    monkeypatch.setenv("MARKETPLACE_STORAGE_PUBLIC_URL", "https://market.example.com/")
    base = urls.storage_public_base()
    assert base == "https://market.example.com"
    assert urls.storage_relay_url("s3-main", "control", "node-releases/v1/files/a.bin", base=base) == (
        "https://market.example.com/api/v1/public/storage/s3-main/control/node-releases/v1/files/a.bin"
    )


def test_storage_public_base_falls_back_to_gateway_origin(monkeypatch):
    monkeypatch.delenv("MARKETPLACE_STORAGE_PUBLIC_URL", raising=False)
    monkeypatch.setenv("AI_LUBRICANT_GATEWAY_PUBLIC_URL", "https://gw.example.com")
    assert urls.storage_public_base() == "https://gw.example.com"
    monkeypatch.delenv("AI_LUBRICANT_GATEWAY_PUBLIC_URL", raising=False)
    assert urls.storage_public_base() == ""


def test_render_storage_asset_url_requires_both_fields():
    assert urls.render_storage_asset_url({"storage_backend": "s3-main", "storage_key": "k"}) != ""
    assert urls.render_storage_asset_url({"storage_backend": "s3-main"}) == ""
    assert urls.render_storage_asset_url({"storage_key": "k"}) == ""
    assert urls.render_storage_asset_url({}) == ""
    assert urls.render_storage_asset_url(None) == ""


# ── ReleaseBackend.backend_id 注入 ────────────────────────────────────────────


def test_release_backend_backend_id_defaults_github():
    from user_platform.marketplace import storage

    backend = storage.GitHubReleaseBackend("node")
    assert backend.backend_id == "github"


def test_registry_injects_backend_id_for_non_github(monkeypatch):
    """注册表实例化非 github 后端时注入配置条目 id（backend_id 来自 zones 绑定）。"""
    from user_platform.marketplace import storage

    monkeypatch.setattr(storage, "_zone_binding", lambda zone: "cfg-1")
    monkeypatch.setattr(storage, "_resolve_backend_sync", lambda bid: {
        "id": bid, "type": "local", "root_dir": "/tmp/whatever",
    })
    backend = storage.release_backend("node")
    assert backend.backend_id == "cfg-1"


# ── 端到端：假非 github ReleaseBackend 跑 _run_github_transfer ────────────────


class _FakeStoreRow(dict):
    pass


def _fake_store(stored: dict):
    import marketplace_store as store

    async def get_item(module, item_id):
        row = stored.get((module, item_id))
        return copy.deepcopy(row) if row else None

    async def upsert_item(module, manifest):
        stored[(module, str(manifest.get("id")))] = {"manifest": copy.deepcopy(manifest)}
        return {"module": module, "item_id": str(manifest.get("id"))}

    return get_item, upsert_item


def _make_upload_job(version: str, files: list[dict], monkeypatch, tmp_path) -> str:
    from user_platform.marketplace import upload_jobs

    monkeypatch.setattr(upload_jobs, "tmp_dir", lambda job_id: str(tmp_path / job_id))
    job_id = upload_jobs.create_job(version, [])
    os.makedirs(upload_jobs.tmp_dir(job_id), exist_ok=True)
    meta = []
    for f in files:
        path = upload_jobs.tmp_path_for(job_id, f["filename"])
        with open(path, "wb") as fh:
            fh.write(f["data"])
        meta.append({
            "filename": f["filename"], "role": f["role"], "platform": f["platform"],
            "arch": f["arch"], "format": f.get("format", ""), "size": len(f["data"]),
            "tmp_path": path, "content_type": "application/octet-stream",
        })
    upload_jobs.set_files(job_id, meta)
    job = upload_jobs.get_job(job_id)
    job["version_notes"] = "note"
    job["status_form"] = "published"
    job["test_version"] = False
    return job_id


class _FakeNonGithubBackend(storage.ReleaseBackend):
    """非 github ReleaseBackend 形态：upload_asset 返回 storage_key 契约体。

    继承基类拿 ensure_release / backend_id 默认实现（backend_id 覆写为 fake id）。
    """

    backend_id = "fake-s3"
    kind = "node"

    class _Settings:
        enabled = True
        github_owner = ""
        github_repo = ""
        github_token = ""

    settings = _Settings()

    @property
    def enabled(self):
        return True

    def release_tag(self, version):
        return f"node-v{version}"

    def release_name(self, version):
        return f"节点程序套件 v{version}"

    async def get_release_by_tag(self, tag):
        return None

    async def create_release(self, tag, name, body, draft=False, prerelease=False):
        return {"upload_url": "", "html_url": tag, "assets": []}

    async def upload_asset(self, release_info, filename, content, content_type="application/octet-stream"):
        version = str(release_info.get("html_url") or "").removeprefix("node-v")
        key = f"node-releases/{version}/files/{filename}"
        return {"browser_download_url": "", "size": len(content), "name": filename, "storage_key": key}


def test_end_to_end_node_transfer_with_storage_backend(monkeypatch, tmp_path):
    """假非 github backend 跑完整第②阶段：manifest 落 store，asset 带三字段与
    relay download_url，validate_manifest 通过。"""
    from user_platform.marketplace import upload_jobs
    from user_platform.marketplace import routes as mp_routes
    from user_platform.marketplace import storage
    from user_platform.marketplace.validator import validate_manifest
    from user_platform.marketplace import urls as mp_urls

    files = [
        {"filename": "node-execution-linux-amd64", "role": "execution",
         "platform": "linux", "arch": "amd64", "data": b"ELF-exec"},
        {"filename": "node-runtime.tar.gz", "role": "runtime",
         "platform": "any", "arch": "any", "data": b"rt"},
    ]
    job_id = _make_upload_job("20260830-1200", files, monkeypatch, tmp_path)

    # 环境无关的相对路径渲染（CI/开发机可能带 GATEWAY env）。
    monkeypatch.setattr(mp_urls, "storage_public_base", lambda: "")

    monkeypatch.setattr(storage, "release_backend", lambda kind: _FakeNonGithubBackend())
    stored: dict = {}
    get_item, upsert_item = _fake_store(stored)
    import marketplace_store as store

    monkeypatch.setattr(store, "get_item", get_item)
    monkeypatch.setattr(store, "upsert_item", upsert_item)

    # store 无 prior manifest 时的回落读（旧架构 release manifest）必须打桩，
    # 绝不能让它对配置里的真实仓库出网。
    class _NoRepoClient:
        async def read_json_or_none(self, path, use_cache=True):
            return None

    monkeypatch.setattr(mp_routes, "_client", lambda: _NoRepoClient())

    asyncio.run(mp_routes._run_github_transfer(job_id))

    job = upload_jobs.get_job(job_id)
    assert job["status"] == "done", job
    manifest = stored[("node-versions", "node-suite-20260830-1200")]["manifest"]
    by_role = {a["role"]: a for a in manifest["assets"]}
    exec_asset = by_role["execution"]
    assert exec_asset["storage_backend"] == "fake-s3"
    assert exec_asset["zone"] == "control"
    assert exec_asset["storage_key"] == (
        "node-releases/20260830-1200/files/node-execution-linux-amd64"
    )
    assert exec_asset["download_url"] == (
        "/api/v1/public/storage/fake-s3/control/node-releases/20260830-1200/files/node-execution-linux-amd64"
    )
    assert validate_manifest("node-versions", manifest) == []
    upload_jobs.cleanup_job(job_id)
