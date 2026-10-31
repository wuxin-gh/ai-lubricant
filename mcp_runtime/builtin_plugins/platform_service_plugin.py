"""平台业务域的通用 MCP 投影器 —— 一个函数喂 7 个内置服务。

测试域注册表（``testing_platform.surface.methods`` 的 ``default_method_registry()``）
是全部业务方法的**单一声明源**（read/write/execute kind + params_schema 齐全）。
本模块把它按域前缀投影成 MCP 工具：``reg.tool(tool_name, description, params, kind)(handler)``。

各域 adapter（squad_plugin / worktask_plugin / ...）只有一行::

    def register(reg: PluginRegistrar) -> None:
        project_domain(reg, ("squad.",))

要点：

* **工具名去域前缀** —— 服务名已表达模块边界（``/mcp/squad/sse`` 下叫 ``list``
  而不是 ``squad.list``），也让 MCP 工具名总长远离 64 字符上限。
* **handler 走 ``registry.invoke``** —— 复用入参校验（params_schema）与域异常归一
  （``_translate_error``），不在投影层重写一遍校验。
* **caller 注入** —— service 层按 ``user_id``/``created_by`` 归属校验；MCP 调用方
  没有 session，这里从请求 token 解析 owner user id，仅当调用方**没显式传**时注入
  （显式传的以调用方为准；服务层自己的归属校验照常把关）。
* **错误信封** —— ``MethodError`` 返回 ``{"isError": True, "content": [...],
  "structuredContent": {...}}``，网关透传 isError（sse_gateway 的 tools/call 分支），
  客户端拿到标准 MCP 错误而不是炸连接。
"""
from __future__ import annotations

import json
from typing import Any, Awaitable, Callable, Iterable, Mapping

from mcp_runtime.plugin_loader import PluginContext, PluginRegistrar, current_request_token
from testing_platform.surface.methods import (
    Method,
    MethodError,
    default_method_registry,
    to_jsonable,
)


def _error_result(exc: MethodError) -> dict[str, Any]:
    payload = exc.to_dict()
    text = json.dumps(payload, ensure_ascii=False)
    return {
        "isError": True,
        "content": [{"type": "text", "text": text}],
        "structuredContent": payload,
    }


async def _resolve_caller_user_id(args: Mapping[str, Any]) -> str | None:
    """请求 token → owner user id（外部/agent 调用方的身份）。

    解析不出（session builtin / resource token / 主体无 owner）→ None：caller 由
    调用方在参数里显式给，否则由 service 层的归属校验拒绝——不静默用匿名身份。
    """
    import mcp_plugin_store

    token = current_request_token.get().strip()
    if not token:
        return None
    try:
        return await mcp_plugin_store.resolve_token_owner_user_id(token)
    except Exception:  # noqa: BLE001 — 身份解析失败不升级为 500，交给 service 层拒绝
        return None


async def _invoke_with_caller(method: Method, args: dict[str, Any]) -> Any:
    """带 caller 注入地调用一个注册方法。

    各域 service 要求的归属字段名不一（``user_id`` / ``created_by`` / ``requester_id``），
    统一在「调用方未显式传」时注入 caller 值；解析不出就不注入（显式缺参报错比
    静默匿名更诚实）。
    """
    caller = await _resolve_caller_user_id(args)
    if caller is not None:
        for key in ("user_id", "created_by", "requester_id"):
            if key not in args:
                args.setdefault(key, caller)
    from testing_platform.surface.methods import call_method

    return await call_method(method.name, args)


def project_domain(
    reg: PluginRegistrar,
    prefixes: str | Iterable[str],
    *,
    exclude: Iterable[str] = (),
    strip_prefix: bool = True,
    allow: Iterable[str] | None = None,
) -> None:
    """把注册表里匹配前缀的方法投影成本服务的 MCP 工具。

    :param prefixes: 域前缀（如 ``("bug.",)`` 或 ``"squad."``）。
    :param exclude: 显式排除的方法全名（多服务共享同一注册表时防重叠）。
    :param strip_prefix: 单域服务为 True（squad.list → list）；聚合的 testing 服务
        必须为 False，保留 case.create/project.create 的完整名避免撞成两个 create。
    :param allow: 方法全名**白名单**；给定时只投影清单内的方法（对外 agent 面按
        「agent 干活的动词」收口——UI 操作/配置/审计/派生关联不进 MCP）。
        白名单与 prefixes 同时生效（交集），防止白名单笔误漏出域外方法。
    """
    if isinstance(prefixes, str):
        prefixes = (prefixes,)
    exclude_set = frozenset(exclude)
    allow_set = frozenset(allow) if allow is not None else None
    registry = default_method_registry()

    for method in registry.all():
        if not any(method.name.startswith(p) for p in prefixes):
            continue
        if method.name in exclude_set:
            continue
        if allow_set is not None and method.name not in allow_set:
            continue
        tool_name = (
            method.name.split(".", 1)[1]
            if strip_prefix and "." in method.name
            else method.name
        )

        def _make_handler(m: Method) -> Callable[[dict, PluginContext], Awaitable[Any]]:
            async def _handler(args: dict, ctx: PluginContext) -> Any:
                try:
                    raw = await _invoke_with_caller(m, dict(args or {}))
                except MethodError as exc:
                    return _error_result(exc)
                return to_jsonable(raw)

            return _handler

        reg.tool(
            tool_name,
            description=method.description or method.name,
            params=method.params_schema or {"type": "object", "properties": {}},
            kind=method.kind,
        )(_make_handler(method))
