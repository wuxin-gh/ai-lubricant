"""账号保存接口：**不允许改用户名**。

username 是本地账号标识，服务端按它定位账号行。授权回填一度把表单 username 改成上游
身份（华为云 hid_xxx），保存 PUT 因此把账号静默改名（删旧行写新行，本地命名/归属前缀丢失）。
改名一律 400 拒绝，需要换名请删除后重建。
"""
from __future__ import annotations

import asyncio

import pytest
from fastapi import HTTPException

import admin


@pytest.fixture()
def _env(monkeypatch):
    persisted: list[dict] = []
    removed: list[str] = []

    async def read_config(_name):
        return {"accounts": [{
            "username": "7155-hid_abc",
            "switch": True,
            "refresh_token": "OLD-RT",
            "price_remark": "7155-hid_abc",
        }]}

    async def persist_account(_name, account):
        persisted.append(dict(account))

    async def remove_row(_name, username):
        removed.append(username)
        return True

    monkeypatch.setattr(admin, "_read_provider_config", read_config)
    monkeypatch.setattr(admin, "_persist_account", persist_account)
    monkeypatch.setattr(admin, "_remove_account_row", remove_row)
    monkeypatch.setattr(admin, "_remove_account_from_pool", lambda *_a, **_k: None)
    monkeypatch.setattr(admin, "_reload_account_into_pool", lambda *_a, **_k: None)
    monkeypatch.setattr(admin, "_read_proxies", lambda: [])
    monkeypatch.setattr(admin, "_normalize_account_proxy_ref", lambda acc, _proxies: acc)
    monkeypatch.setattr(admin, "_provider_rpm", lambda _cfg: 0)
    monkeypatch.setattr(admin, "_provider_extra", lambda *_a, **_k: {})
    monkeypatch.setattr(admin, "_demask_custom_account_credentials", lambda *_a, **_k: None)
    return persisted, removed


def test_update_account_rejects_username_change(_env):
    """payload.username 与路径账号名不一致 → 400，不落库、不删旧行。"""
    persisted, removed = _env
    with pytest.raises(HTTPException) as ei:
        asyncio.run(admin.apply_account_update(
            "ch-35", "7155-hid_abc", {"username": "hid_abc", "switch": True}))
    assert ei.value.status_code == 400
    assert "不允许修改账号用户名" in str(ei.value.detail)
    assert persisted == [] and removed == []


def test_update_account_allows_other_fields(_env):
    """不带/带同值 username 的正常保存照常落库，其它字段照常更新。"""
    persisted, removed = _env
    asyncio.run(admin.apply_account_update(
        "ch-35", "7155-hid_abc",
        {"username": "7155-hid_abc", "switch": True, "price_remark": "新备注"}))
    assert removed == []
    assert persisted and persisted[0]["username"] == "7155-hid_abc"
    assert persisted[0]["price_remark"] == "新备注"
    assert persisted[0]["refresh_token"] == "OLD-RT"