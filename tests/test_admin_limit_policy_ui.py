from pathlib import Path


ADMIN_HTML = Path(__file__).resolve().parents[1] / "static" / "admin.html"


def admin_html() -> str:
    return ADMIN_HTML.read_text(encoding="utf-8")


def function_body(source: str, name: str) -> str:
    marker = f"function {name}("
    assert marker in source, f"Function {name} declaration not found"
    start = source.index(marker)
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


def test_channel_detail_layout_renders_three_top_cards_in_one_row():
    html = admin_html()

    assert ".channel-detail-grid" in html
    body = function_body(html, "renderChannelLayout")
    expected_layout = """return `<div class=\"channel-detail-grid\">
    ${renderChannelConfig(name, p, viewType, ctx)}
    ${renderLimitPolicyCard(name, ctx.limitPolicy, ctx.balanceMethods)}
    ${renderModelConfig(name, p, viewType, ctx)}
  </div>`;"""
    assert expected_layout in body
    assert "admin-split-layout" not in body


def test_limit_policy_page_card_is_summary_only_and_opens_editor_modal():
    html = admin_html()
    body = function_body(html, "renderLimitPolicyCard")

    assert "showLimitPolicy(" in body
    assert "保存策略" not in body
    assert "id=\"lpEnabled\"" not in body
    assert "policy-editor-grid" not in body
    for label in ["策略状态", "账号 RPM", "账号 TPM", "模型 TPM", "账号并发", "余额限制", "冷却策略"]:
        assert label in body


def test_limit_policy_editor_modal_uses_dedicated_editor_renderer():
    html = admin_html()
    modal_body = function_body(html, "showLimitPolicy")
    editor_body = function_body(html, "renderLimitPolicyEditor")

    assert "renderLimitPolicyEditor(policy, methods)" in modal_body
    assert ".replace(" not in modal_body

def test_limit_policy_editor_persists_visible_fields_and_refreshes_summary():
    html = admin_html()
    card_body = function_body(html, "renderLimitPolicyCard")
    builder_body = function_body(html, "buildLimitPolicyFromProvider")
    save_body = function_body(html, "saveLimitPolicyCard")
    modal_body = function_body(html, "showLimitPolicy")
    add_row_body = function_body(html, "addCooldownRow")

    assert "enabled: rateLimit.rate_limit_enabled !== false" in builder_body
    assert "rate_limit_enabled: payload.enabled" in save_body
    assert "balance_method_id: payload.balance_method_id" in save_body
    assert "balance_cache_ttl_seconds: payload.balance_cache_ttl_seconds" in save_body
    assert "cooldownEntries.flatMap" in save_body
    assert "cooldown_policy: payload.cooldown_policy" not in save_body
    assert "saveLimitPolicyCard(name, true)" in modal_body
    assert "showLimitPolicy(${escAttr(JSON.stringify(name))})" in card_body
    assert "renderCooldownRows({'429':'60'}, false)" in add_row_body
