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


@router.post("/agents")
async def create_agent(request: CreateAgentRequest) -> dict:
    from db import PostgresClient
    if not PostgresClient.pool:
        raise HTTPException(503, "Database not available")
    async with PostgresClient.pool.acquire() as conn:
        try:
            row = await conn.fetchrow(
                """
                INSERT INTO agents(
                    name, display_name, description, api_key, model, system_prompt, max_turns,
                    enabled, memory_enabled, skill_auto_learn, scheduler_enabled, mcp_servers,
                    workspace_root, allowed_roots, denied_patterns,
                    guardian_enabled, guardian_interval, autonomous_enabled
                ) VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12::jsonb,$13,$14,$15,$16,$17,$18)
                RETURNING id, name, display_name, description, api_key, model, system_prompt, max_turns,
                    enabled, memory_enabled, skill_auto_learn, scheduler_enabled, mcp_servers,
                    workspace_root, allowed_roots, denied_patterns,
                    guardian_enabled, guardian_interval, autonomous_enabled,
                    created_at, updated_at
                """,
                request.name, request.display_name or request.name, request.description,
                request.api_key, request.model, request.system_prompt, request.max_turns,
                request.enabled, request.memory_enabled, request.skill_auto_learn,
                request.scheduler_enabled, json.dumps(request.mcp_servers, ensure_ascii=False),
                request.workspace_root, request.allowed_roots, request.denied_patterns,
                request.guardian_enabled, request.guardian_interval, request.autonomous_enabled,
            )
            return _agent_row_to_dict(row)
        except Exception as e:
            if "unique" in str(e).lower() or "duplicate" in str(e).lower():
                raise HTTPException(409, f"Agent name '{request.name}' already exists")
            raise HTTPException(500, str(e))


@router.get("/agents")
async def list_agents() -> list[dict]:
    from db import PostgresClient
    if not PostgresClient.pool:
        return []
    async with PostgresClient.pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT * FROM agents ORDER BY id ASC"
        )
    return [_agent_row_to_dict(row) for row in rows]


@router.get("/agents/{agent_id}")
async def get_agent(agent_id: int) -> dict:
    from db import PostgresClient
    if not PostgresClient.pool:
        raise HTTPException(503, "Database not available")
    async with PostgresClient.pool.acquire() as conn:
        row = await conn.fetchrow("SELECT * FROM agents WHERE id=$1", agent_id)
    if not row:
        raise HTTPException(404, f"Agent {agent_id} not found")
    result = _agent_row_to_dict(row)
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

    field_map = {
        "display_name": str, "description": str, "api_key": str, "model": str,
        "system_prompt": str, "max_turns": int, "enabled": bool, "memory_enabled": bool,
        "skill_auto_learn": bool, "scheduler_enabled": bool, "workspace_root": str,
        "allowed_roots": list, "denied_patterns": list, "guardian_enabled": bool,
        "guardian_interval": int, "autonomous_enabled": bool,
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
    return _agent_row_to_dict(row)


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


def _agent_row_to_dict(row) -> dict:
    """Convert an agent DB row to a JSON-serializable dict."""
    d = dict(row)
    # Serialize datetime fields
    for key in ("created_at", "updated_at"):
        if key in d and d[key] is not None:
            d[key] = d[key].isoformat()
    # Mask API key in responses
    if "api_key" in d and d["api_key"]:
        key = d["api_key"]
        if len(key) > 8:
            d["api_key_masked"] = key[:4] + "****" + key[-4:]
        else:
            d["api_key_masked"] = "****"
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


class UpdateConversationRequest(BaseModel):
    title: str | None = None
    system_prompt: str | None = None
    model: str | None = None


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
    }


# ── 对话端点 ────────────────────────────────────────────────────────

@router.post("/conversations")
async def create_conversation(request: CreateConversationRequest) -> dict:
    from db import PostgresClient
    conv = await PostgresClient.create_conversation(
        title=request.title,
        system_prompt=request.system_prompt,
        model=request.model,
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

    async def on_event(event: dict):
        await queue.put(event)

    async def run_agent():
        try:
            from agent.agent_main import GenericAgent
            from agent.agent_loop import agent_runner_loop, BaseHandler as _BH

            # 构建历史消息上下文
            history = await PostgresClient.get_messages(conv_id)
            initial_messages: list[dict] = []
            if conv.get("system_prompt"):
                initial_messages.append({"role": "system", "content": conv["system_prompt"]})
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

            config = AgentConfig()
            if conv.get("model"):
                config.model = conv["model"]
            agent = GenericAgent(config, tools=_build_tool_registry())
            handler = _BH(tools_registry=agent.tools, max_turns=request.max_turns or config.max_turns)

            final_content = ""
            async for item in agent_runner_loop(
                agent.llm,
                system_prompt=conv.get("system_prompt", ""),
                user_input=request.content,
                handler=handler,
                tools_schema=agent.tools.get_schema(),
                max_turns=request.max_turns or config.max_turns,
                on_event=on_event,
                initial_messages=initial_messages if initial_messages else None,
            ):
                final_content = item.get("data", final_content)

            # 更新 assistant 消息为完成状态
            await PostgresClient.update_message(assistant_msg_id, content=final_content, status="done")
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

