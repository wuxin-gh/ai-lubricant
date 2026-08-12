from __future__ import annotations

import asyncio
import json
import traceback
import uuid
from typing import Any, Literal, TYPE_CHECKING

from fastapi import APIRouter, HTTPException, Depends, Header
from fastapi.responses import StreamingResponse
from loguru import logger
from pydantic import BaseModel, Field

from agent.config import AgentConfig
from agent.memory import MemorySystem
from agent.tools import ToolContext, ToolRegistry
from agent import conversation_store

if TYPE_CHECKING:
    from agent.agent_main import GenericAgent


router = APIRouter(prefix="/agent", tags=["agent"])


# ── 调用者鉴权 ────────────────────────────────────────────────────────
# 一套 /agent/* 接口同时服务两类调用者：
#   - C 端用户（monkeycode session cookie）：get_agent_caller 返回其 user_id(str)，
#     数据按 user_id 隔离（只看/管自己的 + 平台公共 Agent）。
#   - 管理员（/admin/login 换取的 Bearer token）：返回 None，不过滤，保持旧行为。
# 两者都拿不到 → 401。

async def _resolve_user_from_session() -> str | None:
    """从 monkeycode C 端 session cookie 解析当前用户 id；无则 None。"""
    try:
        from admin import _current_user_cookie
        from monkeycode_compat.session import session_store, USER_SESSION_COOKIE
        cookie = _current_user_cookie.get(None)
        if not cookie:
            return None
        data = await session_store.get(USER_SESSION_COOKIE, cookie)
        return data.uid if data and data.uid else None
    except Exception:
        return None


async def _is_valid_admin(authorization: str | None) -> bool:
    """校验应急管理员 Bearer token（复用 admin session 存储）。"""
    if not authorization or not authorization.startswith("Bearer "):
        return False
    try:
        import time
        from admin import _get_admin_session
        session = await _get_admin_session(authorization[7:])
        return bool(session and time.time() < session["expires_at"])
    except Exception:
        return False


async def get_agent_caller(authorization: str | None = Header(None)) -> str | None:
    """返回 user_id(str)=用户模式；None=管理员模式。两者皆无 → 401。"""
    uid = await _resolve_user_from_session()
    if uid:
        return uid
    if await _is_valid_admin(authorization):
        return None
    raise HTTPException(status_code=401, detail="未登录")


def _require_ch() -> None:
    """对话存储依赖 ClickHouse；未启用 -> 503 明确错误，不进 handler 抛 500。"""
    if not conversation_store.is_ready():
        raise HTTPException(
            status_code=503,
            detail="ClickHouse 未启用，Agent/聊天对话存储不可用",
        )

TaskStatus = Literal["queued", "running", "completed", "failed", "aborted"]


class AgentTaskRequest(BaseModel):
    prompt: str = Field(..., min_length=1)
    api_key: str | None = None
    model: str | None = None
    max_turns: int | None = Field(default=None, ge=1)
    workspace_root: str | None = None
    allowed_roots: list[str] | None = None
    denied_patterns: list[str] | None = None
    system_prompt: str = ""


class AgentTaskResponse(BaseModel):
    task_id: str
    status: TaskStatus
    result: list[dict[str, Any]] | None = None
    error: str | None = None


class AgentStatusResponse(BaseModel):
    tasks: dict[str, int]


class ToolsSchemaResponse(BaseModel):
    tools: list[dict[str, Any]]


class SkillsResponse(BaseModel):
    skills: list[dict[str, Any]]


class MemoryResponse(BaseModel):
    l1_insights: list[dict[str, Any]]
    l2_facts: list[dict[str, Any]]
    l4_archive: list[dict[str, Any]]


_TASKS: dict[str, AgentTaskResponse] = {}
_TASK_HANDLES: dict[str, asyncio.Task] = {}
_AGENT_CONFIG = AgentConfig()


def _build_tool_registry() -> ToolRegistry:
    try:
        return ToolRegistry(ToolContext(AgentConfig()))
    except (AttributeError, NameError):
        class Phase1ToolRegistry(ToolRegistry):
            def _register_phase2(self) -> None:
                return None

        return Phase1ToolRegistry(ToolContext(AgentConfig()))


@router.post("/task", response_model=AgentTaskResponse)
async def create_task(request: AgentTaskRequest) -> AgentTaskResponse:
    task_id = uuid.uuid4().hex
    task_state = AgentTaskResponse(task_id=task_id, status="queued")
    _TASKS[task_id] = task_state
    _TASK_HANDLES[task_id] = asyncio.create_task(_run_agent_task(task_id, request))
    return task_state


@router.get("/task/{task_id}", response_model=AgentTaskResponse)
async def get_task(task_id: str) -> AgentTaskResponse:
    task_state = _TASKS.get(task_id)
    if task_state is None:
        raise HTTPException(status_code=404, detail="task not found")
    return task_state


@router.post("/task/{task_id}/abort", response_model=AgentTaskResponse)
async def abort_task(task_id: str) -> AgentTaskResponse:
    task_state = _TASKS.get(task_id)
    if task_state is None:
        raise HTTPException(status_code=404, detail="task not found")

    handle = _TASK_HANDLES.get(task_id)
    if handle is not None and not handle.done():
        handle.cancel()

    if task_state.status in {"queued", "running"}:
        task_state.status = "aborted"
        task_state.result = None
        task_state.error = "task aborted"
    return task_state


@router.get("/status", response_model=AgentStatusResponse)
async def get_status() -> AgentStatusResponse:
    counts = {status: 0 for status in ("queued", "running", "completed", "failed", "aborted")}
    for task in _TASKS.values():
        counts[task.status] += 1
    counts["total"] = len(_TASKS)
    counts["active"] = counts["queued"] + counts["running"]
    ordered = {
        "total": counts["total"],
        "queued": counts["queued"],
        "running": counts["running"],
        "active": counts["active"],
        "completed": counts["completed"],
        "failed": counts["failed"],
        "aborted": counts["aborted"],
    }
    return AgentStatusResponse(tasks=ordered)


@router.get("/tools/schema", response_model=ToolsSchemaResponse)
async def get_tools_schema() -> ToolsSchemaResponse:
    return ToolsSchemaResponse(tools=_build_tool_registry().get_schema())


@router.get("/skills", response_model=SkillsResponse)
async def get_skills(category: str | None = None, limit: int = 100) -> SkillsResponse:
    skills = await MemorySystem().list_skills(category=category, limit=limit)
    return SkillsResponse(skills=skills)


@router.get("/memory", response_model=MemoryResponse)
async def get_memory(limit: int = 50) -> MemoryResponse:
    memory = MemorySystem()
    l1_insights, l2_facts, l4_archive = await asyncio.gather(
        memory.get_l1_insights(limit=limit),
        memory.get_l2_facts(limit=limit),
        memory.get_l4_archive(limit=min(limit, 50)),
    )
    return MemoryResponse(
        l1_insights=l1_insights,
        l2_facts=l2_facts,
        l4_archive=l4_archive,
    )


@router.get("/config")
async def get_config() -> dict[str, Any]:
    return _AGENT_CONFIG.to_dict()


@router.post("/config")
async def update_config(config_update: dict[str, Any]) -> dict[str, Any]:
    global _AGENT_CONFIG
    merged = _AGENT_CONFIG.to_dict()
    merged.update(config_update)
    _AGENT_CONFIG = AgentConfig.from_dict(merged)
    return _AGENT_CONFIG.to_dict()


# ---------------------------------------------------------------------------
# Agent CRUD endpoints
# ---------------------------------------------------------------------------

class CreateAgentRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=100)
    display_name: str | None = None
    description: str = ""
    system_prompt: str = ""
    max_turns: int = 80
    enabled: bool = True
    memory_enabled: bool = True
    skill_auto_learn: bool = True
    scheduler_enabled: bool = False
    mcp_servers: list[dict[str, Any]] = []
    workspace_root: str = "agent/workspace"
    allowed_roots: list[str] = ["agent/workspace", "agent/temp"]
    denied_patterns: list[str] = ["/etc/", "/var/", ".env", ".git/", "node_modules/"]
    guardian_enabled: bool = False
    guardian_interval: int = 300
    autonomous_enabled: bool = False
    thinking_enabled: bool = False
    reasoning_effort: str = ""
    # 网关秘钥绑定：agent LLM 走网关 dispatch_entry（计费/限流/归属闭环）。
    # 主 Agent 必须选（网关 api_keys.id + 模型名）；子 Agent 可空（跟随主）。
    main_api_key_id: int | None = None
    main_model: str = ""
    subagent_api_key_id: int | None = None
    subagent_model: str = ""
    mcp_user_id: int | None = None


class UpdateAgentRequest(BaseModel):
    display_name: str | None = None
    description: str | None = None
    system_prompt: str | None = None
    max_turns: int | None = None
    enabled: bool | None = None
    memory_enabled: bool | None = None
    skill_auto_learn: bool | None = None
    scheduler_enabled: bool | None = None
    mcp_servers: list[dict[str, Any]] | None = None
    workspace_root: str | None = None
    allowed_roots: list[str] | None = None
    denied_patterns: list[str] | None = None
    guardian_enabled: bool | None = None
    guardian_interval: int | None = None
    autonomous_enabled: bool | None = None
    thinking_enabled: bool | None = None
    reasoning_effort: str | None = None
    main_api_key_id: int | None = None
    main_model: str | None = None
    subagent_api_key_id: int | None = None
    subagent_model: str | None = None
    mcp_user_id: int | None = None


async def _validate_agent_gateway_key(api_key_id: int, caller: str | None) -> None:
    """校验 api_key_id 对该 Agent owner 可用（自有/分组系统 key）；不可用 → 抛 HTTP。

    复用聊天发送链路的解析器：个人 Agent（caller=用户）只能绑自己名下或所在分组
    授权的网关 key；平台 Agent（caller=None，管理员建）走全量查找。绑定不可用的 key
    会让 Agent 运行时报错，故在写库前就挡掉。
    """
    await _resolve_caller_api_key(api_key_id, caller)


@router.post("/agents")
async def create_agent(request: CreateAgentRequest, caller: str | None = Depends(get_agent_caller)) -> dict:
    from db import PostgresClient
    if not PostgresClient.pool:
        raise HTTPException(503, "Database not available")
    # 主 Agent 必须绑定可用网关 key + 模型（LLM 走网关，形成计费/限流/归属闭环）。
    if not request.main_api_key_id:
        raise HTTPException(400, "请选择主 Agent 的网关 API Key")
    if not (request.main_model or "").strip():
        raise HTTPException(400, "请选择主 Agent 的模型")
    await _validate_agent_gateway_key(request.main_api_key_id, caller)
    if request.subagent_api_key_id:
        await _validate_agent_gateway_key(request.subagent_api_key_id, caller)
    # 旧列 api_key/model NOT NULL：写空串 / 主模型名以满足约束，新链路只读 *_api_key_id/*_model。
    # caller=用户 → 归属自己；caller=None（管理员）→ user_id NULL（平台 Agent，所有用户可见）
    async with PostgresClient.pool.acquire() as conn:
        try:
            row = await conn.fetchrow(
                """
                INSERT INTO agents(
                    name, display_name, description, api_key, model, system_prompt, max_turns,
                    enabled, memory_enabled, skill_auto_learn, scheduler_enabled, mcp_servers,
                    workspace_root, allowed_roots, denied_patterns,
                    guardian_enabled, guardian_interval, autonomous_enabled,
                    thinking_enabled, reasoning_effort, mcp_user_id, user_id,
                    main_api_key_id, main_model, subagent_api_key_id, subagent_model
                ) VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12::jsonb,$13,$14,$15,$16,$17,$18,$19,$20,$21,$22,$23,$24,$25,$26)
                RETURNING *
                """,
                request.name, request.display_name or request.name, request.description,
                "", request.main_model, request.system_prompt, request.max_turns,
                request.enabled, request.memory_enabled, request.skill_auto_learn,
                request.scheduler_enabled, json.dumps(request.mcp_servers, ensure_ascii=False),
                request.workspace_root, request.allowed_roots, request.denied_patterns,
                request.guardian_enabled, request.guardian_interval, request.autonomous_enabled,
                request.thinking_enabled, request.reasoning_effort,
                request.mcp_user_id, caller,
                request.main_api_key_id, request.main_model,
                request.subagent_api_key_id, request.subagent_model or "",
            )
        except Exception as e:
            raise HTTPException(500, str(e))
    agent_id = row["id"]
    result = await _agent_row_to_dict(row)
    # 为 agent 签发一个身份 token，作为其启动时连内部 MCP runtime 的环境变量。
    # 明文只此一次返回（token 表只存哈希）；失败不阻断建 agent。
    try:
        import builtin_tool_store
        _token_row, mcp_token = await builtin_tool_store.issue_token(
            "agent", str(agent_id), display_token=False,
        )
        result["mcp_token"] = mcp_token
    except Exception as exc:  # noqa: BLE001
        logger.warning("[mcp] issue agent token failed agent=%s: %s", agent_id, exc)
    return result


@router.get("/agents")
async def list_agents(caller: str | None = Depends(get_agent_caller)) -> list[dict]:
    from db import PostgresClient
    if not PostgresClient.pool:
        return []
    # caller=None（管理员）看全部；caller=用户 只看自己创建的 Agent（Agent 属于个人）
    rows = await PostgresClient.list_agents_for_caller(caller)
    return [await _agent_row_to_dict(row) for row in rows]


@router.get("/agents/{agent_id}")
async def get_agent(agent_id: int, caller: str | None = Depends(get_agent_caller)) -> dict:
    from db import PostgresClient
    if not PostgresClient.pool:
        raise HTTPException(503, "Database not available")
    async with PostgresClient.pool.acquire() as conn:
        row = await conn.fetchrow("SELECT * FROM agents WHERE id=$1", agent_id)
    if not row:
        raise HTTPException(404, f"Agent {agent_id} not found")
    # 可见性：用户能看平台 Agent（user_id IS NULL，管理员建，公共可用）+ 自己创建的；
    # 看不到别人的私有 Agent。改/删权限另在 update/delete 里按 owner 校验（平台 Agent 用户不可改）。
    if caller is not None:
        owner = row["user_id"]
        if owner is not None and str(owner) != str(caller):
            raise HTTPException(404, f"Agent {agent_id} not found")
    result = await _agent_row_to_dict(row)
    # Add stats
    async with PostgresClient.pool.acquire() as conn:
        result["stats"] = {
            "conversations": await conn.fetchval(
                "SELECT COUNT(*) FROM agent_conversations WHERE agent_id=$1", agent_id
            ) or 0,
            "insights": await conn.fetchval(
                "SELECT COUNT(*) FROM agent_insight_index WHERE agent_id=$1", agent_id
            ) or 0,
            "facts": await conn.fetchval(
                "SELECT COUNT(*) FROM agent_global_facts WHERE agent_id=$1", agent_id
            ) or 0,
            "skills": await conn.fetchval(
                "SELECT COUNT(*) FROM agent_skills WHERE agent_id=$1", agent_id
            ) or 0,
            "scheduled_tasks": await conn.fetchval(
                "SELECT COUNT(*) FROM agent_scheduled_tasks WHERE agent_id=$1", agent_id
            ) or 0,
        }
    return result


@router.patch("/agents/{agent_id}")
async def update_agent(agent_id: int, request: UpdateAgentRequest, caller: str | None = Depends(get_agent_caller)) -> dict:
    from db import PostgresClient
    if not PostgresClient.pool:
        raise HTTPException(503, "Database not available")

    # 编辑权限：用户可改自己创建的 Agent 与平台 Agent（user_id IS NULL，公共可配置）；
    # 不能改别的用户的私有 Agent。删除权限在 delete_agent 里另行收紧（平台 Agent 不可删）。
    if caller is not None:
        owned = await PostgresClient.get_agent_owned(caller, agent_id)
        if owned is None:
            # 非本人创建：再确认是否平台 Agent（user_id IS NULL），是则允许编辑。
            platform = await PostgresClient.get_agent(agent_id)
            if not platform or platform.get("user_id") is not None:
                raise HTTPException(404, f"Agent {agent_id} not found")

    # Build dynamic SET clause from non-None fields
    updates = []
    params: list[Any] = [agent_id]
    param_idx = 2

    # 网关秘钥绑定：显式出现在请求里才更新。写库前校验 key 对该 Agent owner 可用。
    # owner=None 表示平台 Agent（走管理员全量查找）；否则用其 owner 校验归属。
    owner = None if caller is None else caller
    if request.main_api_key_id is not None:
        await _validate_agent_gateway_key(request.main_api_key_id, owner)
    if request.subagent_api_key_id is not None:
        await _validate_agent_gateway_key(request.subagent_api_key_id, owner)

    field_map = {
        "display_name": str, "description": str,
        "system_prompt": str, "max_turns": int, "enabled": bool, "memory_enabled": bool,
        "skill_auto_learn": bool, "scheduler_enabled": bool, "workspace_root": str,
        "allowed_roots": list, "denied_patterns": list, "guardian_enabled": bool,
        "guardian_interval": int, "autonomous_enabled": bool,
        "thinking_enabled": bool, "reasoning_effort": str,
        "main_model": str, "subagent_model": str,
    }
    for field_name, field_type in field_map.items():
        value = getattr(request, field_name, None)
        if value is not None:
            updates.append(f"{field_name}=${param_idx}")
            params.append(value)
            param_idx += 1

    # 网关 key id：显式出现在请求里才更新（允许传 null 解绑，子 Agent 回退到跟随主）。
    for key_field in ("main_api_key_id", "subagent_api_key_id"):
        if key_field in request.model_fields_set:
            updates.append(f"{key_field}=${param_idx}")
            params.append(getattr(request, key_field))
            param_idx += 1

    # mcp_servers needs JSON serialization
    if request.mcp_servers is not None:
        updates.append(f"mcp_servers=${param_idx}::jsonb")
        params.append(json.dumps(request.mcp_servers, ensure_ascii=False))
        param_idx += 1

    # mcp_user_id：显式出现在请求里才更新（允许传 null 解绑）。
    if "mcp_user_id" in request.model_fields_set:
        updates.append(f"mcp_user_id=${param_idx}")
        params.append(request.mcp_user_id)
        param_idx += 1

    if not updates:
        raise HTTPException(400, "No fields to update")

    updates.append("updated_at=now()")
    set_clause = ", ".join(updates)
    async with PostgresClient.pool.acquire() as conn:
        row = await conn.fetchrow(
            f"UPDATE agents SET {set_clause} WHERE id=$1 RETURNING *", *params
        )
    if not row:
        raise HTTPException(404, f"Agent {agent_id} not found")
    return await _agent_row_to_dict(row)


@router.delete("/agents/{agent_id}")
async def delete_agent(agent_id: int, caller: str | None = Depends(get_agent_caller)) -> dict:
    from db import PostgresClient
    if not PostgresClient.pool:
        raise HTTPException(503, "Database not available")
    # 用户模式：只能删自己创建的 Agent。
    if caller is not None:
        if await PostgresClient.get_agent_owned(caller, agent_id) is None:
            raise HTTPException(404, f"Agent {agent_id} not found")
    elif agent_id == 1:
        # 管理员模式保留旧行为：禁删默认 Agent。
        raise HTTPException(400, "Cannot delete the default agent")
    async with PostgresClient.pool.acquire() as conn:
        result = await conn.execute("DELETE FROM agents WHERE id=$1", agent_id)
    if result.endswith("0"):
        raise HTTPException(404, f"Agent {agent_id} not found")
    return {"ok": True, "msg": f"Agent {agent_id} deleted"}


@router.post("/agents/{agent_id}/toggle")
async def toggle_agent(agent_id: int, caller: str | None = Depends(get_agent_caller)) -> dict:
    from db import PostgresClient
    if not PostgresClient.pool:
        raise HTTPException(503, "Database not available")
    # 用户模式：只能切换自己创建的 Agent。
    if caller is not None and await PostgresClient.get_agent_owned(caller, agent_id) is None:
        raise HTTPException(404, f"Agent {agent_id} not found")
    async with PostgresClient.pool.acquire() as conn:
        row = await conn.fetchrow(
            "UPDATE agents SET enabled = NOT enabled, updated_at=now() "
            "WHERE id=$1 RETURNING id, enabled", agent_id
        )
    if not row:
        raise HTTPException(404, f"Agent {agent_id} not found")
    return {"id": row["id"], "enabled": row["enabled"]}


@router.get("/agents/{agent_id}/memory")
async def get_agent_memory(agent_id: int, limit: int = 50) -> MemoryResponse:
    memory = MemorySystem(agent_id=agent_id)
    l1, l2, l4 = await asyncio.gather(
        memory.get_l1_insights(limit=limit),
        memory.get_l2_facts(limit=limit),
        memory.get_l4_archive(limit=limit),
    )
    return MemoryResponse(l1_insights=l1, l2_facts=l2, l4_archive=l4)


async def _agent_row_to_dict(row) -> dict:
    """Convert an agent DB row to a JSON-serializable dict."""
    d = dict(row)
    # Serialize datetime fields
    for key in ("created_at", "updated_at"):
        if key in d and d[key] is not None:
            d[key] = d[key].isoformat()
    # mcp_servers 来自 JSONB，某些驱动会返回字符串，统一反序列化为列表
    mcp = d.get("mcp_servers")
    if isinstance(mcp, str):
        try:
            d["mcp_servers"] = json.loads(mcp)
        except (json.JSONDecodeError, TypeError):
            d["mcp_servers"] = []
    elif mcp is None:
        d["mcp_servers"] = []
    # Mask API key in responses
    if "api_key" in d and d["api_key"]:
        key = d["api_key"]
        if len(key) > 8:
            d["api_key_masked"] = key[:4] + "****" + key[-4:]
        else:
            d["api_key_masked"] = "****"
        # 不向前端回传明文 key
        d.pop("api_key", None)
    # 网关秘钥绑定回显：主/子 Agent 各自的 api_key_id + 模型名（秘钥值不回传，
    # 只回 id 供选择器回显，脱敏名由前端按 listUsableKeys 匹配展示）。
    d["main_api_key_id"] = d.get("main_api_key_id")
    d["main_model"] = d.get("main_model") or d.get("model") or ""
    d["subagent_api_key_id"] = d.get("subagent_api_key_id")
    d["subagent_model"] = d.get("subagent_model") or ""
    return d



async def _run_agent_task(task_id: str, request: AgentTaskRequest) -> None:
    from agent.agent_main import GenericAgent

    task_state = _TASKS[task_id]
    task_state.status = "running"
    try:
        config = AgentConfig.from_dict(request.model_dump(exclude_none=True, exclude={"prompt", "system_prompt", "max_turns"}))
        result = await GenericAgent(config, tools=_build_tool_registry()).run_task(
            request.prompt,
            system_prompt=request.system_prompt,
            max_turns=request.max_turns,
        )
        task_state.status = "completed"
        task_state.result = result
        task_state.error = None
    except asyncio.CancelledError:
        task_state.status = "aborted"
        task_state.result = None
        task_state.error = "task aborted"
        raise
    except Exception as exc:
        task_state.status = "failed"
        task_state.result = None
        task_state.error = "".join(traceback.format_exception_only(type(exc), exc)).strip()


# ── 对话管理 ─────────────────────────────────────────────────────────

_CONV_TASKS: dict[str, asyncio.Task] = {}


class CreateConversationRequest(BaseModel):
    title: str = "新对话"
    system_prompt: str = ""
    model: str = ""
    llm_model_id: int | None = None
    agent_id: int | None = None
    node_id: str | None = None


class UpdateConversationRequest(BaseModel):
    title: str | None = None
    system_prompt: str | None = None
    model: str | None = None
    llm_model_id: int | None = None


class TerminalContext(BaseModel):
    """Per-turn terminal snapshot from the node terminal page.

    ``cwd`` is the directory the operator is currently looking at — it is also
    the working directory agent commands run in, so the model never picks it.
    ``terminal_id`` binds this turn to the PTY the browser is attached to, so an
    approved command runs in the terminal the operator can actually see.
    ``recent_lines`` is a tail of the xterm scrollback. All are transient
    context for this turn only — never persisted into the system_prompt.
    """
    cwd: str = ""
    terminal_id: str = ""
    recent_lines: list[str] = Field(default_factory=list)


class SendMessageRequest(BaseModel):
    content: str = Field(..., min_length=1)
    max_turns: int | None = Field(default=None, ge=1)
    terminal_context: TerminalContext | None = None


class CreateScheduledTaskRequest(BaseModel):
    name: str = Field(..., min_length=1)
    cron_expression: str = Field(..., min_length=1)
    task_prompt: str = Field(..., min_length=1)
    skill_id: int | None = None
    enabled: bool = True


class UpdateScheduledTaskRequest(BaseModel):
    name: str | None = None
    cron_expression: str | None = None
    task_prompt: str | None = None
    enabled: bool | None = None


def _stream_headers() -> dict[str, str]:
    return {
        "Cache-Control": "no-cache",
        "Connection": "keep-alive",
        "X-Accel-Buffering": "no",
        "X-Agent-SSE-Version": "2",
    }


# ── 对话端点 ────────────────────────────────────────────────────────

@router.post("/conversations")
async def create_conversation(request: CreateConversationRequest, caller: str | None = Depends(get_agent_caller)) -> dict:
    _require_ch()
    from db import PostgresClient

    title = request.title
    system_prompt = request.system_prompt
    model = request.model
    llm_model_id = request.llm_model_id

    if request.node_id and not request.agent_id:
        raise HTTPException(status_code=400, detail="节点 AI 对话必须选择 Agent")

    # 用户模式：可用平台 Agent（user_id IS NULL）或自己的 Agent 开对话；
    # 别人的私有 Agent → 404。运行时再按调用者校验网关 key 权限（无权则发送失败）。
    if caller is not None and request.agent_id:
        agent_row = await PostgresClient.get_agent(request.agent_id)
        if not agent_row:
            raise HTTPException(status_code=404, detail="agent not found")
        owner = agent_row.get("user_id")
        if owner is not None and str(owner) != str(caller):
            raise HTTPException(status_code=404, detail="agent not found")

    if request.node_id:
        if not await _caller_authorized_for_node(caller, request.node_id):
            raise HTTPException(status_code=403, detail="无权操作该节点")
        agent_row = await PostgresClient.get_agent(request.agent_id) if request.agent_id else None
        if not agent_row or not agent_row.get("enabled", True):
            raise HTTPException(status_code=400, detail="所选 Agent 不可用")
        if not agent_row.get("main_api_key_id") or not agent_row.get("main_model"):
            raise HTTPException(status_code=400, detail="所选 Agent 未配置网关 API Key 或模型")

    # 模型跟随 Agent 的主网关模型（main_model）；对话级不再引用旧 agent_llm_models。
    # request.model 若显式给出则作为对话级覆盖（须是该 Agent 网关 key 允许的模型名）。
    if request.agent_id and (not system_prompt or not model or not title):
        agent = await PostgresClient.get_agent(request.agent_id)
        if agent:
            system_prompt = system_prompt or agent.get("system_prompt") or ""
            model = model or agent.get("main_model") or ""
            title = title or agent.get("display_name") or agent.get("name") or "新对话"

    if request.node_id:
        # 节点提示追加到 Agent 系统提示之后（而非仅空提示时注入），让配置了
        # 自定义提示的 Agent 也能感知节点绑定、使用 node_shell_exec、且不得绕过
        # confirmation_required 审批。提示一次性写进对话 system_prompt，后续轮次
        # 复用，避免每轮重复追加。
        node_prompt = (
            "\n\n[节点操作上下文] 目标节点由服务端绑定，不要要求用户重复提供节点 ID。"
            "需要读取或修改节点宿主机时，使用 node_shell_exec 工具；没有工具结果时不要声称操作成功。"
            "如果工具返回 confirmation_required 或 denied，明确告诉管理员需要确认或已被拒绝，"
            "不要尝试改写命令绕过确认。"
        )
        system_prompt = (system_prompt or "") + node_prompt

    conv = await conversation_store.create_conversation(
        title=title,
        system_prompt=system_prompt,
        model=model,
        agent_id=request.agent_id,
        llm_model_id=llm_model_id,
        user_id=caller,
        chat_settings={"node_id": request.node_id} if request.node_id else None,
    )
    return conv


@router.get("/conversations")
async def list_conversations(limit: int = 50, caller: str | None = Depends(get_agent_caller)) -> list[dict]:
    _require_ch()
    return await conversation_store.list_conversations_for_caller(caller, limit=limit, kind="agent")


@router.get("/conversations/{conv_id}")
async def get_conversation(conv_id: str, caller: str | None = Depends(get_agent_caller)) -> dict:
    _require_ch()
    conv = await conversation_store.get_conversation_owned(caller, conv_id)
    if not conv:
        raise HTTPException(status_code=404, detail="conversation not found")
    messages = await conversation_store.get_messages(conv_id)
    return {"conversation": conv, "messages": messages}


@router.delete("/conversations/{conv_id}")
async def delete_conversation(conv_id: str, caller: str | None = Depends(get_agent_caller)) -> dict:
    _require_ch()
    # 归属校验：用户只能删自己的对话
    if await conversation_store.get_conversation_owned(caller, conv_id) is None:
        raise HTTPException(status_code=404, detail="conversation not found")
    # 如果有正在运行的任务，先取消
    task = _CONV_TASKS.pop(conv_id, None)
    if task and not task.done():
        task.cancel()
    deleted = await conversation_store.delete_conversation(conv_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="conversation not found")
    return {"deleted": True}


@router.patch("/conversations/{conv_id}")
async def update_conversation(conv_id: str, request: UpdateConversationRequest, caller: str | None = Depends(get_agent_caller)) -> dict:
    _require_ch()
    if await conversation_store.get_conversation_owned(caller, conv_id) is None:
        raise HTTPException(status_code=404, detail="conversation not found")
    fields = {k: v for k, v in request.model_dump(exclude_none=True).items()}
    if not fields:
        raise HTTPException(status_code=400, detail="no fields to update")
    conv = await conversation_store.update_conversation(conv_id, **fields)
    if not conv:
        raise HTTPException(status_code=404, detail="conversation not found")
    return conv


@router.post("/conversations/{conv_id}/messages")
async def send_message(conv_id: str, request: SendMessageRequest, caller: str | None = Depends(get_agent_caller)):
    _require_ch()
    from db import PostgresClient

    # 检查对话存在 + 归属
    conv = await conversation_store.get_conversation_owned(caller, conv_id)
    if not conv:
        raise HTTPException(status_code=404, detail="conversation not found")
    node_id = ((conv.get("chat_settings") or {}).get("node_id") or "").strip()
    if node_id and not await _caller_authorized_for_node(caller, node_id):
        raise HTTPException(status_code=403, detail="无权操作该节点")

    # 检查是否已有运行中的任务
    existing = _CONV_TASKS.get(conv_id)
    if existing and not existing.done():
        raise HTTPException(status_code=409, detail="a task is already running for this conversation")

    # 保存用户消息
    user_msg = await conversation_store.add_message(conv_id, "user", request.content)
    # 创建 assistant 占位消息
    assistant_msg = await conversation_store.add_message(conv_id, "assistant", "", status="streaming")
    assistant_msg_id = assistant_msg["id"]

    # 刷新对话时间
    await conversation_store.touch_conversation(conv_id)

    # 首次对话自动用用户输入截断做标题
    if conv.get("title") == "新对话":
        title = request.content[:30] + ("..." if len(request.content) > 30 else "")
        await conversation_store.update_conversation(conv_id, title=title)

    queue: asyncio.Queue = asyncio.Queue()
    collected_tool_calls: list[dict[str, Any]] = []
    collected_tool_results: list[Any] = []

    async def on_event(event: dict):
        # 主 agent 工具调用落库，供历史回放显示；子 agent 事件只实时展示，不混入主轮次。
        etype = event.get("type")
        if etype == "tool_call":
            collected_tool_calls.append({
                "name": event.get("name"),
                "args": event.get("args"),
                "status": "running",
            })
        elif etype == "tool_result":
            idx = event.get("index")
            result = event.get("data")
            if isinstance(idx, int):
                while len(collected_tool_results) <= idx:
                    collected_tool_results.append(None)
                collected_tool_results[idx] = result
                if 0 <= idx < len(collected_tool_calls):
                    collected_tool_calls[idx]["status"] = "done"
            else:
                collected_tool_results.append(result)
        await queue.put(event)

    async def run_agent():
        try:
            from agent.agent_main import GenericAgent
            from agent.agent_loop import agent_runner_loop, BaseHandler as _BH

            # Agent 配置一律由 GenericAgent 按 agent_id 从 DB 加载（含网关秘钥绑定
            # main_api_key_id/main_model 与 owner），不再手工预建 config —— 预建 config
            # 会让 _ensure_config 提前返回、跳过 DB 加载，导致网关列/owner 缺失。
            agent_id = conv.get("agent_id")
            agent_system_prompt = ""
            agent_max_turns = 80
            if agent_id:
                agent_row = await PostgresClient.get_agent(agent_id)
                if agent_row:
                    agent_system_prompt = agent_row.get("system_prompt") or ""
                    agent_max_turns = agent_row.get("max_turns") or 80
            # system_prompt：对话级覆盖优先，否则用 Agent 当前配置
            effective_system_prompt = conv.get("system_prompt") or agent_system_prompt or ""

            # 构建历史消息上下文
            history = await conversation_store.get_messages(conv_id)
            initial_messages: list[dict] = []
            if effective_system_prompt:
                initial_messages.append({"role": "system", "content": effective_system_prompt})
            # 加载除最后一条 streaming assistant 之外的历史
            for msg in history:
                if msg["id"] == assistant_msg_id:
                    continue
                entry: dict[str, Any] = {"role": msg["role"], "content": msg.get("content", "")}
                if msg.get("tool_calls"):
                    entry["tool_calls"] = msg["tool_calls"]
                if msg.get("tool_results"):
                    entry["tool_results"] = msg["tool_results"]
                initial_messages.append(entry)

            # 终端上下文作为本轮 system 上下文注入（不污染持久 system_prompt）：
            # 让 AI 感知管理员当前所在目录与最近终端输出，回答更贴合现场。仅本轮生效，
            # 不写入消息表，刷新或下一轮不带 terminal_context 时自然消失。
            tc = request.terminal_context
            if tc and (tc.cwd or tc.recent_lines):
                ctx_lines = ["[当前终端上下文]"]
                if tc.cwd:
                    ctx_lines.append(f"当前目录：{tc.cwd}")
                if tc.recent_lines:
                    shown = tc.recent_lines[-20:]
                    ctx_lines.append("最近终端输出：")
                    ctx_lines.extend(shown)
                initial_messages.append({"role": "system", "content": "\n".join(ctx_lines)})

            # run_as_caller=caller：网关 key 权限按当前发起用户校验（无权 → 发送失败），
            # 而非按 Agent owner。平台 Agent 对所有用户可见但各自用自己的身份跑。
            agent = GenericAgent(agent_id=agent_id, tools=_build_tool_registry(), run_as_caller=caller)
            node_id = ((conv.get("chat_settings") or {}).get("node_id") or "").strip()
            node_shell_batch = None
            if node_id:
                from monkeycode_compat.node_client.tools import register_node_shell_exec

                # 终端绑定：命令注入浏览器当前连着的那个 PTY，工作目录用页面正在看的
                # 目录（模型不自己选 cwd）。没有 terminal_id 时工具直接报错，不退回
                # 独立 host_exec —— 否则用户看不到命令与输出，违背「像用户输入一样」。
                tctx = request.terminal_context
                shell_flavor = await _node_shell_flavor(node_id)
                # Persistent authorization is owned by this execution node and is
                # shared by every caller. A lookup failure is fail-closed: use no
                # allow-list and keep the normal one-time confirmation flow.
                auto_allow_keys: set[str] | None = None
                try:
                    from monkeycode_compat.shell_approval_service import list_node_auto_allow_keys

                    auto_allow_keys = await list_node_auto_allow_keys(node_id, shell_flavor)
                except Exception:  # noqa: BLE001 — policy must never break sending
                    auto_allow_keys = None
                node_shell_batch = register_node_shell_exec(
                    agent._tools,
                    node_id,
                    caller,
                    conv_id,
                    emit=on_event,
                    terminal_id=(tctx.terminal_id if tctx else "") or "",
                    cwd=(tctx.cwd if tctx else "") or "",
                    shell_flavor=shell_flavor,
                    auto_allow_keys=auto_allow_keys,
                )
            # 注入事件出口：子 agent spawn 时把 subagent_* 事件透传回主对话 SSE 流。
            agent.set_event_sink(on_event)
            config = await agent._ensure_config()
            llm = await agent._ensure_llm()
            # 对话级模型覆盖（conv.model 与 Agent 主模型不同）：复用主 Agent 的网关 key，
            # 仅换模型名 —— fork 保留同一 api_key，计费/归属仍归主 key。
            conv_model = conv.get("model")
            if conv_model and conv_model != getattr(llm, "model", None):
                llm = llm.fork(model=conv_model)
            # 本轮实际生效的模型，随 assistant 消息落库供历史回放标注
            effective_model = getattr(llm, "model", "") or ""
            tools = await agent._ensure_tools()
            handler = _BH(tools_registry=tools, max_turns=request.max_turns or config.max_turns or agent_max_turns)

            final_content = ""
            async for item in agent_runner_loop(
                llm,
                system_prompt=effective_system_prompt,
                user_input=request.content,
                handler=handler,
                tools_schema=tools.get_schema(),
                max_turns=request.max_turns or config.max_turns,
                on_event=on_event,
                initial_messages=initial_messages if initial_messages else None,
                on_tool_batch=node_shell_batch.prepare if node_shell_batch else None,
            ):
                final_content = item.get("data", final_content)

            # 更新 assistant 消息为完成状态，并持久化工具调用供历史回放。
            await conversation_store.update_message(
                assistant_msg_id,
                content=final_content,
                tool_calls=collected_tool_calls or None,
                tool_results=collected_tool_results or None,
                status="done",
                model=effective_model,
            )
            await queue.put({"type": "end"})
        except asyncio.CancelledError:
            await conversation_store.update_message(assistant_msg_id, status="error", error="已中止")
            await queue.put({"type": "end"})
        except Exception as e:
            error_text = "".join(traceback.format_exception_only(type(e), e)).strip()
            await conversation_store.update_message(assistant_msg_id, status="error", error=error_text)
            await queue.put({"type": "error", "message": error_text})
            await queue.put({"type": "end"})

    task = asyncio.create_task(run_agent())
    _CONV_TASKS[conv_id] = task

    async def event_generator():
        try:
            while True:
                event = await queue.get()
                if event.get("type") == "end":
                    break
                yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
        finally:
            _CONV_TASKS.pop(conv_id, None)

    return StreamingResponse(event_generator(), media_type="text/event-stream", headers=_stream_headers())


# ── 节点命令审批 ────────────────────────────────────────────────────────
# node_shell_exec 命中需确认命令时，工具在 approval_registry 上挂起 future；
# 这两个端点让管理员批准/拒绝，并支持断线重连后查 pending。


async def _caller_authorized_for_node(caller: str | None, node_id: str) -> bool:
    """管理员（caller=None）可用任意节点；用户模式必须持有该节点绑定。"""
    if not node_id:
        return False
    if caller is None:
        return True  # 管理员
    try:
        from monkeycode_compat.nodes_service import nodes_service
        binding = await nodes_service.user_can_use_node(str(caller), node_id)
        return binding is not None
    except Exception:  # noqa: BLE001 — 授权失败按拒绝处理
        return False


async def _node_shell_flavor(node_id: str) -> str:
    """Derive the terminal shell from trusted node telemetry, failing closed."""
    try:
        from monkeycode_compat.node_client.client import get_local_node_client
        from monkeycode_compat.shell_approval_service import infer_node_shell_flavor

        rows = await get_local_node_client().list_nodes()
        node = next((row for row in rows if row.get("node_id") == node_id), None)
        return infer_node_shell_flavor(node)
    except Exception:  # noqa: BLE001 — unknown shell must use the conservative policy
        return "unknown"


async def _node_available_for_host_exec(node_id: str) -> bool:
    """Re-check approval, liveness and terminal capability before approval.

    Agent commands now run inside the browser-attached PTY, so the relevant
    capability is ``terminal`` (interactive shell), not ``host_exec``.
    """
    try:
        from monkeycode_compat.node_client.client import get_local_node_client

        rows = await get_local_node_client().list_nodes()
        node = next((row for row in rows if row.get("node_id") == node_id), None)
        if not node or node.get("status") != "approved" or not node.get("online"):
            return False
        return str((node.get("capabilities") or {}).get("terminal", "")).lower() == "true"
    except Exception:  # noqa: BLE001 — control-plane failure must fail closed
        return False


class ApprovalRequest(BaseModel):
    result: str  # "allow" | "deny"
    command_hash: str = ""


@router.post("/conversations/{conv_id}/approvals/{confirmation_id}")
async def resolve_approval(
    conv_id: str,
    confirmation_id: str,
    body: ApprovalRequest,
    caller: str | None = Depends(get_agent_caller),
) -> dict:
    _require_ch()
    from monkeycode_compat.node_client.approvals import approval_registry

    conv = await conversation_store.get_conversation_owned(caller, conv_id)
    if not conv:
        raise HTTPException(status_code=404, detail="conversation not found")

    action = approval_registry.get(confirmation_id)
    if action is None or action.conversation_id != conv_id:
        raise HTTPException(status_code=404, detail="confirmation not found")
    if action.resolved is not None:
        raise HTTPException(status_code=409, detail=f"confirmation already {action.resolved}")

    # Re-validate the caller is still authorized for this node (a binding may
    # have been revoked since the conversation started) and that the command the
    # admin is approving is the one that produced the prompt (hash match).
    if not await _caller_authorized_for_node(caller, action.node_id):
        raise HTTPException(status_code=403, detail="无权操作该节点")
    if not await _node_available_for_host_exec(action.node_id):
        raise HTTPException(status_code=409, detail="节点已离线、未批准或不支持宿主机命令")
    if not body.command_hash or body.command_hash != action.command_hash:
        raise HTTPException(status_code=409, detail="command hash mismatch")

    result = (body.result or "").strip().lower()
    if result not in {"allow", "deny"}:
        raise HTTPException(status_code=400, detail="result must be allow or deny")

    resolved = approval_registry.resolve(confirmation_id, result)
    if resolved is None:
        # Lost a race with a concurrent resolve / timeout between the get() and
        # resolve() above.
        raise HTTPException(status_code=409, detail="confirmation already resolved")
    return {"ok": True, "confirmation_id": confirmation_id, "result": result}


@router.get("/conversations/{conv_id}/approvals")
async def list_approvals(
    conv_id: str, caller: str | None = Depends(get_agent_caller)
) -> dict:
    """Pending confirmations for a conversation (reconnect recovery)."""
    _require_ch()
    from monkeycode_compat.node_client.approvals import approval_registry

    conv = await conversation_store.get_conversation_owned(caller, conv_id)
    if not conv:
        raise HTTPException(status_code=404, detail="conversation not found")
    approval_registry.reap_expired()
    pending = [a.to_dict() for a in approval_registry.list_pending(conv_id)]
    return {"approvals": pending}


@router.post("/conversations/{conv_id}/abort")
async def abort_conversation(conv_id: str, caller: str | None = Depends(get_agent_caller)) -> dict:
    _require_ch()
    if await conversation_store.get_conversation_owned(caller, conv_id) is None:
        raise HTTPException(status_code=404, detail="conversation not found")
    task = _CONV_TASKS.get(conv_id)
    if task and not task.done():
        task.cancel()
        return {"aborted": True}
    return {"aborted": False, "detail": "no running task"}


# ── 聊天页（操练场/聊天）对话管理 ──────────────────────────────────────
# 复用 agent_conversations/agent_messages，以 kind='chat' 与 Agent 会话隔离。
# 仅做持久化 CRUD；流式发送由前端直连 /v1/* 端点，不跑 agent_runner_loop。

class CreateChatConversationRequest(BaseModel):
    title: str = "新对话"
    system_prompt: str = ""
    model: str = ""
    chat_settings: dict | None = None


class UpdateChatConversationRequest(BaseModel):
    title: str | None = None
    system_prompt: str | None = None
    model: str | None = None
    chat_settings: dict | None = None


class AppendChatMessageRequest(BaseModel):
    role: str = Field(..., min_length=1)
    content: str = ""
    status: str = "done"
    error: str | None = None
    media: list | None = None
    model: str = ""


async def _get_chat_conversation_or_404(conv_id: str, caller: str | None) -> dict:
    _require_ch()
    conv = await conversation_store.get_conversation_owned(caller, conv_id)
    if not conv or conv.get("kind") != "chat":
        raise HTTPException(status_code=404, detail="conversation not found")
    return conv


@router.post("/chat/conversations")
async def create_chat_conversation(request: CreateChatConversationRequest, caller: str | None = Depends(get_agent_caller)) -> dict:
    _require_ch()
    return await conversation_store.create_conversation(
        title=request.title,
        system_prompt=request.system_prompt,
        model=request.model,
        kind="chat",
        chat_settings=request.chat_settings,
        user_id=caller,
    )


@router.get("/chat/conversations")
async def list_chat_conversations(limit: int = 50, caller: str | None = Depends(get_agent_caller)) -> list[dict]:
    _require_ch()
    return await conversation_store.list_conversations_for_caller(caller, limit=limit, kind="chat")


@router.get("/chat/conversations/{conv_id}")
async def get_chat_conversation(conv_id: str, caller: str | None = Depends(get_agent_caller)) -> dict:
    _require_ch()
    conv = await _get_chat_conversation_or_404(conv_id, caller)
    messages = await conversation_store.get_messages(conv_id)
    return {"conversation": conv, "messages": messages}


@router.delete("/chat/conversations/{conv_id}")
async def delete_chat_conversation(conv_id: str, caller: str | None = Depends(get_agent_caller)) -> dict:
    _require_ch()
    await _get_chat_conversation_or_404(conv_id, caller)
    deleted = await conversation_store.delete_conversation(conv_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="conversation not found")
    return {"deleted": True}


@router.patch("/chat/conversations/{conv_id}")
async def update_chat_conversation(conv_id: str, request: UpdateChatConversationRequest, caller: str | None = Depends(get_agent_caller)) -> dict:
    _require_ch()
    await _get_chat_conversation_or_404(conv_id, caller)
    fields = {k: v for k, v in request.model_dump(exclude_none=True).items()}
    if not fields:
        raise HTTPException(status_code=400, detail="no fields to update")
    conv = await conversation_store.update_conversation(conv_id, **fields)
    if not conv:
        raise HTTPException(status_code=404, detail="conversation not found")
    return conv


@router.post("/chat/conversations/{conv_id}/messages")
async def append_chat_message(conv_id: str, request: AppendChatMessageRequest, caller: str | None = Depends(get_agent_caller)) -> dict:
    conv = await _get_chat_conversation_or_404(conv_id, caller)
    msg = await conversation_store.add_message(
        conv_id, request.role, request.content, status=request.status, error=request.error,
        media=request.media, model=request.model,
    )
    await conversation_store.touch_conversation(conv_id)
    # 首条用户消息自动取标题
    if conv.get("title") == "新对话" and request.role == "user" and request.content:
        title = request.content[:30] + ("..." if len(request.content) > 30 else "")
        await conversation_store.update_conversation(conv_id, title=title)
    return msg


# ── 聊天发送（服务端内部调主链路，前端不碰 api key 明文）────────────────
# 前端传 api_key_id（整数），后端校验该 key 属于当前用户后取明文，
# 用它调 main.dispatch_entry 走完整主链路（限流/计费/日志归属）。
# 用户模式：只能用自己名下的 key；越权 key_id → 403。

class ChatSendRequest(BaseModel):
    api_key_id: int
    model: str = Field(..., min_length=1)
    messages: list[dict] = Field(..., min_length=1)
    stream: bool = True
    temperature: float | None = None
    max_tokens: int | None = None


class ChatMediaRequest(BaseModel):
    api_key_id: int
    mode: Literal["image", "video", "tts"]
    model: str = Field(..., min_length=1)
    prompt: str | None = None          # image / video
    input: str | None = None           # tts
    size: str | None = None
    n: int | None = None
    seconds: int | None = None         # video
    voice: str | None = None           # tts
    response_format: str | None = None
    speed: float | None = None         # tts


async def _resolve_group_system_key(api_key_id: int, caller: str) -> dict | None:
    """在调用者所在分组绑定的系统 key 里找 api_key_id（平台代配 key 兜底）。

    系统 key 的 user_id 为 NULL（不属于个人），靠 group_ids 授权给分组成员。
    compat 层未启用 / 无绑定 / 越权 id → None，交由调用方按 403 处理。任何
    import/查询失败都吞成 None，不影响自有 key 的既有路径。
    """
    try:
        from monkeycode_compat.routes import resolve_system_api_key_for_user
    except Exception:
        return None
    try:
        rows = await resolve_system_api_key_for_user(str(caller))
    except Exception:
        return None
    for row in rows:
        if row.get("id") == api_key_id:
            return row
    return None


async def _resolve_caller_api_key(api_key_id: int, caller: str | None) -> dict:
    """按调用者解析 api_key_id → 含明文 key 的行；无权/不存在 → 403。

    用户模式：先在自己名下的 key 里找；找不到再看该用户所在分组绑定的系统
    key（平台代配，user_id 为 NULL，不属于任何人但授权给分组成员使用）。
    管理员模式：全量 key 里找。
    """
    from db import PostgresClient
    if caller is not None:
        row = await PostgresClient.get_api_key_by_id_for_user(api_key_id, caller)
        if not row:
            row = await _resolve_group_system_key(api_key_id, caller)
    else:
        row = None
        for k in await PostgresClient.list_api_keys():
            if k.get("id") == api_key_id:
                row = k
                break
    if not row or not row.get("key"):
        raise HTTPException(status_code=403, detail="无权使用该 API Key")
    if row.get("disabled"):
        raise HTTPException(status_code=403, detail="该 API Key 已禁用")
    return row


def _humanize_context_window(tokens: int | None) -> str:
    """把上下文 token 数格式化成人类可读的窗口大小（如 1M / 200K）。"""
    try:
        n = int(tokens or 0)
    except (TypeError, ValueError):
        return ""
    if n <= 0:
        return ""
    if n >= 1_000_000:
        value = n / 1_000_000
        return (f"{value:.1f}".rstrip("0").rstrip(".")) + "M"
    if n >= 1_000:
        return f"{n // 1000}K"
    return str(n)


def _model_description(m: dict) -> str:
    """从模型元数据合成一段人类可读的说明（上下文窗口 + 能力标签）。

    模型元数据没有独立的 description 字段，可读信息分散在 name/上下文/能力/模态
    里。这里把它们拼成聊天与 Agent 选择器要展示的「模型 ID 下方说明」。
    """
    parts: list[str] = []
    if m.get("type") == "model_group":
        parts.append("自定义模型组")
    ctx = _humanize_context_window(m.get("max_context_tokens"))
    if ctx:
        parts.append(f"{ctx} 上下文")
    if m.get("function_calling"):
        parts.append("工具调用")
    if m.get("is_thinking") or m.get("auto_thinking"):
        parts.append("思考")
    outputs = m.get("output_modalities") or []
    modality_labels = {"image": "图片", "video": "视频", "audio": "语音"}
    extra_out = [modality_labels[o] for o in outputs if o in modality_labels]
    if extra_out:
        parts.append("生成" + "/".join(extra_out))
    inputs = m.get("input_modalities") or []
    if any(i in ("image", "video", "audio") for i in inputs):
        parts.append("多模态输入")
    return " · ".join(parts)


@router.get("/chat/models")
async def chat_available_models(api_key_id: int, caller: str | None = Depends(get_agent_caller)) -> dict:
    """按 api_key_id 的白/黑名单过滤后的可用模型列表（含自定义 model_group）。

    每条附带合成的 ``description``：上下文窗口 + 能力标签，供前端在模型 ID 下方
    展示（元数据无独立说明字段，故在此拼装）。
    """
    key_row = await _resolve_caller_api_key(api_key_id, caller)
    api_key = key_row["key"]
    from rate_limiter import ModelClientPool
    import config as _config_mod
    resp = await ModelClientPool.get_models_response()
    all_models = resp.get("data", []) if isinstance(resp, dict) else []
    out = []
    for m in all_models:
        mid = m.get("id")
        if not mid:
            continue
        if await _config_mod.Config.api_key_allows_model(api_key, mid):
            item = dict(m)
            item["description"] = _model_description(item)
            out.append(item)
    return {"object": "list", "data": out}


@router.get("/agent-llm-models")
async def list_agent_llm_models_for_caller(caller: str | None = Depends(get_agent_caller)) -> list[dict]:
    """Agent 创建/编辑时可选的 LLM 模型库存（仅启用项，脱敏）。

    仅返回 id/model_name/display_name/config 名称等展示字段，绝不回传 api_key
    等密钥。用户和管理员都能读（共享的 LLM 基础设施），依赖 get_agent_caller 拦未登录。
    """
    from db import PostgresClient
    if not PostgresClient.pool:
        return []
    rows = await PostgresClient.list_agent_llm_models(enabled_only=True)
    out = []
    for r in rows:
        out.append({
            "id": r.get("id"),
            "llm_config_id": r.get("llm_config_id"),
            "model_name": r.get("model_name"),
            "display_name": r.get("display_name"),
            "config_name": r.get("config_name"),
            "enabled": r.get("enabled"),
            "config_enabled": r.get("config_enabled"),
        })
    return out


@router.get("/available-mcp")
async def list_available_mcp(caller: str | None = Depends(get_agent_caller)) -> dict:
    """Agent 编辑器可选的 MCP 服务，按来源分组返回。

    三类：
      - builtin：内置服务（cdp-bridge/mail），用户登录即可挂（受服务本身 enabled 门禁）。
      - admin：管理端配置且 enabled 的服务，user_id IS NULL；用户需被 mcp_service_users 授权。
      - upstream：当前用户自配的 kind=sse 服务（user_id=自己）。

    每项字段：{id, name, display_name, source, kind, tool_count, enabled, description}。
    管理员模式（caller=None）不区分个人 upstream，admin 段返回全部管理端服务。
    """
    import mcp_plugin_store

    async def _summarize(svc: dict, source: str) -> dict:
        tools_cache = svc.get("tools_cache") or []
        return {
            "id": svc.get("id"),
            "name": svc.get("name"),
            "display_name": svc.get("display_name") or svc.get("name"),
            "source": source,
            "kind": svc.get("kind") or ("builtin" if svc.get("builtin") else "custom"),
            "tool_count": len(tools_cache) if isinstance(tools_cache, list) else 0,
            "enabled": bool(svc.get("enabled")),
            "description": svc.get("description") or "",
        }

    try:
        all_services = await mcp_plugin_store.list_services()
    except Exception as exc:  # noqa: BLE001 — DB 不可用不阻断 Agent 编辑器打开
        logger.warning("[agent] available-mcp list_services failed: %s", exc)
        return {"builtin": [], "admin": [], "upstream": []}

    builtin_items: list[dict] = []
    admin_items: list[dict] = []
    upstream_items: list[dict] = []

    # 注：mcp_service_users 表的 user_id 引用 mcp_users.id（INTEGER），与 C 端 session 的
    # monkeycode user_id（UUID）不是同一个用户模型。此处 admin 段不做按用户授权过滤，
    # 返回所有 user_id IS NULL 且 enabled 的管理端服务；per-user 授权在此处无意义。
    for svc in all_services:
        is_builtin = bool(svc.get("builtin")) or (svc.get("kind") or "stdio") == "builtin"
        owner = svc.get("user_id")
        if is_builtin:
            builtin_items.append(await _summarize(svc, "builtin"))
            continue
        if owner is None:
            admin_items.append(await _summarize(svc, "admin"))
        elif caller is None or owner == caller:
            # 用户模式只看自己；管理员模式看所有个人 upstream。
            upstream_items.append(await _summarize(svc, "upstream"))

    return {"builtin": builtin_items, "admin": admin_items, "upstream": upstream_items}


@router.post("/chat/send")
async def chat_send(request: ChatSendRequest, caller: str | None = Depends(get_agent_caller)):
    """文本对话：服务端用 api_key_id 对应的明文 key 调主链路 dispatch_entry。"""
    key_row = await _resolve_caller_api_key(request.api_key_id, caller)
    api_key = key_row["key"]
    api_key_name = key_row.get("name") or ""

    import main as _main
    import config as _config_mod

    body: dict[str, Any] = {
        "model": request.model,
        "messages": request.messages,
        "stream": request.stream,
    }
    if request.temperature is not None:
        body["temperature"] = request.temperature
    if request.max_tokens is not None:
        body["max_tokens"] = request.max_tokens

    provider_whitelist, provider_blacklist = await _config_mod.Config.get_api_key_provider_filter(api_key)
    dispatch = await _main.dispatch_entry(
        endpoint="/v1/chat/completions",
        body=body,
        headers=None,
        api_key=api_key,
        api_key_name=api_key_name,
        provider_whitelist=provider_whitelist,
        provider_blacklist=provider_blacklist,
        request_protocol="openai",
        chat_method="chat",
        client_type="user-chat",
    )
    stream_gen = dispatch["generator"]

    if dispatch["stream"]:
        async def event_stream():
            try:
                async for chunk in stream_gen:
                    if isinstance(chunk, dict) and "_last_route_info" in chunk:
                        continue
                    yield chunk
            except Exception as e:
                err = _main._openai_stream_error_chunk(str(e)) if hasattr(_main, "_openai_stream_error_chunk") else f"data: {json.dumps({'error': {'message': str(e)}}, ensure_ascii=False)}\n\n"
                yield err
                yield "data: [DONE]\n\n"
        return StreamingResponse(event_stream(), media_type="text/event-stream", headers=_stream_headers())

    result = await _main._collect_non_stream_result(stream_gen)
    if isinstance(result, dict):
        result.pop("_last_route_info", None)
        result.pop("_first_token_ms", None)
    return result


@router.post("/chat/media")
async def chat_media(request: ChatMediaRequest, caller: str | None = Depends(get_agent_caller)):
    """图片 / 视频 / 语音生成：服务端用 api_key_id 对应明文 key 调主链路。"""
    key_row = await _resolve_caller_api_key(request.api_key_id, caller)
    api_key = key_row["key"]
    api_key_name = key_row.get("name") or ""

    import main as _main
    import config as _config_mod

    body: dict[str, Any] = {"model": request.model}
    if request.mode in ("image", "video"):
        if not request.prompt:
            raise HTTPException(status_code=400, detail="缺少 prompt 参数")
        body["prompt"] = request.prompt
        if request.size:
            body["size"] = request.size
        if request.n is not None:
            body["n"] = request.n
        if request.mode == "video" and request.seconds is not None:
            body["seconds"] = request.seconds
        body["response_format"] = request.response_format or "url"
        operation = request.mode
    else:  # tts
        if not request.input:
            raise HTTPException(status_code=400, detail="缺少 input 参数")
        body["input"] = request.input
        body["voice"] = request.voice or "alloy"
        body["response_format"] = request.response_format or "mp3"
        if request.speed is not None:
            body["speed"] = request.speed
        operation = "tts_generation"

    endpoint_map = {
        "image": "/v1/images/generations",
        "video": "/v1/videos/generations",
        "tts": "/v1/audio/speech",
    }
    provider_whitelist, provider_blacklist = await _config_mod.Config.get_api_key_provider_filter(api_key)
    dispatch = await _main.dispatch_entry(
        endpoint=endpoint_map[request.mode],
        body=body,
        headers=None,
        api_key=api_key,
        api_key_name=api_key_name,
        provider_whitelist=provider_whitelist,
        provider_blacklist=provider_blacklist,
        operation=operation,
        client_type="user-chat",
    )
    result = dispatch["result"]
    # TTS 二进制结果转 base64 交给前端播放；image/video 返回 dict（含 url/b64）
    if request.mode == "tts":
        import base64 as _b64
        if isinstance(result, (bytes, bytearray)):
            audio_b64 = _b64.b64encode(bytes(result)).decode("ascii")
            return {"audio": audio_b64, "content_type": _main._audio_content_type(request.response_format or "mp3")}
        if isinstance(result, dict):
            return result
        return {"audio": None, "raw": result}
    return result


# ── 定时任务管理 ─────────────────────────────────────────────────────

def _get_scheduler():
    from agent.scheduler import AgentScheduler
    return AgentScheduler()


@router.get("/scheduled-tasks")
async def list_scheduled_tasks() -> list[dict]:
    scheduler = _get_scheduler()
    return await scheduler.get_jobs()


@router.post("/scheduled-tasks")
async def create_scheduled_task(request: CreateScheduledTaskRequest) -> dict:
    scheduler = _get_scheduler()
    job_id = await scheduler.add_job(
        name=request.name,
        cron_expression=request.cron_expression,
        task_prompt=request.task_prompt,
        skill_id=request.skill_id,
        enabled=request.enabled,
    )
    if not job_id:
        raise HTTPException(status_code=500, detail="failed to create scheduled task")
    return {"id": job_id, "name": request.name, "cron_expression": request.cron_expression}


@router.patch("/scheduled-tasks/{job_id}")
async def update_scheduled_task(job_id: int, request: UpdateScheduledTaskRequest) -> dict:
    from db import PostgresClient
    scheduler = _get_scheduler()

    # 先更新 DB
    updates = {k: v for k, v in request.model_dump(exclude_none=True).items()}
    if not updates:
        raise HTTPException(status_code=400, detail="no fields to update")

    set_parts = [f"{k}=${i+2}" for i, k in enumerate(updates)]
    values = list(updates.values())
    async with PostgresClient.pool.acquire() as conn:
        row = await conn.fetchrow(
            f"UPDATE agent_scheduled_tasks SET {', '.join(set_parts)} WHERE id=$1 RETURNING *",
            job_id, *values,
        )
    if not row:
        raise HTTPException(status_code=404, detail="scheduled task not found")

    # 如果更新了 cron 或 enabled，重新注册到 APScheduler
    if "cron_expression" in updates or "enabled" in updates:
        try:
            scheduler._scheduler.remove_job(str(job_id))
        except Exception:
            pass
        if row["enabled"]:
            try:
                from apscheduler.triggers.cron import CronTrigger
                trigger = CronTrigger.from_crontab(row["cron_expression"])
                scheduler._scheduler.add_job(
                    "_execute_job", trigger=trigger,
                    id=str(job_id), kwargs={"job_id": job_id},
                    replace_existing=True,
                )
            except Exception as e:
                raise HTTPException(status_code=400, detail=f"invalid cron expression: {e}")

    return dict(row)


@router.delete("/scheduled-tasks/{job_id}")
async def delete_scheduled_task(job_id: int) -> dict:
    from db import PostgresClient
    scheduler = _get_scheduler()
    # 从 APScheduler 移除
    try:
        scheduler._scheduler.remove_job(str(job_id))
    except Exception:
        pass
    # 从 DB 删除
    async with PostgresClient.pool.acquire() as conn:
        row = await conn.fetchrow("DELETE FROM agent_scheduled_tasks WHERE id=$1 RETURNING id", job_id)
    if not row:
        raise HTTPException(status_code=404, detail="scheduled task not found")
    return {"deleted": True}


@router.post("/scheduled-tasks/{job_id}/run")
async def run_scheduled_task(job_id: int) -> dict:
    scheduler = _get_scheduler()
    ok = await scheduler.run_now(job_id)
    if not ok:
        raise HTTPException(status_code=404, detail="scheduled task not found or disabled")
    return {"triggered": True}


@router.post("/scheduled-tasks/{job_id}/toggle")
async def toggle_scheduled_task(job_id: int) -> dict:
    from db import PostgresClient
    scheduler = _get_scheduler()

    async with PostgresClient.pool.acquire() as conn:
        row = await conn.fetchrow(
            "UPDATE agent_scheduled_tasks SET enabled = NOT enabled WHERE id=$1 RETURNING id, enabled",
            job_id,
        )
    if not row:
        raise HTTPException(status_code=404, detail="scheduled task not found")

    new_enabled = row["enabled"]
    # 同步 APScheduler
    if new_enabled:
        async with PostgresClient.pool.acquire() as conn:
            task = await conn.fetchrow("SELECT cron_expression FROM agent_scheduled_tasks WHERE id=$1", job_id)
        if task:
            try:
                from apscheduler.triggers.cron import CronTrigger
                trigger = CronTrigger.from_crontab(task["cron_expression"])
                scheduler._scheduler.add_job(
                    "_execute_job", trigger=trigger,
                    id=str(job_id), kwargs={"job_id": job_id},
                    replace_existing=True,
                )
            except Exception:
                pass
    else:
        try:
            scheduler._scheduler.remove_job(str(job_id))
        except Exception:
            pass

    return {"id": job_id, "enabled": new_enabled}


# ---------------------------------------------------------------------------
# Guardian mode endpoints (Goal Mode + Autonomous Mode)
# ---------------------------------------------------------------------------

class GoalModeRequest(BaseModel):
    objective: str = Field(..., min_length=1)
    budget_seconds: int = Field(..., ge=60)
    max_turns: int = 50


class AutonomousRequest(BaseModel):
    enabled: bool


@router.post("/agents/{agent_id}/goal-mode")
async def start_goal_mode(agent_id: int, request: GoalModeRequest) -> dict:
    """Start a goal-mode run for the agent."""
    from agent.guardian import Guardian
    guardian = Guardian(agent_id=agent_id)
    try:
        return await guardian.start_goal_mode(
            objective=request.objective,
            budget_seconds=request.budget_seconds,
            max_turns=request.max_turns,
        )
    except RuntimeError as e:
        raise HTTPException(503, str(e))


@router.post("/agents/{agent_id}/goal-mode/stop")
async def stop_goal_mode(agent_id: int) -> dict:
    """Stop active goal mode for the agent."""
    from agent.guardian import Guardian
    guardian = Guardian(agent_id=agent_id)
    stopped = await guardian.stop_goal_mode()
    return {"agent_id": agent_id, "stopped": stopped}


@router.get("/agents/{agent_id}/goal-mode/status")
async def goal_mode_status(agent_id: int) -> dict:
    """Get the latest goal-mode state for the agent."""
    from agent.guardian import Guardian
    guardian = Guardian(agent_id=agent_id)
    status = await guardian.get_goal_status()
    return status or {"agent_id": agent_id, "status": "idle"}


@router.post("/agents/{agent_id}/autonomous")
async def toggle_autonomous(agent_id: int, request: AutonomousRequest) -> dict:
    """Enable or disable autonomous mode for the agent."""
    from agent.guardian import Guardian
    guardian = Guardian(agent_id=agent_id)
    try:
        return await guardian.set_autonomous_enabled(request.enabled)
    except RuntimeError as e:
        raise HTTPException(404, str(e))


@router.get("/agents/{agent_id}/autonomous/status")
async def autonomous_status(agent_id: int) -> dict:
    """Get autonomous mode status for the agent."""
    from agent.guardian import Guardian
    guardian = Guardian(agent_id=agent_id)
    return await guardian.get_autonomous_status()
