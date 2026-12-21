"""MCP 附件 version / files 端点测试（扩展自升级数据源）。

- /version：directory_zip 附件读源目录 manifest.json 的 version，供扩展轻量探测。
- /files：全量文件清单（base64 内联），path 相对扩展根目录（不带目录名前缀），
  manifest.json 必须在清单里；__pycache__/.git 跳过。
- 非 directory_zip 附件 400；未知附件 404。
"""
import base64
import os
import sys

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

_proj = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _proj not in sys.path:
    sys.path.insert(0, _proj)

import mcp.api as mcp_api
import mcp.api_catalog as mcp_catalog

EXT_DIR = os.path.join(_proj, "mcp_builtin", "cdp_bridge", "tmwd_cdp_bridge")


@pytest.fixture
def client(monkeypatch):
    async def _fake_get_service_by_name(name):
        if name != "cdp-bridge":
            return None
        return {"id": 1, "name": name, "builtin": True, "runtime_status": "loaded", "enabled": True}

    monkeypatch.setattr(mcp_catalog.mcp_plugin_store, "get_service_by_name", _fake_get_service_by_name)

    app = FastAPI()
    app.include_router(mcp_api.router)
    return TestClient(app)


def test_asset_version_returns_ext_manifest_version(client):
    r = client.get("/mcp/services/cdp-bridge/assets/chrome-extension/version")
    assert r.status_code == 200
    body = r.json()
    # 版本必须与扩展 manifest.json 一致且非空
    import json
    with open(os.path.join(EXT_DIR, "manifest.json"), encoding="utf-8") as f:
        assert body["version"] == json.load(f)["version"]
    assert body["download_url"].endswith("/assets/chrome-extension/download")


def test_asset_files_lists_ext_files_without_dir_prefix(client):
    r = client.get("/mcp/services/cdp-bridge/assets/chrome-extension/files")
    assert r.status_code == 200
    body = r.json()
    paths = {f["path"] for f in body["files"]}
    # 不带 tmwd_cdp_bridge 前缀：扩展端以扩展根目录为写入目标
    assert "manifest.json" in paths
    assert "content.js" in paths
    assert "background.js" in paths
    assert "vendor/purify.min.js" in paths
    assert not any(p.startswith("tmwd_cdp_bridge/") for p in paths)
    # 内容 base64 可解且与磁盘一致（抽 manifest.json）
    mf = next(f for f in body["files"] if f["path"] == "manifest.json")
    with open(os.path.join(EXT_DIR, "manifest.json"), "rb") as f:
        assert base64.b64decode(mf["content"]) == f.read()
    assert body["version"] == client.get(
        "/mcp/services/cdp-bridge/assets/chrome-extension/version"
    ).json()["version"]


def test_asset_version_unknown_service_and_asset(client):
    assert client.get("/mcp/services/no-such/assets/chrome-extension/version").status_code == 404
    assert client.get("/mcp/services/cdp-bridge/assets/no-such-asset/version").status_code == 404


def test_asset_version_rejects_non_directory_zip(monkeypatch):
    """file 类型附件不提供 version/files（只有 download）。"""
    async def _fake_get_service_by_name(name):
        return {"id": 1, "name": name, "builtin": True, "runtime_status": "loaded", "enabled": True}

    monkeypatch.setattr(mcp_catalog.mcp_plugin_store, "get_service_by_name", _fake_get_service_by_name)

    manifest = {
        "assets": [{"id": "plain", "label": "P", "kind": "file", "source": "x.bin", "mime": "application/octet-stream"}],
    }
    # api_catalog 以 from-import 绑定了 _manifest_for_service，补丁要落在它的命名空间
    monkeypatch.setattr(mcp_catalog, "_manifest_for_service", lambda service: manifest)

    app = FastAPI()
    app.include_router(mcp_api.router)
    client = TestClient(app)
    assert client.get("/mcp/services/cdp-bridge/assets/plain/version").status_code == 400
    assert client.get("/mcp/services/cdp-bridge/assets/plain/files").status_code == 400
