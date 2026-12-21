"""统一资源池域能力面方法 —— ``resource.*``。

注册机制同 ``kb/methods.py``：``@register_method`` 一处注册，MCP（``/mcp/resource/sse``）
单通道生效。薄包装层：业务复用 ``server/resource_store.py``（新表 resources /
resource_references 的存储函数，2026-11 权限收敛后归属按 user_id/created_by/admin
三态判定），与 HTTP v2 资源路由同一实现。

身份口径（见 ``mcp_identity``）：
- 调用方必须有可归属的 user（owner_user_id / agents.user_id / tasks.user_id）；
  平台身份（user_id=None）落到应急管理员的团队。team 由服务端解析（resolve_team_id），
  不接受参数指定——防横向越权。
- 管理员（mc_users.role=admin）可见/可管团队全量引用。
"""
from __future__ import annotations

from typing import Any, Mapping

from testing_platform.surface.methods import (
    MethodError,
    register_method,
)

from .mcp_identity import forbid, resolve_caller


def _rs():
    import resource_store  # noqa: PLC0415 — 延迟 import（server/ 在 sys.path）

    return resource_store


def _http_err(exc: Exception) -> MethodError:
    from fastapi import HTTPException

    if isinstance(exc, HTTPException):
        code = {
            400: "invalid_params",
            401: "forbidden",
            403: "forbidden",
            404: "not_found",
            409: "conflict",
            503: "unavailable",
        }.get(int(getattr(exc, "status_code", 0) or 0), "resource_error")
        return MethodError(str(getattr(exc, "detail", "") or exc), code=code)
    return MethodError(str(exc), code="resource_error")


async def _invoke(coro) -> Any:  # noqa: ANN001
    try:
        return await coro
    except Exception as exc:  # noqa: BLE001
        raise _http_err(exc) from exc


async def _caller_team() -> tuple[str, str, bool]:
    """token → (user_id, team_id, is_admin)。平台身份落到应急管理员。无 user → 拒绝。"""
    user, is_admin = await resolve_caller()
    if not user:
        forbid("资源池方法需要可归属的调用方身份（用户/用户 Agent）")
    from .deps import resolve_team_id

    return user, await _invoke(resolve_team_id(user)), is_admin


# ── read：资源池检索 / 引用列表 / 详情 ────────────────────────────────────────


@register_method(
    "resource.search",
    kind="read",
    description="检索**资源池**（市场已发布的资源本体：skill/plugin/mcp/project_prompt）。"
                "返回 {items, total}；带分页（limit 缺省 50）。",
    params_schema={
        "type": "object",
        "properties": {
            "resource_type": {"type": "string", "enum": ["skill", "plugin", "mcp", "project_prompt"]},
            "q": {"type": "string", "description": "名称/描述/关联子项模糊匹配"},
            "status": {"type": "string", "description": "缺省 published"},
            "source_type": {"type": "string", "description": "来源类型过滤（github/…）"},
            "limit": {"type": "integer"},
            "offset": {"type": "integer"},
        },
    },
    returns_schema={"type": "object", "properties": {"items": {"type": "array"}, "total": {"type": "integer"}}},
)
async def resource_search(params: Mapping[str, Any]) -> dict[str, Any]:
    rs = _rs()
    rows, total = await _invoke(rs.search_resources(
        resource_type=params.get("resource_type") or None,
        source_type=params.get("source_type") or None,
        status=str(params.get("status") or "published"),
        q=str(params.get("q") or ""),
        limit=int(params.get("limit") or 50),
        offset=int(params.get("offset") or 0),
    ))
    return {"items": rows, "total": total}


@register_method(
    "resource.get",
    kind="read",
    description="按 id 读资源池条目（本体，不含团队引用参数）。",
    params_schema={
        "type": "object",
        "properties": {"resource_id": {"type": "integer"}},
        "required": ["resource_id"],
    },
    returns_schema={"type": "object"},
)
async def resource_get(params: Mapping[str, Any]) -> dict[str, Any]:
    rs = _rs()
    try:
        rid = int(params.get("resource_id"))
    except (TypeError, ValueError):
        raise MethodError("resource_id 必须是整数", code="invalid_params") from None
    row = await _invoke(rs.get_resource(rid))
    if not row:
        raise MethodError(f"资源 {rid} 不存在", code="not_found")
    return row


@register_method(
    "resource.list",
    kind="read",
    description="列调用者可见的**团队资源引用**（新表：团队共享 + 本人个人引用；管理员全量）。"
                "resource_type 非空时按类型过滤（skill 通道含 skills 集合与 plugin 容器）。",
    params_schema={
        "type": "object",
        "properties": {"resource_type": {"type": "string", "enum": ["skill", "plugin", "mcp", "project_prompt"]}},
    },
    returns_schema={"type": "object", "properties": {"items": {"type": "array"}}},
)
async def resource_list(params: Mapping[str, Any]) -> dict[str, Any]:
    rs = _rs()
    user, team_id, is_admin = await _caller_team()
    requested = str(params.get("resource_type") or "").strip()
    types: list[str] = []
    if requested:
        base = {"project_prompt": "prompt"}.get(requested, requested)
        types.append(base)
        if base == "skill":
            types.extend(["skills", "plugin"])
    rows: list[dict] = []
    seen: set[str] = set()
    for t in (types or [None]):
        for row in await _invoke(rs.visible_references(
            user, team_id, resource_type=t, is_admin=is_admin,
        )):
            key = str(row.get("id") or "")
            if key and key in seen:
                continue
            seen.add(key)
            rows.append(row)
    return {"items": rows}


# ── write：引用 / 发布 / 撤销 / 删除 ─────────────────────────────────────────


@register_method(
    "resource.install",
    kind="write",
    description="把资源池里一个已发布资源**引用**进团队（params 可带资源参数）。缺省落为"
                "调用者的个人引用（仅本人可见）；shared=true 且调用方是管理员 → 团队共享。",
    params_schema={
        "type": "object",
        "properties": {
            "resource_id": {"type": "integer", "description": "资源池行 id"},
            "params": {"type": "object", "description": "引用参数（资源定义的 params 键）"},
            "shared": {"type": "boolean", "description": "缺省 false（个人引用）"},
        },
        "required": ["resource_id"],
    },
    returns_schema={"type": "object"},
)
async def resource_install(params: Mapping[str, Any]) -> dict[str, Any]:
    rs = _rs()
    user, team_id, is_admin = await _caller_team()
    try:
        resource_id = int(params.get("resource_id"))
    except (TypeError, ValueError):
        raise MethodError("resource_id 必须是整数", code="invalid_params") from None
    resource = await _invoke(rs.get_resource(resource_id))
    if not resource:
        raise MethodError(f"资源 {resource_id} 不存在", code="not_found")
    if str(resource.get("status") or "") != "published":
        raise MethodError("resource_not_published", code="invalid_request")
    shared = bool(params.get("shared"))
    try:
        row = await _invoke(rs.create_reference(
            team_id=team_id,
            resource_id=resource_id,
            params=params.get("params") if isinstance(params.get("params"), dict) else {},
            display_name=str(resource.get("display_name") or resource.get("name") or ""),
            description=str(resource.get("description") or ""),
            version=str(resource.get("version") or ""),
            created_by=user,
            user_id=None if (shared and is_admin) else user,
        ))
    except ValueError as exc:
        raise MethodError(str(exc), code="invalid_request") from None
    return row


@register_method(
    "resource.publish",
    kind="write",
    description="把自己的个人引用发布到团队（user_id → NULL，全员可见）。同一资源只允许一份共享引用。",
    params_schema={
        "type": "object",
        "properties": {"reference_id": {"type": "string"}},
        "required": ["reference_id"],
    },
    returns_schema={"type": "object"},
)
async def resource_publish(params: Mapping[str, Any]) -> dict[str, Any]:
    rs = _rs()
    user, team_id, _is_admin = await _caller_team()
    reference_id = str(params.get("reference_id") or "").strip()
    try:
        row = await _invoke(rs.publish_reference(team_id, reference_id, user))
    except ValueError as exc:
        code = "already_shared" if str(exc) == "already_shared" else "not_found"
        raise MethodError(str(exc), code=code) from None
    return row


@register_method(
    "resource.unpublish",
    kind="write",
    description="撤销团队共享：退回发布者名下。只有发布者本人或管理员可撤。",
    params_schema={
        "type": "object",
        "properties": {"reference_id": {"type": "string"}},
        "required": ["reference_id"],
    },
    returns_schema={"type": "object"},
)
async def resource_unpublish(params: Mapping[str, Any]) -> dict[str, Any]:
    rs = _rs()
    user, team_id, is_admin = await _caller_team()
    reference_id = str(params.get("reference_id") or "").strip()
    try:
        row = await _invoke(rs.unpublish_reference(team_id, reference_id, user, is_admin=is_admin))
    except ValueError as exc:
        raise MethodError(str(exc), code="not_found") from None
    return row


@register_method(
    "resource.delete",
    kind="write",
    description="删除一条团队引用（本人 / 管理员可删；不删资源本体）。不可恢复。",
    params_schema={
        "type": "object",
        "properties": {"reference_id": {"type": "string"}},
        "required": ["reference_id"],
    },
    returns_schema={"type": "object"},
)
async def resource_delete(params: Mapping[str, Any]) -> dict[str, Any]:
    rs = _rs()
    user, team_id, is_admin = await _caller_team()
    reference_id = str(params.get("reference_id") or "").strip()
    row = await _invoke(rs.get_reference(team_id, reference_id))
    if not row:
        raise MethodError("reference not found", code="not_found")
    if not is_admin and str(row.get("user_id") or "") not in ("", user):
        # 团队共享行：只有管理员可删（创建人想要回退先用 unpublish）。
        raise MethodError("只能删除自己的引用", code="forbidden")
    ok = await _invoke(rs.delete_reference(team_id, reference_id))
    return {"deleted": bool(ok)}
