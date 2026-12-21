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

from loguru import logger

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
    服务层归属校验拒绝——不静默用匿名身份。
    """
    import mcp_plugin_store

    token = current_request_token.get().strip()
    if not token:
        return None
    try:
        return await mcp_plugin_store.resolve_token_owner_user_id(token)
    except Exception:  # noqa: BLE001 — 身份解析失败不升级为 500，交给 service 层拒绝
        logger.exception("[platform-service] resolve_token_owner_user_id failed; caller not injected")
        return None


async def _invoke_with_caller(method: Method, args: dict[str, Any]) -> Any:
    """带 caller **强制覆盖**地调用一个注册方法（2026-11-20 安全修复）。

    各域 service 要求的归属字段名不一（``user_id`` / ``created_by`` /
    ``requester_id``）。旧实现「显式传的不覆盖」是越权根因：调用方（或被劫持的
    模型输出）显式传他人 user_id 即可冒充归属。现在改为——

    * token 能解析出身份：三个归属键**强制覆盖**为 token 身份（显式传值无效）；
    * token 解析不出身份：显式传的值原样放行（调用方自己担责），并记 warning
      日志；未传则不注入（显式缺参报错比静默匿名更诚实）。

    同时把身份放进 ``RequestIdentity`` 上下文，方法面 handler 经
    ``current_caller_id()`` 取可信身份（``methods.py`` 的密钥解析等 fail-closed
    逻辑依赖它）。

    只处理方法 ``params_schema`` 里声明过的归属键——盲目三键全塞会撞上方法自身
    的严参校验（``validate_params`` 拒绝未声明字段，2026-11-16 TASK-003 实证）。
    """
    caller = await _resolve_caller_user_id(args)
    schema = method.params_schema or {}
    properties = schema.get("properties") or {}
    if caller is not None:
        for key in ("user_id", "created_by", "requester_id"):
            if key in properties:
                if key in args and args[key] != caller:
                    logger.warning(
                        "[platform-service] {} 显式传 caller={} 被覆盖为 token 身份 {}（method={}）",
                        key, args[key], caller, method.name,
                    )
                args[key] = caller
    else:
        for key in ("user_id", "created_by", "requester_id"):
            if key in args:
                logger.warning(
                    "[platform-service] token 未解析出身份，保留调用方显式传的 {}={}（method={}）",
                    key, args[key], method.name,
                )
    from testing_platform.surface.methods import (
        RequestIdentity,
        call_method,
        set_request_identity,
        reset_request_identity,
    )

    token = set_request_identity(
        RequestIdentity(user_id=caller, is_admin=False, via_token=True) if caller else None
    )
    try:
        return await call_method(method.name, args)
    finally:
        reset_request_identity(token)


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
            params=_advertised_params(method.params_schema),
            kind=method.kind,
        )(_make_handler(method))


def _advertised_params(schema: Mapping[str, Any] | None) -> dict[str, Any]:
    """对外广告的 MCP inputSchema：服务端会自动注入的归属键不再标 required。

    ``_invoke_with_caller`` 在调用方身份可解析时替调用方补上必填归属键
    （``user_id`` / ``created_by`` / ``requester_id``）。但 agent 运行时的
    ``capability_call`` 会照**广告的** schema 先做本地缺参预检，schema 里若仍写
    required，模型在不知道 owner UUID 的情况下只能瞎填（实测填成 agent id "41"），
    预检直接拦下，永远到不了服务端的注入点——两层必须同口径（2026-11-16
    TASK-003：小队队长读不了任务、建不了子任务）。身份解析不出时服务端
    ``validate_params`` 仍会以「缺少必填参数」明确拒绝，不会静默匿名。
    """
    params = dict(schema or {"type": "object", "properties": {}})
    required = params.get("required")
    if isinstance(required, list):
        kept = [
            key for key in required
            if str(key) not in ("user_id", "created_by", "requester_id")
        ]
        if len(kept) != len(required):
            params["required"] = kept
    return params
