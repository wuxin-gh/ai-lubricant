"""渠道（供应商）域能力面方法 —— ``provider.*``。

注册机制同 ``kb/methods.py``：``@register_method`` 一处注册，MCP（``/mcp/provider/sse``）
单通道生效。薄包装层：业务全部复用 ``server/admin.py`` 的内部函数（读配置、写基础
配置、创建、删除、运行时加载/卸载），与 HTTP 管理端同一实现——不新写控制逻辑，
避免两条创建/删除路径漂移。

身份口径（见 ``mcp_identity``）：
- **全部方法仅管理身份**（平台级 principal / 平台 Agent / mc_users.role=admin）放行；
  渠道是网关全局配置（账号凭据、选路、计费），用户身份的渠道自助操作走网页
  （非管理员可建 owner=自己的渠道，不在 MCP 面暴露）。
- 审计：写操作经 admin._log_operation(token="") → 记 operator="system"；MCP 侧
  另有请求日志（session_id/subagent_id 归因）。

import 口径：``import admin`` 延迟到 handler 内执行——admin.py 顶层初始化很重，
方法模块被 surface/__init__ import 时绝不触碰（避免启动顺序耦合）。
"""
from __future__ import annotations

from typing import Any, Mapping

from testing_platform.surface.methods import (
    MethodError,
    register_method,
)

from .mcp_identity import forbid, resolve_caller


async def _require_admin() -> None:
    user, is_admin = await resolve_caller()
    if user is None and is_admin:
        return
    if user and is_admin:
        return
    forbid("渠道管理仅限管理身份的 MCP 调用方（平台级 principal / 平台 Agent / 管理员用户）")


def _admin():
    import admin  # noqa: PLC0415 — 延迟 import（见模块 docstring）

    return admin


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
        }.get(int(getattr(exc, "status_code", 0) or 0), "provider_error")
        return MethodError(str(getattr(exc, "detail", "") or exc), code=code)
    return MethodError(str(exc), code="provider_error")


async def _invoke(coro) -> Any:  # noqa: ANN001
    try:
        return await coro
    except Exception as exc:  # noqa: BLE001
        raise _http_err(exc) from exc


# ── read ─────────────────────────────────────────────────────────────────────


@register_method(
    "provider.list",
    kind="read",
    description="列出全部已持久化渠道（lite=true 精简条目：名称/备注/标签/启用/模型名列表；"
                "false 运行态摘要：账号计数/冻结计数/认证状态）。",
    params_schema={
        "type": "object",
        "properties": {"lite": {"type": "boolean", "description": "缺省 true"}},
    },
    returns_schema={"type": "object", "properties": {"items": {"type": "array"}}},
)
async def provider_list(params: Mapping[str, Any]) -> dict[str, Any]:
    await _require_admin()
    admin = _admin()
    provider_configs = await _invoke(admin.config.Config.get_providers())
    names = sorted(provider_configs.keys())
    models_map = admin._build_provider_models_map()
    if bool(params.get("lite", True)):
        items = [
            admin._provider_lite_response(name, provider_configs.get(name, {}), models_map.get(name, []))
            for name in names
        ]
    else:
        items = [
            admin._provider_summary_response(name, provider_configs.get(name, {}), models_map.get(name, []))
            for name in names
        ]
    return {"items": items}


@register_method(
    "provider.get",
    kind="read",
    description="读单个渠道的基础配置（不含账号列表/凭据；含代码渠道源码、协议行、运行时摘要）。",
    params_schema={
        "type": "object",
        "properties": {"name": {"type": "string", "description": "渠道名"}},
        "required": ["name"],
    },
    returns_schema={"type": "object"},
)
async def provider_get(params: Mapping[str, Any]) -> dict[str, Any]:
    await _require_admin()
    admin = _admin()
    name = str(params.get("name") or "").strip()
    cfg = await _invoke(admin._read_provider_base_config(name))
    if cfg is None:
        raise MethodError(f"渠道 {name} 不存在", code="not_found")
    return admin._provider_base_response(name, cfg)


@register_method(
    "provider.models",
    kind="read",
    description="读渠道的模型清单（provider_models 表全行，含倍率/上下文等列）。",
    params_schema={
        "type": "object",
        "properties": {"name": {"type": "string"}},
        "required": ["name"],
    },
    returns_schema={"type": "object", "properties": {"models": {"type": "array"}}},
)
async def provider_models(params: Mapping[str, Any]) -> dict[str, Any]:
    await _require_admin()
    admin = _admin()
    name = str(params.get("name") or "").strip()
    cfg = await _invoke(admin._read_provider_base_config(name))
    if cfg is None:
        raise MethodError(f"渠道 {name} 不存在", code="not_found")
    rows = await _invoke(admin.PostgresClient.list_provider_models(name))
    return {"provider": name, "models": rows}


# ── write ────────────────────────────────────────────────────────────────────


@register_method(
    "provider.create",
    kind="write",
    description="创建渠道（内置模板分支 builtin_type=xxx / 自定义分支）。覆盖：名称生成→配置归一→"
                "base_url 校验→整份落库→模型批量写→限流策略种子→运行时加载→审计→通知。",
    params_schema={
        "type": "object",
        "properties": {
            "data": {
                "type": "object",
                "description": "建渠道 payload（与 POST /admin/custom-providers 同形）："
                               "builtin_type（内置模板类型）或自定义渠道字段（name/base_url/models/…）",
            },
        },
        "required": ["data"],
    },
    returns_schema={"type": "object"},
)
async def provider_create(params: Mapping[str, Any]) -> dict[str, Any]:
    await _require_admin()
    admin = _admin()
    data = params.get("data")
    if not isinstance(data, dict):
        raise MethodError("data 必须是对象", code="invalid_params")
    result = await _invoke(admin._create_provider_from_config(
        data, token="", is_admin=True, user_id=None, log_action="create_provider_mcp",
    ))
    return result


@register_method(
    "provider.update",
    kind="write",
    description="窄更新渠道基础字段（remark/tags/base_url/website_url/icon/enabled/timeout/"
                "retry_count/rate_limit/billing_mode/price_remark），写后全量热重载运行时"
                "（不重建账号表；语义与管理端 PUT /providers/{name}/custom 一致的子集）。",
    params_schema={
        "type": "object",
        "properties": {
            "name": {"type": "string"},
            "fields": {
                "type": "object",
                "description": "要更新的字段 dict（只收白名单键；tags 为字符串数组）",
            },
        },
        "required": ["name", "fields"],
    },
    returns_schema={"type": "object"},
)
async def provider_update(params: Mapping[str, Any]) -> dict[str, Any]:
    await _require_admin()
    admin = _admin()
    name = str(params.get("name") or "").strip()
    fields = params.get("fields")
    if not isinstance(fields, dict):
        raise MethodError("fields 必须是对象", code="invalid_params")
    cfg = await _invoke(admin._read_provider_config(name))
    if not cfg:
        raise MethodError(f"渠道 {name} 不存在", code="not_found")

    allowed = (
        "remark", "tags", "base_url", "website_url", "icon", "enabled",
        "timeout", "retry_count", "rate_limit", "billing_mode", "price_remark",
    )
    changed: set[str] = set()
    for key in allowed:
        if key in fields:
            cfg[key] = fields[key]
            changed.add(key)
    if "tags" in changed:
        try:
            cfg["tags"] = admin._normalize_provider_tags(cfg.get("tags"), strict=True)
        except Exception as exc:  # noqa: BLE001
            raise _http_err(exc) from None
    if {"base_url"} & changed:
        admin._validate_provider_requires_base_url(name, cfg)
    await _invoke(admin._write_provider_base(name, cfg))
    # 窄写后全量热重载（重建运行池——正确性优先，MCP 更新频率低）。
    await _invoke(admin._load_provider_runtime(name, cfg))
    await _invoke(admin._log_operation("", "update_provider_mcp", "provider", name, None,
                                       {k: cfg.get(k) for k in changed}))
    return {"ok": True, "changed": sorted(changed)}


@register_method(
    "provider.delete",
    kind="write",
    description="删除渠道（不可恢复）：备份整份快照 → 清路由引用 → 清 API Key 过滤 → 删配置 →"
                "卸运行时 → 广播事件。与 HTTP DELETE /admin/providers/{name} 同一实现。",
    params_schema={
        "type": "object",
        "properties": {"name": {"type": "string"}},
        "required": ["name"],
    },
    returns_schema={"type": "object"},
)
async def provider_delete(params: Mapping[str, Any]) -> dict[str, Any]:
    await _require_admin()
    admin = _admin()
    name = str(params.get("name") or "").strip()
    cfg = await _invoke(admin._read_provider_config(name))
    if not cfg:
        raise MethodError(f"渠道 {name} 不存在", code="not_found")

    main_cfg = await _invoke(admin._read_json_async(admin.CONFIG_FILE))
    old_data = {
        "provider": cfg,
        "models": await admin.PostgresClient.list_provider_models(name),
        "model_routes": main_cfg.get("model_routes", {}),
        "model_groups": main_cfg.get("model_groups", {}),
    }
    admin._write_delete_backup("provider", name, old_data)
    routing_changed = admin._remove_provider_from_routing_config(main_cfg, name)
    if routing_changed:
        await _invoke(admin._write_json_async(admin.CONFIG_FILE, main_cfg))
    api_key_filters_changed = await admin.PostgresClient.remove_provider_from_api_key_filters(name)
    if api_key_filters_changed:
        await _invoke(admin.config.Config.refresh_api_keys_cache())
    await _invoke(admin.CONFIG_STORE.delete_provider_async(name))
    await _invoke(admin._publish_channel_event(name))
    await _invoke(admin._remove_provider_runtime(name))
    await _invoke(admin._log_operation("", "delete_provider_mcp", "provider", name, old_data, None))
    return {"ok": True}


@register_method(
    "provider.refresh_models",
    kind="write",
    description="触发一次渠道模型刷新（拉上游模型清单并更新本地模型行）。缺省=后台任务；"
                "await=true 时等待本轮刷新结果。",
    params_schema={
        "type": "object",
        "properties": {
            "name": {"type": "string"},
            "await_result": {"type": "boolean", "description": "缺省 false（fire-and-forget）"},
        },
        "required": ["name"],
    },
    returns_schema={"type": "object"},
)
async def provider_refresh_models(params: Mapping[str, Any]) -> dict[str, Any]:
    await _require_admin()
    admin = _admin()
    name = str(params.get("name") or "").strip()
    if not await _invoke(admin._ensure_provider_runtime(name)):
        raise MethodError(f"渠道 '{name}' 不存在", code="not_found")
    upstream = await _invoke(admin.ModelClientPool.fetch_provider_upstream_models(name))
    await _invoke(admin.ModelClientPool.refresh_models())
    await _invoke(admin._log_operation("", "refresh_provider_models", "provider", name, None, upstream))
    return {"ok": True, **(upstream if isinstance(upstream, dict) else {})}
