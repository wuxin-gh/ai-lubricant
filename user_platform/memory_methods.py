"""记忆域能力面方法 —— ``memory.*``。

注册机制同 ``kb/methods.py``：一个 ``@register_method`` 装饰器同时生效于 HTTP
（``POST /api/v1/testing/methods/memory.propose``）与 MCP（``tools/list`` /
``tools/call``）。由 ``testing_platform/surface/__init__.py`` import 即注册。

方法面（薄包装，业务全在 ``user_platform/memory_service.py``）：

* ``memory.propose``（write）—— 沉淀一条候选记忆，evidence 必填。
  scope 由调用上下文注入：params 缺 ``scope_id`` 时从调用方所属 agent 行
  （agents → 环境 → project_id）反查，agent 不能越自己的项目。
* ``memory.search``（read）—— 按需检索某作用域的 confirmed 条目。
* ``memory.index``（read）—— 常驻索引渲染源（confirmed fact 标题行，给 prompt
  组装器/前端用）。

身份口径：``proposed_by`` 优先取注入的 ``caller``（平台内部调用方），否则按
``agent:<agent_id>`` 记名；owner 自提判定按 ``agents.mcp_user_id`` 所属小队
leader 粗匹配，匹配不上宁可多一道预筛（错杀不越权）。
"""
from __future__ import annotations

from typing import Any, Mapping

from testing_platform.surface.methods import MethodError, MethodParamError, register_method

from . import memory_service
from .models_memory import MEMORY_CLASSES, MEMORY_SCOPES

_PARAMS_SCOPE = {
    "scope_type": {"type": "string", "enum": list(MEMORY_SCOPES),
                   "description": "作用域：project（L2 项目共享）/ squad（L1 小队）"},
    "scope_id": {"type": "string", "description":
                 "作用域 id（项目/小队 UUID）。缺省=调用方所属 agent 的项目（服务端反查，越权拒绝）。"},
}


async def _agent_id_from_token() -> int | None:
    """请求 token → agent id（仅 agent 身份令牌）；否则 None。"""
    try:
        from mcp_runtime.plugin_loader import current_request_token

        token = current_request_token.get().strip()
    except Exception:  # noqa: BLE001
        return None
    if not token:
        return None
    try:
        import builtin_tool_store

        resolved = await builtin_tool_store.resolve_token(token) or {}
    except Exception:  # noqa: BLE001 — 解析失败按无身份
        return None
    meta = resolved.get("token") or {}
    if resolved.get("kind") == "identity" and meta.get("target_type") == "agent":
        raw = str(meta.get("target_id") or "")
        return int(raw) if raw.isdigit() else None
    return None


async def _scope_project_id(scope_type: str, scope_id: str) -> str | None:
    """scope → 所属项目 id（squad 作用域反查小队归属；project 作用域即自身）。"""
    if scope_type == "project":
        return scope_id or None
    if scope_type == "squad":
        try:
            from .models_squad import Squad

            row = await Squad.get_or_none(id=scope_id)
            return str(row.project_id) if row else None
        except Exception:  # noqa: BLE001
            return None
    return None


async def _scope_in_project(scope_type: str, scope_id: str, project_id: str) -> bool:
    """scope 是否落在给定项目内。"""
    scope_proj = await _scope_project_id(scope_type, scope_id)
    return bool(scope_proj) and scope_proj == str(project_id)


async def _ensure_explicit_scope_allowed(
    params: Mapping[str, Any], scope_type: str, scope_id: str,
) -> None:
    """显式 scope 的越权闸门。

    * agent/MCP 身份（params.agent_id 或 agent 身份令牌）→ 显式 scope 必须落在
      该 agent 所属项目内，越界抛 forbidden；
    * 登录用户/平台身份 → 校验其对 scope 所属项目有任一角色；
    * 无任何身份（HTTP 直调 / 平台内部通道）→ 维持直通（内部写入能力）。
    """
    from .mcp_identity import resolve_caller

    agent_id = params.get("agent_id")
    if agent_id is None or str(agent_id).strip() == "":
        agent_id = await _agent_id_from_token()
    user_id, is_admin = await resolve_caller()

    if agent_id is None and user_id is None and not is_admin:
        return  # 无身份 → 平台内部通道直通
    if agent_id is not None:
        proj = await _project_for_agent(int(agent_id))
        if proj is None:
            raise MethodError("agent 反查不到所属项目，拒绝显式 scope", code="forbidden")
        if not await _scope_in_project(scope_type, scope_id, str(proj)):
            raise MethodError("显式 scope 越出调用方所属项目", code="forbidden")
        return
    scope_proj = await _scope_project_id(scope_type, scope_id)
    if scope_proj is None:
        raise MethodError("显式 scope 解析不出所属项目", code="forbidden")
    from . import service_squad

    role = await service_squad._project_role(scope_proj, user_id)
    if role is None:
        raise MethodError("显式 scope 越出调用方可访问的项目", code="forbidden")


async def _resolve_scope(params: Mapping[str, Any]) -> tuple[str, str, bool]:
    """返回 (scope_type, scope_id, is_owner)。

    params 给了 scope 就走越权闸门（agent 只能落自己项目、用户只能落可访问项目）；
    没给则从 ``agent_id`` 反查其项目。owner 自提判定：agent 是该项目下任一小队
    的 leader → True（跳过预筛，直接 pending_human）。
    """
    scope_type = str(params.get("scope_type") or "").strip().lower()
    scope_id = str(params.get("scope_id") or "").strip()
    if scope_type and scope_id:
        if scope_type not in MEMORY_SCOPES:
            raise MethodParamError(f"scope_type 必须是 {MEMORY_SCOPES} 之一")
        await _ensure_explicit_scope_allowed(params, scope_type, scope_id)
        return scope_type, scope_id, False

    agent_id = params.get("agent_id")
    if agent_id is None or str(agent_id).strip() == "":
        raise MethodParamError("缺 scope_type/scope_id 时必须给 agent_id（由注入的调用上下文提供）")
    resolved = await _project_for_agent(int(agent_id))
    if resolved is None:
        raise MethodParamError(f"agent {agent_id} 反查不到所属项目，无法确定记忆作用域")
    st, sid = "project", resolved
    is_owner = await _is_project_squad_leader(int(agent_id), sid)
    return st, sid, is_owner


async def _project_for_agent(agent_id: int) -> str | None:
    """agent → 所属项目。唯一反查路径在 ``memory_service.project_for_agent``
    （agent 侧与能力面共用，避免两处实现漂移）。"""
    return await memory_service.project_for_agent(int(agent_id))


async def _is_project_squad_leader(agent_id: int, project_id: str) -> bool:
    try:
        from .models_squad import Squad

        return await Squad.filter(project_id=project_id, leader_agent_id=agent_id).exists()
    except Exception:  # noqa: BLE001 — 判定失败按非 owner（宁可多一道预筛）
        return False


@register_method(
    "memory.propose",
    kind="write",
    description="沉淀一条候选记忆（agent 提出，evidence 必填）。scope 缺省=你所属项目。"
                "只有被工具结果验证过的经验才能提；只对「我」有用的作业习惯不要提。",
    params_schema={
        "type": "object",
        "properties": {
            **_PARAMS_SCOPE,
            "class": {"type": "string", "enum": list(MEMORY_CLASSES),
                      "description": "fact=世界是什么样（一行）；procedure=该怎么做（步骤）"},
            "title": {"type": "string", "description": "一行标题（常驻索引的键）"},
            "content": {"type": "string", "description": "正文：fact 一段；procedure 带步骤"},
            "evidence": {"type": "object", "description":
                         "验证它的工具结果引用，如 {\"task\": \"...\", \"tool\": \"code_run\", \"note\": \"...\"}。必填。"},
            "source_ref": {"type": "object", "description": "产生它的任务/对话（溯源）"},
            "ref_doc": {"type": "string", "description": "可选：指回 wiki 文档/issue 的 UUID"},
            "agent_id": {"type": "integer", "description": "提出方 agent（proposed_by 缺省时用它）"},
            "caller": {"type": "string", "description": "提出者身份 agent:<id> | user:<id>（平台内部注入）"},
        },
        "required": ["class", "title", "evidence"],
    },
    returns_schema={"type": "object", "properties": {"memory": {"type": "object"}}},
)
async def memory_propose(params: Mapping[str, Any]) -> dict:
    memory_class = str(params.get("class") or "").strip().lower()
    if memory_class not in MEMORY_CLASSES:
        raise MethodParamError(f"class 必须是 {MEMORY_CLASSES} 之一")
    scope_type, scope_id, is_owner = await _resolve_scope(params)

    proposed_by = str(params.get("caller") or "").strip()
    if not proposed_by:
        agent_id = params.get("agent_id")
        if agent_id is None or str(agent_id).strip() == "":
            raise MethodParamError("caller 与 agent_id 至少给一个（proposed_by 落不到人/agent）")
        proposed_by = f"agent:{int(agent_id)}"

    row = await memory_service.propose(
        scope_type=scope_type,
        scope_id=scope_id,
        memory_class=memory_class,
        title=str(params.get("title") or ""),
        content=str(params.get("content") or ""),
        evidence=params.get("evidence"),
        source_ref=params.get("source_ref") or {},
        ref_doc=params.get("ref_doc"),
        proposed_by=proposed_by,
        proposed_task_id=params.get("proposed_task_id"),
        proposed_is_owner=is_owner,
    )
    return {"memory": row}


@register_method(
    "memory.search",
    kind="read",
    description="按需检索记忆（confirmed 条目）。记忆≠知识库：原子事实/流程在记忆，长文档去 kb.search。",
    params_schema={
        "type": "object",
        "properties": {
            **_PARAMS_SCOPE,
            "q": {"type": "string", "description": "关键词（title/content 子串匹配，大小写不敏感）"},
            "class": {"type": "string", "enum": list(MEMORY_CLASSES), "description": "可选形态过滤"},
            "top_k": {"type": "integer", "description": f"返回条数（默认 {memory_service.DEFAULT_SEARCH_TOP_K}）"},
        },
    },
    returns_schema={"type": "object", "properties": {"items": {"type": "array"}}},
)
async def memory_search(params: Mapping[str, Any]) -> dict:
    scope_type, scope_id, _ = await _resolve_scope(params)
    items = await memory_service.search(
        scope_type=scope_type,
        scope_id=scope_id,
        q=str(params.get("q") or ""),
        memory_class=params.get("class"),
        top_k=int(params.get("top_k") or memory_service.DEFAULT_SEARCH_TOP_K),
    )
    return {"items": items}


@register_method(
    "memory.index",
    kind="read",
    description="常驻索引渲染源：某作用域 confirmed fact 的标题行（给 prompt 组装器/管理面）。",
    params_schema={
        "type": "object",
        "properties": {
            **_PARAMS_SCOPE,
            "limit": {"type": "integer", "description": "条数上限（默认 200）"},
        },
        "required": ["scope_type", "scope_id"],
    },
    returns_schema={"type": "object", "properties": {"items": {"type": "array"}}},
)
async def memory_index(params: Mapping[str, Any]) -> dict:
    scope_type = str(params.get("scope_type") or "").strip().lower()
    if scope_type not in MEMORY_SCOPES:
        raise MethodParamError(f"scope_type 必须是 {MEMORY_SCOPES} 之一")
    scope_id = str(params.get("scope_id") or "").strip()
    if not scope_id:
        raise MethodParamError("scope_id 必填")
    await _ensure_explicit_scope_allowed(params, scope_type, scope_id)
    rows = await memory_service.index_rows(scope_type, params.get("scope_id"),
                                           limit=int(params.get("limit") or 200))
    return {"items": [{"title": r["title"], "id": r["id"], "use_count": r["use_count"]} for r in rows]}
