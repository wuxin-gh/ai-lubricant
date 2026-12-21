"""``/mcp/device-control/apk/latest`` 回归（节点「发现即装」的 APK 目录端点）。

2026-11-19 发布 0.3.23 时暴露的两个 bug：

1. **模块双实例**：``sse_gateway`` 曾用 ``from server import device_control_release_catalog``，
   而 main.py 把 ``server/`` 插进 sys.path 后发布链路（publisher.apply_release）与启动
   load_snapshot 都写在**顶层**实例上。两个实例各持一份 ``_snapshot``，``server.`` 那份
   永远空 → 端点恒 404，即使 PG 快照已是新版本。
2. **摘要字段**：发布落库的是 ``digest``（``sha256:<hex>``），端点却读 ``sha256``，
   返回空串。节点 apkjob 拿空串跳过校验；一旦有值又必须与裸 hex 比对——前缀不剥会
   ``sha256 mismatch`` 永远装不上。
"""
from __future__ import annotations

import os
import sys

_proj = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_server = os.path.join(_proj, "server")
for p in (_server, _proj):
    if p not in sys.path:
        sys.path.insert(0, p)

import pytest  # noqa: E402


def _load_endpoint():
    """取 device_apk_latest 端点函数（不 import 整个 sse_gateway 的依赖树太重，
    只做源码级校验 + 直接跑 handler）。"""
    from mcp_runtime import sse_gateway

    return sse_gateway.device_apk_latest


@pytest.mark.asyncio
async def test_endpoint_reads_top_level_module(monkeypatch):
    """端点必须读顶层 catalog 实例（发布链路写入的那份）。"""
    import device_control_release_catalog as top

    async def _latest():
        return {
            "version": "0.3.23",
            "assets": [{
                "platform": "android",
                "filename": "device-control-0.3.23-android.apk",
                "download_url": "https://example.test/apk",
                "digest": "sha256:" + "b" * 64,
                "size_bytes": 19012979,
            }],
        }

    monkeypatch.setattr(top, "get_latest_release", _latest)
    body = await _load_endpoint()()
    assert body["version"] == "0.3.23"
    assert body["url"] == "https://example.test/apk"
    assert body["size"] == 19012979


@pytest.mark.asyncio
async def test_endpoint_strips_digest_prefix(monkeypatch):
    """``sha256:`` 前缀必须剥掉——节点 apkjob 比的是裸 hex。"""
    import device_control_release_catalog as top

    async def _latest():
        return {
            "version": "0.3.23",
            "assets": [{
                "platform": "android",
                "download_url": "https://example.test/apk",
                "digest": "sha256:" + "c" * 64,
                "size_bytes": 1,
            }],
        }

    monkeypatch.setattr(top, "get_latest_release", _latest)
    body = await _load_endpoint()()
    assert body["sha256"] == "c" * 64, "digest 前缀没剥，节点会 sha256 mismatch"
    assert not body["sha256"].startswith("sha256:")


@pytest.mark.asyncio
async def test_endpoint_404_when_no_android_asset(monkeypatch):
    import device_control_release_catalog as top
    from fastapi import HTTPException

    async def _latest():
        return {"version": "0.3.23", "assets": []}

    monkeypatch.setattr(top, "get_latest_release", _latest)
    with pytest.raises(HTTPException) as ei:
        await _load_endpoint()()
    assert ei.value.status_code == 404


def test_gateway_uses_top_level_import():
    """源码级护栏：不许再用 ``from server import device_control_release_catalog``
    （会造出第二个模块实例、快照恒空）。"""
    import inspect

    from mcp_runtime import sse_gateway

    src = inspect.getsource(sse_gateway.device_apk_latest)
    assert "from server import device_control_release_catalog" not in src
    assert "import device_control_release_catalog as catalog" in src
