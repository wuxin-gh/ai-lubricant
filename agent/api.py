from __future__ import annotations

import asyncio
import json
import traceback
import uuid
from typing import Any, Literal, TYPE_CHECKING

from fastapi import APIRouter, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from agent.config import AgentConfig
from agent.memory import MemorySystem
from agent.tools import ToolContext, ToolRegistry

if TYPE_CHECKING:
    from agent.agent_main import GenericAgent


router = APIRouter(prefix="/agent", tags=["agent"])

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
    api_key: str = Field(..., min_length=1)
    model: str = Field(..., min_length=1)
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
    llm_config_id: int | None = None
    main_llm_model_id: int | None = None
    subagent_llm_model_id: int | None = None
    mcp_user_id: int | None = None


class UpdateAgentRequest(BaseModel):
    display_name: str | None = None
    description: str | None = None
    api_key: str | None = None
    model: str | None = None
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
    llm_config_id: int | None = None
    main_llm_model_id: int | None = None
    subagent_llm_model_id: int | None = None
    mcp_user_id: int | None = None


async def _resolve_llm_model_with_config(model_id: int) -> dict:
    """校验模型库存行并返回模型名和 LLM 配置。"""
    from db import PostgresClient
    row = await PostgresClient.get_agent_llm_model_with_config(model_id)
    if not row:
        raise HTTPException(404, f"LLM model {model_id} not found")
    if not row.get("model_enabled") or not row.get("config_enabled"):
        raise HTTPException(400, f"LLM model {model_id} 或其 LLM 配置已停用")
    return row


async def _sync_agent_main_model(agent_id: int, llm_model_id: int) -> None:
    """写主 Agent 角色映射，并同步旧字段 agents.model/llm_config_id。"""
    from db import PostgresClient
    row = await _resolve_llm_model_with_config(llm_model_id)
    await PostgresClient.upsert_agent_llm_role_mapping(agent_id, "main_agent", llm_model_id)
    async with PostgresClient.pool.acquire() as conn:
        await conn.execute(
            "UPDATE agents SET model=$1, llm_config_id=$2, updated_at=now() WHERE id=$3",
            row["model_name"], row["llm_config_id"], agent_id,
        )


async def _sync_agent_subagent_model(agent_id: int, llm_model_id: int | None) -> None:
    """写子 Agent 角色映射；None 表示跟随主 Agent。"""
    from db import PostgresClient
    if llm_model_id is None:
        await PostgresClient.delete_agent_llm_role_mapping(agent_id, "subagent")
        return
    await _resolve_llm_model_with_config(llm_model_id)
    await PostgresClient.upsert_agent_llm_role_mapping(agent_id, "subagent", llm_model_id)


@router.post("/agents")
async def create_agent(request: CreateAgentRequest) -> dict:
    from db import PostgresClient
    if not PostgresClient.pool:
        raise HTTPException(503, "Database not available")
    main_model_row = None
    if request.main_llm_model_id is not None:
        main_model_row = await _resolve_llm_model_with_config(request.main_llm_model_id)
    model = main_model_row["model_name"] if main_model_row else request.model
    llm_config_id = main_model_row["llm_config_id"] if main_model_row else request.llm_config_id
    async with PostgresClient.pool.acquire() as conn:
        try:
            row = await conn.fetchrow(
                """
                INSERT INTO agents(
                    name, display_name, description, api_key, model, system_prompt, max_turns,
                    enabled, memory_enabled, skill_auto_learn, scheduler_enabled, mcp_servers,
                    workspace_root, allowed_roots, denied_patterns,
                    guardian_enabled, guardian_interval, autonomous_enabled,
                    thinking_enabled, reasoning_effort, llm_config_id, mcp_user_id
                ) VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12::jsonb,$13,$14,$15,$16,$17,$18,$19,$20,$21,$22)
                RETURNING id, name, display_name, description, api_key, model, system_prompt, max_turns,
                    enabled, memory_enabled, skill_auto_learn, scheduler_enabled, mcp_servers,
                    workspace_root, allowed_roots, denied_patterns,
                    guardian_enabled, guardian_interval, autonomous_enabled,
                    thinking_enabled, reasoning_effort, llm_config_id, mcp_user_id,
                    created_at, updated_at
                """,
                request.name, request.display_name or request.name, request.description,
                request.api_key, model, request.system_prompt, request.max_turns,
                request.enabled, request.memory_enabled, request.skill_auto_learn,
                request.scheduler_enabled, json.dumps(request.mcp_servers, ensure_ascii=False),
                request.workspace_root, request.allowed_roots, request.denied_patterns,
                request.guardian_enabled, request.guardian_interval, request.autonomous_enabled,
                request.thinking_enabled, request.reasoning_effort,
                llm_config_id, request.mcp_user_id,
            )
        except Exception as e:
            if "unique" in str(e).lower() or "duplicate" in str(e).lower():
                raise HTTPException(409, f"Agent name '{request.name}' already exists")
            raise HTTPException(500, str(e))
    agent_id = row["id"]
    if request.main_llm_model_id is not None:
        await PostgresClient.upsert_agent_llm_role_mapping(agent_id, "main_agent", request.main_llm_model_id)
    if request.subagent_llm_model_id is not None:
        await _sync_agent_subagent_model(agent_id, request.subagent_llm_model_id)
    return await _agent_row_to_dict(row)


@router.get("/agents")
async def list_agents() -> list[dict]:
    from db import PostgresClient
    if not PostgresClient.pool:
        return []
    async with PostgresClient.pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT * FROM agents ORDER BY id ASC"
        )
    return [await _agent_row_to_dict(row) for row in rows]


@router.get("/agents/{agent_id}")
async def get_agent(agent_id: int) -> dict:
    from db import PostgresClient
    if not PostgresClient.pool:
        raise HTTPException(503, "Database not available")
    async with PostgresClient.pool.acquire() as conn:
        row = await conn.fetchrow("SELECT * FROM agents WHERE id=$1", agent_id)
    if not row:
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
async def update_agent(agent_id: int, request: UpdateAgentRequest) -> dict:
    from db import PostgresClient
    if not PostgresClient.pool:
        raise HTTPException(503, "Database not available")

    # Build dynamic SET clause from non-None fields
    updates = []
    params: list[Any] = [agent_id]
    param_idx = 2

    # main_llm_model_id 是新主路径：同步角色映射和旧字段 model/llm_config_id
    if request.main_llm_model_id is not None:
        main_model_row = await _resolve_llm_model_with_config(request.main_llm_model_id)
        request.model = main_model_row["model_name"]
        request.llm_config_id = main_model_row["llm_config_id"]

    field_map = {
        "display_name": str, "description": str, "api_key": str, "model": str,
        "system_prompt": str, "max_turns": int, "enabled": bool, "memory_enabled": bool,
        "skill_auto_learn": bool, "scheduler_enabled": bool, "workspace_root": str,
        "allowed_roots": list, "denied_patterns": list, "guardian_enabled": bool,
        "guardian_interval": int, "autonomous_enabled": bool, "llm_config_id": int,
        "thinking_enabled": bool, "reasoning_effort": str,
    }
    for field_name, field_type in field_map.items():
        value = getattr(request, field_name, None)
        if value is not None:
            updates.append(f"{field_name}=${param_idx}")
            params.append(value)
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

    # 允许仅更新角色映射（main_llm_model_id / subagent_llm_model_id）而无其他字段
    has_role_update = (
        request.main_llm_model_id is not None
        or "subagent_llm_model_id" in request.model_fields_set
    )
    if not updates and not has_role_update:
        raise HTTPException(400, "No fields to update")

    if updates:
        updates.append("updated_at=now()")
        set_clause = ", ".join(updates)
        async with PostgresClient.pool.acquire() as conn:
            row = await conn.fetchrow(
                f"UPDATE agents SET {set_clause} WHERE id=$1 RETURNING *", *params
            )
        if not row:
            raise HTTPException(404, f"Agent {agent_id} not found")
    else:
        row = await PostgresClient.get_agent(agent_id)
        if not row:
            raise HTTPException(404, f"Agent {agent_id} not found")

    if request.main_llm_model_id is not None:
        await PostgresClient.upsert_agent_llm_role_mapping(agent_id, "main_agent", request.main_llm_model_id)
    if "subagent_llm_model_id" in request.model_fields_set:
        await _sync_agent_subagent_model(agent_id, request.subagent_llm_model_id)
    return await _agent_row_to_dict(row)


@router.delete("/agents/{agent_id}")
async def delete_agent(agent_id: int) -> dict:
    from db import PostgresClient
    if not PostgresClient.pool:
        raise HTTPException(503, "Database not available")
    if agent_id == 1:
        raise HTTPException(400, "Cannot delete the default agent")
    async with PostgresClient.pool.acquire() as conn:
        result = await conn.execute("DELETE FROM agents WHERE id=$1", agent_id)
    if result.endswith("0"):
        raise HTTPException(404, f"Agent {agent_id} not found")
    return {"ok": True, "msg": f"Agent {agent_id} deleted"}


@router.post("/agents/{agent_id}/toggle")
async def toggle_agent(agent_id: int) -> dict:
    from db import PostgresClient
    if not PostgresClient.pool:
        raise HTTPException(503, "Database not available")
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
    # 附加 LLM 角色映射（main_agent / subagent），供前端回显
    agent_id = d.get("id")
    main_model_id: int | None = None
    subagent_model_id: int | None = None
    role_mappings: dict[str, Any] = {}
    try:
        from db import PostgresClient
        if PostgresClient.pool and agent_id is not None:
            mappings = await PostgresClient.list_agent_llm_role_mappings(agent_id)
            for m in mappings:
                role = m.get("role")
                entry = {
                    "llm_model_id": m.get("llm_model_id"),
                    "model_name": m.get("model_name"),
                    "llm_config_id": m.get("llm_config_id"),
                    "config_name": m.get("config_name"),
                    "model_enabled": m.get("model_enabled"),
                    "config_enabled": m.get("config_enabled"),
                }
                role_mappings[role] = entry
                if role == "main_agent":
                    main_model_id = m.get("llm_model_id")
                elif role == "subagent":
                    subagent_model_id = m.get("llm_model_id")
    except Exception:
        pass
    d["main_llm_model_id"] = main_model_id
    d["subagent_llm_model_id"] = subagent_model_id
    d["llm_role_mappings"] = role_mappings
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


class UpdateConversationRequest(BaseModel):
    title: str | None = None
    system_prompt: str | None = None
    model: str | None = None
    llm_model_id: int | None = None


class SendMessageRequest(BaseModel):
    content: str = Field(..., min_length=1)
    max_turns: int | None = Field(default=None, ge=1)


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
async def create_conversation(request: CreateConversationRequest) -> dict:
    from db import PostgresClient

    title = request.title
    system_prompt = request.system_prompt
    model = request.model
    llm_model_id = request.llm_model_id

    if llm_model_id is not None:
        model_row = await _resolve_llm_model_with_config(llm_model_id)
        model = model_row["model_name"]
    elif request.agent_id:
        role_row = await PostgresClient.resolve_agent_llm_role(request.agent_id, "main_agent")
        if role_row:
            llm_model_id = role_row.get("llm_model_id")
            model = role_row.get("model_name") or model

    if request.agent_id and (not system_prompt or not model):
        agent = await PostgresClient.get_agent(request.agent_id)
        if agent:
            system_prompt = system_prompt or agent.get("system_prompt") or ""
            model = model or agent.get("model") or ""
            title = title or agent.get("display_name") or agent.get("name") or "新对话"

    conv = await PostgresClient.create_conversation(
        title=title,
        system_prompt=system_prompt,
        model=model,
        agent_id=request.agent_id,
        llm_model_id=llm_model_id,
    )
    return conv


@router.get("/conversations")
async def list_conversations(limit: int = 50) -> list[dict]:
    from db import PostgresClient
    return await PostgresClient.list_conversations(limit=limit)


@router.get("/conversations/{conv_id}")
async def get_conversation(conv_id: str) -> dict:
    from db import PostgresClient
    conv = await PostgresClient.get_conversation(conv_id)
    if not conv:
        raise HTTPException(status_code=404, detail="conversation not found")
    messages = await PostgresClient.get_messages(conv_id)
    return {"conversation": conv, "messages": messages}


@router.delete("/conversations/{conv_id}")
async def delete_conversation(conv_id: str) -> dict:
    from db import PostgresClient
    # 如果有正在运行的任务，先取消
    task = _CONV_TASKS.pop(conv_id, None)
    if task and not task.done():
        task.cancel()
    deleted = await PostgresClient.delete_conversation(conv_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="conversation not found")
    return {"deleted": True}


@router.patch("/conversations/{conv_id}")
async def update_conversation(conv_id: str, request: UpdateConversationRequest) -> dict:
    from db import PostgresClient
    fields = {k: v for k, v in request.model_dump(exclude_none=True).items()}
    if not fields:
        raise HTTPException(status_code=400, detail="no fields to update")
    conv = await PostgresClient.update_conversation(conv_id, **fields)
    if not conv:
        raise HTTPException(status_code=404, detail="conversation not found")
    return conv


@router.post("/conversations/{conv_id}/messages")
async def send_message(conv_id: str, request: SendMessageRequest):
    from db import PostgresClient

    # 检查对话存在
    conv = await PostgresClient.get_conversation(conv_id)
    if not conv:
        raise HTTPException(status_code=404, detail="conversation not found")

    # 检查是否已有运行中的任务
    existing = _CONV_TASKS.get(conv_id)
    if existing and not existing.done():
        raise HTTPException(status_code=409, detail="a task is already running for this conversation")

    # 保存用户消息
    user_msg = await PostgresClient.add_message(conv_id, "user", request.content)
    # 创建 assistant 占位消息
    assistant_msg = await PostgresClient.add_message(conv_id, "assistant", "", status="streaming")
    assistant_msg_id = assistant_msg["id"]

    # 刷新对话时间
    await PostgresClient.touch_conversation(conv_id)

    # 首次对话自动用用户输入截断做标题
    if conv.get("title") == "新对话":
        title = request.content[:30] + ("..." if len(request.content) > 30 else "")
        await PostgresClient.update_conversation(conv_id, title=title)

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
            from agent.llm_bridge import LLMBridge

            config = AgentConfig()
            # 从关联 Agent 加载 api_key / model / system_prompt / max_turns，始终以 Agent 当前配置为准
            # 注意：AgentConfig 没有 system_prompt 字段，用局部变量承接，避免 AttributeError
            agent_id = conv.get("agent_id")
            agent_system_prompt = ""
            if agent_id:
                agent_row = await PostgresClient.get_agent(agent_id)
                if agent_row:
                    if agent_row.get("api_key"):
                        config.api_key = agent_row["api_key"]
                    if agent_row.get("model"):
                        config.model = agent_row["model"]
                    if agent_row.get("llm_config_id"):
                        config.llm_config_id = agent_row["llm_config_id"]
                    if agent_row.get("system_prompt"):
                        agent_system_prompt = agent_row["system_prompt"]
                    if agent_row.get("max_turns"):
                        config.max_turns = agent_row["max_turns"]
                    # agent 级思考模式
                    config.thinking_enabled = bool(agent_row.get("thinking_enabled", False))
                    config.reasoning_effort = agent_row.get("reasoning_effort") or ""
            # system_prompt：对话级覆盖优先，否则用 Agent 当前配置
            effective_system_prompt = conv.get("system_prompt") or agent_system_prompt or ""

            # 构建历史消息上下文
            history = await PostgresClient.get_messages(conv_id)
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

            llm_override = None
            conv_llm_model_id = conv.get("llm_model_id")
            if conv_llm_model_id:
                model_row = await _resolve_llm_model_with_config(conv_llm_model_id)
                llm_override = LLMBridge(
                    {
                        "id": model_row.get("llm_config_id"),
                        "name": model_row.get("name"),
                        "base_url": model_row.get("base_url"),
                        "chat_path": model_row.get("chat_path"),
                        "api_key": model_row.get("api_key"),
                        "protocol": model_row.get("protocol"),
                        "enabled": model_row.get("config_enabled"),
                        "timeout_seconds": model_row.get("timeout_seconds"),
                        "max_retries": model_row.get("max_retries"),
                        # agent 级思考模式（LLMBridge 只认 llm_config dict）
                        "thinking_enabled": getattr(config, "thinking_enabled", False),
                        "reasoning_effort": getattr(config, "reasoning_effort", ""),
                    },
                    model_row["model_name"],
                )

            agent = GenericAgent(config, agent_id=agent_id, llm=llm_override, tools=_build_tool_registry())
            # 注入事件出口：子 agent spawn 时把 subagent_* 事件透传回主对话 SSE 流。
            agent.set_event_sink(on_event)
            llm = await agent._ensure_llm()
            tools = await agent._ensure_tools()
            handler = _BH(tools_registry=tools, max_turns=request.max_turns or config.max_turns)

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
            ):
                final_content = item.get("data", final_content)

            # 更新 assistant 消息为完成状态，并持久化工具调用供历史回放。
            await PostgresClient.update_message(
                assistant_msg_id,
                content=final_content,
                tool_calls=collected_tool_calls or None,
                tool_results=collected_tool_results or None,
                status="done",
            )
            await queue.put({"type": "end"})
        except asyncio.CancelledError:
            await PostgresClient.update_message(assistant_msg_id, status="error", error="已中止")
            await queue.put({"type": "end"})
        except Exception as e:
            error_text = "".join(traceback.format_exception_only(type(e), e)).strip()
            await PostgresClient.update_message(assistant_msg_id, status="error", error=error_text)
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


@router.post("/conversations/{conv_id}/abort")
async def abort_conversation(conv_id: str) -> dict:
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


async def _get_chat_conversation_or_404(conv_id: str) -> dict:
    from db import PostgresClient
    conv = await PostgresClient.get_conversation(conv_id)
    if not conv or conv.get("kind") != "chat":
        raise HTTPException(status_code=404, detail="conversation not found")
    return conv


@router.post("/chat/conversations")
async def create_chat_conversation(request: CreateChatConversationRequest) -> dict:
    from db import PostgresClient
    return await PostgresClient.create_conversation(
        title=request.title,
        system_prompt=request.system_prompt,
        model=request.model,
        kind="chat",
        chat_settings=request.chat_settings,
    )


@router.get("/chat/conversations")
async def list_chat_conversations(limit: int = 50) -> list[dict]:
    from db import PostgresClient
    return await PostgresClient.list_conversations(limit=limit, kind="chat")


@router.get("/chat/conversations/{conv_id}")
async def get_chat_conversation(conv_id: str) -> dict:
    from db import PostgresClient
    conv = await _get_chat_conversation_or_404(conv_id)
    messages = await PostgresClient.get_messages(conv_id)
    return {"conversation": conv, "messages": messages}


@router.delete("/chat/conversations/{conv_id}")
async def delete_chat_conversation(conv_id: str) -> dict:
    from db import PostgresClient
    await _get_chat_conversation_or_404(conv_id)
    deleted = await PostgresClient.delete_conversation(conv_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="conversation not found")
    return {"deleted": True}


@router.patch("/chat/conversations/{conv_id}")
async def update_chat_conversation(conv_id: str, request: UpdateChatConversationRequest) -> dict:
    from db import PostgresClient
    await _get_chat_conversation_or_404(conv_id)
    fields = {k: v for k, v in request.model_dump(exclude_none=True).items()}
    if not fields:
        raise HTTPException(status_code=400, detail="no fields to update")
    conv = await PostgresClient.update_conversation(conv_id, **fields)
    if not conv:
        raise HTTPException(status_code=404, detail="conversation not found")
    return conv


@router.post("/chat/conversations/{conv_id}/messages")
async def append_chat_message(conv_id: str, request: AppendChatMessageRequest) -> dict:
    from db import PostgresClient
    conv = await _get_chat_conversation_or_404(conv_id)
    msg = await PostgresClient.add_message(
        conv_id, request.role, request.content, status=request.status, error=request.error,
        media=request.media,
    )
    await PostgresClient.touch_conversation(conv_id)
    # 首条用户消息自动取标题
    if conv.get("title") == "新对话" and request.role == "user" and request.content:
        title = request.content[:30] + ("..." if len(request.content) > 30 else "")
        await PostgresClient.update_conversation(conv_id, title=title)
    return msg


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

