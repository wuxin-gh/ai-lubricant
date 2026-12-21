"""代理配置域能力面方法 —— ``proxy.*``。

注册机制同 ``kb/methods.py``：``@register_method`` 一处注册，MCP（``/mcp/proxy/sse``）
单通道生效。薄包装层：代理池落 config.json（``server/admin.py`` 的
``_normalize_proxy_item`` 归一 + ``_hot_update_proxy_pool`` 热更新 +
``sync_proxy_manager_configs`` 广播），与 HTTP PUT/GET /admin/config/proxies 同一实现。

身份口径（见 ``mcp_identity``）：**全部方法仅管理身份**。代理池是网关全局出站
配置（URL 凭据），列表返回时统一遮蔽 password。
"""
from __future__ import annotations

from typing import Any, Mapping

from testing_platform.surface.methods import (
    MethodError,
    register_method,
)

from .provider_methods import _admin, _http_err, _require_admin


def _mask(p: Mapping[str, Any]) -> dict[str, Any]:
    out = dict(p)
    out["password"] = "******" if out.get("password") else ""
    return out


async def _persist(admin, proxies: list[dict]) -> int:  # noqa: ANN001
    """写回 config.json + 热更新代理池 + 同步 ProxyManager + 广播事件（与 update_proxies 同尾）。"""
    cfg = admin._read_json(admin.CONFIG_FILE)
    cfg["proxies"] = proxies
    await admin._write_json_async(admin.CONFIG_FILE, cfg)
    update_result = admin._hot_update_proxy_pool(proxies)
    try:
        from proxy_utils import sync_proxy_manager_configs

        await sync_proxy_manager_configs(proxies)
    except Exception:  # noqa: BLE001 — 同步失败等 60s 对账兜底
        pass
    await admin._publish_proxy_event()
    return int(update_result.get("changed") if isinstance(update_result, dict) else 0)


def _current_pool(admin) -> list[dict]:  # noqa: ANN001
    raw = admin._read_json(admin.CONFIG_FILE).get("proxies", []) or []
    return [dict(p) for p in raw if isinstance(p, dict)]


# ── read ─────────────────────────────────────────────────────────────────────


@register_method(
    "proxy.list",
    kind="read",
    description="列出出站代理池（password 统一遮蔽）。q 非空时按 name/url 子串过滤。",
    params_schema={
        "type": "object",
        "properties": {"q": {"type": "string"}},
    },
    returns_schema={"type": "object", "properties": {"items": {"type": "array"}}},
)
async def proxy_list(params: Mapping[str, Any]) -> dict[str, Any]:
    await _require_admin()
    admin = _admin()
    try:
        proxies = admin._normalize_proxies(_current_pool(admin))
    except Exception as exc:  # noqa: BLE001 — 脏数据归一失败按原样返回
        proxies = _current_pool(admin)
    q = str(params.get("q") or "").strip().lower()
    if q:
        proxies = [
            p for p in proxies
            if q in str(p.get("name") or "").lower() or q in str(p.get("url") or "").lower()
        ]
    return {"items": [_mask(p) for p in proxies]}


# ── write ────────────────────────────────────────────────────────────────────


@register_method(
    "proxy.upsert",
    kind="write",
    description="新增/更新一条代理（按 id 替换或追加；id 缺省由 name/mode/url/凭据推导）。\n"
                "item 形状与 PUT /admin/config/proxies 的条目同形：{name, mode: network|url_prefix|"
                "direct|node|browser, url?, username?, password?, node_id?, client_id?}。",
    params_schema={
        "type": "object",
        "properties": {
            "item": {"type": "object", "description": "代理条目（同 HTTP 面 payload）"},
        },
        "required": ["item"],
    },
    returns_schema={"type": "object"},
)
async def proxy_upsert(params: Mapping[str, Any]) -> dict[str, Any]:
    await _require_admin()
    admin = _admin()
    item = params.get("item")
    if not isinstance(item, dict):
        raise MethodError("item 必须是对象", code="invalid_params")
    try:
        norm = admin._normalize_proxy_item(dict(item))
    except Exception as exc:  # noqa: BLE001 — 校验失败（mode 非法/缺 name 等）
        raise _http_err(exc) from None
    pool = _current_pool(admin)
    replaced = False
    out: list[dict] = []
    for p in pool:
        if str(p.get("id") or "") == norm["id"]:
            # 编辑既有条目时保留原归属（owner_user_id 不被 MCP 面覆盖）。
            merged = dict(norm)
            merged["owner_user_id"] = p.get("owner_user_id")
            out.append(merged)
            replaced = True
        else:
            out.append(p)
    if not replaced:
        out.append(norm)
    try:
        out = admin._normalize_proxies(out)
    except Exception as exc:
        raise _http_err(exc) from None
    changed = await _persist(admin, out)
    return {"ok": True, "id": norm["id"], "replaced": replaced, "count": len(out), "hot_reloaded": changed}


@register_method(
    "proxy.delete",
    kind="write",
    description="从代理池删除一条（按 id）。热更新与广播同 upsert。",
    params_schema={
        "type": "object",
        "properties": {"id": {"type": "string", "description": "代理条目 id（proxy_xxxxxxxx）"}},
        "required": ["id"],
    },
    returns_schema={"type": "object"},
)
async def proxy_delete(params: Mapping[str, Any]) -> dict[str, Any]:
    await _require_admin()
    admin = _admin()
    pid = str(params.get("id") or "").strip()
    if not pid:
        raise MethodError("id 必填", code="invalid_params")
    pool = _current_pool(admin)
    out = [p for p in pool if str(p.get("id") or "") != pid]
    if len(out) == len(pool):
        raise MethodError(f"代理 {pid} 不存在", code="not_found")
    changed = await _persist(admin, out)
    return {"ok": True, "deleted": pid, "count": len(out), "hot_reloaded": changed}
