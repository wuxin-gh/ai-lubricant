"""版本管理域（平台版本容器 mc_version）能力面方法 —— ``version.*``。

区别于测试域的 ``project.version.*``（mc_test_project_version，测试版本一等实体）：
本域是**平台级容器**（挂 mc_projects，覆盖纯编程/agent 项目），通过可选的
``test_version_id`` 桥接测试版本。注册机制同 ``kb/methods.py``。

owner 制：``update`` 只有 ``created_by == user_id`` 可改；``create``/``list``/
``collect`` 不强制 owner（按 project_id 过滤）。MCP 调用方无 session，user_id 由
调用方显式传。
"""
from __future__ import annotations

from typing import Any, Mapping

from testing_platform.surface.methods import (
    MethodError,
    register_method,
)

from .service_version import (
    InvalidVersionStatus,
    VersionError,
    VersionNotFound,
    collect as version_collect,
    create as version_create,
    default_version_for,
    get as version_get,
    link_doc,
    list_versions,
    update as version_update,
)
from .models_version import DOC_LINK_KINDS, VERSION_STATUSES


def _err(exc: Exception) -> MethodError:
    if isinstance(exc, VersionNotFound):
        return MethodError(str(exc), code="not_found")
    if isinstance(exc, InvalidVersionStatus):
        return MethodError(str(exc), code="invalid_status")
    if "无权" in str(exc):
        return MethodError(str(exc), code="forbidden")
    return MethodError(str(exc), code="invalid_params")


@register_method(
    "version.create",
    kind="write",
    description="创建平台版本容器（默认 status=active）。code 缺省则项目内自动发号。可经 test_version_id 桥接测试域版本。",
    params_schema={
        "type": "object",
        "properties": {
            "user_id": {"type": "string", "description": "创建人 user id（UUID）"},
            "project_id": {"type": "string", "description": "归属项目 id"},
            "name": {"type": "string"},
            "code": {"type": "string", "description": "版本编号（可选；缺省自动发号）"},
            "status": {"type": "string", "enum": list(VERSION_STATUSES), "description": "默认 active"},
            "description": {"type": "string"},
            "test_version_id": {"type": "string", "description": "桥接的测试域版本 id（可选）"},
            "created_by": {"type": "string", "description": "创建人（默认= user_id）"},
        },
        "required": ["user_id", "project_id", "name"],
    },
    returns_schema={"type": "object"},
)
async def version_create_m(params: Mapping[str, Any]) -> dict[str, Any]:
    try:
        return await version_create(
            user_id=str(params["user_id"]),
            project_id=str(params["project_id"]),
            name=str(params["name"]),
            code=params.get("code"),
            status=str(params.get("status") or "active"),
            description=params.get("description"),
            test_version_id=params.get("test_version_id"),
            created_by=params.get("created_by"),
        )
    except (VersionError, ValueError, TypeError) as exc:
        raise _err(exc) from None


@register_method(
    "version.list",
    kind="read",
    description="列出版本（project_id/status 过滤；按创建倒序）。",
    params_schema={
        "type": "object",
        "properties": {
            "project_id": {"type": "string"},
            "status": {"type": "string", "enum": list(VERSION_STATUSES)},
            "limit": {"type": "integer", "description": "默认 200"},
        },
        "required": [],
    },
    returns_schema={"type": "object", "properties": {"items": {"type": "array"}}},
)
async def version_list_m(params: Mapping[str, Any]) -> dict[str, Any]:
    try:
        items = await list_versions(
            project_id=params.get("project_id"),
            status=params.get("status"),
            limit=int(params.get("limit", 200)),
        )
    except (VersionError, ValueError, TypeError) as exc:
        raise _err(exc) from None
    return {"items": items}


@register_method(
    "version.get",
    kind="read",
    description="取版本详情摘要（不含聚合资产；资产走 version.collect）。",
    params_schema={
        "type": "object",
        "properties": {"version_id": {"type": "string"}},
        "required": ["version_id"],
    },
    returns_schema={"type": "object"},
)
async def version_get_m(params: Mapping[str, Any]) -> dict[str, Any]:
    out = await version_get(str(params["version_id"]))
    if not out:
        raise MethodError(f"version 不存在：{params['version_id']!r}", code="not_found")
    return out


@register_method(
    "version.update",
    kind="write",
    description="更新版本（owner 制：只有 created_by == user_id 可改）。字段缺省不改。",
    params_schema={
        "type": "object",
        "properties": {
            "version_id": {"type": "string"},
            "user_id": {"type": "string", "description": "调用方 user id（必须是 owner）"},
            "name": {"type": "string"},
            "status": {"type": "string", "enum": list(VERSION_STATUSES)},
            "description": {"type": "string"},
        },
        "required": ["version_id", "user_id"],
    },
    returns_schema={"type": "object"},
)
async def version_update_m(params: Mapping[str, Any]) -> dict[str, Any]:
    try:
        return await version_update(
            str(params["version_id"]),
            user_id=str(params["user_id"]),
            name=params.get("name"),
            status=params.get("status"),
            description=params.get("description"),
        )
    except (VersionError, ValueError, TypeError) as exc:
        raise _err(exc) from None


@register_method(
    "version.default_for_project",
    kind="read",
    description="取项目的默认挂载版本（最新 active；无则最新 planning；无则 null）。新建任务/会话未给 version_id 时用。",
    params_schema={
        "type": "object",
        "properties": {"project_id": {"type": "string"}},
        "required": ["project_id"],
    },
    returns_schema={"type": "object"},
)
async def version_default_for_project(params: Mapping[str, Any]) -> dict[str, Any]:
    try:
        out = await default_version_for(str(params["project_id"]))
    except (VersionError, ValueError, TypeError) as exc:
        raise _err(exc) from None
    return out or {}


@register_method(
    "version.collect",
    kind="read",
    description="聚合版本下的全部活动（需求/用例/任务/会话/文档），只读投影——数据归属不动。用于版本详情页四 tab。",
    params_schema={
        "type": "object",
        "properties": {
            "version_id": {"type": "string"},
            "limit": {"type": "integer", "description": "各类资产上限（默认 200）"},
        },
        "required": ["version_id"],
    },
    returns_schema={"type": "object"},
)
async def version_collect_m(params: Mapping[str, Any]) -> dict[str, Any]:
    try:
        return await version_collect(str(params["version_id"]), limit=int(params.get("limit", 200)))
    except (VersionError, ValueError, TypeError) as exc:
        raise _err(exc) from None


@register_method(
    "version.link_doc",
    kind="write",
    description="版本 ↔ kb 文档关联边（需求 tab 用）。幂等：重复关联返回既有行。",
    params_schema={
        "type": "object",
        "properties": {
            "version_id": {"type": "string"},
            "doc_id": {"type": "string", "description": "kb 文档 id"},
            "kind": {"type": "string", "enum": list(DOC_LINK_KINDS), "description": "默认 requirement"},
            "created_by": {"type": "string", "description": "操作人 user id"},
        },
        "required": ["version_id", "doc_id", "created_by"],
    },
    returns_schema={"type": "object"},
)
async def version_link_doc_m(params: Mapping[str, Any]) -> dict[str, Any]:
    try:
        return await link_doc(
            version_id=str(params["version_id"]),
            doc_id=str(params["doc_id"]),
            kind=str(params.get("kind") or "requirement"),
            created_by=str(params["created_by"]),
        )
    except (VersionError, ValueError, TypeError) as exc:
        raise _err(exc) from None