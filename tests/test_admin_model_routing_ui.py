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


def test_model_routing_page_has_no_global_save_button():
    html = admin_html()
    body = function_body(html, "renderModelRoutingPage")

    assert "saveModelRouting" not in body
    assert "模型路由 / 分组" in body
    assert "自动保存" not in body
    assert "独立保存" in body


def test_model_routing_uses_card_dashboard_and_per_item_apis():
    html = admin_html()

    assert ".routing-dashboard" in html
    assert ".routing-card-grid" in html
    assert "async function saveModelRouteDetail" in html
    assert "async function saveModelGroupDetail" in html
    assert "api('/admin/model-routes'" in html
    assert "api(`/admin/model-routes/${" in html
    assert "api(`/admin/model-groups/${" in html


def test_add_opens_editor_without_saving_and_delete_calls_delete_endpoint():
    html = admin_html()
    add_route_body = function_body(html, "addModelRouteRow")
    add_group_body = function_body(html, "addModelGroupRow")
    delete_route_body = function_body(html, "deleteModelRoute")
    delete_group_body = function_body(html, "deleteModelGroup")

    assert "openRouteDetail(null)" in add_route_body
    assert "api(" not in add_route_body
    assert "openGroupDetail(null)" in add_group_body
    assert "api(" not in add_group_body
    assert "method:'DELETE'" in delete_route_body
    assert "method:'DELETE'" in delete_group_body


def test_new_group_save_uses_post_path():
    html = admin_html()
    body = function_body(html, "openGroupDetail")
    save_body = function_body(html, "saveModelGroupDetail")

    assert "window._pendingModelGroup = nextGroup" in body
    assert "saveModelGroupDetail(isNew ? null : name)" in body
    assert "const group = name ? window._modelGroups[name] : window._pendingModelGroup" in save_body
    assert "remark:" in body
    assert "hidden_in_admin:" in body
    assert "extra_cache:" in body
