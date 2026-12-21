"""平台接口密钥（platform_api_keys）契约测试。

覆盖：
- token 铸造 / SHA-256 哈希 / 前缀脱敏；
- scope 归一化（未知项 400、去重保序）；
- 鉴权依赖：缺密钥 401、无效 401、停用 401、过期 401、缺 scope 403；
- /platform/v1 路由的 scope 门禁（读要求 channels:read，写要求 channels:write）；
- 写接口对 code 的处置（2026-12-08 变更）：只允许替换已存在的代码渠道，且必须先过
  `load_code_provider_class` 编译校验；非代码渠道 / 编译失败 / 空源码一律 400 不落库；
- /admin/platform-api-keys 管理接口的 admin 门禁与「只存哈希、明文仅返一次」。
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

_PROJ = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_PROJ / "server"))
sys.path.insert(0, str(_PROJ))

import admin
import platform_api
import platform_api_keys as pak
from platform_api_keys import generate_token, hash_token, make_token_prefix, normalize_scopes, require_scope

PLATFORM_TOKEN = "plt_test_token_for_unit_tests"
HEADERS = {"X-API-Key": PLATFORM_TOKEN}


def _key_row(scopes, disabled=False, expires_at=None, key_id=1, name="test-key"):
    return {
        "id": key_id,
        "name": name,
        "scopes": scopes,
        "disabled": disabled,
        "expires_at": expires_at,
    }


@pytest.fixture()
def app():
    application = FastAPI()
    application.include_router(platform_api.router)
    application.include_router(admin.router)
    return application


def _patch_key(monkeypatch, row):
    """把鉴权取数路径固定到指定密钥行。"""

    async def fake_get(_token):
        return row

    monkeypatch.setattr(pak.PostgresClient, "get_platform_api_key_by_hash", fake_get)
    return row


def _no_key(monkeypatch):
    async def fake_get(_token):
        return None

    monkeypatch.setattr(pak.PostgresClient, "get_platform_api_key_by_hash", fake_get)


# ────────────────────────── 基础工具 ──────────────────────────

def test_generate_token_shape():
    token = generate_token()
    assert token.startswith(pak.TOKEN_PREFIX)
    assert len(token) >= 40


def test_hash_token_is_sha256_of_plaintext():
    token = generate_token()
    digest = hash_token(token)
    assert len(digest) == 64
    assert digest == hash_token(token)
    assert digest != token


def test_token_prefix_masking():
    assert make_token_prefix("plt_short") == "plt_short"
    assert "…" in make_token_prefix("plt_" + "x" * 40)


def test_normalize_scopes_dedup_and_order():
    assert normalize_scopes(["channels:write", "channels:read", "channels:read"]) == [
        "channels:write",
        "channels:read",
    ]


def test_normalize_scopes_rejects_unknown():
    with pytest.raises(HTTPException) as excinfo:
        normalize_scopes(["channels:read", "not-a-scope"])
    assert excinfo.value.status_code == 400


def test_normalize_scopes_rejects_non_list():
    with pytest.raises(HTTPException) as excinfo:
        normalize_scopes("channels:read")
    assert excinfo.value.status_code == 400


# ────────────────────────── 鉴权依赖 ──────────────────────────

@pytest.mark.asyncio
async def test_require_scope_rejects_missing_scope():
    async def fake_auth(_token):
        return _key_row(["channels:read"])

    dep = require_scope("channels:write")
    with pytest.raises(HTTPException) as excinfo:
        await dep(key_row=_key_row(["channels:read"]))
    assert excinfo.value.status_code == 403
    assert "channels:write" in excinfo.value.detail
    _ = fake_auth


@pytest.mark.asyncio
async def test_require_scope_allows_when_granted():
    dep = require_scope("channels:write")
    result = await dep(key_row=_key_row(["channels:write"]))
    assert result["scopes"] == ["channels:write"]


def test_authenticate_missing_token_401():
    with pytest.raises(HTTPException) as excinfo:
        asyncio.run(pak.authenticate_platform_token(None))
    assert excinfo.value.status_code == 401


def test_authenticate_unknown_token_401():
    async def fake_get(_hash):
        return None

    original = pak.PostgresClient.get_platform_api_key_by_hash
    pak.PostgresClient.get_platform_api_key_by_hash = fake_get
    try:
        with pytest.raises(HTTPException) as excinfo:
            asyncio.run(pak.authenticate_platform_token("plt_unknown"))
        assert excinfo.value.status_code == 401
    finally:
        pak.PostgresClient.get_platform_api_key_by_hash = original


def test_authenticate_disabled_key_401(monkeypatch):
    _patch_key(monkeypatch, _key_row(["channels:read"], disabled=True))
    with pytest.raises(HTTPException) as excinfo:
        asyncio.run(pak.authenticate_platform_token("plt_disabled"))
    assert excinfo.value.status_code == 401


def test_authenticate_expired_key_401(monkeypatch):
    _patch_key(monkeypatch, _key_row(["channels:read"], expires_at=1.0))
    with pytest.raises(HTTPException) as excinfo:
        asyncio.run(pak.authenticate_platform_token("plt_expired"))
    assert excinfo.value.status_code == 401


def test_authenticate_accepts_valid_key(monkeypatch):
    row = _patch_key(monkeypatch, _key_row(["channels:read"]))
    result = asyncio.run(pak.authenticate_platform_token("plt_valid"))
    assert result["id"] == row["id"]
    assert result["scopes"] == ["channels:read"]


# ────────────────────────── /platform/v1 路由门禁 ──────────────────────────

def test_platform_routes_registered():
    application = FastAPI()
    application.include_router(platform_api.router)
    paths: dict[str, set[str]] = {}
    for route in application.router.routes:
        if hasattr(route, "methods"):
            paths.setdefault(route.path, set()).update(route.methods)
    assert paths["/platform/v1/scopes"] == {"GET"}
    assert paths["/platform/v1/channels"] == {"GET", "POST"}
    assert paths["/platform/v1/channels/{name}/models"] == {"GET"}
    assert paths["/platform/v1/channels/{name}"] == {"GET", "PUT", "DELETE"}
    # 账号面：受限/全量视图 + 新增 + 发送测试 + 单账号动作 + 刷新别名，不暴露 admin 的批量/导入。
    assert paths["/platform/v1/channels/{name}/accounts"] == {"GET", "POST"}
    assert paths["/platform/v1/channels/{name}/accounts/test"] == {"POST"}
    assert paths["/platform/v1/channels/{name}/accounts/{account}/actions/{action_id}"] == {"POST"}
    assert paths["/platform/v1/channels/{name}/accounts/{account}/refresh-auth"] == {"POST"}
    assert paths["/platform/v1/channels/{name}/accounts/{account}"] == {"PUT"}
    assert paths["/platform/v1/channels/{name}/accounts"] == {"GET", "POST"}
    assert paths["/platform/v1/channels/{name}"] == {"GET", "PUT", "DELETE"}


def test_scopes_endpoint_requires_valid_key(app, monkeypatch):
    _patch_key(monkeypatch, _key_row(["channels:read"]))
    response = TestClient(app).get("/platform/v1/scopes", headers=HEADERS)
    assert response.status_code == 200
    assert [s["id"] for s in response.json()["scopes"]] == [
        "channels:read", "channels:write", "providers:create", "models:upstream",
        "accounts:read", "accounts:test", "accounts:actions", "accounts:write", "channels:delete"
    ]


def test_channels_without_key_401(app, monkeypatch):
    _no_key(monkeypatch)
    response = TestClient(app).get("/platform/v1/channels")
    assert response.status_code == 401


def test_read_channels_requires_channels_read(app, monkeypatch):
    _patch_key(monkeypatch, _key_row(["channels:write"]))
    response = TestClient(app).get("/platform/v1/channels", headers=HEADERS)
    assert response.status_code == 403


def test_write_channel_requires_channels_write(app, monkeypatch):
    _patch_key(monkeypatch, _key_row(["channels:read"]))
    response = TestClient(app).put("/platform/v1/channels/demo", json={"base_url": "x"}, headers=HEADERS)
    assert response.status_code == 403


def test_channels_list_excludes_code_and_accounts(app, monkeypatch):
    _patch_key(monkeypatch, _key_row(["channels:read"]))

    async def fake_get_providers():
        return {"demo": {"base_url": "https://x", "auto_update_models": True}}

    monkeypatch.setattr(admin.config.Config, "get_providers", classmethod(lambda cls: fake_get_providers()))
    monkeypatch.setattr(admin, "_build_provider_models_map", lambda: {"demo": ["m1"]})

    response = TestClient(app).get("/platform/v1/channels", headers=HEADERS)
    assert response.status_code == 200
    channel = response.json()["channels"][0]
    assert channel["name"] == "demo"
    assert channel["models"] == ["m1"]
    for leaked in ("code", "accounts", "model_rows", "account_count", "scheduled_tasks"):
        assert leaked not in channel


def test_channel_detail_strips_sensitive_fields(app, monkeypatch):
    _patch_key(monkeypatch, _key_row(["channels:read"]))

    async def fake_read_base(_name):
        return {"base_url": "https://x"}

    monkeypatch.setattr(admin, "_read_provider_base_config", fake_read_base)
    monkeypatch.setattr(admin, "_provider_base_response", lambda name, cfg: {
        "id": name,
        "name": name,
        "base_url": "https://x",
        "models": ["m1"],
        "code": "print(1)",
        "model_rows": [{"account": "u"}],
        "scheduled_tasks": [{"task_id": "t"}],
        "account_count": 3,
    })

    response = TestClient(app).get("/platform/v1/channels/demo", headers=HEADERS)
    assert response.status_code == 200
    detail = response.json()
    assert detail["name"] == "demo"
    assert detail["base_url"] == "https://x"
    # 代码渠道源码**可回读**（2026-12-08 起，下发核对需要），账号/调度内部仍不外泄
    assert detail["code"] == "print(1)"
    for leaked in ("model_rows", "scheduled_tasks", "account_count"):
        assert leaked not in detail


def test_update_channel_forwards_no_code(app, monkeypatch):
    _patch_key(monkeypatch, _key_row(["channels:write"], key_id=42, name="ci"))
    captured: dict = {}

    async def fake_apply(name, data, *, actor, allow_code):
        captured["name"] = name
        captured["actor"] = actor
        captured["allow_code"] = allow_code
        return {"ok": True}

    monkeypatch.setattr(admin, "_apply_provider_config_update", fake_apply)
    response = TestClient(app).put("/platform/v1/channels/demo", json={"base_url": "https://y"}, headers=HEADERS)
    assert response.status_code == 200
    assert captured["name"] == "demo"
    assert captured["allow_code"] is False
    assert captured["actor"].startswith("platform-key:42:")


def test_update_channel_rejects_code_for_non_code_channel(app, monkeypatch):
    """非代码渠道（builtin_type 不是 code）不接受源码：那是新建代码渠道的路径，平台接口不开。"""
    _patch_key(monkeypatch, _key_row(["channels:write"]))

    async def fake_read_base(_name):
        return {"builtin_type": "custom"}

    monkeypatch.setattr(admin, "_read_provider_base_config", fake_read_base)
    response = TestClient(app).put("/platform/v1/channels/demo", json={"code": "print(1)"}, headers=HEADERS)
    assert response.status_code == 400
    assert "代码渠道" in response.json()["detail"]


def test_update_channel_accepts_code_for_code_channel(app, monkeypatch):
    """代码渠道可换源码：编译校验通过后按 allow_code=True 交给 admin 热更新。"""
    _patch_key(monkeypatch, _key_row(["channels:write"], key_id=7, name="deploy"))
    captured: dict = {}

    async def fake_read_base(_name):
        return {"builtin_type": "code"}

    async def fake_apply(name, data, *, actor, allow_code):
        captured.update({"name": name, "allow_code": allow_code, "code": data.get("code")})
        return {"ok": True}

    import providers.code_loader as loader
    monkeypatch.setattr(admin, "_read_provider_base_config", fake_read_base)
    monkeypatch.setattr(admin, "_apply_provider_config_update", fake_apply)
    monkeypatch.setattr(loader, "load_code_provider_class", lambda name, src: object())

    response = TestClient(app).put(
        "/platform/v1/channels/demo", json={"code": "class X: pass"}, headers=HEADERS)
    assert response.status_code == 200
    assert captured == {"name": "demo", "allow_code": True, "code": "class X: pass"}


def test_update_channel_rejects_uncompilable_code(app, monkeypatch):
    """编译不过的源码不下发、不落库。"""
    _patch_key(monkeypatch, _key_row(["channels:write"]))

    async def fake_read_base(_name):
        return {"builtin_type": "code"}

    async def fake_apply(name, data, *, actor, allow_code):  # 不该被调用
        raise AssertionError("编译失败时不能进入写入路径")

    import providers.code_loader as loader

    def boom(name, src):
        raise loader.CodeChannelError("SyntaxError: invalid syntax")

    monkeypatch.setattr(admin, "_read_provider_base_config", fake_read_base)
    monkeypatch.setattr(admin, "_apply_provider_config_update", fake_apply)
    monkeypatch.setattr(loader, "load_code_provider_class", boom)

    response = TestClient(app).put(
        "/platform/v1/channels/demo", json={"code": "def ("}, headers=HEADERS)
    assert response.status_code == 400
    assert "编译失败" in response.json()["detail"]


def test_update_channel_rejects_empty_code(app, monkeypatch):
    _patch_key(monkeypatch, _key_row(["channels:write"]))

    async def fake_read_base(_name):
        return {"builtin_type": "code"}

    monkeypatch.setattr(admin, "_read_provider_base_config", fake_read_base)
    response = TestClient(app).put("/platform/v1/channels/demo", json={"code": "  "}, headers=HEADERS)
    assert response.status_code == 400


def test_channel_models_endpoint(app, monkeypatch):
    _patch_key(monkeypatch, _key_row(["channels:read"]))

    async def fake_read_base(_name):
        return {}

    monkeypatch.setattr(admin, "_read_provider_base_config", fake_read_base)
    monkeypatch.setattr(admin, "_provider_models", lambda name: ["a", "b"])
    response = TestClient(app).get("/platform/v1/channels/demo/models", headers=HEADERS)
    assert response.status_code == 200
    assert response.json()["models"] == ["a", "b"]


def test_channel_models_404_for_unknown(app, monkeypatch):
    _patch_key(monkeypatch, _key_row(["channels:read"]))

    async def fake_read_base(_name):
        raise HTTPException(status_code=404, detail="nope")

    monkeypatch.setattr(admin, "_read_provider_base_config", fake_read_base)
    response = TestClient(app).get("/platform/v1/channels/demo/models", headers=HEADERS)
    assert response.status_code == 404
# ────────────────────────── 添加供应商 ──────────────────────────

def test_create_channel_requires_providers_create(app, monkeypatch):
    _patch_key(monkeypatch, _key_row(["channels:read", "channels:write"]))
    response = TestClient(app).post("/platform/v1/channels", json={"remark": "x"}, headers=HEADERS)
    assert response.status_code == 403
    assert "providers:create" in response.json()["detail"]


def test_create_channel_passes_payload_and_strips_accounts(app, monkeypatch):
    _patch_key(monkeypatch, _key_row(["providers:create"], key_id=7, name="ci"))
    captured: dict = {}

    async def fake_create(payload, *, token, is_admin, user_id, log_action):
        captured.update(payload=payload, token=token, is_admin=is_admin, user_id=user_id, log_action=log_action)
        return {"ok": True, "name": "ch-1"}

    monkeypatch.setattr(admin, "_create_provider_from_config", fake_create)
    response = TestClient(app).post("/platform/v1/channels", json={
        "remark": "测试供应商",
        "builtin_type": "cloudflare",
        "accounts": [{"username": "a", "password": "p"}],
    }, headers=HEADERS)
    assert response.status_code == 200
    assert response.json() == {"ok": True, "name": "ch-1", "accounts_dropped": True}
    assert "accounts" not in captured["payload"], "平台密钥不得写入账号凭据"
    assert captured["payload"]["remark"] == "测试供应商"
    assert captured["is_admin"] is True and captured["user_id"] is None
    assert captured["token"] == "platform-key:7:ci"
    assert captured["log_action"] == "platform_create_provider"


def test_create_channel_code_requires_channels_write(app, monkeypatch):
    _patch_key(monkeypatch, _key_row(["providers:create"]))
    response = TestClient(app).post("/platform/v1/channels", json={
        "remark": "代码渠道", "builtin_type": "code", "code": "class X: pass",
    }, headers=HEADERS)
    assert response.status_code == 403
    assert "channels:write" in response.json()["detail"]


def test_create_channel_code_requires_code_builtin_type(app, monkeypatch):
    _patch_key(monkeypatch, _key_row(["providers:create", "channels:write"]))
    response = TestClient(app).post("/platform/v1/channels", json={
        "remark": "普通渠道", "code": "class X: pass",
    }, headers=HEADERS)
    assert response.status_code == 400
    assert "builtin_type=code" in response.json()["detail"]


def test_create_channel_rejects_uncompilable_code(app, monkeypatch):
    _patch_key(monkeypatch, _key_row(["providers:create", "channels:write"]))

    def fake_loader(_name, _source):
        from providers.code_loader import CodeChannelError
        raise CodeChannelError("boom")

    import providers.code_loader as code_loader
    monkeypatch.setattr(code_loader, "load_code_provider_class", fake_loader)
    response = TestClient(app).post("/platform/v1/channels", json={
        "remark": "代码渠道", "builtin_type": "code", "code": "class X: pass",
    }, headers=HEADERS)
    assert response.status_code == 400
    assert "编译失败" in response.json()["detail"]


def test_create_channel_code_compiles_and_passes(app, monkeypatch):
    _patch_key(monkeypatch, _key_row(["providers:create", "channels:write"]))
    captured: dict = {}

    async def fake_create(payload, **_kwargs):
        captured["payload"] = payload
        return {"ok": True, "name": "ch-9"}

    import providers.code_loader as code_loader
    monkeypatch.setattr(code_loader, "load_code_provider_class", lambda _name, _src: object())
    monkeypatch.setattr(admin, "_create_provider_from_config", fake_create)
    response = TestClient(app).post("/platform/v1/channels", json={
        "remark": "代码渠道", "builtin_type": "code", "code": "class X: pass",
    }, headers=HEADERS)
    assert response.status_code == 200
    assert captured["payload"]["code"] == "class X: pass"
    assert "accounts_dropped" not in response.json()


def test_create_channel_rejects_oversized_code(app, monkeypatch):
    _patch_key(monkeypatch, _key_row(["providers:create", "channels:write"]))
    response = TestClient(app).post("/platform/v1/channels", json={
        "remark": "代码渠道", "builtin_type": "code", "code": "x" * (4 * 1024 * 1024 + 1),
    }, headers=HEADERS)
    assert response.status_code == 413


# ────────────────────────── 上游模型 / 账号信息 ──────────────────────────

def test_mask_username_logic():
    from platform_api import mask_username
    assert mask_username("") == ""
    assert mask_username("abc") == "***"
    assert mask_username("abcd") == "***"
    assert mask_username("abcdef") == "ab***"
    assert mask_username("alice-1") == "al***", "最多保留前 2 位，其余 ***"
    assert mask_username("  alice-1  ") == "al***", "先去空白再脱敏"


def test_account_secret_pattern_drops_credentials():
    from platform_api import _ACCOUNT_SECRET_KEY_PATTERN
    for secret_key in ("password", "api_key", "token", "cookies", "access_token", "key", "session_id",
                       "client_jwt", "jwt_token"):
        assert _ACCOUNT_SECRET_KEY_PATTERN.search(secret_key), f"{secret_key} 应被识别为凭据"
    for safe_key in ("quota", "credit_balance", "checkin_runs", "state", "rpm_limit"):
        assert not _ACCOUNT_SECRET_KEY_PATTERN.search(safe_key), f"{safe_key} 不是凭据"


def test_account_projection_masks_names_and_strips_secrets():
    from platform_api import _account_projection
    row = {
        "username": "alice-1", "display_name": "alice-1", "password": "p", "api_key": "k",
        "key": "z", "token": "t", "cookies": "c", "access_token": "a", "refresh_token": "r",
        "client_jwt": "cj", "jwt": "j",
        "quota": "500", "credit_balance": 12, "state": "available", "rpm_limit": 10,
        "checkin_runs": {"ok": {"status": "ok", "detail": "+80", "at": 1}},
        "last_checkin": "done", "last_checkin_status": "ok",
    }
    out = _account_projection(row)
    assert out["name"] == "al***"
    assert out["display_name"] == "al***"
    # 状态 / 限额 / 签到 / 额度都要在，但凭据一个不能留。
    assert out["state"] == "available"
    assert out["limits"]["rpm"] == 10
    assert out["checkin"]["runs"]["ok"]["status"] == "ok"
    assert out["quota"] == {"quota": "500", "credit_balance": 12}
    refresh_info = out["refresh_info"]
    for leaked in ("password", "api_key", "key", "token", "cookies", "access_token", "refresh_token",
                   "client_jwt", "jwt"):
        assert leaked not in refresh_info, f"凭据 {leaked} 不应出现在 refresh_info"
    assert "alice-1" not in str(refresh_info), "明文账号名不应外泄"


def test_identity_fields_are_masked():
    from platform_api import _account_projection
    out = _account_projection({
        "username": "alice@example.com",
        "email": "alice@example.com",
        "phone": "13800001111",
        "remark": "alice@example.com",
        "note": "keep me",
        "nested": {"login": "bob-77"},
    })
    info = out["refresh_info"]
    assert info["username"] == "al***"
    assert info["email"] == "al***"
    assert info["phone"] == "13***"
    assert info["remark"] == "al***"
    assert info["note"] == "keep me", "非身份字段原样保留"
    assert info["nested"]["login"] == "bo***", "嵌套身份字段同样脱敏"
    assert "alice@example.com" not in str(out), "明文账号/邮箱不得外泄"


def test_derived_fields_value_is_scrubbed():
    """派生字段的键名不命中身份模式（account_id/device_name），但值内嵌明文账号名
    必须按值替换掉——Capy 的 account_id 就是邮箱、device_name 形如 ai-lubricant-<邮箱>。"""
    from platform_api import _account_projection
    email = "jia404812@gmail.com"
    out = _account_projection({
        "username": email, "display_name": email,
        "account_id": email, "device_name": f"ai-lubricant-{email}",
        "org_id": "org_1",
    })
    info = out["refresh_info"]
    assert email not in str(info)
    assert info["account_id"].endswith("***")
    assert "ai-lubricant-ji***" in info["device_name"], info["device_name"]


def test_upstream_models_requires_channels_upstream_models(app, monkeypatch):
    _patch_key(monkeypatch, _key_row(["channels:read"]))
    response = TestClient(app).get("/platform/v1/channels/demo/upstream-models", headers=HEADERS)
    assert response.status_code == 403


def test_upstream_models_ok_and_masks_account(app, monkeypatch):
    _patch_key(monkeypatch, _key_row(["models:upstream"]))
    async def fake_runtime(_name):
        return True

    monkeypatch.setattr(admin, "_ensure_provider_runtime", fake_runtime)

    async def fake_fetch(_name, _account):
        return {"ok": True, "account": "alice-1", "account_display": "alice-1", "models": ["gpt-4"]}

    monkeypatch.setattr(admin.ModelClientPool, "fetch_provider_upstream_models", fake_fetch)
    response = TestClient(app).get("/platform/v1/channels/demo/upstream-models", headers=HEADERS)
    assert response.status_code == 200
    body = response.json()
    assert body["models"] == ["gpt-4"]
    assert body["account"] == "al***", "上游接口响应里的账号名也要脱敏"
    assert body["account_display"] == "al***"


def test_upstream_models_404_when_not_loaded(app, monkeypatch):
    _patch_key(monkeypatch, _key_row(["models:upstream"]))
    async def fake_runtime(_name):
        return False

    monkeypatch.setattr(admin, "_ensure_provider_runtime", fake_runtime)
    response = TestClient(app).get("/platform/v1/channels/demo/upstream-models", headers=HEADERS)
    assert response.status_code == 404


def test_accounts_requires_accounts_read(app, monkeypatch):
    _patch_key(monkeypatch, _key_row(["channels:read"]))
    response = TestClient(app).get("/platform/v1/channels/demo/accounts", headers=HEADERS)
    assert response.status_code == 403


def test_accounts_endpoint_projects_and_masks(app, monkeypatch):
    _patch_key(monkeypatch, _key_row(["accounts:read"]))

    async def fake_read_provider(_name):
        return {"accounts": [{"username": "alice-1", "password": "p", "quota": "500"}]}

    async def fake_accounts_response(_name, _cfg):
        return [{"username": "alice-1", "display_name": "alice-1", "password": "p",
                 "quota": "500", "state": "available", "checkin_runs": {"ok": {"status": "ok"}}}]

    monkeypatch.setattr(admin, "_read_provider_config", fake_read_provider)
    monkeypatch.setattr(admin, "_provider_accounts_response", fake_accounts_response)
    response = TestClient(app).get("/platform/v1/channels/demo/accounts", headers=HEADERS)
    assert response.status_code == 200
    account = response.json()["accounts"][0]
    assert account["name"] == "al***"
    assert account["state"] == "available"
    assert account["quota"] == {"quota": "500"}
    assert "password" not in account["refresh_info"]


def test_account_routes_registered():
    paths = {r.path for r in platform_api.router.routes}
    assert "/platform/v1/channels/{name}/upstream-models" in paths
    assert "/platform/v1/channels/{name}/accounts" in paths
    # 账号面只开放「受限视图 + 发送测试 + 单账号动作 + 刷新别名」；admin 的账号增删改/
    # 批量/导入/授权回环等一律不经平台接口。
    account_paths = {p for p in paths if p.startswith("/platform/v1/channels/{name}/accounts")}
    assert account_paths == {
        "/platform/v1/channels/{name}/accounts",
        "/platform/v1/channels/{name}/accounts/test",
        "/platform/v1/channels/{name}/accounts/{account}",
        "/platform/v1/channels/{name}/accounts/{account}/actions/{action_id}",
        "/platform/v1/channels/{name}/accounts/{account}/refresh-auth",
    }
    for forbidden in ("batch", "import", "auth/start", "auth/step", "switch", "add"):
        assert not [p for p in account_paths if forbidden in p], f"账号面不应暴露 {forbidden}"


def test_scopes_endpoint_lists_new_scopes(app, monkeypatch):
    _patch_key(monkeypatch, _key_row(["accounts:read"]))
    response = TestClient(app).get("/platform/v1/scopes", headers=HEADERS)
    ids = [s["id"] for s in response.json()["scopes"]]
    assert ids == [
        "channels:read", "channels:write", "providers:create", "models:upstream",
        "accounts:read", "accounts:test", "accounts:actions", "accounts:write", "channels:delete"
    ]


# ────────────────────────── 账号 ref / 脱敏 ──────────────────────────

def test_account_ref_is_stable_and_provider_scoped():
    from platform_api import account_ref
    ref1 = account_ref("demo", "alice-1")
    assert ref1.startswith("acct_") and len(ref1) == len("acct_") + 16
    assert ref1 == account_ref("demo", "alice-1"), "同渠道同账号 ref 稳定"
    assert ref1 != account_ref("other", "alice-1"), "不同渠道同名账号 ref 不同"
    assert "alice-1" not in ref1, "ref 不得包含明文账号名"
    assert account_ref("demo", "") == ""


def test_resolve_account_by_ref_or_plain_username():
    from platform_api import _resolve_account, account_ref
    cfg = {"accounts": [{"username": "alice-1"}, {"username": "bob-2"}]}
    assert _resolve_account(cfg, "demo", "alice-1")["username"] == "alice-1"
    assert _resolve_account(cfg, "demo", account_ref("demo", "bob-2"))["username"] == "bob-2"
    assert _resolve_account(cfg, "demo", "acct_deadbeefdeadbeef") is None
    assert _resolve_account(cfg, "demo", "") is None


def test_scrub_identity_masks_plain_username_in_text():
    from platform_api import _scrub_identity
    out = _scrub_identity({"error": "账号 alice-1 刷新失败", "nested": ["alice-1"]}, "alice-1", "ab")
    assert out["error"] == "账号 al*** 刷新失败"
    assert out["nested"] == ["al***"]
    # 过短的名字（<3）不做全文替换，避免把正常文案打碎
    assert _scrub_identity("ab value", "ab") == "ab value"


def test_account_projection_includes_ref():
    from platform_api import _account_projection, account_ref
    out = _account_projection({"username": "alice-1"}, "demo")
    assert out["ref"] == account_ref("demo", "alice-1")
    assert out["name"] == "al***"


# ────────────────────────── 账号测试 / 动作 scope 门禁 ──────────────────────────

def test_account_test_requires_accounts_test(app, monkeypatch):
    _patch_key(monkeypatch, _key_row(["accounts:read"]))
    response = TestClient(app).post("/platform/v1/channels/demo/accounts/test", json={}, headers=HEADERS)
    assert response.status_code == 403
    assert "accounts:test" in response.json()["detail"]


def test_account_action_requires_accounts_actions(app, monkeypatch):
    _patch_key(monkeypatch, _key_row(["accounts:read", "accounts:test"]))
    response = TestClient(app).post(
        "/platform/v1/channels/demo/accounts/alice-1/actions/checkin", headers=HEADERS)
    assert response.status_code == 403
    assert "accounts:actions" in response.json()["detail"]


def test_refresh_alias_requires_accounts_actions(app, monkeypatch):
    _patch_key(monkeypatch, _key_row(["accounts:read"]))
    response = TestClient(app).post(
        "/platform/v1/channels/demo/accounts/alice-1/refresh-auth", headers=HEADERS)
    assert response.status_code == 403


def test_accounts_view_lists_action_catalog(app, monkeypatch):
    _patch_key(monkeypatch, _key_row(["accounts:read"]))

    async def fake_read_provider(_name):
        return {"accounts": [{"username": "alice-1"}]}

    async def fake_accounts_response(_name, _cfg):
        return [{"username": "alice-1", "state": "available"}]

    monkeypatch.setattr(admin, "_read_provider_config", fake_read_provider)
    monkeypatch.setattr(admin, "_provider_accounts_response", fake_accounts_response)
    monkeypatch.setattr(admin, "_account_actions_meta", lambda _n, _c: [
        {"id": "refresh_token", "label": "刷新 token", "manual": True},
        {"id": "checkin", "label": "签到", "manual": True},
    ])
    body = TestClient(app).get("/platform/v1/channels/demo/accounts", headers=HEADERS).json()
    assert [a["id"] for a in body["actions"]] == ["refresh_token", "checkin"]
    assert body["accounts"][0]["ref"].startswith("acct_")


def test_account_test_endpoint_runs_and_masks(app, monkeypatch):
    _patch_key(monkeypatch, _key_row(["accounts:test"], key_id=5, name="ci"))
    captured: dict = {}

    async def fake_read_provider(_name):
        return {"accounts": [{"username": "alice-1"}]}

    async def fake_runtime(_name):
        return True

    class _Pool:
        pass

    async def fake_run_test(name, pool, data):
        captured.update(name=name, data=data)
        return {"ok": True, "results": [
            {"username": "alice-1", "ok": True, "preview": "hi", "duration_ms": 3},
        ]}

    logged: list = []

    async def fake_log(actor, action, target_type, target_name, old_data, new_data):
        logged.append((actor, action, target_name))

    monkeypatch.setattr(admin, "_read_provider_config", fake_read_provider)
    monkeypatch.setattr(admin, "_ensure_provider_runtime", fake_runtime)
    monkeypatch.setattr(admin.ModelClientPool, "get_provider_pool", staticmethod(lambda _n: _Pool()))
    monkeypatch.setattr(admin, "_run_provider_test", fake_run_test)
    monkeypatch.setattr(admin, "_log_operation_by_actor", fake_log)

    response = TestClient(app).post(
        "/platform/v1/channels/demo/accounts/test",
        json={"username": "alice-1", "model": "m1"},
        headers=HEADERS,
    )
    assert response.status_code == 200
    body = response.json()
    assert body["results"][0]["name"] == "al***"
    assert body["results"][0]["ref"].startswith("acct_")
    assert "alice-1" not in str(body), "响应不得回显明文账号名"
    assert captured["data"]["username"] == "alice-1", "明文 username 会解析成真实账号下发给 admin"
    assert logged == [("platform-key:5:ci", "platform_account_test", "demo")]


def test_account_action_endpoint_runs_and_projects(app, monkeypatch):
    _patch_key(monkeypatch, _key_row(["accounts:actions"], key_id=8, name="ops"))
    captured: dict = {}

    async def fake_read_provider(_name):
        return {"accounts": [{"username": "alice-1"}]}

    async def fake_run_action(name, action_id, account, cfg):
        captured.update(name=name, action_id=action_id, username=account.get("username"))
        return {"ok": True, "error": "", "status": 0, "merged": {
            "username": "alice-1", "state": "available",
            "checkin_runs": {"checkin": {"status": "ok", "detail": "+80", "at": 1}},
        }}

    async def fake_log(*_a, **_k):
        return None

    monkeypatch.setattr(admin, "_read_provider_config", fake_read_provider)
    monkeypatch.setattr(admin, "_account_actions_meta", lambda _n, _c: [{"id": "checkin", "label": "签到"}])
    monkeypatch.setattr(admin, "_run_account_action_once", fake_run_action)
    monkeypatch.setattr(admin, "_log_operation_by_actor", fake_log)

    response = TestClient(app).post(
        "/platform/v1/channels/demo/accounts/alice-1/actions/checkin", headers=HEADERS)
    assert response.status_code == 200
    body = response.json()
    assert captured == {"name": "demo", "action_id": "checkin", "username": "alice-1"}
    assert body["action_id"] == "checkin"
    assert body["account"]["name"] == "al***"
    assert body["checkin_run"]["status"] == "ok"
    assert "alice-1" not in str(body)


def test_account_action_unknown_action_404(app, monkeypatch):
    _patch_key(monkeypatch, _key_row(["accounts:actions"]))

    async def fake_read_provider(_name):
        return {"accounts": [{"username": "alice-1"}]}

    monkeypatch.setattr(admin, "_read_provider_config", fake_read_provider)
    monkeypatch.setattr(admin, "_account_actions_meta", lambda _n, _c: [{"id": "checkin"}])
    response = TestClient(app).post(
        "/platform/v1/channels/demo/accounts/alice-1/actions/unknown", headers=HEADERS)
    assert response.status_code == 404
    assert "checkin" in response.json()["detail"]


def test_account_action_unknown_account_404(app, monkeypatch):
    _patch_key(monkeypatch, _key_row(["accounts:actions"]))

    async def fake_read_provider(_name):
        return {"accounts": [{"username": "alice-1"}]}

    monkeypatch.setattr(admin, "_read_provider_config", fake_read_provider)
    response = TestClient(app).post(
        "/platform/v1/channels/demo/accounts/ghost/actions/checkin", headers=HEADERS)
    assert response.status_code == 404


def test_account_action_failure_masks_and_maps_status(app, monkeypatch):
    """动作失败：错误文案里的明文账号名脱敏；上游 401/403 归一成 502（不当成密钥问题）。"""
    _patch_key(monkeypatch, _key_row(["accounts:actions"], key_id=9, name="ops"))

    async def fake_read_provider(_name):
        return {"accounts": [{"username": "alice-1"}]}

    async def fake_run_action(name, action_id, account, cfg):
        return {"ok": False, "error": "账号 alice-1 凭证失效", "status": 401, "merged": dict(account)}

    async def fake_log(*_a, **_k):
        return None

    monkeypatch.setattr(admin, "_read_provider_config", fake_read_provider)
    monkeypatch.setattr(admin, "_account_actions_meta", lambda _n, _c: [{"id": "refresh_token"}])
    monkeypatch.setattr(admin, "_run_account_action_once", fake_run_action)
    monkeypatch.setattr(admin, "_log_operation_by_actor", fake_log)

    response = TestClient(app).post(
        "/platform/v1/channels/demo/accounts/alice-1/refresh-auth", headers=HEADERS)
    assert response.status_code == 502
    assert "al***" in response.json()["detail"]
    assert "alice-1" not in response.json()["detail"]


def test_refresh_alias_routes_to_refresh_token(app, monkeypatch):
    _patch_key(monkeypatch, _key_row(["accounts:actions"], key_id=3, name="ci"))
    captured: dict = {}

    async def fake_read_provider(_name):
        return {"accounts": [{"username": "alice-1"}]}

    async def fake_run_action(name, action_id, account, cfg):
        captured["action_id"] = action_id
        return {"ok": True, "error": "", "status": 0, "merged": dict(account)}

    async def fake_log(*_a, **_k):
        return None

    monkeypatch.setattr(admin, "_read_provider_config", fake_read_provider)
    monkeypatch.setattr(admin, "_account_actions_meta", lambda _n, _c: [{"id": "refresh_token"}])
    monkeypatch.setattr(admin, "_run_account_action_once", fake_run_action)
    monkeypatch.setattr(admin, "_log_operation_by_actor", fake_log)

    response = TestClient(app).post(
        "/platform/v1/channels/demo/accounts/alice-1/refresh-auth", headers=HEADERS)
    assert response.status_code == 200
    assert captured["action_id"] == "refresh_token"


# ────────────────────────── 共享更新实现 ──────────────────────────

# ────────────────────────── 共享更新实现 ──────────────────────────

# ────────────────── 账号全量视图（accounts:write）──────────────────

def test_full_projection_keeps_credentials_and_plain_names():
    from platform_api import _account_full_projection
    row = {
        "username": "alice-1", "display_name": "alice-1", "password": "p", "api_key": "k",
        "token": "t", "cookies": "c", "quota": "500", "state": "available",
        "checkin_runs": {"checkin": {"status": "ok", "detail": "+80", "at": 1}},
    }
    out = _account_full_projection(row, "demo")
    assert out["name"] == "alice-1", "全量视图账号名不脱敏"
    assert out["refresh_info"]["password"] == "p", "全量视图保留凭据"
    assert out["refresh_info"]["api_key"] == "k"
    assert out["refresh_info"]["token"] == "t"
    assert out["checkin"]["runs"]["checkin"]["status"] == "ok"
    assert out["quota"] == {"quota": "500"}
    assert out["full"] is True
    assert out["ref"].startswith("acct_")


def test_full_projection_filters_none_fields(app, monkeypatch):
    from platform_api import _account_full_projection
    out = _account_full_projection({"username": "a", "state": None}, "demo")
    assert out["state"] is None and out["name"] == "a"


def test_accounts_view_full_mode_requires_accounts_write(app, monkeypatch):
    """有 accounts:write 时账号视图返回全量（含凭据与明文账号名）。"""
    _patch_key(monkeypatch, _key_row(["accounts:write"]))

    async def fake_read_provider(_name):
        return {"accounts": []}

    async def fake_accounts_response(_name, _cfg):
        return [{"username": "alice-1", "display_name": "alice-1", "password": "p",
                 "quota": "500", "state": "available"}]

    monkeypatch.setattr(admin, "_read_provider_config", fake_read_provider)
    monkeypatch.setattr(admin, "_provider_accounts_response", fake_accounts_response)
    monkeypatch.setattr(admin, "_account_actions_meta", lambda _n, _c: [])
    body = TestClient(app).get("/platform/v1/channels/demo/accounts", headers=HEADERS).json()
    assert body["full"] is True
    account = body["accounts"][0]
    assert account["name"] == "alice-1"
    assert account["refresh_info"]["password"] == "p", "accounts:write 全量视图可读凭据"


def test_accounts_view_restricted_without_accounts_write(app, monkeypatch):
    _patch_key(monkeypatch, _key_row(["accounts:read"]))

    async def fake_read_provider(_name):
        return {"accounts": []}

    async def fake_accounts_response(_name, _cfg):
        return [{"username": "alice-1", "password": "p", "quota": "500"}]

    monkeypatch.setattr(admin, "_read_provider_config", fake_read_provider)
    monkeypatch.setattr(admin, "_provider_accounts_response", fake_accounts_response)
    monkeypatch.setattr(admin, "_account_actions_meta", lambda _n, _c: [])
    body = TestClient(app).get("/platform/v1/channels/demo/accounts", headers=HEADERS).json()
    assert body["full"] is False
    assert body["accounts"][0]["name"] == "al***"
    assert "password" not in body["accounts"][0]["refresh_info"]


def test_accounts_view_rejects_key_with_only_actions(app, monkeypatch):
    """accounts:test / accounts:actions 不能拿来读账号视图。"""
    _patch_key(monkeypatch, _key_row(["accounts:test"]))
    response = TestClient(app).get("/platform/v1/channels/demo/accounts", headers=HEADERS)
    assert response.status_code == 403
    assert "accounts:read" in response.json()["detail"]


# ────────────────── 账号修改 / 新增（accounts:write）──────────────────

def test_update_account_requires_accounts_write(app, monkeypatch):
    _patch_key(monkeypatch, _key_row(["accounts:read"]))
    response = TestClient(app).put(
        "/platform/v1/channels/demo/accounts/alice-1", json={"quota": "9"}, headers=HEADERS)
    assert response.status_code == 403
    assert "accounts:write" in response.json()["detail"]


def test_update_account_delegates_to_admin_and_returns_full(app, monkeypatch):
    _patch_key(monkeypatch, _key_row(["accounts:write"], key_id=6, name="ops"))
    captured: dict = {}

    reads = {
        "before": {"accounts": [{"username": "alice-1", "password": "p", "quota": "500"}]},
        "after": {"accounts": [{"username": "alice-1", "password": "p", "quota": "9"}]},
    }

    async def staged_read(_name, _stage=[0]):
        _stage[0] += 1
        return reads["after"] if _stage[0] >= 2 else reads["before"]

    async def fake_apply(name, username, data, *, log_token=None):
        captured.update(name=name, username=username, data=data)

    logged: list = []

    async def fake_log(actor, action, *_a, **_k):
        logged.append((actor, action))

    monkeypatch.setattr(admin, "_read_provider_config", staged_read)
    monkeypatch.setattr(admin, "apply_account_update", fake_apply)
    monkeypatch.setattr(admin, "_log_operation_by_actor", fake_log)

    response = TestClient(app).put(
        "/platform/v1/channels/demo/accounts/alice-1",
        json={"quota": "9", "password": ""}, headers=HEADERS)
    assert response.status_code == 200
    body = response.json()
    assert captured == {"name": "demo", "username": "alice-1",
                        "data": {"quota": "9", "password": ""}}
    assert body["account"]["name"] == "alice-1", "修改后返回全量账号"
    assert body["account"]["refresh_info"]["password"] == "p"
    assert logged == [("platform-key:6:ops", "platform_account_update")]


def test_update_account_unknown_404(app, monkeypatch):
    _patch_key(monkeypatch, _key_row(["accounts:write"]))

    async def fake_read_provider(_name):
        return {"accounts": [{"username": "alice-1"}]}

    monkeypatch.setattr(admin, "_read_provider_config", fake_read_provider)
    response = TestClient(app).put(
        "/platform/v1/channels/demo/accounts/ghost", json={"quota": "1"}, headers=HEADERS)
    assert response.status_code == 404


def test_add_account_requires_accounts_write(app, monkeypatch):
    _patch_key(monkeypatch, _key_row(["accounts:read"]))
    response = TestClient(app).post(
        "/platform/v1/channels/demo/accounts", json={"username": "bob"}, headers=HEADERS)
    assert response.status_code == 403


def test_add_account_rejects_empty_username(app, monkeypatch):
    _patch_key(monkeypatch, _key_row(["accounts:write"]))
    response = TestClient(app).post("/platform/v1/channels/demo/accounts", json={}, headers=HEADERS)
    assert response.status_code == 400


def test_add_account_delegates_and_returns_full(app, monkeypatch):
    _patch_key(monkeypatch, _key_row(["accounts:write"], key_id=11, name="ops"))
    captured: dict = {}

    reads = {"before": {"accounts": []}, "after": {"accounts": [{"username": "bob-2", "password": "p2", "switch": True}]}}

    async def staged_read(_name, _stage=[0]):
        _stage[0] += 1
        return reads["after"] if _stage[0] >= 2 else reads["before"]

    async def fake_add(name, data, *, token=None):
        captured.update(name=name, data=data)

    logged: list = []

    async def fake_log(actor, action, *_a, **_k):
        logged.append((actor, action))

    monkeypatch.setattr(admin, "_read_provider_config", staged_read)
    monkeypatch.setattr(admin, "add_account", fake_add)
    monkeypatch.setattr(admin, "_log_operation_by_actor", fake_log)

    response = TestClient(app).post(
        "/platform/v1/channels/demo/accounts",
        json={"username": "bob-2", "password": "p2"}, headers=HEADERS)
    assert response.status_code == 200
    assert captured == {"name": "demo", "data": {"username": "bob-2", "password": "p2"}}
    assert response.json()["account"]["refresh_info"]["password"] == "p2"
    assert logged == [("platform-key:11:ops", "platform_account_add")]


def test_add_account_duplicate_409(app, monkeypatch):
    _patch_key(monkeypatch, _key_row(["accounts:write"]))

    async def fake_read_provider(_name):
        return {"accounts": [{"username": "alice-1"}]}

    monkeypatch.setattr(admin, "_read_provider_config", fake_read_provider)
    response = TestClient(app).post(
        "/platform/v1/channels/demo/accounts", json={"username": "alice-1"}, headers=HEADERS)
    assert response.status_code == 409


# ────────────────── 删除渠道（channels:delete）──────────────────

def test_delete_channel_requires_channels_delete(app, monkeypatch):
    _patch_key(monkeypatch, _key_row(["channels:write"]))
    response = TestClient(app).delete("/platform/v1/channels/demo", headers=HEADERS)
    assert response.status_code == 403
    assert "channels:delete" in response.json()["detail"]


def test_delete_channel_delegates_and_logs(app, monkeypatch):
    _patch_key(monkeypatch, _key_row(["channels:delete"], key_id=12, name="ops"))
    captured: dict = {}

    async def fake_read_provider(_name):
        return {"remark": "演示渠道", "builtin_type": "code"}

    async def fake_delete(name, *, token=None):
        captured["name"] = name
        return {"ok": True}

    logged: list = []

    async def fake_log(actor, action, *_a, **_k):
        logged.append((actor, action))

    monkeypatch.setattr(admin, "_read_provider_config", fake_read_provider)
    monkeypatch.setattr(admin, "delete_provider", fake_delete)
    monkeypatch.setattr(admin, "_log_operation_by_actor", fake_log)

    response = TestClient(app).delete("/platform/v1/channels/demo", headers=HEADERS)
    assert response.status_code == 200
    assert response.json() == {"ok": True, "deleted": "demo"}
    assert captured["name"] == "demo"
    assert logged == [("platform-key:12:ops", "platform_delete_provider")]


def test_delete_channel_unknown_404(app, monkeypatch):
    _patch_key(monkeypatch, _key_row(["channels:delete"]))

    async def fake_read_provider(_name):
        return {}

    monkeypatch.setattr(admin, "_read_provider_config", fake_read_provider)
    response = TestClient(app).delete("/platform/v1/channels/ghost", headers=HEADERS)
    assert response.status_code == 404


# ────────────────────────── 共享更新实现 ──────────────────────────

@pytest.mark.asyncio
async def test_apply_update_rejects_code_without_code_perm():
    with pytest.raises(HTTPException) as excinfo:
        await admin._apply_provider_config_update(
            "demo", {"code": "x"}, actor="platform-key:1:ci", allow_code=False
        )
    assert excinfo.value.status_code == 403


# ────────────────────────── /admin 管理接口 ──────────────────────────

def test_admin_key_routes_registered():
    paths = {r.path for r in admin.router.routes}
    assert "/admin/platform-api-keys" in paths
    assert "/admin/platform-api-keys/{key_id}" in paths


@pytest.mark.asyncio
async def test_admin_create_stores_hash_not_plaintext(monkeypatch):
    async def fake_require(_token):
        return "admin"

    captured: dict = {}

    async def fake_create(data):
        captured["data"] = data
        return {"id": 9, "name": data["name"], "scopes": data["scopes"], "token_prefix": data["token_prefix"]}

    async def fake_log(*_a, **_k):
        return None

    monkeypatch.setattr(admin, "_require_admin", fake_require)
    monkeypatch.setattr(admin.PostgresClient, "create_platform_api_key", fake_create)
    monkeypatch.setattr(admin, "_log_operation", fake_log)

    result = await admin.create_platform_api_key({"name": "ci", "scopes": ["channels:read"]}, token="Bearer t")
    token = result["token"]
    assert token.startswith(pak.TOKEN_PREFIX)
    assert captured["data"]["token_hash"] == hash_token(token)
    assert token not in str(captured["data"]), "明文 token 不得落库"
    assert captured["data"]["scopes"] == ["channels:read"]
    assert captured["data"]["token_prefix"] != token


@pytest.mark.asyncio
async def test_admin_create_requires_admin(monkeypatch):
    async def deny(_token):
        raise HTTPException(status_code=401, detail="需要登录")

    monkeypatch.setattr(admin, "_require_admin", deny)
    with pytest.raises(HTTPException) as excinfo:
        await admin.create_platform_api_key({"name": "x", "scopes": ["channels:read"]}, token=None)
    assert excinfo.value.status_code == 401


@pytest.mark.asyncio
async def test_admin_create_rejects_empty_scopes(monkeypatch):
    async def allow(_token):
        return "admin"

    monkeypatch.setattr(admin, "_require_admin", allow)
    with pytest.raises(HTTPException) as excinfo:
        await admin.create_platform_api_key({"name": "x", "scopes": []}, token="Bearer t")
    assert excinfo.value.status_code == 400


@pytest.mark.asyncio
async def test_admin_create_rejects_past_expiry(monkeypatch):
    async def allow(_token):
        return "admin"

    monkeypatch.setattr(admin, "_require_admin", allow)
    with pytest.raises(HTTPException) as excinfo:
        await admin.create_platform_api_key(
            {"name": "x", "scopes": ["channels:read"], "expires_at": 1.0}, token="Bearer t"
        )
    assert excinfo.value.status_code == 400


@pytest.mark.asyncio
async def test_admin_update_missing_key_404(monkeypatch):
    async def allow(_token):
        return "admin"

    async def fake_get(_key_id):
        return None

    monkeypatch.setattr(admin, "_require_admin", allow)
    monkeypatch.setattr(admin.PostgresClient, "get_platform_api_key_by_id", fake_get)
    with pytest.raises(HTTPException) as excinfo:
        await admin.update_platform_api_key(1, {"name": "x"}, token="Bearer t")
    assert excinfo.value.status_code == 404


@pytest.mark.asyncio
async def test_admin_delete_missing_key_404(monkeypatch):
    async def allow(_token):
        return "admin"

    async def fake_get(_key_id):
        return None

    monkeypatch.setattr(admin, "_require_admin", allow)
    monkeypatch.setattr(admin.PostgresClient, "get_platform_api_key_by_id", fake_get)
    with pytest.raises(HTTPException) as excinfo:
        await admin.delete_platform_api_key(1, token="Bearer t")
    assert excinfo.value.status_code == 404


@pytest.mark.asyncio
async def test_admin_update_changes_scopes_and_logs(monkeypatch):
    async def allow(_token):
        return "admin"

    async def fake_get(_key_id):
        return _key_row(["channels:read"])

    async def fake_update(_key_id, patch):
        return _key_row(["channels:write", "channels:read"])

    logged: list = []

    async def fake_log(token, action, target_type, target_name, old_data, new_data):
        logged.append((action, target_type, target_name))

    monkeypatch.setattr(admin, "_require_admin", allow)
    monkeypatch.setattr(admin.PostgresClient, "get_platform_api_key_by_id", fake_get)
    monkeypatch.setattr(admin.PostgresClient, "update_platform_api_key", fake_update)
    monkeypatch.setattr(admin, "_log_operation", fake_log)

    result = await admin.update_platform_api_key(3, {"scopes": ["channels:write"]}, token="Bearer t")
    assert result["ok"] is True
    assert logged == [("update_platform_api_key", "platform_api_key", "3")]
