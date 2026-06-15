import asyncio
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import admin
import relay_admin
from relay_admin import NewApiRelayClient, RelayActionResult


def run(coro):
    return asyncio.run(coro)


def admin_html_source():
    return (PROJECT_ROOT / "static" / "admin.html").read_text(encoding="utf-8")


def function_body(source, function_name):
    marker = f"function {function_name}"
    async_marker = f"async function {function_name}"
    start = source.find(async_marker)
    if start == -1:
        start = source.find(marker)
    assert start != -1, f"{function_name} not found"
    params_end = source.find(")", start)
    brace = source.find("{", params_end if params_end != -1 else start)
    assert brace != -1, f"{function_name} body not found"
    depth = 0
    for idx in range(brace, len(source)):
        ch = source[idx]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return source[start:idx + 1]
    raise AssertionError(f"{function_name} body did not close")


def test_admin_html_relay_detail_page_exists_and_cards_link_to_it():
    source = admin_html_source()
    detail = function_body(source, "renderRelaySiteDetail")
    cards = function_body(source, "renderRelaySitesPage")

    assert "async function renderRelaySiteDetail" in detail
    assert "navTo('relay-site'" in cards
    assert "详情" in cards
    assert "ensureRelaySitesLoaded" in detail
    assert "/admin/relay-sites" in detail
    assert "relay-site" in source
    assert "page === 'relay-site'" in source
    assert "?id=" in source


def test_admin_html_create_key_fetches_groups_before_modal():
    source = admin_html_source()
    create_key = function_body(source, "openRelayCreateKeyForAccount")
    group_helper = function_body(source, "loadRelayGroupsForCreate")

    assert "loadRelayGroupsForCreate(siteId)" in create_key
    assert "/admin/relay-sites/${siteId}/groups" in group_helper
    assert "/accounts/${accountId}/create-api-key" in create_key
    assert "rckGroup" in create_key
    assert "groups API" in function_body(source, "relayGroupFieldHtml")


def test_admin_html_relay_site_form_keeps_credentials_account_scoped():
    source = admin_html_source()
    form = function_body(source, "openRelaySite")
    account_form = function_body(source, "openRelayAccountModal")

    assert "rsAccessToken" not in form
    assert "rsUserId" not in form
    assert "rsUsername" not in form
    assert "rsPassword" not in form
    assert "站点只保存 Base URL" in form
    assert "raAccessToken" in account_form
    assert "raUserId" in account_form
    assert "access_token" in account_form
    assert "user_id" in account_form
    assert "用户名" not in account_form
    assert "密码" not in account_form
    assert "raUserId" in account_form and "raAccessToken" in account_form and "查看" in account_form


def test_admin_html_relay_detail_includes_accounts_keys_checkin_and_channel_binding():
    source = admin_html_source()
    detail = function_body(source, "renderRelaySiteDetail")
    summary = function_body(source, "relayDetailSummaryHtml")
    accounts_loader = function_body(source, "loadRelayAccounts")
    keys_loader = function_body(source, "loadRelayDetailKeys")
    bindings_loader = function_body(source, "loadRelayChannelBindings")
    link = function_body(source, "openRelayLinkChannel")

    assert "账号列表" in detail
    assert "API Key 列表" in detail
    assert "渠道绑定关系" in detail
    assert "channel binding" in detail
    assert "capabilities.checkin_supported" in summary
    assert "签到能力" in summary
    assert "/admin/relay-sites/${siteId}/accounts" in accounts_loader
    assert "relayAccountValidate" in accounts_loader
    assert "relayAccountCheckin" in accounts_loader
    assert "openRelayCreateKeyForAccount" not in accounts_loader
    assert "openRelayApiKeyModal" not in accounts_loader
    assert "/admin/relay-sites/${siteId}/relay-api-keys" in keys_loader
    assert "openRelayBindingModal" in keys_loader
    assert "/admin/relay-sites/${siteId}/channel-bindings" in bindings_loader
    assert "api_key_name" in bindings_loader
    assert "provider_name" in bindings_loader
    assert "已选择 API Key" in link
    assert "请仍然粘贴完整 API Key" in link

    sync_helper = function_body(source, "syncRelayApiKeys")
    delete_helper = function_body(source, "deleteRelayDetailKey")
    name_helper = function_body(source, "updateRelayAccountName")
    toggle_helper = function_body(source, "toggleRelaySecretInput")

    assert "sync-api-keys" in sync_helper
    assert "将先删除远端 API Key" in delete_helper
    assert "validate" in name_helper
    assert "toggleRelaySecretInput" in toggle_helper


def test_newapi_token_mode_headers_are_centralized_and_exact():
    client = NewApiRelayClient({
        "id": 1,
        "framework": "newapi",
        "base_url": "https://api.pie-xian.com",
        "access_token": "tok-secret",
        "user_id": "12345",
        "session": {"headers": {"X-Ignore": "legacy"}},
    })

    assert client._session_headers() == {
        "user-agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/149.0.0.0 Safari/537.36",
        "Authorization": "Bearer tok-secret",
        "new-api-user": "12345",
        "referer": "https://api.pie-xian.com/profile",
    }
    variables = client.variables()
    assert variables["access_token"] == "tok-secret"
    assert variables["user_id"] == "12345"


def test_newapi_token_mode_login_validates_self_and_detects_checkin(monkeypatch):
    persisted = []
    persisted_configs = []

    async def fake_update(site_id, session):
        persisted.append((site_id, session))
        return {"id": site_id, "session": session}

    async def fake_update_config(site_id, config):
        persisted_configs.append((site_id, config))
        return {"id": site_id, "config": config}

    monkeypatch.setattr(relay_admin.PostgresClient, "update_relay_site_session", fake_update)
    monkeypatch.setattr(relay_admin.PostgresClient, "update_relay_site_config", fake_update_config)

    client = NewApiRelayClient({
        "id": 7,
        "framework": "newapi",
        "base_url": "https://api.pie-xian.com",
        "access_token": "tok-secret",
        "user_id": "user-7",
        "config": {},
        "session": {},
    })
    calls = []

    async def fake_request(key, default, extra_vars=None):
        calls.append((key, default, extra_vars))
        assert "/api/user/login" not in default.get("path", "")
        if key == "validate_token":
            return RelayActionResult(ok=True, data={"username": "alice", "quota": 10}, raw={"success": True, "data": {"username": "alice", "quota": 10}})
        if key == "status":
            return RelayActionResult(ok=True, data={"checkin_enabled": True}, raw={"success": True, "data": {"checkin_enabled": True}})
        raise AssertionError(f"unexpected request {key}")

    monkeypatch.setattr(client, "request_endpoint", fake_request)

    result = run(client.login())

    assert result.ok is True
    assert [call[0] for call in calls] == ["validate_token", "status"]
    assert persisted
    session = persisted[-1][1]
    assert session["logged_in_at"] > 0
    assert session["auth_source"] == "access_token"
    assert session["token_summary"] == "tok-...cret"
    assert session["user_id"] == "user-7"
    assert session["capabilities"]["checkin_supported"] is True
    assert client.config["capabilities"]["checkin_supported"] is True
    assert persisted[-1][1]["capabilities"]["checkin_supported"] is True
    assert "tok-secret" not in str(result.to_dict())


def test_newapi_token_mode_ensure_login_skips_password_login(monkeypatch):
    client = NewApiRelayClient({
        "id": 8,
        "framework": "newapi",
        "base_url": "https://api.pie-xian.com",
        "access_token": "tok-secret",
        "user_id": "user-8",
        "config": {},
        "session": {"logged_in_at": 0},
    })

    async def fail_login():
        raise AssertionError("password/cookie login must not be used for token credentials")

    monkeypatch.setattr(client, "login", fail_login)

    assert run(client.ensure_login()) is None


def test_newapi_create_api_key_validates_requested_group_and_defaults_first(monkeypatch):
    client = NewApiRelayClient({"id": 9, "framework": "newapi", "base_url": "https://api.pie-xian.com", "access_token": "tok", "user_id": "u"})
    payloads = []

    async def fake_ensure_login():
        return None

    async def fake_list_groups():
        return RelayActionResult(ok=True, data=[{"id": "vip", "name": "VIP"}, {"id": "default", "name": "Default"}])

    async def fake_request(key, default, extra_vars=None):
        payloads.append(default["body"])
        return RelayActionResult(ok=True, data={}, raw={"success": True, "data": {}})

    monkeypatch.setattr(client, "ensure_login", fake_ensure_login)
    monkeypatch.setattr(client, "list_groups", fake_list_groups)
    monkeypatch.setattr(client, "request_endpoint", fake_request)

    defaulted = run(client.create_api_key({"name": "k"}))
    missing = run(client.create_api_key({"name": "k", "group": "missing"}))

    assert defaulted.ok is True
    assert payloads[0]["group"] == "vip"
    assert missing.ok is False
    assert "missing" in missing.error
    assert len(payloads) == 1


def test_relay_site_masking_scrubs_token_user_headers_and_created_keys():
    masked = admin._mask_relay_site({
        "password": "pw-secret",
        "access_token": "tok-secret",
        "user_id": "user-secret",
        "session": {
            "Authorization": "Bearer tok-secret",
            "new-api-user": "user-secret",
            "cookies": {"session": "cookie-secret"},
            "last_create": {"api_key": "sk-created-secret"},
        },
    })

    text = str(masked)
    assert "tok-secret" not in text
    assert "user-secret" not in text
    assert "cookie-secret" not in text
    assert "sk-created-secret" not in text
    assert masked["password"] == "********"
    assert masked["access_token"] == "********"
    assert masked["user_id"] == "********"


def test_relay_site_db_source_persists_token_credentials_and_due_tasks_select_them():
    source = (PROJECT_ROOT / "db.py").read_text(encoding="utf-8")
    relay_schema = source[source.index("CREATE TABLE IF NOT EXISTS relay_sites"):source.index("CREATE TABLE IF NOT EXISTS relay_site_tasks")]
    upsert = source[source.index("async def upsert_relay_site"):source.index("async def delete_relay_site")]
    due = source[source.index("async def list_due_relay_tasks"):source.index("# ==================== API Keys")]

    assert "access_token TEXT NOT NULL DEFAULT ''" in relay_schema
    assert "user_id TEXT NOT NULL DEFAULT ''" in relay_schema
    assert "ALTER TABLE relay_sites ADD COLUMN IF NOT EXISTS access_token" in source
    assert "ALTER TABLE relay_sites ADD COLUMN IF NOT EXISTS user_id" in source
    assert "access_token=CASE WHEN EXCLUDED.access_token = '__KEEP__' THEN relay_sites.access_token ELSE EXCLUDED.access_token END" in upsert
    assert "user_id=CASE WHEN EXCLUDED.user_id = '__KEEP__' THEN relay_sites.user_id ELSE EXCLUDED.user_id END" in upsert
    assert "s.access_token" in due
    assert "s.user_id" in due


def test_update_relay_site_applies_keep_to_blank_or_masked_token_fields(monkeypatch):
    calls = []

    async def fake_require_admin(token):
        return True

    async def fake_get(site_id):
        return {"id": site_id, "name": "s", "access_token": "old-token", "user_id": "old-user", "session": {}}

    async def fake_upsert(payload):
        calls.append(payload)
        return {"id": payload["id"], "name": "s", "access_token": "old-token", "user_id": "old-user", "session": {}}

    async def fake_log(*args, **kwargs):
        return None

    monkeypatch.setattr(admin, "_require_admin", fake_require_admin)
    monkeypatch.setattr(admin, "_get_relay_site_or_404", fake_get)
    monkeypatch.setattr(admin.PostgresClient, "upsert_relay_site", fake_upsert)
    monkeypatch.setattr(admin, "_log_operation", fake_log)

    response = run(admin.update_relay_site(3, {"name": "s", "access_token": "********", "user_id": ""}, token="Bearer admin"))

    assert response["ok"] is True



