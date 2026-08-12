from channel_template_service import apply_channel_template
from monkeycode_compat.marketplace import config as marketplace_config
from monkeycode_compat.marketplace.channel_template_export import build_manifest, resolve_requested_providers
from monkeycode_compat.marketplace.validator import validate_manifest


def _channel_manifest() -> dict:
    return {
        "schema": "model-api.channel-template/v1",
        "id": "openai-compatible",
        "name": "openai-compatible",
        "display_name": "OpenAI 兼容",
        "version": "1.0.0",
        "summary": "标准 OpenAI 兼容渠道",
        "kind": "channel_template",
        "resource": {
            "type": "channel_template",
            "channel": {
                "name": "OpenAI 兼容",
                "base_url": "https://api.openai.com/v1",
                "billing_mode": "token",
                "chat_protocols": [
                    {"enabled": True, "protocol": "openai", "path": "/v1/chat/completions"}
                ],
            },
            "freeze_policy": {"enabled": True, "rules": []},
        },
    }


def test_channels_is_default_marketplace_module():
    assert "channels" in marketplace_config._DEFAULT_MODULES


def test_node_versions_is_default_marketplace_module():
    assert "node-versions" in marketplace_config._DEFAULT_MODULES


def test_channel_template_manifest_is_accepted():
    assert validate_manifest("channels", _channel_manifest()) == []


def test_mcp_manifest_still_validates_after_marketplace_extensions():
    manifest = {
        "id": "example.remote-mcp",
        "name": "remote-mcp",
        "display_name": "Remote MCP",
        "summary": "远程 MCP 服务",
        "version": "1.0.0",
        "kind": "mcp",
        "resource": {"type": "remote_mcp", "url": "https://mcp.example.com/sse", "transport": "sse"},
    }
    assert validate_manifest("mcp", manifest) == []


def test_channel_template_rejects_secret_and_local_header_id():
    manifest = _channel_manifest()
    manifest["resource"]["channel"]["api_key"] = "secret"
    assert any("禁止携带" in error for error in validate_manifest("channels", manifest))

    manifest = _channel_manifest()
    manifest["resource"]["channel"]["chat_protocols"][0]["header_template"] = "local-id"
    assert any("禁止携带" in error for error in validate_manifest("channels", manifest))


def test_channel_template_rejects_unknown_icon_key():
    manifest = _channel_manifest()
    manifest["icon"] = "https://example.com/icon.svg"
    assert any("icon 只能是" in error for error in validate_manifest("channels", manifest))

    manifest["icon"] = "brain"
    assert validate_manifest("channels", manifest) == []



def test_channel_template_requires_enabled_protocol_and_freeze_rules():
    manifest = _channel_manifest()
    manifest["resource"]["channel"]["chat_protocols"][0]["enabled"] = False
    assert any("至少启用一条" in error for error in validate_manifest("channels", manifest))

    manifest = _channel_manifest()
    manifest["resource"]["freeze_policy"].pop("rules")
    assert any("freeze_policy.rules" in error for error in validate_manifest("channels", manifest))


def test_channel_template_requires_base_url_and_protocol_paths():
    """模板必须带 base_url 与每条协议行 path：缺了就退化成只有名字的假模板。"""
    manifest = _channel_manifest()
    manifest["resource"]["channel"]["base_url"] = ""
    errors = validate_manifest("channels", manifest)
    assert any("base_url 必填" in error for error in errors)

    manifest = _channel_manifest()
    manifest["resource"]["channel"]["base_url"] = "http://insecure.example.com"
    assert any("base_url 必须是 HTTPS" in error for error in validate_manifest("channels", manifest))

    manifest = _channel_manifest()
    manifest["resource"]["channel"]["chat_protocols"][0]["path"] = ""
    assert any("path 必填" in error for error in validate_manifest("channels", manifest))


def test_apply_channel_template_only_updates_base_configuration():
    existing = {
        "base_url": "https://old.example.com",
        "remark": "现有渠道名称",
        "local_only_setting": "keep-me",
        "accounts": [{"username": "must-never-be-read"}],
        "channel_config_revision": 4,
    }
    applied, freeze_policy = apply_channel_template(existing, _channel_manifest())
    assert applied["base_url"] == "https://api.openai.com/v1"
    assert applied["local_only_setting"] == "keep-me"
    # 服务本身不读取/转换账号；真正持久化则走 base-config 窄写，不触 account 表。
    assert applied["accounts"] == existing["accounts"]
    assert applied["channel_template_id"] == "openai-compatible"
    assert applied["channel_config_revision"] == 5
    assert freeze_policy == {"enabled": True, "rules": []}


def test_apply_channel_template_rejects_secret_before_merge():
    manifest = _channel_manifest()
    manifest["resource"]["channel"]["token"] = "secret"
    try:
        apply_channel_template({}, manifest)
    except ValueError as exc:
        assert "禁止携带" in str(exc)
    else:
        raise AssertionError("secret-bearing template must be rejected")


def test_resolve_requested_providers_exports_all_when_unspecified():
    """「从当前平台导入」缺省=导出全部（脚本与旧调用方兼容）。"""
    available = {"openai", "anthropic", "gemini"}
    selected, unknown = resolve_requested_providers(None, available)
    assert selected == ["anthropic", "gemini", "openai"]
    assert unknown == []
    selected, unknown = resolve_requested_providers([], available)
    assert selected == ["anthropic", "gemini", "openai"]
    assert unknown == []
    # 非列表入参也走「全部」分支，避免脏请求体误清空。
    selected, unknown = resolve_requested_providers("openai", available)
    assert selected == ["anthropic", "gemini", "openai"]


def test_resolve_requested_providers_filters_to_selection_and_flags_unknown():
    """勾选时只导出所选，并把不存在的渠道挑出来交给路由报 400。"""
    available = {"openai", "anthropic", "gemini"}
    selected, unknown = resolve_requested_providers(["anthropic", "openai"], available)
    assert selected == ["anthropic", "openai"]
    assert unknown == []

    # 去重 + 保留未知项顺序，交路由报「渠道不存在」。
    selected, unknown = resolve_requested_providers(["openai", "openai", "nope"], available)
    assert selected == ["openai"]
    assert unknown == ["nope"]

    # 空白条目被忽略。
    selected, unknown = resolve_requested_providers(["  ", "anthropic", ""], available)
    assert selected == ["anthropic"]
    assert unknown == []


def test_export_current_channel_never_packages_accounts_or_url_credentials():
    cfg = {
        "remark": "测试渠道",
        "base_url": "https://user:pass@api.example.com/v1?token=secret",
        "billing_mode": "token",
        "accounts": [{"username": "u", "api_key": "secret"}],
        "chat_protocols": [{"protocol": "openai", "path": "/v1/chat/completions", "header_template": "local"}],
    }
    manifest = build_manifest("test", cfg, {"freeze_policy": {"enabled": True, "rules": []}})
    assert manifest["resource"]["channel"]["base_url"] == "https://api.example.com/v1"
    assert "accounts" not in str(manifest).lower()
    assert "api_key" not in str(manifest).lower()
    assert "header_template" not in str(manifest).lower()
    assert validate_manifest("channels", manifest) == []


def _node_version_manifest() -> dict:
    return {
        "schema": "model-api.node-version/v1",
        "id": "node-suite-1.2.3",
        "kind": "node_program_version",
        "name": "node-suite",
        "display_name": "节点程序套件 1.2.3",
        "version": "1.2.3",
        "version_notes": "首个多平台发行",
        "status": "published",
        "test_version": False,
        "assets": [
            {
                "filename": "node-execution-linux-amd64",
                "component": "node", "role": "execution", "platform": "linux", "arch": "amd64", "format": "executable",
                "download_url": "https://github.com/example/releases/download/node-suite-1.2.3/node-execution-linux-amd64",
                "digest": "sha256:" + "a" * 64, "size_bytes": 1024, "asset_id": 1,
            },
            {
                "filename": "agent-compose-runtime-linux-amd64.tar.gz",
                "component": "agent-compose", "role": "runtime", "platform": "linux", "arch": "amd64", "format": "tar.gz",
                "download_url": "https://github.com/example/releases/download/node-suite-1.2.3/agent-compose-runtime-linux-amd64.tar.gz",
                "digest": "sha256:" + "b" * 64, "size_bytes": 2048, "asset_id": 2,
            },
        ],
    }


def test_node_version_manifest_is_accepted():
    assert validate_manifest("node-versions", _node_version_manifest()) == []


def test_node_version_rejects_editor_cli_and_channel_fields():
    from monkeycode_compat.marketplace.validator import _NODE_COMPONENTS
    assert "editor-cli" not in _NODE_COMPONENTS


def test_node_version_requires_status_and_test_flag():
    manifest = _node_version_manifest()
    manifest["status"] = "beta"
    assert any("status" in error for error in validate_manifest("node-versions", manifest))

    manifest = _node_version_manifest()
    manifest["test_version"] = "yes"
    assert any("test_version" in error for error in validate_manifest("node-versions", manifest))


def test_node_version_rejects_unrecognized_asset_filename():
    manifest = _node_version_manifest()
    manifest["assets"][0]["filename"] = "random-binary.bin"
    assert any("命名规范" in error for error in validate_manifest("node-versions", manifest))


def test_node_version_rejects_windows_asset_without_exe():
    manifest = _node_version_manifest()
    manifest["assets"][0].update({
        "filename": "node-execution-windows-amd64", "platform": "windows",
    })
    assert any("命名规范" in error for error in validate_manifest("node-versions", manifest))


def test_node_version_rejects_duplicate_assets():
    manifest = _node_version_manifest()
    manifest["assets"].append(dict(manifest["assets"][0]))
    assert any("重复" in error for error in validate_manifest("node-versions", manifest))


def test_node_version_rejects_download_url_with_token_query():
    manifest = _node_version_manifest()
    manifest["assets"][0]["download_url"] += "?token=secret"
    assert any("token" in error for error in validate_manifest("node-versions", manifest))


def test_node_version_rejects_non_https_download_url():
    manifest = _node_version_manifest()
    manifest["assets"][0]["download_url"] = "http://insecure.example.com/node-execution-linux-amd64"
    assert any("HTTPS" in error for error in validate_manifest("node-versions", manifest))


def test_node_version_rejects_secret_fields():
    manifest = _node_version_manifest()
    manifest["token"] = "secret"
    assert any("禁止携带" in error for error in validate_manifest("node-versions", manifest))


def test_identify_node_asset_covers_all_kinds():
    from monkeycode_compat.marketplace.validator import identify_node_asset
    assert identify_node_asset("node-execution-linux-amd64")["role"] == "execution"
    assert identify_node_asset("agent-compose-node-management-windows-arm64.exe")["role"] == "management"
    assert identify_node_asset("agent-compose-runtime-darwin-arm64.tar.gz")["role"] == "runtime"
    assert identify_node_asset("node-execution-windows-amd64") == {}  # 缺 .exe
    assert identify_node_asset("whatever.zip") == {}
