from pathlib import Path


ADMIN_HTML = Path(__file__).resolve().parents[1] / "static" / "admin.html"


def admin_html() -> str:
    return ADMIN_HTML.read_text(encoding="utf-8")


def function_body(source: str, name: str) -> str:
    marker = f"function {name}("
    async_marker = f"async function {name}("
    assert marker in source or async_marker in source, f"Function {name} declaration not found"
    start = source.index(async_marker) if async_marker in source else source.index(marker)
    brace = source.index("{", start)
    depth = 0
    quote = None
    escaped = False
    template_expr_depth = 0
    for index in range(brace, len(source)):
        char = source[index]
        if quote:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif quote == "`" and char == "$" and source[index + 1:index + 2] == "{":
                template_expr_depth += 1
            elif quote == "`" and char == "}" and template_expr_depth:
                template_expr_depth -= 1
            elif char == quote and not template_expr_depth:
                quote = None
            continue
        if char in "'\"`":
            quote = char
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return source[brace + 1:index]
    raise AssertionError(f"Function {name} body not found")


def test_existing_model_group_name_is_readonly_and_not_renamed():
    body = function_body(admin_html(), "openGroupDetail")

    assert 'id="gdName"' in body
    assert 'readonly' in body
    assert 'delete window._modelGroups[name]' not in body
    assert 'nextName !== name' not in body


def test_model_group_actions_include_copy_flow():
    html = admin_html()
    card_body = function_body(html, "groupCardHtml")
    detail_body = function_body(html, "openGroupDetail")

    assert 'openCopyModelGroup' in card_body
    assert 'openCopyModelGroup' in detail_body
    assert '复制' in card_body
    assert '复制模型组' in detail_body
    assert 'function openCopyModelGroup(' in html
    assert 'function copyModelGroup(' in html


def test_copy_model_group_name_validation_checks_duplicates_and_disables_confirm():
    body = function_body(admin_html(), "validateCopyModelGroupName")

    assert 'window._modelGroups' in body
    assert '模型组名称已存在' in body
    assert 'copyModelGroupConfirm' in body
    assert 'disabled' in body


def test_copy_model_group_preserves_source_settings():
    body = function_body(admin_html(), "copyModelGroup")

    for field in ['models', 'provider_whitelist', 'provider_blacklist', 'use_all_api_keys', 'api_key_ids', 'api_key_names', 'enabled', 'remark']:
        assert field in body
    assert 'JSON.parse(JSON.stringify(source))' in body
    assert 'copy.name = nextName' in body
    assert 'window._modelGroups[nextName] = copy' in body
    assert 'await saveModelRouting()' in body
    save_body = function_body(admin_html(), "saveModelRouting")
    assert "api('/admin/model-routing'" in save_body
    assert "api('/admin/model-groups'" not in body


def test_model_group_inline_handlers_use_json_escaped_arguments():
    html = admin_html()
    card_body = function_body(html, "groupCardHtml")
    detail_body = function_body(html, "openGroupDetail")

    assert "function jsArg(" in html
    assert "async function jsArg(" not in html
    assert "toggleModelGroupEnabled(${jsArg(name)}, this.checked)" in card_body
    assert "openGroupDetail(${jsArg(name)})" in card_body
    assert "openCopyModelGroup(${jsArg(name)})" in card_body
    assert "deleteModelGroup(${jsArg(name)})" in card_body
    assert "openCopyModelGroup(${jsArg(name)})" in detail_body
    assert "openCopyModelGroup('${escAttr(name)}')" not in html
    assert "window._modelGroups['${escAttr(name)}']" not in html


def test_model_routing_page_remains_async_for_api_loading():
    html = admin_html()

    assert "async function renderModelRoutingPage()" in html
    assert "function renderModelRoutingPage()" in html


def test_model_routing_endpoint_uses_lightweight_model_options():
    source = (Path(__file__).resolve().parents[1] / "admin.py").read_text(encoding="utf-8")
    helper_body = source[source.index("async def _routing_models_metadata"):source.index("async def _real_model_ids")]

    assert "get_admin_model_route_options" in helper_body
    assert "get_admin_models_response" not in helper_body


def test_api_key_scope_uses_grouped_layout():
    body = function_body(admin_html(), "apiKeyScopeHtml")

    assert 'api-key-scope' in body
    assert '可使用 API Key' in body


def test_provider_tag_html_renders_display_name():
    body = function_body(admin_html(), "providerTagHtml")

    assert "providerDisplayName(name)" in body
    assert "title=" in body


def test_api_key_scope_form_uses_provider_display_name_in_dropdown():
    body = function_body(admin_html(), "apiKeyProviderScopeForm")

    assert "providerDisplayName(p.name)" in body
    assert "{value: p.name, label: providerDisplayName(p.name)}" in body


def test_open_group_detail_renders_selection_strategy_select():
    body = function_body(admin_html(), "openGroupDetail")

    assert 'id="gdSelectionStrategy"' in body
    assert 'value="sequential"' in body
    assert 'value="random_member"' in body
    assert 'value="random_all"' in body
    assert "选择策略" in body


def test_open_group_detail_defaults_selection_strategy_to_sequential_for_new_group():
    body = function_body(admin_html(), "openGroupDetail")

    assert "selection_strategy: 'sequential'" in body


def test_copy_model_group_preserves_selection_strategy():
    body = function_body(admin_html(), "copyModelGroup")

    assert "selection_strategy" in body
