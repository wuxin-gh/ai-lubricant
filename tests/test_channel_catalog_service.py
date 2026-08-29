from __future__ import annotations

import asyncio
from types import SimpleNamespace

from monkeycode_compat.marketplace import channel_catalog


def test_catalog_always_merges_custom_system_and_remote(monkeypatch):
    channel_catalog.configure_builtin_loader(lambda: [{
        "id": "demo", "name": "Demo", "description": "D", "tags": [],
        "builtin_type": "demo", "preset": {"remark": "old", "billing_mode": "token"},
    }])
    monkeypatch.setattr(channel_catalog, "_snapshot", {
        "remote_items": [{
            "id": "demo-channel", "name": "Demo 渠道", "description": "new", "tags": ["推荐"],
            "builtin_type": "demo", "preset": {"remark": "new"},
        }, {
            "id": "vendor", "name": "Vendor", "description": "V", "tags": [],
            "builtin_type": "", "preset": {"billing_mode": "request"},
        }],
        "updated_at": "now", "stale": False,
    })

    async def headers():
        return []

    monkeypatch.setattr(channel_catalog.PostgresClient, "get_header_templates", headers)
    result = asyncio.run(channel_catalog.get_catalog())
    by_id = {item["id"]: item for item in result["items"]}

    assert set(by_id) == {"custom", "demo", "vendor"}
    assert by_id["demo"]["name"] == "Demo 渠道"
    assert by_id["demo"]["builtin_type"] == "demo"
    assert by_id["demo"]["preset"]["billing_mode"] == "token"
    assert by_id["demo"]["preset"]["remark"] == "new"


def test_catalog_resolves_header_name_to_local_id(monkeypatch):
    channel_catalog.configure_builtin_loader(lambda: [])
    monkeypatch.setattr(channel_catalog, "_snapshot", {
        "remote_items": [{
            "id": "vendor", "name": "Vendor", "description": "", "tags": [], "builtin_type": "",
            "preset": {"chat_protocols": [{"protocol": "openai", "path": "/v1/chat/completions", "header_template_name": "Claude"}]},
        }],
        "updated_at": "now", "stale": False,
    })

    async def headers():
        return [{"id": "header-1", "name": "Claude", "headers": {}}]

    monkeypatch.setattr(channel_catalog.PostgresClient, "get_header_templates", headers)
    result = asyncio.run(channel_catalog.get_catalog())
    vendor = next(item for item in result["items"] if item["id"] == "vendor")
    assert vendor["preset"]["chat_protocols"][0]["header_template"] == "header-1"
    assert "header_template_name" not in vendor["preset"]["chat_protocols"][0]


def test_failed_refresh_keeps_last_good_snapshot(monkeypatch):
    original = {"remote_items": [{"id": "old", "name": "Old", "description": "", "tags": [], "builtin_type": "", "preset": {}}], "updated_at": "old", "stale": False}
    monkeypatch.setattr(channel_catalog, "_snapshot", original.copy())
    monkeypatch.setattr(channel_catalog.mp_config, "settings", SimpleNamespace(
        enabled=True, modules=("channels",), github_owner="owner", github_repo="repo",
        github_branch="main", index_name="index.json",
    ))

    async def headers():
        return []

    monkeypatch.setattr(channel_catalog.PostgresClient, "get_header_templates", headers)
    channel_catalog.configure_builtin_loader(lambda: [])

    class BrokenSession:
        async def __aenter__(self):
            raise RuntimeError("offline")
        async def __aexit__(self, *_args):
            return None

    monkeypatch.setattr(channel_catalog.aiohttp, "ClientSession", lambda **_kwargs: BrokenSession())
    result = asyncio.run(channel_catalog.refresh(publish=False))

    assert result["ok"] is False
    assert any(item["id"] == "old" for item in result["items"])
