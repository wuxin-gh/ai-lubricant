"""管理端 MCP 用户 grants 端点 + authorization-options 口径。

回归背景：管理端授权编辑器长期停留在过渡态——前端自己过滤掉服务区、
实例沿用旧 /params 端点（UNIQUE 单值，多选必炸），根因是管理端
/mcp/users/{id}/grants 端点一直没落地。同时 authorization-options 把已停用
的 site 遗留行也下发，实例区冒出「site」分组误导配置。

这里锁住：grants 读写走 mcp_plugin_store（owner_user_id=None）且保存后触发
重下发；options 不再下发 site/mail_address，服务行带 required_param/kind/
stdio/source，返回体含 param_kinds 目录。
"""
from __future__ import annotations

import sys
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi import HTTPException

import mcp.api_principals as routes
from mcp.api_common import GrantReq, ReplacePrincipalGrantsReq


class _FakeAdmin:
    pass


def _install_store(monkeypatch, *, user=None, grants=None):
    """把 routes 里的 mcp_plugin_store 换成假 store（只 mock 用到的函数）。"""
    calls: dict[str, object] = {}

    async def get_mcp_user(uid):
        return user

    async def list_principal_grants(uid):
        calls["list_grants"] = uid
        return grants or []

    async def set_principal_grants(uid, payload, *, owner_user_id=None):
        calls["set_grants"] = (uid, payload, owner_user_id)
        return [{"grant_key": g["grant_key"], "grant_value": g["grant_value"]} for g in payload]

    async def list_services_by_user(owner):
        return []

    def param_kind_catalog():
        return [{"key": "cdp_client_id", "label": "CDP 浏览器客户端", "resource_type": "cdp_client"}]

    async def list_resources(resource_type=None, owner_user_id=None, enabled=None, **kw):
        return [
            {"id": 1, "resource_type": "cdp_client", "name": "robot浏览器", "enabled": True},
            {"id": 2, "resource_type": "site", "name": "zcode", "enabled": True},
            {"id": 3, "resource_type": "mail_address", "name": "3", "enabled": True},
            {"id": 4, "resource_type": "device", "name": "123手机", "enabled": True},
        ]

    fake = types.SimpleNamespace(
        get_mcp_user=get_mcp_user,
        list_principal_grants=list_principal_grants,
        set_principal_grants=set_principal_grants,
        list_services_by_user=list_services_by_user,
        param_kind_catalog=param_kind_catalog,
    )
    monkeypatch.setattr(routes, "mcp_plugin_store", fake)

    # builtin_tool_store 是端点内延迟导入的，替换 sys.modules。
    fake_bts = types.SimpleNamespace(list_resources=list_resources)
    monkeypatch.setitem(sys.modules, "builtin_tool_store", fake_bts)

    async def _noop_resync():
        calls["resync"] = True

    monkeypatch.setattr(routes, "_resync_builtin_principals", _noop_resync)

    # _require_admin 是真实鉴权（Redis/session），单测里直接放行。
    async def _allow_admin(authorization=None):
        return "admin"

    monkeypatch.setattr(routes, "_require_admin", _allow_admin)
    return calls


@pytest.mark.asyncio
async def test_list_user_grants_requires_existing_user(monkeypatch):
    _install_store(monkeypatch, user={"id": 118})
    out = await routes.list_user_grants(118, authorization="admin")
    assert out == {"grants": []}


@pytest.mark.asyncio
async def test_list_user_grants_unknown_user_is_404(monkeypatch):
    _install_store(monkeypatch, user=None)
    with pytest.raises(HTTPException) as exc:
        await routes.list_user_grants(999, authorization="admin")
    assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_replace_user_grants_uses_store_and_resyncs(monkeypatch):
    calls = _install_store(monkeypatch, user={"id": 118})
    body = ReplacePrincipalGrantsReq(grants=[
        GrantReq(grant_key="service", grant_value="3"),
        GrantReq(grant_key="cdp_client_id", grant_value="1"),
    ])
    out = await routes.replace_user_grants(118, body, authorization="admin")
    assert [g["grant_key"] for g in out["grants"]] == ["service", "cdp_client_id"]
    # 管理端口径：owner_user_id=None（平台级 principal）。
    assert calls["set_grants"][2] is None
    assert calls["resync"] is True


@pytest.mark.asyncio
async def test_replace_user_grants_value_error_is_400(monkeypatch):
    _install_store(monkeypatch, user={"id": 118})

    async def boom(uid, payload, *, owner_user_id=None):
        raise ValueError("参数 cdp_client_id=1 指向的资源不存在或无权访问")

    monkeypatch.setattr(routes.mcp_plugin_store, "set_principal_grants", boom)
    body = ReplacePrincipalGrantsReq(grants=[GrantReq(grant_key="cdp_client_id", grant_value="1")])
    with pytest.raises(HTTPException) as exc:
        await routes.replace_user_grants(118, body, authorization="admin")
    assert exc.value.status_code == 400


@pytest.mark.asyncio
async def test_authorization_options_filters_stale_types_and_has_param_kinds(monkeypatch):
    _install_store(monkeypatch)
    out = await routes.list_user_authorization_options(authorization="admin")
    kinds = {r["resource_type"] for r in out["resources"] if r["resource_kind"] == "builtin_resource"}
    # site/mail_address 是停用遗留/子项类型，不下发。
    assert "site" not in kinds
    assert "mail_address" not in kinds
    assert kinds == {"cdp_client", "device"}
    # param_kinds 目录直传，前端不再自己从 resource_type 反推。
    assert out["param_kinds"][0]["key"] == "cdp_client_id"
