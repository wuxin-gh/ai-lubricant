"""凭据文件导入识别（providers/credential_import.py）单元测试。

覆盖三种格式（JSON / HAR / cookies.txt）的解析、格式探测、schema 字段映射与错误路径，
以及管理端 ``/accounts/import-file`` 端点的胶水层（大小护栏、格式探测、spec 钩子覆盖）。
"""
import asyncio
import io
import json

import pytest
from fastapi import HTTPException, UploadFile

import admin
from providers import credential_import as ci


# ---- 格式探测 ----

def test_detect_format_by_extension():
    assert ci.detect_format("creds.json", b"{}") == "json"
    assert ci.detect_format("dump.har", b"{}") == "har"
    assert ci.detect_format("my-cookies.txt", b"x") == "cookies"


def test_detect_format_har_by_content():
    """无扩展名时，log.entries 形态识别为 har。"""
    har = json.dumps({"log": {"entries": []}}).encode()
    assert ci.detect_format("dump.txt", har) == "har"


def test_detect_format_unknown():
    assert ci.detect_format("notes.md", b"hello world") == "unknown"
    assert ci.detect_format("a.bin", b"\xff\xfe\x00") == "unknown"


# ---- 凭据 JSON ----

def test_parse_json_flat_credentials():
    content = json.dumps({
        "access_token": "sk-abc",
        "refresh_token": "rt-1",
        "user_name": "alice",
        "account_id": "acct-9",
    }).encode()
    result = ci.parse_credentials(content, "json")
    assert result["format"] == "json"
    # 按 schema_fields 映射（有 schema 时）；无 schema 时全部进 extras
    assert result["extras"]["access_token"] == "sk-abc"
    assert result["extras"]["refresh_token"] == "rt-1"
    assert result["extras"]["username"] == "alice"
    assert result["extras"]["account_id"] == "acct-9"


def test_parse_json_nested_and_bearer_stripped():
    content = json.dumps({
        "data": {"auth": {"authorization": "Bearer eyJhbGci"}},
    }).encode()
    result = ci.parse_credentials(content, "json")
    assert result["extras"]["access_token"] == "eyJhbGci"


def test_parse_json_accounts_wrapper():
    content = json.dumps({"accounts": [{"token": "t-1", "user_email": "a@b.com"}]}).encode()
    result = ci.parse_credentials(content, "json")
    assert result["extras"]["access_token"] == "t-1"
    assert result["extras"]["email"] == "a@b.com"
    assert any("1 个账号" in n for n in result["notes"])


def test_parse_json_maps_to_schema_fields():
    content = json.dumps({"access_token": "sk-abc", "refresh_token": "rt-1"}).encode()
    schema_fields = [
        {"key": "password", "label": "API Key"},
        {"key": "refresh_token", "label": "Refresh Token"},
    ]
    result = ci.parse_credentials(content, "json", schema_fields)
    assert result["fields"] == {"password": "sk-abc", "refresh_token": "rt-1"}
    assert result["extras"] == {}


def test_parse_json_no_credentials_raises():
    content = json.dumps({"hello": "world", "n": 1}).encode()
    with pytest.raises(ValueError, match="没找到可识别的凭据字段"):
        ci.parse_credentials(content, "json")


def test_parse_json_invalid_raises():
    with pytest.raises(ValueError, match="无效的 JSON"):
        ci.parse_credentials(b"{not json", "json")


# ---- HAR ----

def _har(entries: list[dict]) -> bytes:
    return json.dumps({"log": {"version": "1.2", "entries": entries}}).encode()


def test_parse_har_extracts_auth_and_cookie():
    content = _har([{
        "request": {
            "url": "https://api.example.com/v1/chat",
            "headers": [
                {"name": "Authorization", "value": "Bearer sk-har"},
                {"name": "Cookie", "value": "sid=abc; token=xyz"},
            ],
        },
    }])
    result = ci.parse_credentials(content, "har")
    assert result["extras"]["access_token"] == "sk-har"
    assert result["extras"]["cookie"] == "sid=abc; token=xyz"


def test_parse_har_prefers_latest_entry():
    content = _har([
        {"request": {"url": "https://api.example.com/1", "headers": [
            {"name": "Authorization", "value": "Bearer old"}]}},
        {"request": {"url": "https://api.example.com/2", "headers": [
            {"name": "Authorization", "value": "Bearer new"}]}},
    ])
    result = ci.parse_credentials(content, "har")
    assert result["extras"]["access_token"] == "new"


def test_parse_har_filters_by_base_url_host():
    content = _har([
        {"request": {"url": "https://other.com/x", "headers": [
            {"name": "Authorization", "value": "Bearer wrong"}]}},
        {"request": {"url": "https://api.example.com/x", "headers": [
            {"name": "Authorization", "value": "Bearer right"}]}},
    ])
    result = ci.parse_credentials(content, "har", base_url="https://api.example.com")
    assert result["extras"]["access_token"] == "right"


def test_parse_har_no_credentials_raises():
    content = _har([{"request": {"url": "https://a.com", "headers": [
        {"name": "Accept", "value": "*/*"}]}}])
    with pytest.raises(ValueError, match="没找到 Cookie / Authorization"):
        ci.parse_credentials(content, "har")


# ---- cookies.txt ----

def test_parse_cookies_txt_netscape():
    content = (
        "# Netscape HTTP Cookie File\n"
        ".example.com\tTRUE\t/\tTRUE\t1700000000\tsid\tabc123\n"
        ".example.com\tTRUE\t/\tFALSE\t1700000000\ttoken\txyz789\n"
    ).encode()
    result = ci.parse_credentials(content, "cookies")
    assert result["format"] == "cookies"
    assert result["extras"]["cookie"] == "sid=abc123; token=xyz789"
    assert any("2 条 cookie" in n for n in result["notes"])


def test_parse_cookies_txt_httponly_prefix():
    content = (
        "#HttpOnly_.example.com\tTRUE\t/\tTRUE\t1700000000\tsession_id\ts-1\n"
        ".example.com\tTRUE\t/\tFALSE\t1700000000\tx\t1\n"
    ).encode()
    result = ci.parse_credentials(content, "cookies")
    # #HttpOnly_ 前缀是真实 cookie 行（不是注释）
    assert result["extras"]["cookie"] == "session_id=s-1; x=1"
    assert any("2 条 cookie" in n for n in result["notes"])


def test_parse_cookies_txt_maps_to_schema_cookie_field():
    content = ".example.com\tTRUE\t/\tTRUE\t1700000000\tsid\tabc\n".encode()
    schema_fields = [{"key": "cookies", "label": "Cookie"}]
    result = ci.parse_credentials(content, "cookies", schema_fields)
    assert result["fields"] == {"cookies": "sid=abc"}


def test_parse_cookies_txt_empty_raises():
    with pytest.raises(ValueError, match="没找到有效的 cookie 行"):
        ci.parse_credentials(b"# nothing here\n", "cookies")


# ---- 通用 ----

def test_unknown_format_raises():
    with pytest.raises(ValueError, match="无法识别文件格式"):
        ci.parse_credentials(b"hello", "nope")


def test_non_utf8_raises():
    with pytest.raises(ValueError, match="不是 UTF-8"):
        ci.parse_credentials(b"\xff\xfe\x00\x01", "json")


def test_accepted_keys_cover_common_variants():
    """schema 里 password/api_key/key/access_token 都能接住 access_token 槽位。"""
    content = json.dumps({"token": "t-1"}).encode()
    for key in ("password", "api_key", "key", "access_token"):
        result = ci.parse_credentials(content, "json", [{"key": key}])
        assert result["fields"] == {key: "t-1"}, key


# ---- 管理端 /accounts/import-file 端点 ----

def _upload(content: bytes, filename: str = "creds.json") -> UploadFile:
    return UploadFile(file=io.BytesIO(content), filename=filename)


async def _allow_admin(*_a, **_k):
    return "admin-token-abcdef0123456789"


def _install_import_deps(monkeypatch, *, schema_fields=None, provider_class=None):
    """装好 import-file 端点的桩：admin 鉴权、配置、schema、provider 类/实例。"""
    monkeypatch.setattr(admin, "_require_admin", _allow_admin)

    async def read_config(_name):
        return {"base_url": "https://api.example.com"}

    cls = provider_class or type("P", (), {})
    monkeypatch.setattr(admin, "_read_provider_config", read_config)
    monkeypatch.setattr(admin, "_provider_account_schema",
                        lambda *_a, **_k: {"fields": schema_fields or []})
    monkeypatch.setattr(admin, "_get_provider_class", lambda *_a, **_k: cls)
    monkeypatch.setattr(admin, "_build_auth_runtime_instance", lambda *_a, **_k: cls())

    async def log_op(*_a, **_k):
        return None

    monkeypatch.setattr(admin, "_log_operation", log_op)


def test_import_file_json_returns_mapped_fields(monkeypatch):
    content = json.dumps({"access_token": "sk-abc", "refresh_token": "rt-1"}).encode()
    schema = [{"key": "password", "label": "API Key"}, {"key": "refresh_token", "label": "Refresh"}]
    _install_import_deps(monkeypatch, schema_fields=schema)

    result = asyncio.run(admin.import_provider_account_credentials("demo", _upload(content), "Bearer t"))
    assert result["ok"] is True
    assert result["format"] == "json"
    assert result["fields"] == {"password": "sk-abc", "refresh_token": "rt-1"}
    assert result["extras"] == {}


def test_import_file_unknown_format_400(monkeypatch):
    _install_import_deps(monkeypatch)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(admin.import_provider_account_credentials(
            "demo", _upload(b"hello world", "notes.md"), "Bearer t"))
    assert exc.value.status_code == 400
    assert "无法识别" in str(exc.value.detail)


def test_import_file_empty_400(monkeypatch):
    _install_import_deps(monkeypatch)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(admin.import_provider_account_credentials(
            "demo", _upload(b"", "creds.json"), "Bearer t"))
    assert exc.value.status_code == 400
    assert "为空" in str(exc.value.detail)


def test_import_file_oversized_400(monkeypatch):
    _install_import_deps(monkeypatch)
    monkeypatch.setattr(admin, "ACCOUNT_IMPORT_MAX_BYTES", 16)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(admin.import_provider_account_credentials(
            "demo", _upload(b"x" * 100, "creds.json"), "Bearer t"))
    assert exc.value.status_code == 400
    assert "过大" in str(exc.value.detail)


def test_import_file_custom_hook_overrides_generic_parser(monkeypatch):
    """渠道声明 parse_credential_file 时优先于通用解析器。"""

    class Provider:
        async def parse_credential_file(self, filename, content_bytes, cfg=None):
            return {"fields": {"password": "from-hook"}, "extras": {"raw": "x"},
                    "notes": ["由渠道自定义解析器识别"]}

    _install_import_deps(monkeypatch, provider_class=Provider)

    result = asyncio.run(admin.import_provider_account_credentials(
        "demo", _upload(b"nonstandard", "creds.dat"), "Bearer t"))
    assert result["format"] == "custom"
    assert result["fields"] == {"password": "from-hook"}
    assert result["extras"] == {"raw": "x"}


def test_import_file_custom_hook_failure_falls_back(monkeypatch):
    """钩子抛错 → 回落通用解析器（非标格式渠道自己炸不影响标格式用户）。"""

    class Provider:
        async def parse_credential_file(self, filename, content_bytes, cfg=None):
            raise RuntimeError("解析炸了")

    schema = [{"key": "password"}]
    _install_import_deps(monkeypatch, schema_fields=schema, provider_class=Provider)

    content = json.dumps({"access_token": "sk-abc"}).encode()
    result = asyncio.run(admin.import_provider_account_credentials(
        "demo", _upload(content, "creds.json"), "Bearer t"))
    assert result["format"] == "json"
    assert result["fields"] == {"password": "sk-abc"}