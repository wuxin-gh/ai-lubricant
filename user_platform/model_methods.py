"""模型策略元数据域能力面方法 —— ``model.*``。

注册机制同 ``kb/methods.py``：``@register_method`` 一处注册，MCP（``/mcp/model/sse``）
单通道生效。薄包装层：业务复用 ``server/model_metadata.py`` 的存储函数与
``server/admin.py`` 的白名单清洗/写后刷新（``_clean_metadata_payload`` /
``_after_metadata_write``），与 HTTP 管理端 PUT/DELETE /admin/model-metadata 同一实现。

身份口径（见 ``mcp_identity``）：**全部方法仅管理身份**（平台级 principal /
平台 Agent / mc_users.role=admin）。模型元数据是网关全局策略（渠道标签过滤、
压缩候选、能力位），非管理员的模型自助配置走团队模型页（team_models）。
"""
from __future__ import annotations

from typing import Any, Mapping

from testing_platform.surface.methods import (
    MethodError,
    register_method,
)

from .provider_methods import _admin, _invoke, _require_admin


def _mm():
    admin = _admin()
    return admin._mm


# ── read ─────────────────────────────────────────────────────────────────────


@register_method(
    "model.metadata_list",
    kind="read",
    description="列出模型策略元数据（内存快照：default + 全部 real 行，含渠道标签过滤与压缩候选）。"
                "q 非空时按 model_id/name 子串过滤；limit 上限 500。",
    params_schema={
        "type": "object",
        "properties": {
            "q": {"type": "string", "description": "按 model_id/name 子串过滤（可空）"},
            "limit": {"type": "integer", "description": "返回条数上限（1-500，缺省 100）"},
        },
    },
    returns_schema={"type": "object", "properties": {"models": {"type": "array"}}},
)
async def model_metadata_list(params: Mapping[str, Any]) -> dict[str, Any]:
    await _require_admin()
    payload = await _invoke(_mm().list_metadata_from_db_async())
    models = list(payload.get("models") or [])
    q = str(params.get("q") or "").strip().lower()
    if q:
        models = [
            m for m in models
            if q in str(m.get("model_id") or "").lower() or q in str(m.get("name") or "").lower()
        ]
    try:
        limit = min(max(int(params.get("limit") or 100), 1), 500)
    except (TypeError, ValueError):
        limit = 100
    return {"models": models[:limit], "total": len(models)}


@register_method(
    "model.metadata_get",
    kind="read",
    description="读单个模型的策略元数据（未配置返回 not_found）。",
    params_schema={
        "type": "object",
        "properties": {"model_id": {"type": "string"}},
        "required": ["model_id"],
    },
    returns_schema={"type": "object"},
)
async def model_metadata_get(params: Mapping[str, Any]) -> dict[str, Any]:
    await _require_admin()
    model_id = str(params.get("model_id") or "").strip()
    payload = await _invoke(_mm().list_metadata_from_db_async())
    hit = next(
        (m for m in (payload.get("models") or []) if str(m.get("model_id") or "") == model_id),
        None,
    )
    if hit is None:
        raise MethodError(f"模型 {model_id} 未配置元数据", code="not_found")
    return hit


# ── write ────────────────────────────────────────────────────────────────────


@register_method(
    "model.metadata_upsert",
    kind="write",
    description="新增/更新单个模型的策略元数据（只收白名单字段：name/owned_by/max_tokens/"
                "max_context_tokens/输入输出模态/能力位/icon_url/provider_whitelist/"
                "provider_blacklist/compress_models）。写后刷新运行时元数据快照。",
    params_schema={
        "type": "object",
        "properties": {
            "model_id": {"type": "string"},
            "fields": {"type": "object", "description": "白名单字段 dict"},
        },
        "required": ["model_id", "fields"],
    },
    returns_schema={"type": "object"},
)
async def model_metadata_upsert(params: Mapping[str, Any]) -> dict[str, Any]:
    await _require_admin()
    admin = _admin()
    model_id = str(params.get("model_id") or "").strip()
    if not model_id:
        raise MethodError("model_id 必填", code="invalid_params")
    fields = params.get("fields")
    if not isinstance(fields, dict):
        raise MethodError("fields 必须是对象", code="invalid_params")
    cleaned = admin._clean_metadata_payload(fields)
    try:
        merged = await _invoke(_mm().upsert_metadata_async(model_id, cleaned))
    except ValueError as exc:
        raise MethodError(str(exc), code="invalid_params") from None
    await _invoke(admin._after_metadata_write(model_id))
    return {"ok": True, "model": merged}


@register_method(
    "model.metadata_delete",
    kind="write",
    description="删除单个模型的策略元数据（回落无默认值），写后刷新运行时快照。",
    params_schema={
        "type": "object",
        "properties": {"model_id": {"type": "string"}},
        "required": ["model_id"],
    },
    returns_schema={"type": "object"},
)
async def model_metadata_delete(params: Mapping[str, Any]) -> dict[str, Any]:
    await _require_admin()
    admin = _admin()
    model_id = str(params.get("model_id") or "").strip()
    if not model_id:
        raise MethodError("model_id 必填", code="invalid_params")
    ok = await _invoke(_mm().delete_metadata_async(model_id))
    await _invoke(admin._after_metadata_write(model_id))
    return {"ok": bool(ok)}
