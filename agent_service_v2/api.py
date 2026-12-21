from __future__ import annotations

import asyncio
import base64
import json
import os
import mimetypes
import time
import traceback
import uuid
from pathlib import Path
from typing import Any, Literal, TYPE_CHECKING

from fastapi import APIRouter, HTTPException, Depends, Header, Query, Request
from fastapi.responses import FileResponse, StreamingResponse
from loguru import logger
from pydantic import BaseModel, Field

from agent_service_v2.config import AgentConfig, DEFAULT_MAX_TURNS
from agent_service_v2.context_manager import rebuild_history_messages
from agent_service_v2.turn_writer import ConversationTurnWriter
from agent_service_v2.memory import MemorySystem
from agent_service_v2.tools import ToolContext, ToolRegistry
from agent_service_v2 import conversation_hub, conversation_state, conversation_store, realtime, scene_context, run_state
# 审批超时中止本轮的信号异常（仅 stdlib 依赖，模块级导入无循环风险）。
from user_platform.node_client.approvals import ApprovalDenied, ApprovalTimeout
from db import PostgresClient
import uuid as _uuid_mod

if TYPE_CHECKING:
    from agent_service_v2.agent_main import GenericAgent


router = APIRouter(prefix="/agent", tags=["agent"])

_REASONING_EFFORTS = {"", "low", "medium", "high", "xhigh"}

# 审批等待时长的可配置区间。0 = 不过期（一直等人裁决）；下限 60s 是为了避免
# 配出「卡片还没看到就过期」的值；上限 7 天纯属兜底——审批挂起会钉住 asyncio
# task + SSE 连接 + 绑定的节点 PTY，且注册表是纯内存的，重启即丢。
_APPROVAL_TIMEOUT_MIN_SECONDS = 60
_APPROVAL_TIMEOUT_MAX_SECONDS = 7 * 24 * 60 * 60


def _validate_approval_timeout(value: int | None) -> None:
    """校验 approval_timeout_seconds：0 或 [60, 7 天]，越界抛 400。"""
    if value is None:
        return
    seconds = int(value)
    if seconds == 0:
        return
    if seconds < _APPROVAL_TIMEOUT_MIN_SECONDS or seconds > _APPROVAL_TIMEOUT_MAX_SECONDS:
        raise HTTPException(
            status_code=400,
            detail="approval_timeout_seconds 必须为 0（不过期）或 60 秒到 7 天之间",
        )


def _normalize_reasoning_effort(value: str | None) -> str:
    effort = (value or "").strip().lower()
    if effort == "max":
        effort = "xhigh"
    if effort not in _REASONING_EFFORTS:
        raise HTTPException(status_code=400, detail="reasoning_effort 必须为 low/medium/high/xhigh 或空")
    return effort

# 附件上传上限与「按文本发给模型」的 mime 白名单。
_ATTACHMENT_LIMIT = 10 << 20  # 10 MiB
_TEXTUAL_MIMES = {
    "application/json",
    "application/xml",
    "application/javascript",
    "application/x-yaml",
    "application/yaml",
    "application/toml",
}


async def _read_attachment_body(request: Request) -> bytes:
    """读取原始附件字节，超限即 413，空则 400。"""
    raw = await request.body()
    if not raw:
        raise HTTPException(status_code=400, detail="附件内容为空")
    if len(raw) > _ATTACHMENT_LIMIT:
        raise HTTPException(status_code=413, detail="附件不能超过 10 MiB")
    return raw


def _attachment_target(root: str, conv_id: str, filename: str) -> tuple[str, Path]:
    """把 root/.chat-attachments/<conv_id>/<uuid>-<safe> 解析成 (相对路径, 绝对路径)。

    剥目录 + 白名单字符 + uuid 前缀，并校验最终路径落在 root 内（防穿越）。
    """
    safe_name = Path(filename.replace("\\", "/")).name
    safe_name = "".join(ch if ch.isalnum() or ch in ("-", "_", ".") else "_" for ch in safe_name)
    if safe_name in ("", ".", ".."):
        safe_name = "attachment.bin"
    safe_conv = "".join(ch for ch in conv_id if ch.isalnum() or ch in ("-", "_")) or "conv"
    relative = f".chat-attachments/{safe_conv}/{uuid.uuid4().hex}-{safe_name}"
    base = Path(root).resolve()
    target = (base / relative).resolve()
    if not target.is_relative_to(base):
        raise HTTPException(status_code=400, detail="非法的附件路径")
    target.parent.mkdir(parents=True, exist_ok=True)
    return relative, target


# ── Agent → 用户 文件/图片展示（outbound media）──────────────────────────
# _media_part_from_result / _collect_attachment_media 已移到 agent.context_manager，
# 与定时任务路径（agent/scheduler.py 的 on_event）共用，避免两边各抄一份漂移。
# 这里直接 import 使用，不再重复定义。


# ── 调用者鉴权 ────────────────────────────────────────────────────────
# 一套 /agent/* 接口同时服务两类调用者：
#   - C 端用户（user_platform session cookie）：get_agent_caller 返回其 user_id(str)，
#     数据按 user_id 隔离（只看/管自己的 + 平台公共 Agent）。
#   - 管理员（/admin/login 换取的 Bearer token）：返回 None，不过滤，保持旧行为。
# 两者都拿不到 → 401。

async def _resolve_agent_int_id(agent_ref: str | int) -> int:
    """Resolve agent reference (int or UUID) to internal agents.id (int)"""
    if not PostgresClient.pool:
        raise HTTPException(503, "Database not available")
    if isinstance(agent_ref, int):
        return agent_ref
    ref = str(agent_ref or "").strip()
    if ref.isdigit():
        return int(ref)
    try:
        eid = _uuid_mod.UUID(ref)
    except (TypeError, ValueError):
        raise HTTPException(404, f"Agent {ref} not found")
    async with PostgresClient.pool.acquire() as conn:
        rid = await conn.fetchval("SELECT id FROM agents WHERE env_id=$1", eid)
    if rid is None:
        raise HTTPException(404, f"Agent {ref} not found")
    return int(rid)


async def _agent_id_from_path(agent_id: str) -> int:
    """For FastAPI route parameter, resolve env UUID to int"""
    return await _resolve_agent_int_id(agent_id)


async def _resolve_user_from_session() -> str | None:
    """从 user_platform C 端 session cookie 解析当前用户 id；无则 None。"""
    try:
        from admin import _current_user_cookie
        from user_platform.session import session_store, USER_SESSION_COOKIE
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


async def _resolve_agent_owner(caller: str | None) -> str:
    """create_agent 的 owner 落库值。

    caller 为 uid（C 端用户或经 C 端 session 登录的管理员）时直接用它；caller=None
    （仅应急管理员 Bearer）时解析到一个真实 admin user id 作为 owner，避免落库
    user_id=NULL 变成全员可见的平台 Agent。团队共享改由显式 is_team_shared 表达。
    """
    if caller is not None:
        return caller
    from user_platform.deps import _ensure_emergency_admin
    admin = await _ensure_emergency_admin()
    return str(admin.id)


async def _resolve_team_id_safe(user_id: str) -> str | None:
    """解析用户所属 team；失败返回 None（不阻断建 agent）。"""
    try:
        from user_platform.deps import resolve_team_id
        return await resolve_team_id(user_id)
    except Exception:
        return None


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


class SopCreateRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=255)
    description: str = ""
    content: str = ""


class SopUpdateRequest(BaseModel):
    name: str | None = None
    description: str | None = None
    content: str | None = None
    enabled: bool | None = None
    expected_revision: int | None = None


class MemoryResponse(BaseModel):
    l1_insights: list[dict[str, Any]]
    l2_facts: list[dict[str, Any]]
    l4_archive: list[dict[str, Any]]


_TASKS: dict[str, AgentTaskResponse] = {}
_TASK_HANDLES: dict[str, asyncio.Task] = {}
_AGENT_CONFIG = AgentConfig()

# supervisor 模式的常驻红线（api.py 与 cdp_chat_service.py 两个注入点共用同一份，
# 防止两处文案漂移）。只内联红线关键句 + SOP 路径——SOP 正文（5KB）不进 prompt，
# 让模型 file_read；本仓库 agent 侧无 prompt cache，正文常驻是纯开销。
_SUPERVISOR_HINT = (
    "\n\n[Supervisor Mode] You supervise; you do NOT do the work. Never perform the "
    "task yourself — no file_write/file_patch, no side-effect code_run, no browser "
    "actions. Only read-only probing is allowed (file_read, web read_page, read-only "
    "inspect). Your loop: decompose the user's goal → spawn_subagent (role: "
    "explore|verify|build, self-contained task brief) → verify its evidence → rework "
    "via a new spawn if it fails. Delegation is your default action, not a last "
    "resort. Read memory/sop/supervisor_sop.md first for the full SOP."
)


def _build_tool_registry(agent_id: int | None = None, owner_user_id: str | None = None) -> ToolRegistry:
    """Build the fixed GA tool registry (GA atomic tools + capability_call).

    owner_user_id 传当前发起者（C 端 uid）：capability_call 建定时任务时用它落归属，
    否则任务 user_id 为 NULL、用户态列表看不到。
    """
    return ToolRegistry(ToolContext(AgentConfig()), agent_id=agent_id, owner_user_id=owner_user_id)


@router.post("/task", response_model=AgentTaskResponse)
async def create_task(
    request: AgentTaskRequest,
    caller: str | None = Depends(get_agent_caller),
) -> AgentTaskResponse:
    """创建一次性 Agent 任务：立即返回 task_id（status=queued），后台异步执行。

    任务不经对话/事件流，结果只落在 GET /task/{task_id} 轮询的进程内任务表。

    2026-11-20 安全修复：补鉴权依赖（原匿名可建任务）；且 workspace_root /
    allowed_roots / denied_patterns 等文件系统面配置不再由请求任意指定
    （非管理员调用方一律忽略，用安全缺省）。
    """
    task_id = uuid.uuid4().hex
    task_state = AgentTaskResponse(task_id=task_id, status="queued")
    _TASKS[task_id] = task_state
    _TASK_HANDLES[task_id] = asyncio.create_task(_run_agent_task(task_id, request, caller))
    return task_state


@router.get("/task/{task_id}", response_model=AgentTaskResponse)
async def get_task(
    task_id: str,
    _caller: str | None = Depends(get_agent_caller),
) -> AgentTaskResponse:
    """查询一次性任务状态；task_id 未找到 → 404。"""
    task_state = _TASKS.get(task_id)
    if task_state is None:
        raise HTTPException(status_code=404, detail="task not found")
    return task_state


@router.post("/task/{task_id}/abort", response_model=AgentTaskResponse)
async def abort_task(
    task_id: str,
    _caller: str | None = Depends(get_agent_caller),
) -> AgentTaskResponse:
    """中止一次性任务：cancel 后台协程，queued/running 翻成 aborted（已结束的不改）。"""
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


@router.post("/task-mcp-refresh")
async def lubricant_task_mcp_refresh(request: Request) -> dict:
    """节点润滑服务的 MCP token 自愈：任务子 Key 换现签 wire spec。

    节点上跑的会话 403（identity token 过期/被轮换）时，润滑服务持任务子 Key
    （spec.llm.apiKey，即 task.api_key_id 对应的网关 Key，节点本来就持有）回这里
    取新 wire spec——``task_service._principal_mcp_specs`` 现签 identity token，
    与派发同源同形状。鉴权 fail closed：Bearer Key 缺失/查不到 → 403；任务定位
    靠 key→task 一一对应（每任务派发时复制独享子 Key，task.api_key_id 唯一），
    对不上一律 403。body 的 taskId 可选（runner 的 runId 是随机数不是任务 id，
    不能信）；带了就必须与 key 匹配。

    响应：{"ok": true, "mcps": [wire spec...]}——relative url 由节点按网关
    origin 自拼，与派发线同语义。
    """
    from db import PostgresClient

    auth = (request.headers.get("authorization") or "").strip()
    key = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
    if not key:
        raise HTTPException(status_code=401, detail="missing bearer key")

    try:
        body = await request.json()
    except Exception:
        body = {}
    task_id = str((body or {}).get("taskId") or "").strip()

    key_row = await PostgresClient.get_api_key_by_key(key)
    if not key_row or key_row.get("disabled") or not key_row.get("key"):
        raise HTTPException(status_code=403, detail="invalid key")
    try:
        key_id = int(key_row["id"])
    except (KeyError, TypeError, ValueError):
        raise HTTPException(status_code=403, detail="invalid key")

    from user_platform.models_task import Task

    task: Task | None = None
    if task_id:
        # 带 taskId 就必须与 key 匹配——防拿 key 枚举/串刷其它任务
        task = await Task.filter(id=task_id, api_key_id=key_id).first()
        if task is None:
            raise HTTPException(status_code=403, detail="key does not match task")
    else:
        # 子 Key 是每任务复制的独享 Key（task.api_key_id 唯一）；解析不出唯一
        # 任务（历史任务共用 Key 等）按 fail closed 收口
        task = await Task.filter(api_key_id=key_id).order_by("-updated_at").first()
        if task is None:
            raise HTTPException(status_code=403, detail="no task bound to key")

    from user_platform.task_service import task_service

    specs = await task_service._principal_mcp_specs(task)
    return {"ok": True, "mcps": specs}


@router.get("/status", response_model=AgentStatusResponse)
async def get_status() -> AgentStatusResponse:
    """汇总本进程内一次性任务的计数（total/queued/running/active/completed/failed/aborted）。"""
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
    """返回 Agent 工具注册表全量 schema（GA 原子工具 + capability_call）。"""
    return ToolsSchemaResponse(tools=_build_tool_registry().get_schema())


@router.get("/sops")
async def list_sops(caller: str | None = Depends(get_agent_caller)) -> dict:
    """列出 SOP 资源目录（含停用条目）并附每条正文；写操作仅管理员。"""
    # SOP 目录退役：数据源切到 Skill 库（响应形状保持旧契约，前端不断链）。
    from user_platform.models_skill import AgentSkill as _AS

    rows_raw = await _AS.filter(
        source_type="builtin", enabled=True, is_deleted=False,
    ).order_by("name")
    rows = [
        {
            "id": str(r.id), "name": r.name,
            "description": r.admin_description or r.description or "",
            "filename": f"{r.name}.md", "category": (r.admin_tags or [""])[0],
            "enabled": True, "is_builtin": True, "revision": 1,
            "updated_at": r.updated_at.isoformat() if r.updated_at else None,
            "exists": True, "content": "",
        }
        for r in rows_raw
    ]
    return {"sops": rows}


@router.post("/sops")
async def _sop_write_retired() -> dict:
    raise HTTPException(410, "SOP 资源写操作已退役：请改用 Skill（/resources Skill Tab 或 PUT /agents/{id}/skills）")



@router.patch("/sops/{sop_id}")
async def _sop_write_retired() -> dict:
    raise HTTPException(410, "SOP 资源写操作已退役：请改用 Skill（/resources Skill Tab 或 PUT /agents/{id}/skills）")



@router.delete("/sops/{sop_id}")
async def _sop_write_retired() -> dict:
    raise HTTPException(410, "SOP 资源写操作已退役：请改用 Skill（/resources Skill Tab 或 PUT /agents/{id}/skills）")



@router.get("/skills")
async def get_skills(category: str | None = None, limit: int = 100) -> dict:
    """Skill 目录（SOP→Skill 接桥）：返回 Skill 库的内置+全局条目。

    供能力面板/管理页消费；`category` 按标签过滤，`limit` 截断。
    """
    from user_platform.models_skill import AgentSkill

    rows = await AgentSkill.filter(
        is_deleted=False, enabled=True, scope_type="global",
        source_type__in=("builtin", "upload"),
    ).order_by("source_type", "name")
    skills = []
    for row in rows:
        tags = row.admin_tags or []
        if category and category not in tags:
            continue
        skills.append({
            "id": str(row.id),
            "name": row.name,
            "description": row.admin_description or row.description or "",
            "tags": tags,
            "source_type": row.source_type,
            "is_builtin": row.source_type == "builtin",
        })
        if len(skills) >= limit:
            break
    return {"skills": skills}


class SetAgentSkillsRequest(BaseModel):
    skill_ids: list[str] = Field(default_factory=list)


@router.put("/agents/{agent_id}/skills")
async def set_agent_skills(
    request: SetAgentSkillsRequest, agent_id: int = Depends(_agent_id_from_path), caller: str | None = Depends(get_agent_caller),
) -> dict:
    """把 Agent 绑定的 Skill 设为 ``skill_ids`` 全集（能力面板保存用）。

    全量替换语义，与 PUT /agents/{id}/sops 同构。保存后立即物化
    （sync_agent_skills：写 memory/skill/ + 重建 L1 路由），不等问题跑
    下一轮 _ensure_resources 才生效。
    """
    from db import PostgresClient
    from agent_service_v2.skill_runtime import (
        bind_skill, list_bound_skill_ids, sync_agent_skills, unbind_skill,
    )

    if not PostgresClient.pool:
        raise HTTPException(503, "Database not available")
    # 配置写面：能力面板保存，仅创建者与管理员。
    await _require_agent_manage(agent_id, caller)

    target = {str(s).strip() for s in request.skill_ids if str(s).strip()}
    current = set(await list_bound_skill_ids(agent_id))
    for skill_id in current - target:
        try:
            await unbind_skill(agent_id, skill_id)
        except Exception as exc:  # noqa: BLE001 - best-effort per-item
            logger.warning("[agent] unbind skill %s from %s failed: %s", skill_id, agent_id, exc)
    for skill_id in target - current:
        try:
            await bind_skill(agent_id, skill_id)
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(400, f"绑定 Skill {skill_id} 失败：{exc}")
    try:
        await sync_agent_skills(agent_id)
    except Exception as exc:  # noqa: BLE001 — 物化失败不挡保存
        logger.warning("[agent] skill sync after bind failed agent=%s: %s", agent_id, exc)
    return {"ok": True, "bound_ids": await list_bound_skill_ids(agent_id)}


@router.get("/memory", response_model=MemoryResponse)
async def get_memory(limit: int = 50) -> MemoryResponse:
    """Deprecated legacy endpoint; GA memory subsystem removed in D6 unification."""
    return MemoryResponse(l1_insights=[], l2_facts=[], l4_archive=[])


@router.get("/config")
async def get_config() -> dict[str, Any]:
    """读取 Agent 主配置快照（内存态 AgentConfig）。"""
    return _AGENT_CONFIG.to_dict()


@router.post("/config")
async def update_config(config_update: dict[str, Any]) -> dict[str, Any]:
    """合并更新 Agent 主配置（仅覆盖传入键）。

    调度总开关已下线：调度意图只来自 per-agent 开关与任务创建/启用。
    """
    global _AGENT_CONFIG
    merged = _AGENT_CONFIG.to_dict()
    merged.update(config_update)
    _AGENT_CONFIG = AgentConfig.from_dict(merged)
    # 调度闸门不再有主配置总开关（agent.scheduler_enabled 已删）：调度意图只来自
    # per-agent 开关（/agents CRUD 里 _ensure_scheduler_running）和任务创建/启用。
    return _AGENT_CONFIG.to_dict()


# ---------------------------------------------------------------------------
# Agent CRUD endpoints
# ---------------------------------------------------------------------------

# D11 Access 档位。可使用（=列表可见=能对话/派活）只由这一列决定；配置面另算
# （见 user_platform.agent_access：可管理=创建者+管理员）。与前端 AgentAccessLevel 同口径。
AGENT_ACCESS_LEVELS = ("only_me", "entire_workspace", "specific_people", "specific_squad")


def _jsonb_dict(raw: Any) -> dict:
    """JSONB 列归一成 dict（asyncpg 无 codec 时返回 JSON 文本）。"""
    import json as _json
    if isinstance(raw, str):
        try:
            raw = _json.loads(raw)
        except (_json.JSONDecodeError, TypeError):
            return {}
    return raw if isinstance(raw, dict) else {}


def _jsonb_list(raw: Any) -> list:
    """JSONB 列归一成 list（asyncpg 无 codec 时返回 JSON 文本）。"""
    import json as _json
    if isinstance(raw, str):
        try:
            raw = _json.loads(raw)
        except (_json.JSONDecodeError, TypeError):
            return []
    return list(raw) if isinstance(raw, (list, tuple)) else []


def _normalize_agent_access(
    access: str | None, members: list[str] | None, squad_id: str | None = None,
) -> tuple[str, list[str], str | None]:
    """归一 Access 档位 + 成员表 + 小队：非法档位回落 only_me；非 specific_people 档位
    恒存空成员表、非 specific_squad 档位恒存空小队（避免遗留授权在切回私有后仍生效）。
    成员去空、去重、保序；小队 id 去空白。"""
    level = str(access or "").strip() or "only_me"
    if level not in AGENT_ACCESS_LEVELS:
        level = "only_me"
    squad = str(squad_id or "").strip() or None
    cleaned: list[str] = []
    if level == "specific_people":
        seen: set[str] = set()
        for raw in members or []:
            uid = str(raw or "").strip()
            if uid and uid not in seen:
                seen.add(uid)
                cleaned.append(uid)
    # 成员表只对 specific_people 有意义；小队只对 specific_squad 有意义——其余恒清。
    if level != "specific_squad":
        squad = None
    return level, cleaned, squad


async def _normalize_agent_access_checked(
    access: str | None, members: list[str] | None, squad_id: str | None = None,
) -> tuple[str, list[str], str | None]:
    """``_normalize_agent_access`` + 指定小队的校验：specific_squad 必须绑一个小队且
    小队存在（否则 400，不静默存死 id / 不让空绑当全员放行）。"""
    from user_platform.agent_access import squad_exists

    level, cleaned, squad = _normalize_agent_access(access, members, squad_id)
    if level == "specific_squad":
        if not squad:
            raise HTTPException(400, "指定小队需选择一个小队")
        if not await squad_exists(squad):
            raise HTTPException(400, "指定小队不存在")
    return level, cleaned, squad


class GitConfigIn(BaseModel):
    """一条 git 仓库配置（多 git 支持）：clone 到工作目录下一层子目录 ``name``。"""
    name: str | None = None
    repo_url: str
    git_identity_id: str | None = None
    branch: str | None = None
    # 仓库说明（可选）：给到即写注册表人工描述（manual 状态，AI 不再覆盖）。
    description: str | None = None


class CreateAgentRequest(BaseModel):
    """统一智能体创建入参（D6 收敛）。

    智能体 = 本体（node × provider）+ 身份 + 大脑（网关 Key/模型/映射/thinking）
    + 访问 + metadata（编辑器专属属性）。工作目录运行时派生，不入参。
    """
    name: str = Field(..., min_length=1, max_length=100)
    display_name: str | None = None
    description: str = ""
    # 头像：lucide 预设名或图片 URL（data:/https）；空 = 前端用首字母默认头像。
    icon: str = ""
    enabled: bool = True
    # D6 指令定义：每次 run 注入编辑器的指令（取代旧 system_prompt，后者已退役）。
    instructions: str = ""
    # D11 Access 档位：only_me（默认）/ entire_workspace / specific_people / specific_squad。
    access: str = "only_me"
    # access=specific_people 时列出的成员 uid；其他档位忽略入参、恒存 []。
    access_members: list[str] = []
    # access=specific_squad 时绑定的小队 id；其他档位忽略入参、恒存 NULL。
    access_squad_id: str | None = None
    # 本体：哪台机器上的哪个编辑器。node_id='' = 服务端常驻（内置 lubricant）；
    # 「内置 vs 自定义」不是类型，类型=provider。
    node_id: str = ""
    provider: str = "lubricant"
    project_id: str | None = None
    # 节点编辑器的运行时载体（任务派发链路仍按 env 走）；内置为 NULL。
    env_id: str | None = None
    # 多 git 配置：每条 clone 到工作目录下一层子目录（name 从 URL basename 派生，
    # 冲突递增；UI 可改）。第一条约定的主仓，同步写回 repo_url/git_identity_id 反
    # 规范化列。旧单数字段（repo_url/git_identity_id）继续接受，映射为主仓——
    # 向后兼容 mobile/脚本。
    git_configs: list[GitConfigIn] | None = None
    # 单仓旧字段：给了就以它为主仓（git_configs 缺省时的唯一来源）。
    git_identity_id: str | None = None
    repo_url: str | None = None
    # 工作目录落地方式：``worktree``（默认，平台托管 clone）/ ``external``（采用
    # 节点上已有目录，不 clone，external_path 必填）/ ``fresh``（clone 进用户指定
    # 的 external_path）。没给仓库也没给目录时留空=不准备检出。
    workspace_mode: str | None = None
    external_path: str | None = None
    # 网关秘钥绑定：agent LLM 走网关 dispatch_entry（计费/限流/归属闭环）。
    main_api_key_id: int | None = None
    main_model: str = ""
    # 编辑器模型 → 平台模型映射 {main, slots}（per-provider 形状）。
    model_mapping: dict = {}
    # 思考档位：''|low|medium|high|xhigh（部分编辑器不支持则忽略）。
    thinking: str = ""
    # 部分编辑器专属属性（auto_compact/max_turns/llm_retry_429/subagent_model_map…）。
    metadata: dict = {}


def _coerce_uuid_str(value: str | None) -> str | None:
    """字符串 → 规范 UUID 串；非法返回 None（调用方据此 400，别让 asyncpg 500）。"""
    try:
        return str(uuid.UUID(str(value or "").strip()))
    except (TypeError, ValueError, AttributeError):
        return None


def _normalize_git_configs(
    raw_configs: list[GitConfigIn] | None,
    legacy_repo_url: str | None,
    legacy_identity_id: str | None,
) -> list[dict]:
    """把请求里的 git 配置归一成干净列表（多 git + 单仓旧字段 → 统一形状）。

    ``git_configs`` 给了就用它（每条 name 缺省从 URL basename 派生，此处只做
    形状校验；唯一化在写库时做）；没给且旧字段有值 → 视为单条主仓配置。
    返回 [{name?, repo_url, git_identity_id?, branch?}]，空列表 = 不绑仓库。
    """
    from user_platform.agent_git import repo_name_from_url, safe_repo_name

    configs: list[dict] = []
    if raw_configs:
        for cfg in raw_configs:
            url = (cfg.repo_url or "").strip()
            if not url:
                continue
            if not url.startswith(("https://", "http://", "git@")):
                raise HTTPException(400, "仓库地址必须是 http(s) 或 git@ 形式")
            name = (cfg.name or "").strip() or repo_name_from_url(url)
            try:
                safe_repo_name(name)
            except ValueError as exc:
                raise HTTPException(400, str(exc))
            configs.append({
                "name": name,
                "repo_url": url,
                "git_identity_id": (cfg.git_identity_id or "").strip() or None,
                "branch": (cfg.branch or "").strip() or None,
                "description": (cfg.description or "").strip() or None,
            })
    else:
        url = (legacy_repo_url or "").strip()
        if url:
            if not url.startswith(("https://", "http://", "git@")):
                raise HTTPException(400, "仓库地址必须是 http(s) 或 git@ 形式")
            configs.append({
                "name": repo_name_from_url(url),
                "repo_url": url,
                "git_identity_id": (legacy_identity_id or "").strip() or None,
                "branch": None,
                "description": None,
            })
    return configs


async def _validate_git_config_identities(configs: list[dict], owner_uid: str) -> list[dict]:
    """校验每条配置的 git_identity 都归 owner（git 跟人走，硬校验沿用单仓口径）。

    通过后把 identity 归一成 UUID 字符串（与 agents.git_identity_id 列同形状）。
    """
    identities = [c["git_identity_id"] for c in configs if c.get("git_identity_id")]
    valid: set[str] = set()
    if identities:
        async with PostgresClient.pool.acquire() as conn:
            for gid in dict.fromkeys(identities):
                coerced = _coerce_uuid_str(gid)
                if coerced is None:
                    raise HTTPException(400, "Git 身份不存在或不属于你")
                row_id = await conn.fetchval(
                    "SELECT id FROM mc_git_identities WHERE id=$1 AND user_id::text=$2",
                    uuid.UUID(coerced), owner_uid,
                )
                if row_id is None:
                    raise HTTPException(400, "Git 身份不存在或不属于你")
                valid.add(str(row_id))
    for c in configs:
        if c.get("git_identity_id"):
            c["git_identity_id"] = str(c["git_identity_id"])
    return configs


def _aggregate_provision_state(states: list[str]) -> str:
    """per-repo 状态聚合：任一 failed→failed，任一 provisioning→provisioning，否则 ready。"""
    if "failed" in states:
        return "failed"
    if "provisioning" in states:
        return "provisioning"
    return "ready"


async def _write_git_configs(agent_id: int, configs: list[dict], *, existing: list) -> list:
    """把归一后的 git 配置写入 mc_agent_git_repos（create 全量 / update 按 diff）。

    ``existing`` 是现库的 AgentGitRepo 行（create 传空）。语义：
    * 名字不在请求里 → 删行（目录同步由调用方在 update 流程做——这里只管行）；
    * 请求里的每条：有名字在 existing 中 → 复用该行的 id/目录名（改名=删旧建新，
      已 clone 的目录保留原状由 update 流程同步）；全新 → name 冲突递增后插入。
    * 第一条是主仓：is_primary=True，并返回主仓的 (repo_url, git_identity_id)
      供调用方写回 agents 反规范化列。

    返回 (rows, primary_url, primary_identity) 三元组。
    """
    from user_platform.agent_git import unique_repo_name
    from user_platform.models_environment import AgentGitRepo

    kept_by_name = {row.name: row for row in existing}
    wanted = {c["name"] for c in configs if c.get("name")}
    # 删掉请求里没有的行（update 全量替换语义；create 的 existing 为空不受影响）。
    for row in existing:
        if row.name not in wanted:
            await AgentGitRepo.filter(id=row.id).delete()

    rows: list[AgentGitRepo] = []
    claimed: set[str] = set()  # 本批次已占用的名字（同批两条同名 → 第二条递增）
    primary_url, primary_identity = None, None
    for i, cfg in enumerate(configs):
        name = cfg["name"]
        old = kept_by_name.get(name) if name not in claimed else None
        identity_id = cfg.get("git_identity_id") or None
        if old is not None:
            # 复用行：更新 url/identity/branch（目录名不变，已 clone 的内容保留）。
            claimed.add(name)
            await AgentGitRepo.filter(id=old.id).update(
                repo_url=cfg["repo_url"], git_identity_id=identity_id,
                branch=cfg.get("branch"),
                is_primary=(i == 0),
            )
            rows.append(await AgentGitRepo.get(id=old.id))
        else:
            final_name = await unique_repo_name(agent_id, name) if name in claimed else name
            claimed.add(final_name)
            created = await AgentGitRepo.create(
                agent_id=agent_id, name=final_name, repo_url=cfg["repo_url"],
                git_identity_id=identity_id, branch=cfg.get("branch"),
                is_primary=(i == 0),
                provision_state="provisioning",
            )
            rows.append(created)
        if i == 0:
            primary_url = cfg["repo_url"]
            primary_identity = identity_id
        # 可选 description：给到即写注册表人工描述（manual，AI 永不覆盖）。
        # 注册表/描述失败只日志——描述是增强信息，绝不影响绑定保存。
        if cfg.get("description"):
            try:
                row_for_reg = rows[-1]
                from user_platform.models_environment import find_or_create_repo

                reg, _ = await find_or_create_repo(cfg["repo_url"], owner_user_id=None)
                from user_platform.repo_summary_service import set_manual_description

                # 与注册表现值相同 = 前端只是把「选中仓库时回填的缓存」原样存回，
                # 不能转成 manual——否则 AI 识别从此永远被跳过，点「AI 生成」
                # 只会拿回旧缓存（2026-11-18 用户反馈）。
                same = (
                    str(reg.description or "").strip()
                    == str(cfg["description"] or "").strip()
                )
                if not same:
                    await set_manual_description(reg.id, cfg["description"])
                try:
                    await AgentGitRepo.filter(id=row_for_reg.id).update(repo_id=reg.id)
                    row_for_reg.repo_id = reg.id
                except Exception:  # noqa: BLE001
                    pass
            except Exception as exc:  # noqa: BLE001 — 描述失败不影响保存
                logger.warning(
                    "[agent] git description write failed agent=%s name=%s: %s",
                    agent_id, name, exc,
                )
    return rows, primary_url, primary_identity


class UpdateAgentRequest(BaseModel):
    """部分更新（仅更新显式传入字段）。"""
    display_name: str | None = None
    description: str | None = None
    icon: str | None = None
    enabled: bool | None = None
    instructions: str | None = None
    access: str | None = None
    access_members: list[str] | None = None
    access_squad_id: str | None = None
    node_id: str | None = None
    provider: str | None = None
    project_id: str | None = None
    env_id: str | None = None
    # 多 git 配置：显式出现 = 全量替换。后端 diff：删除的配置同步删目录（内置
    # rmtree；节点型发节点 REMOVE_REPO），新增的起准备任务；主仓变化同步
    # repo_url/git_identity_id 反规范化列。
    git_configs: list[GitConfigIn] | None = None
    # 单仓旧字段（同 create 语义：显式出现才更新，含置空 = 解绑主仓）。
    git_identity_id: str | None = None
    repo_url: str | None = None
    workspace_mode: str | None = None
    external_path: str | None = None
    main_api_key_id: int | None = None
    main_model: str | None = None
    model_mapping: dict | None = None
    thinking: str | None = None
    metadata: dict | None = None


async def _validate_agent_gateway_key(api_key_id: int, caller: str | None, project_id: str | None = None) -> None:
    """校验 api_key_id 对该 Agent owner 可用（自有/分组系统 key）；不可用 → 抛 HTTP。

    复用聊天发送链路的解析器：个人 Agent（caller=用户）只能绑自己名下或所在分组
    授权的网关 key；平台 Agent（caller=None，管理员建）走全量查找。绑定不可用的 key
    会让 Agent 运行时报错，故在写库前就挡掉。

    ``project_id`` 给定时再校验项目归属：带项目标记的 Key（``api_keys.project_id``
    非空，项目管理员签发的成员密钥）只能绑到同项目智能体；无项目标记的个人
    Key 不受限制。跨项目绑定会被拒绝，避免 A 项目密钥在 B 项目消耗额度。
    """
    key_row = await _resolve_caller_api_key(api_key_id, caller)
    _assert_key_project_scope(key_row, project_id)


def _assert_key_project_scope(key_row: dict, project_id: str | None) -> None:
    """项目内只能使用归属该项目的 Key。

    - Key 无项目归属（``project_id`` 为空）= 管理后台专用，不能用于项目内对象；
    - Key 归属其它项目 → 跨项目使用，拒绝；
    - 目标对象无项目（个人域）时不校验——那里没有「项目」概念。
    """
    if not project_id:
        return
    key_project = str(key_row.get("project_id") or "").strip()
    if not key_project:
        raise HTTPException(
            403,
            "该 API Key 未归属任何项目（管理后台专用），不能用于项目内智能体",
        )
    if key_project != str(project_id).strip():
        raise HTTPException(
            403,
            f"该 API Key 属于其他项目，不能用于当前项目（密钥项目 {key_project[:8]}…）",
        )


_AGENT_MAPPING_ERRORS = {
    "model_not_available_for_key": "映射里的模型不在父 API Key 的可用范围内",
    "model_mapping_fallback_required": "模型映射需要先选择一个主模型",
    "parent_api_key_invalid": "父 API Key 不可用或已停用",
}


def _agent_mapping_error(reason: str) -> str:
    return _AGENT_MAPPING_ERRORS.get(reason, reason)


async def _normalize_agent_model_mapping_checked(
    provider: str, raw: dict | None, api_key_id: int | None
) -> dict:
    """写边界收口智能体的模型映射（与任务侧 ``_normalize_model_mapping`` 同源）。

    编辑器型智能体（claude/codex/opencode/dsh/gemini/cursor）的模型配置就是映射
    （per-provider 形状 {main, slots, categories}），每个平台模型必须落在网关 Key
    的可执行集合内；形状/越权在写边界就拒掉，不等到首次派发才失败。内置（lubricant）
    没有映射概念，原样返回（该列对内置不生效）。
    """
    if not isinstance(raw, dict) or not raw:
        return {}
    prov = (provider or "").strip().lower()
    if prov in ("", "lubricant"):
        return raw
    from user_platform.task_service import _normalize_model_mapping

    try:
        return await _normalize_model_mapping(prov, raw, api_key_id) or {}
    except ValueError as exc:
        raise HTTPException(400, f"模型映射无效：{_agent_mapping_error(str(exc))}") from exc


async def _create_agent_principal_for(owner: str | None, agent_id: int) -> int:
    """按 Agent 归属建 usage_type=agent 的 principal：平台 Agent 建平台级（owner=NULL），
    用户 Agent 建 user-owned。建 Agent 与启动对账共用这一条路径。

    principal 名用 ``agent-<agent_id>``：名字只是展示标签，mcp_users 上不建
    (owner, name) 唯一约束，重名不撞库；用 id 命名是为了人读时能对回 Agent。
    """
    import mcp_plugin_store

    uname = f"agent-{int(agent_id)}"
    if owner is None:
        principal = await mcp_plugin_store.create_platform_mcp_principal(
            uname,
            description=f"agent principal for #{agent_id}",
            enabled=True,
            chat_enabled=False,
            usage_type="agent",
        )
        return int(principal["id"])
    return await mcp_plugin_store.create_agent_mcp_principal(
        str(owner), uname, description=f"agent principal for #{agent_id}",
    )


async def reconcile_agent_mcp_principals() -> dict[str, int]:
    """启动时幂等对账：每个 Agent 都应绑定一条 usage_type='agent' 的 principal。

    需要补建/改绑的情形（含历史数据）：
      - mcp_user_id 为 NULL（老 Agent 从未建过）；
      - 指向的 principal 不存在（被删）；
      - 指向的 principal 存在但 usage_type != 'agent'（早期绑了 external principal）。

    错绑的旧 principal 在改绑后若没有别处引用，就地删除——避免留孤儿 principal
    占位且继续出现在用户侧 MCP 用户列表里。并发/重复执行安全：新建后用条件 UPDATE
    落绑，仅在当前 old 值未被并发改写时才删旧 principal。
    """
    from db import PostgresClient
    import mcp_plugin_store

    created = rebound = removed = kept = 0
    if not PostgresClient.pool:
        return {"agents": 0, "created": 0, "rebound": 0, "removed": 0, "already_ok": 0}

    async with PostgresClient.pool.acquire() as conn:
        agents = await conn.fetch("SELECT id, name, user_id, mcp_user_id FROM agents ORDER BY id")
    for row in agents:
        agent_id = int(row["id"])
        current = row["mcp_user_id"]
        ok = False
        if current is not None:
            bound = await mcp_plugin_store.get_mcp_principal(int(current))
            ok = bound is not None and bound.get("usage_type") == "agent"
        if ok:
            kept += 1
            continue
        new_id = await _create_agent_principal_for(row["user_id"], agent_id)
        async with PostgresClient.pool.acquire() as conn:
            bound_id = await conn.fetchval(
                """
                UPDATE agents SET mcp_user_id=$2, updated_at=now()
                WHERE id=$1 AND (mcp_user_id IS NULL OR mcp_user_id=$3)
                RETURNING mcp_user_id
                """,
                agent_id, new_id, current,
            )
        if bound_id is None:
            # 并发下别的写入赢了（如用户同时在建 Agent）：丢弃本次新建，避免孤儿。
            await mcp_plugin_store.delete_mcp_principal(new_id)
            continue
        created += 1
        if current is not None and current != new_id:
            rebound += 1
            # 旧 principal 仅当无任何 agent 引用、且没有外部接入授权时才删——
            # 避免误删用户正在用的 external 身份（有 mcp_grants 授权说明在用）。
            async with PostgresClient.pool.acquire() as conn:
                in_use = await conn.fetchval(
                    "SELECT 1 FROM agents WHERE mcp_user_id=$1 AND id<>$2 LIMIT 1",
                    int(current), agent_id,
                )
            if in_use is None:
                granted = await mcp_plugin_store.list_services_for_mcp_user(int(current))
                if not granted:
                    await mcp_plugin_store.delete_mcp_principal(int(current))
                    removed += 1
    summary = {"agents": len(agents), "created": created, "rebound": rebound,
               "removed": removed, "already_ok": kept}
    if created:
        logger.info("[agent] startup principal reconcile: {}", summary)
    return summary


@router.post("/agents")
async def create_agent(request: CreateAgentRequest, caller: str | None = Depends(get_agent_caller)) -> dict:
    """创建统一智能体（本体 + 身份 + 大脑 + 访问 + metadata）。

    - 必填网关 key + 模型（main_api_key_id/main_model），形成计费/限流/归属闭环。
    - 自动创建 usage_type=agent 的 MCP principal 并绑定（失败 500）；落库失败回滚
      该 principal 避免孤儿。
    - owner 恒为真实 uid；可见性按 access（owner 团队由 mc_team_members 现算）。
    - metadata 里的 subagent_model_map 非空时校验模型可执行集合。
    - 初始化工作目录（data/agents/<id>/）并签发 MCP 身份 token（只回明文一次）。
    """
    from db import PostgresClient
    if not PostgresClient.pool:
        raise HTTPException(503, "Database not available")
    metadata = dict(request.metadata or {})
    # 编辑器自带凭据模式（仅非内置编辑器）：允许编辑器用它自带的 API Key / 模型
    # 跑（metadata.use_editor_credentials）——平台不铸子 Key、任务派发走 keyless
    # （见 task_service.create_task 的 _allow_keyless_dispatch）。此时网关 Key /
    # 模型不再是必填；内置（lubricant）不走这条——它没有"自带凭据"一说。
    provider = (request.provider or "lubricant").strip().lower() or "lubricant"
    use_editor_credentials = bool(metadata.get("use_editor_credentials")) and provider != "lubricant"
    # 导入目录型智能体（external workspace）默认开编辑器自带凭据：操作者的编辑器
    # 在那台机器上本来就登录着，不逼用户再绑网关 Key。用户显式给了 main_api_key_id
    # 则以用户选择为准（关掉自带凭据走网关）。
    # workspace_mode 是顶层入参（向导发的就是这个），兼容 metadata 里的旧写法。
    workspace_mode = (
        str(request.workspace_mode or "").strip().lower()
        or str(metadata.get("workspace_mode") or "").strip().lower()
    )
    if (
        not use_editor_credentials
        and workspace_mode == "external"
        and provider != "lubricant"
        and not request.main_api_key_id
    ):
        use_editor_credentials = True
        metadata["use_editor_credentials"] = True
    if use_editor_credentials:
        metadata["use_editor_credentials"] = True
    else:
        metadata.pop("use_editor_credentials", None)
    model_mapping_norm: dict = {}
    if not use_editor_credentials:
        if not request.main_api_key_id:
            raise HTTPException(400, "请选择主 Agent 的网关 API Key")
        await _validate_agent_gateway_key(request.main_api_key_id, caller, request.project_id)
        # 模型：编辑器型 = 模型映射（per-provider 形状 {main, slots}），内置 = 单模型。
        # 映射在写边界收口并校验每个平台模型可被父 Key 执行（与任务侧同口径）。
        model_mapping_norm = await _normalize_agent_model_mapping_checked(
            provider, request.model_mapping, request.main_api_key_id,
        )
        if not (request.main_model or "").strip() and not model_mapping_norm:
            raise HTTPException(400, "请选择主 Agent 的模型或配置模型映射")
    # 子 Agent 岗位/难度 → 模型映射（metadata.subagent_model_map）：非空时校验模型集。
    from agent_service_v2.agent_main import _normalize_subagent_model_map
    normalized_map = _normalize_subagent_model_map(metadata.get("subagent_model_map"))
    if normalized_map.get("roles") or normalized_map.get("categories"):
        metadata["subagent_model_map"] = normalized_map
        _map_values = [v for block in normalized_map.values() for v in block.values() if v]
        if _map_values:
            from user_platform.task_service import _validate_models_for_key
            await _validate_models_for_key(
                request.main_api_key_id, _map_values, active_model=_map_values[0],
            )
    # 审批等待上限（metadata.approval_timeout_seconds，0 或 [60, 7 天]）。
    if "approval_timeout_seconds" in metadata:
        _validate_approval_timeout(int(metadata["approval_timeout_seconds"]))
    # Access 档位归一：非 specific_people 档清空成员、非 specific_squad 档清空小队。
    access_level, access_members_clean, access_squad = await _normalize_agent_access_checked(
        request.access, request.access_members, request.access_squad_id,
    )
    access_members_json = json.dumps(access_members_clean, ensure_ascii=False)
    # 本体/大脑归一。
    provider = (request.provider or "lubricant").strip().lower() or "lubricant"
    node_id = (request.node_id or "").strip()
    project_id = request.project_id or None
    # env_id = 智能体的节点运行时身份（agents.env_id 非空 + 唯一 + 默认随机）。
    # 调用方没给就服务端生成：显式往非空列插 NULL 会撞约束，向导建智能体 500 的根因。
    env_id = request.env_id or str(uuid.uuid4())
    model_mapping_json = json.dumps(model_mapping_norm, ensure_ascii=False)
    thinking = (request.thinking or "").strip().lower()
    if thinking not in ("", "low", "medium", "high", "xhigh"):
        thinking = ""
    metadata_json = json.dumps(metadata, ensure_ascii=False)
    owner_uid = await _resolve_agent_owner(caller)
    # 先落 Agent 行拿到 int id，再按 id 建 principal 回填 mcp_user_id。
    # 顺序刻意如此：principal 名用 agent-<id>（mcp_users 的 (owner,name) 唯一索引
    # 不允许用 name——重名智能体会撞约束），而 id 只有 INSERT 后才有。
    # 工作目录落地（用户口径：导入已有目录 vs 平台托管 clone）。归一：默认 worktree；
    # external 必须给 external_path 且是绝对路径。
    # 直接调 environment_service 的 clone 准备——节点侧 manage_environment 幂等。
    workspace_mode_db = (request.workspace_mode or "").strip().lower() or "worktree"
    external_path_db = (request.external_path or "").strip() or None
    if node_id and workspace_mode_db == "external" and not external_path_db:
        raise HTTPException(400, "导入已有目录时必须给目录路径（external_path）")
    # git 绑定校验（用户口径：git 跟人走）：身份必须是 owner 名下的；repo_url
    # 是 clone 地址，只做 http(s)/git@ 形状检查（权限由远端 ACL 决定，平台不判）。
    # 先取 repo_url 再做内置归一——内置分支要读它（2026-11-05 修一次先读后写的
    # UnboundLocalError：原顺序下 provider=lubricant 必崩，内置智能体根本建不出来）。
    git_identity_uuid: str | None = None
    agent_repo_url = (request.repo_url or "").strip() or None
    if agent_repo_url and not agent_repo_url.startswith(("https://", "http://", "git@")):
        raise HTTPException(400, "仓库地址必须是 http(s) 或 git@ 形式")
    # 多 git 配置归一：git_configs 优先；旧单数字段映射为主仓（向后兼容）。
    # 所有配置的身份一并校验（_validate_git_config_identities 归一成 UUID 串）。
    git_configs = _normalize_git_configs(request.git_configs, agent_repo_url, request.git_identity_id)
    git_configs = await _validate_git_config_identities(git_configs, str(owner_uid))
    if git_configs:
        # 主仓反规范化列（proxy main scope / _env_git_spec 回落链读它）。
        agent_repo_url = git_configs[0]["repo_url"]
        git_identity_uuid = git_configs[0].get("git_identity_id") or None
        # external/fresh 的目录是操作者的/单一用户指定路径，不支持多仓追加。
        if len(git_configs) > 1 and (request.workspace_mode or "").strip().lower() in ("external", "fresh"):
            raise HTTPException(400, "导入/新建目录模式只支持一个仓库，多仓请用托管模式")
    # 内置（lubricant）**无节点** = 服务端语义：绑仓库就是服务端 clone 到
    # data/agents/<id>/<name>，workspace_mode 归一成 server。**有节点**时内置与
    # 编辑器同一条路（绑了仓库就是节点 envs/<env_id>/ 的 worktree clone）——
    # server 模式节点侧接不上工作树，节点型绝不能落这个值。
    if provider == "lubricant" and not node_id:
        if external_path_db:
            raise HTTPException(400, "内置智能体不支持导入机器目录，请选仓库地址")
        if agent_repo_url:
            workspace_mode_db = "server"
    # 先落 Agent 行拿到 int id，再按 id 建 principal 回填 mcp_user_id。
    # 顺序刻意如此：principal 名用 agent-<id>（mcp_users 的 (owner,name) 唯一索引
    # 不允许用 name——重名智能体会撞约束），而 id 只有 INSERT 后才有。
    async with PostgresClient.pool.acquire() as conn:
        try:
            row = await conn.fetchrow(
                """
                INSERT INTO agents(
                    name, display_name, description, icon, instructions,
                    enabled, user_id,
                    main_api_key_id, main_model, model_mapping, thinking,
                    access, access_members, access_squad_id,
                    node_id, provider, project_id, env_id, metadata,
                    git_identity_id, repo_url, workspace_mode, external_path
                ) VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9::jsonb,$10,$11,$12::jsonb,$13,$14,$15,$16,$17,$18::jsonb,$19,$20,$21,$22,$23)
                RETURNING *
                """,
                request.name, request.display_name or request.name, request.description,
                (request.icon or "").strip() or None,
                request.instructions or "",
                request.enabled, owner_uid,
                request.main_api_key_id, request.main_model, model_mapping_json, thinking,
                access_level, access_members_json, access_squad,
                node_id, provider, project_id, env_id, metadata_json,
                git_identity_uuid, agent_repo_url, workspace_mode_db, external_path_db,
            )
        except Exception as e:
            # 500 必须可诊断：入参形状/约束冲突/迁移缺失都在这条里，没有日志只能猜。
            logger.exception("[agent] create agent insert failed name=%s", request.name)
            raise HTTPException(500, str(e))
    agent_id = row["id"]
    # 建 principal（usage_type=agent）并回填 mcp_user_id；平台 Agent（caller=None）
    # 建平台级。失败则回滚刚落的 Agent 行，避免半成品。
    auto_principal_id: int | None = None
    try:
        auto_principal_id = await _create_agent_principal_for(owner_uid, int(agent_id))
    except Exception as exc:  # noqa: BLE001
        logger.exception("[agent] auto-create mcp principal failed for agent=%s", agent_id)
        async with PostgresClient.pool.acquire() as conn:
            await conn.execute("DELETE FROM agents WHERE id=$1", agent_id)
        raise HTTPException(500, f"初始化 Agent MCP 配置失败: {exc}") from exc
    async with PostgresClient.pool.acquire() as conn:
        await conn.execute(
            "UPDATE agents SET mcp_user_id=$2, updated_at=now() WHERE id=$1",
            agent_id, auto_principal_id,
        )
    # 记忆是必选基础能力：建 agent 即授予 memory 服务，运行时才挂得上（运行时只
    # 挂 principal 有 grant 行的服务）。失败不阻断建 agent——能力 tab 里还能补勾。
    try:
        import mcp_plugin_store

        mem = await mcp_plugin_store.get_service_by_name("memory")
        if mem and mem.get("enabled"):
            await mcp_plugin_store.set_principal_grants(
                auto_principal_id,
                [{"grant_key": "service", "grant_value": str(int(mem["id"]))}],
                owner_user_id=str(owner_uid) if owner_uid else None,
            )
    except Exception as exc:  # noqa: BLE001
        logger.warning("[agent] seed memory grant failed agent=%s: %s", agent_id, exc)
    # 新建 Agent 预绑全部内置 Skill（能力面板可逐个取消；SOP 绑定已退役）。
    try:
        from agent_service_v2.skill_runtime import bind_default_skills_for_new_agent

        await bind_default_skills_for_new_agent(int(agent_id))
    except Exception as exc:  # noqa: BLE001
        logger.warning("[agent] seed default skills failed agent=%s: %s", agent_id, exc)
    # git 配置落库（多仓）：创建时没有存量行，全量写入；主仓（第一条）反规范化
    # 回 agents.repo_url/git_identity_id。
    if git_configs:
        try:
            await _write_git_configs(int(agent_id), git_configs, existing=[])
        except Exception as exc:  # noqa: BLE001 — 写配置失败回滚 Agent 行，避免半成品
            logger.exception("[agent] write git configs failed agent=%s", agent_id)
            async with PostgresClient.pool.acquire() as conn:
                await conn.execute("DELETE FROM agents WHERE id=$1", agent_id)
            raise HTTPException(500, f"初始化 Agent git 配置失败: {exc}") from exc
    # 回填后重读，让返回体带上 mcp_user_id。
    async with PostgresClient.pool.acquire() as conn:
        row = await conn.fetchrow("SELECT * FROM agents WHERE id=$1", agent_id)
    result = await _agent_row_to_dict(row)
    # 工作目录准备（用户口径：建智能体这一步就该把代码备好，别让第一个任务现场
    # clone）。复用环境侧的异步准备任务——它按行重建 clone 计划（智能体 repo_url
    # 优先，回落项目）、节点侧幂等、失败落到行的 provision_state/provision_error。
    # 内置（无 node_id）和 external（目录本就存在，节点一个字节都不能动）跳过。
    # 内置（lubricant）runtime 绑仓库且**无节点**：服务端 clone 到 data/agents/<id>/<name>，
    # 多配置逐仓准备（provision_all_builtin）。有节点的内置走下方环境链路
    # （节点 envs/<env_id>/），与服务端 clone 互斥——两套准备链同时触发会打架。
    if provider == "lubricant" and not node_id and agent_repo_url:
        try:
            from user_platform.agent_git import provision_all_builtin
            from user_platform.models_environment import TaskEnvironment as _Env

            await _Env.filter(id=row["env_id"]).update(provision_state="provisioning")
            asyncio.create_task(
                provision_all_builtin(int(agent_id), caller_owner=owner_uid),
                name=f"builtin-git-provision-{agent_id}",
            )
            result["provision_state"] = "provisioning"
        except Exception as exc:  # noqa: BLE001 — 准备失败不阻断建 agent，行上可见可重试
            logger.warning("[agent] builtin git provision on create failed agent=%s: %s", agent_id, exc)
    if node_id and workspace_mode_db != "external":
        try:
            from user_platform import environment_service as _env_svc
            from user_platform.models_environment import TaskEnvironment as _Env

            _env_row = await _Env.get_or_none(id=_env_svc._uuid(str(row["env_id"]), field="env_id"))
            if _env_row is not None:
                git_spec, target_path = await _env_svc._env_git_spec(_env_row)
                if git_spec is not None:
                    await _Env.filter(id=_env_row.id).update(provision_state="provisioning")
                    asyncio.create_task(
                        _env_svc._provision_environment_task(
                            str(row["env_id"]), node_id, git_spec, target_path,
                        ),
                        name=f"env-provision-{row['env_id']}",
                    )
                    result["provision_state"] = "provisioning"
        except Exception as exc:  # noqa: BLE001 — 准备失败不阻断建 agent，行上可见可重试
            logger.warning("[agent] provision on create failed agent=%s: %s", agent_id, exc)
    # 初始化工作目录（data/agents/<id>/workspace），供 code_run 落地。
    try:
        from agent_service_v2.file_memory import agent_workspace_root
        agent_workspace_root(agent_id).mkdir(parents=True, exist_ok=True)
    except Exception as exc:  # noqa: BLE001
        logger.warning("[agent] init workspace dir failed agent=%s: %s", agent_id, exc)
    # 签发 MCP 身份 token（明文只此一次返回；失败不阻断建 agent）。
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
async def list_agents(
    caller: str | None = Depends(get_agent_caller),
    project_id: str | None = None,
) -> list[dict]:
    """列出调用者可见（可使用）的**智能体**。

    口径（2026-11-03 定版）：列表 = 自己创建的 + 访问权限授权可使用的；管理员与
    常人同口径（无全量豁免，应急 Bearer 先解析成真实 uid 再过滤）。可使用 ≠ 可看
    配置：非创建者/管理员的行只回身份与运行态，配置字段由后端清空。
    ``project_id`` 非空时按环境所属项目过滤。
    """
    from user_platform.service_agent_unified import list_agent_rows

    return await list_agent_rows(caller, project_id=project_id)


@router.get("/agents/{agent_id}/detail")
async def get_agent_detail(agent_id: str, caller: str | None = Depends(get_agent_caller)) -> dict:
    """智能体详情四 tab 聚合（概览/工作/能力/设置）。

    ``agent_id`` 可以是 lubrous 型的 agents.id、环境 UUID、或 ``env:<uuid>``。
    返回结构对齐前端 ``AgentDetail``。
    """
    from user_platform.service_agent_unified import agent_detail

    detail = await agent_detail(agent_id, caller)
    if detail is None:
        raise HTTPException(404, f"Agent {agent_id} not found")
    return detail


@router.get("/agents/{agent_id}")
async def get_agent(agent_id: str, caller: str | None = Depends(get_agent_caller)) -> dict:
    """查询单个智能体详情。

    兼容两类：数字 id = 内置 agent（lubricant）；环境 UUID / ``env:<uuid>`` =
    环境型智能体。环境型走 service_agent_unified.agent_detail 的聚合，回同样的结构。
    """
    from user_platform.service_agent_unified import agent_detail

    detail = await agent_detail(agent_id, caller)
    if detail is not None:
        # 环境型智能体：回 AgentInstance 形状的行（非四 tab 包装），兼容旧调用方。
        return detail.get("agent", detail)

    # 回落：内置 agent 的旧详情（含会话/技能/SOP 统计），仅数字 id。
    if not str(agent_id).isdigit():
        raise HTTPException(404, f"Agent {agent_id} not found")
    int_id = int(agent_id)
    from db import PostgresClient
    if not PostgresClient.pool:
        raise HTTPException(503, "Database not available")
    async with PostgresClient.pool.acquire() as conn:
        row = await conn.fetchrow("SELECT * FROM agents WHERE id=$1", int_id)
    if not row:
        raise HTTPException(404, f"Agent {agent_id} not found")
    # 可见性同 detail：可使用者可打开；不可管理者配置字段清空。
    await _require_agent_access(int_id, caller)
    result = await _agent_row_to_dict(row)
    from user_platform.agent_access import agent_can_manage, strip_agent_config

    can_manage = await agent_can_manage(dict(row), caller)
    result["can_manage"] = can_manage
    if not can_manage:
        strip_agent_config(result)
        result["access_squad_id"] = None
    # Add stats
    async with PostgresClient.pool.acquire() as conn:
        result["stats"] = {
            "conversations": await conn.fetchval(
                "SELECT COUNT(*) FROM agent_conversations WHERE agent_id=$1", int_id
            ) or 0,
            "insights": 0,
            "facts": 0,
            "sops": 0,
            "skills": await conn.fetchval(
                "SELECT COUNT(*) FROM agent_skills WHERE agent_id=$1", int_id
            ) or 0,
        }
    try:
        from agent_service_v2.skill_runtime import list_for_agent as list_skills_for_agent

        result["stats"]["sops"] = len((await list_skills_for_agent(int_id)).get("available", []))
    except Exception as exc:  # noqa: BLE001
        logger.warning("[agent] skill stats unavailable agent=%s: %s", int_id, exc)
    return result


@router.get("/agents/{agent_id}/skills")
async def get_agent_skills(agent_id: int = Depends(_agent_id_from_path), caller: str | None = Depends(get_agent_caller)) -> dict:
    """技能目录（对话输入框 `/` 弹层用）：运行时聚合 SOP 目录 + 生效 MCP 服务。

    只回名字/描述，不回正文——正文由模型在命中技能时按需 file_read（见
    skill_slash.collect_activated_skills，只注入基础信息到当前消息，不内联全文）。
    使用面接口：可使用者（含被授权用户）都可用——/ 弹层是对话的一部分。"""
    from db import PostgresClient
    from agent_service_v2.skill_slash import build_catalog

    row = await PostgresClient.get_agent(agent_id)
    if not row:
        raise HTTPException(404, f"Agent {agent_id} not found")
    await _require_agent_access(agent_id, caller)
    catalog = await build_catalog(agent_id, mcp_user_id=row.get("mcp_user_id"))
    return {"skills": [
        {
            "kind": it.kind,
            "name": it.name,
            "display_name": it.display_name or it.name,
            "description": it.description,
            "enabled": it.enabled,
        }
        for it in catalog.items
    ]}


@router.get("/agents/{agent_id}/sops")
async def get_agent_sops(agent_id: int = Depends(_agent_id_from_path), caller: str | None = Depends(get_agent_caller)) -> dict:
    """SOPs in effect for one Agent + the custom SOP ids explicitly bound to it.

    Effective SOPs = built-in catalog SOPs (auto-effective for every Agent) +
    custom catalog SOPs explicitly bound to this Agent + Agent-private distilled
    SOPs under ``memory/sop/``. ``bound_ids`` lets the editor UI pre-check the
    currently-bound custom SOPs.
    """
    from db import PostgresClient
    from agent_service_v2.skill_runtime import list_for_agent as list_skills_for_agent

    row = await PostgresClient.get_agent(agent_id)
    if not row:
        raise HTTPException(404, f"Agent {agent_id} not found")
    # 配置面接口：能力 tab 回填，仅创建者与管理员可看。
    await _require_agent_manage(agent_id, caller)
    # SOP 退役：生效技能 = Skill 库绑定集（形状保持旧契约）。
    data = await list_skills_for_agent(agent_id)
    result = {
        "available": [
            {
                "id": r["id"], "name": r["name"], "description": r["description"],
                "filename": f"{r['name']}.md",
                "category": (r.get("tags") or [""])[0],
                "enabled": True, "is_builtin": r.get("source_type") == "builtin",
                "revision": 1, "updated_at": None, "exists": True,
            }
            for r in data.get("available", [])
        ],
    }
    result["bound_ids"] = [str(s_) for s_ in data.get("bound_ids", [])]
    return result


class SetAgentSopsRequest(BaseModel):
    # 要绑定到该 Agent 的技能 id 列表（全量替换：不在表内的旧绑定解绑）。
    # 内置与自定义同一条绑定链路——都进这张绑定表，用户勾哪个就绑哪个。
    sop_ids: list[str] = []


@router.put("/agents/{agent_id}/sops")
async def set_agent_sops(
    request: SetAgentSopsRequest, agent_id: int = Depends(_agent_id_from_path), caller: str | None = Depends(get_agent_caller),
) -> dict:
    """把 Agent 绑定的技能设为 ``sop_ids`` 全集（向导/详情能力页保存用）。

    全量替换语义：现绑定的、不在目标集合里的 → 解绑；目标集合里新增的 → 绑定。
    内置与自定义走同一条绑定链路（内置不再是全员自动生效）。
    权限=可管理：创建者与管理员。"""
    from db import PostgresClient
    from agent_service_v2.skill_runtime import (
        bind_skill, list_bound_skill_ids, sync_agent_skills, unbind_skill,
    )

    if not PostgresClient.pool:
        raise HTTPException(503, "Database not available")
    await _require_agent_manage(agent_id, caller)

    # SOP 退役：绑定落 Skill 库（skill_ids 即能力面板提交的勾选）。
    target = {str(x).strip() for x in request.sop_ids if str(x).strip()}
    current = set(await list_bound_skill_ids(agent_id))
    for skill_id in current - target:
        try:
            await unbind_skill(agent_id, skill_id)
        except Exception as exc:  # noqa: BLE001 - best-effort per-item
            logger.warning("[agent] unbind skill %s from %s failed: %s", skill_id, agent_id, exc)
    for skill_id in target - current:
        try:
            await bind_skill(agent_id, skill_id)
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(400, f"绑定 Skill {skill_id} 失败：{exc}")
    try:
        await sync_agent_skills(agent_id)
    except Exception as exc:  # noqa: BLE001 — 物化失败不挡保存
        logger.warning("[agent] skill sync after bind failed agent=%s: %s", agent_id, exc)
    return {"ok": True, "bound_ids": await list_bound_skill_ids(agent_id)}


@router.get("/agents/by-mcp-user/{principal_id}")
async def get_agent_by_mcp_user(principal_id: int, caller: str | None = Depends(get_agent_caller)) -> dict:
    """反查 principal → Agent：返回绑定该 mcp_user_id 的 agent_id（无则 null）。

    供 MCP 用户管理弹框「进入 Agent 详情」使用。ownership：用户只能反查自己的 Agent；
    管理员可查平台 Agent。
    """
    from db import PostgresClient
    if not PostgresClient.pool:
        raise HTTPException(503, "Database not available")
    async with PostgresClient.pool.acquire() as conn:
        row = await conn.fetchrow("SELECT id, user_id FROM agents WHERE mcp_user_id=$1", int(principal_id))
    if not row:
        return {"agent_id": None}
    # 归属/共享校验：owner 或同团队共享可反查；否则视作不存在（不泄露 agent 存在性）。
    try:
        await _require_agent_access(int(row["id"]), caller)
    except HTTPException:
        return {"agent_id": None}
    return {"agent_id": int(row["id"])}


@router.get("/agents/{agent_id}/mcp-diagnostics")
async def get_agent_mcp_diagnostics(agent_id: int = Depends(_agent_id_from_path), caller: str | None = Depends(get_agent_caller)) -> dict:
    """会话诊断：这个 Agent 实际生效的 MCP 服务 + 绑定的 principal + params + token 类型。

    供 AgentConversation 右上角「查看详情」弹框用——回答用户「这个会话到底挂了哪些
    MCP 工具、以什么身份调用」。只读，不含明文 token。
    """
    from db import PostgresClient

    if not PostgresClient.pool:
        raise HTTPException(503, "Database not available")
    async with PostgresClient.pool.acquire() as conn:
        row = await conn.fetchrow("SELECT * FROM agents WHERE id=$1", agent_id)
    if not row:
        raise HTTPException(404, f"Agent {agent_id} not found")
    # 可见性：同 get_agent——owner 或团队共享成员可见；别人的私有 Agent → 404。
    await _require_agent_access(agent_id, caller)

    import mcp_plugin_store
    import builtin_tool_store
    from agent_service_v2.mcp_client import resolve_effective_services

    agent_d = await _agent_row_to_dict(row)

    # principal 信息 + params（params 含 param_key→param_value，param_value 是资源 id）。
    principal_id = agent_d.get("mcp_user_id")
    principal: dict | None = None
    params: list[dict] = []
    if principal_id is not None:
        principal = await mcp_plugin_store.get_mcp_user(int(principal_id), mask_token=True)
        try:
            params = await mcp_plugin_store.list_principal_params(int(principal_id))
        except Exception as exc:  # noqa: BLE001
            logger.warning("[agent] diagnostics list_principal_params failed: %s", exc)
            params = []
    param_by_key = {p["param_key"]: p["param_value"] for p in params if p.get("param_key")}

    # 有效服务完全由 principal 授权推导（agent 不再自带 mcp_servers）。
    try:
        effective = await resolve_effective_services(principal_id)
    except Exception as exc:  # noqa: BLE001 — 解析失败不阻断，返回空 + 错误原因
        logger.warning("[agent] diagnostics resolve_effective_services failed: %s", exc)
        effective = []

    # 内置服务 → 该服务鉴权用的 param_key。单一来源在 sse_gateway（鉴权热路径），
    # 这里导入复用，避免与网关判权用的映射漂移。
    from mcp_runtime.sse_gateway import _BUILTIN_SERVICE_PARAM_KEY as builtin_param_key

    services: list[dict] = []
    for svc in effective:
        svc_id = svc.get("id")
        name = svc.get("name")
        tools_cache = svc.get("tools_cache") or []
        try:
            auth = await mcp_plugin_store.get_service_auth(int(svc_id)) if svc_id is not None else None
        except Exception:
            auth = None
        # 该 principal 在本服务下能操控的资源（按 param 绑定的 builtin_tool_resources）。
        resources: list[dict] = []
        pkey = builtin_param_key.get(name or "")
        if pkey:
            bound_value = param_by_key.get(pkey)
            if bound_value and bound_value.isdigit():
                try:
                    resource = await builtin_tool_store.get_resource(int(bound_value))
                except Exception:
                    resource = None
                if resource:
                    resources.append({
                        "id": int(resource["id"]),
                        "kind": resource.get("resource_type"),
                        "name": resource.get("name") or resource.get("display_name") or str(resource["id"]),
                        "enabled": bool(resource.get("enabled", True)),
                    })
        services.append({
            "id": svc_id, "name": name,
            "display_name": svc.get("display_name") or name,
            "kind": svc.get("kind"),
            "builtin": bool(svc.get("builtin")),
            "enabled": bool(svc.get("enabled")),
            "auth_enabled": bool(auth and auth.get("auth_enabled")),
            # 本服务能操控的资源（cdp→浏览器客户端、mail→邮箱账户）；无则空。
            "param_key": pkey,
            "resources": resources,
            # 工具列表：tools_cache 里的 name + description（不回传 input_schema 全量，太长）。
            # 备用——按需求方法在工具处展示，这里仍返回供需要时取用。
            "tools": [
                {"name": t.get("name"), "description": t.get("description") or ""}
                for t in tools_cache if isinstance(t, dict) and t.get("name")
            ] if isinstance(tools_cache, list) else [],
        })

    return {
        "agent_id": int(agent_id),
        "agent_name": agent_d.get("display_name") or agent_d.get("name"),
        "agent_owner_user_id": agent_d.get("user_id"),
        "mcp_user_id": principal_id,
        "principal": principal,
        "params": params,
        # 本次会话调用 MCP 的身份类型：绑了 principal→identity token；否则走 service token。
        "token_kind": "identity" if principal_id is not None else "service",
        "effective_services": services,
    }


@router.patch("/agents/{agent_id}")
async def update_agent(request: UpdateAgentRequest, agent_id: int = Depends(_agent_id_from_path), caller: str | None = Depends(get_agent_caller)) -> dict:
    """部分更新 Agent 配置（仅更新传入字段）。

    权限=可管理（创建者与管理员）。网关 key 绑定显式传入才更新（允许 null 解绑）；
    subagent_model_map 非空时按生效子 key 校验模型可执行集合；mcp_user_id 不支持改绑。
    """
    from db import PostgresClient
    if not PostgresClient.pool:
        raise HTTPException(503, "Database not available")

    # 编辑权限=可管理：创建者与管理员（被授权使用者不能改）。
    _agent_row = await _require_agent_manage(agent_id, caller)

    # Build dynamic SET clause from non-None fields
    updates = []
    params: list[Any] = [agent_id]
    param_idx = 2

    # 网关秘钥绑定：显式出现在请求里才更新。写库前校验 key 对该 Agent owner 可用，
    # 且项目归属与智能体一致（以本次请求生效后的 project_id 为准——key 与项目
    # 同请求一起改时按新项目校验）。owner=None 表示平台 Agent（走管理员全量查找）。
    owner = None if caller is None else caller
    effective_project_id = (
        request.project_id
        if "project_id" in request.model_fields_set
        else (str(_agent_row.get("project_id")) if _agent_row.get("project_id") else None)
    )
    if request.main_api_key_id is not None:
        await _validate_agent_gateway_key(request.main_api_key_id, owner, effective_project_id)
    # MCP 服务授权由绑定 principal 管理，详情页不允许换绑 mcp_user_id。
    # metadata 里的 approval_timeout_seconds 显式出现才校验。
    if "metadata" in request.model_fields_set and isinstance(request.metadata, dict):
        if "approval_timeout_seconds" in request.metadata:
            _validate_approval_timeout(int(request.metadata["approval_timeout_seconds"]))

    field_map = {
        "display_name": str, "description": str,
        "enabled": bool, "main_model": str,
    }
    for field_name, field_type in field_map.items():
        value = getattr(request, field_name, None)
        if value is not None:
            updates.append(f"{field_name}=${param_idx}")
            params.append(value)
            param_idx += 1

    # 头像：显式出现才更新（含空串/None = 清除，回落首字母头像）。
    if "icon" in request.model_fields_set:
        updates.append(f"icon=${param_idx}")
        params.append((request.icon or "").strip() or None)
        param_idx += 1

    # 网关 key id：显式出现才更新（允许传 null 解绑）。
    if "main_api_key_id" in request.model_fields_set:
        updates.append(f"main_api_key_id=${param_idx}")
        params.append(getattr(request, "main_api_key_id"))
        param_idx += 1

    # D6 指令定义：显式出现才更新（空串 = 清空，允许）。
    if "instructions" in request.model_fields_set and request.instructions is not None:
        updates.append(f"instructions=${param_idx}")
        params.append(str(request.instructions))
        param_idx += 1

    # D11 Access 档位：档位/成员/小队任一显式出现就整体归一重写（成员表与小队随
    # 档位走：非命中档位恒存 [] / NULL）。单独传 access_members 时按现档位归一。
    if (
        "access" in request.model_fields_set
        or "access_members" in request.model_fields_set
        or "access_squad_id" in request.model_fields_set
    ):
        async with PostgresClient.pool.acquire() as conn:
            cur = await conn.fetchrow(
                "SELECT access, access_members, access_squad_id FROM agents WHERE id=$1", agent_id,
            )
        eff_access = (
            request.access if "access" in request.model_fields_set and request.access is not None
            else (cur["access"] if cur else None)
        )
        eff_members = (
            request.access_members if "access_members" in request.model_fields_set and request.access_members is not None
            else _jsonb_list(cur.get("access_members")) if cur else None
        )
        eff_squad = (
            request.access_squad_id if "access_squad_id" in request.model_fields_set
            else (cur.get("access_squad_id") if cur else None)
        )
        access_level, access_members_clean, access_squad = await _normalize_agent_access_checked(
            eff_access, eff_members, eff_squad,
        )
        updates.append(f"access=${param_idx}")
        params.append(access_level)
        param_idx += 1
        updates.append(f"access_members=${param_idx}::jsonb")
        params.append(json.dumps(access_members_clean, ensure_ascii=False))
        param_idx += 1
        updates.append(f"access_squad_id=${param_idx}")
        params.append(access_squad)
        param_idx += 1

    # 统一智能体本体/大脑字段。
    for field_name in ("node_id", "provider", "thinking"):
        value = getattr(request, field_name, None)
        if value is not None:
            if field_name == "thinking" and str(value).strip().lower() not in ("", "low", "medium", "high", "xhigh"):
                raise HTTPException(400, "thinking 必须为 low/medium/high/xhigh 或空")
            if field_name == "provider":
                value = str(value).strip().lower() or "lubricant"
            updates.append(f"{field_name}=${param_idx}")
            params.append(value)
            param_idx += 1
    # project_id / env_id 允许显式置空（解绑项目/运行时载体）。
    for field_name in ("project_id", "env_id"):
        if field_name in request.model_fields_set:
            updates.append(f"{field_name}=${param_idx}")
            params.append(getattr(request, field_name) or None)
            param_idx += 1
    # git 绑定：显式出现才更新（含置空解绑）。identity 改绑时校验归属——
    # 按智能体 owner 校验（管理员改他人智能体时，凭据须是该 owner 的）。
    _owner_uid = str(_agent_row.get("user_id") or "").strip()
    if "git_identity_id" in request.model_fields_set:
        gid_val = (request.git_identity_id or "").strip()
        if gid_val:
            gid = _coerce_uuid_str(gid_val)
            if gid is None:
                raise HTTPException(400, "Git 身份不存在或不属于该智能体的创建者")
            async with PostgresClient.pool.acquire() as conn:
                found = await conn.fetchval(
                    "SELECT id FROM mc_git_identities WHERE id=$1 AND user_id::text=$2",
                    uuid.UUID(gid), _owner_uid,
                )
            if found is None:
                raise HTTPException(400, "Git 身份不存在或不属于该智能体的创建者")
            updates.append(f"git_identity_id=${param_idx}")
            params.append(gid)
            # 只有真的往 params 里追加了值才递增占位符序号——否则后续
            # $n / params 错位，asyncpg 直接抛「没有参数 $n」→ 500
            # （前端「添加 git 配置」保存必带 git_identity_id:null，正是这条）。
            param_idx += 1
        else:
            updates.append("git_identity_id=NULL")
    if "repo_url" in request.model_fields_set:
        ru = (request.repo_url or "").strip()
        if ru and not ru.startswith(("https://", "http://", "git@")):
            raise HTTPException(400, "仓库地址必须是 http(s) 或 git@ 形式")
        updates.append(f"repo_url=${param_idx}")
        params.append(ru or None)
        param_idx += 1
    # 工作目录：显式出现才更新（「不绑定代码」的智能体事后绑仓库/换目录就走这里）。
    # external 必须带目录路径——按「本次请求 + 现库值」合成出最终状态来判。
    if "workspace_mode" in request.model_fields_set:
        wm = (request.workspace_mode or "").strip().lower() or "worktree"
        if wm not in ("worktree", "external", "fresh", "shared"):
            raise HTTPException(400, "workspace_mode 必须是 worktree/external/fresh/shared")
        updates.append(f"workspace_mode=${param_idx}")
        params.append(wm)
        param_idx += 1
    if "external_path" in request.model_fields_set:
        updates.append(f"external_path=${param_idx}")
        params.append((request.external_path or "").strip() or None)
        param_idx += 1
    _git_ws_touched = bool(
        {"git_identity_id", "repo_url", "workspace_mode", "external_path", "git_configs"}
        & request.model_fields_set
    )
    # 多 git 配置（git_configs 显式出现 = 全量替换）：提前归一，agent 行 UPDATE 完
    # 之后按 diff 落行 + 同步目录（见下方 _git_sync_after_update）。
    _git_configs_req: list[dict] | None = None
    if "git_configs" in request.model_fields_set:
        _legacy_url = (
            (request.repo_url or "").strip()
            if "repo_url" in request.model_fields_set
            else str(_agent_row.get("repo_url") or "").strip() or None
        )
        _git_configs_req = _normalize_git_configs(
            request.git_configs, _legacy_url, request.git_identity_id
        )
        # 身份归属校验与 create 同口径（git 跟人走：凭据须是智能体 owner 名下的）。
        _git_configs_req = await _validate_git_config_identities(
            _git_configs_req, str(_agent_row.get("user_id") or "")
        )
        if len(_git_configs_req) > 1:
            _eff_mode = (
                (request.workspace_mode or "").strip().lower()
                if "workspace_mode" in request.model_fields_set
                else str(_agent_row.get("workspace_mode") or "worktree").strip().lower() or "worktree"
            )
            if _eff_mode in ("external", "fresh"):
                raise HTTPException(400, "导入/新建目录模式只支持一个仓库，多仓请用托管模式")
    if _git_ws_touched:
        _eff_mode = (
            (request.workspace_mode or "").strip().lower()
            if "workspace_mode" in request.model_fields_set
            else str(_agent_row.get("workspace_mode") or "worktree").strip().lower() or "worktree"
        )
        _eff_path = (
            (request.external_path or "").strip()
            if "external_path" in request.model_fields_set
            else str(_agent_row.get("external_path") or "").strip()
        )
        _node_eff = str(_agent_row.get("node_id") or "").strip()
        if _node_eff and _eff_mode == "external" and not _eff_path:
            raise HTTPException(400, "导入已有目录时必须给目录路径（external_path）")
    # model_mapping / metadata：显式出现才整体重写（jsonb）。metadata 非空时校验
    # 内嵌的 subagent_model_map 模型集（key 可能本次没改，现读一行解析生效 key）。
    if "model_mapping" in request.model_fields_set:
        # 模型映射写边界收口：编辑器型智能体的映射每个平台模型必须落在生效父 Key
        # 的可执行集合内（与创建/任务侧同口径）。生效 provider/key 取「本次请求 +
        # 现库值」合成，避免改映射时漏带 provider/key 被静默放过。
        _eff_provider = (
            str(request.provider or "").strip().lower()
            if "provider" in request.model_fields_set and request.provider
            else str(_agent_row.get("provider") or "lubricant").strip().lower() or "lubricant"
        )
        _eff_key = (
            request.main_api_key_id if "main_api_key_id" in request.model_fields_set
            else _agent_row.get("main_api_key_id")
        )
        _norm_mapping = await _normalize_agent_model_mapping_checked(
            _eff_provider, request.model_mapping, _eff_key,
        )
        updates.append(f"model_mapping=${param_idx}::jsonb")
        params.append(json.dumps(_norm_mapping, ensure_ascii=False))
        param_idx += 1
    if "metadata" in request.model_fields_set:
        _meta = dict(request.metadata or {})
        _sub_map = _meta.get("subagent_model_map")
        if _sub_map:
            from agent_service_v2.agent_main import _normalize_subagent_model_map
            _norm = _normalize_subagent_model_map(_sub_map)
            _vals = [v for b in _norm.values() for v in b.values() if v]
            if _vals:
                async with PostgresClient.pool.acquire() as conn:
                    cur = await conn.fetchrow("SELECT main_api_key_id FROM agents WHERE id=$1", agent_id)
                _eff_main = request.main_api_key_id if "main_api_key_id" in request.model_fields_set else (cur["main_api_key_id"] if cur else None)
                from user_platform.task_service import _validate_models_for_key
                await _validate_models_for_key(_eff_main, _vals, active_model=_vals[0])
            _meta["subagent_model_map"] = _norm
        updates.append(f"metadata=${param_idx}::jsonb")
        params.append(json.dumps(_meta, ensure_ascii=False))
        param_idx += 1

    # mcp_user_id 不再支持 update 改绑（建 Agent 时自动绑定，详情页只配权限）。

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
    # git/工作目录改完 → 按运行时分流补一次代码准备（幂等，目录已在就秒回）。
    # 「不绑定代码 → 事后绑仓库」正是走这里。失败只记行上状态，不回滚。
    _row_dict = dict(row)
    _ws_mode = str(_row_dict.get("workspace_mode") or "").strip().lower()
    _node_id = str(_row_dict.get("node_id") or "").strip()
    # 多 git 配置 diff：全量替换语义——删除的配置同步删目录（内置 rmtree；节点型
    # 发 REMOVE_REPO），新增/改动的起准备任务；主仓变化回写 agents.repo_url 列。
    if _git_configs_req is not None:
        try:
            await _git_sync_after_update(
                int(agent_id), _git_configs_req, _row_dict, caller_owner=_owner_uid,
            )
        except Exception as exc:  # noqa: BLE001 — 准备失败不阻断保存，行上可见可重试
            logger.warning("[agent] git configs sync after update failed agent=%s: %s", agent_id, exc)
    # 内置（lubricant）runtime 改仓库且**无节点**（单数字段路径）：服务端 clone/更新
    # 多配置（provision_all_builtin）。节点型内置（provider=lubricant + node_id）不走
    # 这——它的代码准备走下方环境链路（节点 envs/<env_id>/）。
    if (
        _git_ws_touched
        and _git_configs_req is None
        and not _node_id
        and str(_row_dict.get("provider") or "lubricant").lower() == "lubricant"
        and str(_row_dict.get("repo_url") or "").strip()
        and _row_dict.get("env_id")
    ):
        try:
            from user_platform.agent_git import provision_all_builtin

            asyncio.create_task(
                provision_all_builtin(int(agent_id), caller_owner=_owner_uid),
                name=f"builtin-git-provision-update-{agent_id}",
            )
        except Exception as exc:  # noqa: BLE001 — 准备失败不阻断保存，行上可见可重试
            logger.warning("[agent] builtin git provision after update failed agent=%s: %s", agent_id, exc)
    # 编辑器 runtime 改仓库：节点准备（节点侧幂等，目录已在就秒回）。
    if (
        _git_ws_touched
        and _git_configs_req is None
        and _node_id
        and _ws_mode == "worktree"
        and _row_dict.get("env_id")
    ):
        try:
            from user_platform import environment_service as _env_svc
            from user_platform.models_environment import TaskEnvironment as _Env

            _env_row = await _Env.get_or_none(
                id=_env_svc._uuid(str(_row_dict["env_id"]), field="env_id")
            )
            if _env_row is not None:
                git_spec, target_path = await _env_svc._env_git_spec(_env_row)
                if git_spec is not None:
                    await _Env.filter(id=_env_row.id).update(provision_state="provisioning")
                    asyncio.create_task(
                        _env_svc._provision_environment_task(
                            str(_row_dict["env_id"]), _node_id, git_spec, target_path,
                        ),
                        name=f"env-provision-{_row_dict['env_id']}",
                    )
        except Exception as exc:  # noqa: BLE001 — 准备失败不阻断保存，行上可见可重试
            logger.warning("[agent] provision after update failed agent=%s: %s", agent_id, exc)
    return await _agent_row_to_dict(row)


async def _git_sync_after_update(
    agent_id: int, configs: list[dict], row_dict: dict, *, caller_owner: str
) -> None:
    """update 流程的多 git 配置落行 + 目录同步 + 准备任务（失败不抛，逐仓尽力）。

    * 行 diff 在 :func:`_write_git_configs`（删除的行同步删目录——内置 rmtree、
      节点型发节点 REMOVE_REPO；external 导入环境的目录绝不动）。
    * 主仓变化回写 agents.repo_url/git_identity_id 反规范化列。
    * 之后按运行时分流：内置 provision_all_builtin；节点型 _provision_environment_task
      （它按配置行重建多仓 clone 计划）。
    """
    import shutil

    from user_platform.agent_git import remove_builtin_config
    from user_platform.models_environment import AgentGitRepo

    existing = list(await AgentGitRepo.filter(agent_id=agent_id))
    # 先算出将被删除的配置（在 existing 而不在请求里），供目录同步。
    wanted = {c["name"] for c in configs}
    removed = [r for r in existing if r.name not in wanted]
    node_id = str(row_dict.get("node_id") or "").strip()
    env_id = str(row_dict.get("env_id") or "").strip()
    ws_mode = str(row_dict.get("workspace_mode") or "").strip().lower()
    external_imported = bool(node_id) and ws_mode == "external"
    for cfg in removed:
        # external 导入目录是操作者的树：只解绑，绝不动目录（与删环境同原则）。
        if external_imported:
            logger.info("[agent] git config unbind only (external) agent=%s name=%s", agent_id, cfg.name)
        elif node_id and env_id:
            try:
                from user_platform.nodes_service import nodes_service

                await nodes_service.manage_environment(
                    node_id, env_id, "remove_repo", repo_name=cfg.name,
                )
            except Exception as exc:  # noqa: BLE001 — 节点不在线/旧节点：目录残留可后续清
                logger.warning(
                    "[agent] node remove_repo failed agent=%s name=%s: %s", agent_id, cfg.name, exc,
                )
        else:
            await remove_builtin_config(agent_id, cfg.name)
    rows, primary_url, primary_identity = await _write_git_configs(agent_id, configs, existing=existing)
    if rows:
        if primary_url and (primary_url != str(row_dict.get("repo_url") or "").strip() or primary_identity):
            async with PostgresClient.pool.acquire() as conn:
                await conn.execute(
                    "UPDATE agents SET repo_url=$2, git_identity_id=COALESCE($3::uuid, git_identity_id), "
                    "provision_state='provisioning', updated_at=now() WHERE id=$1",
                    agent_id, primary_url, primary_identity,
                )
    else:
        # 全部配置被删 → 反规范化列同步清空（否则 proxy main scope / 回落链
        # 还指着一个已经不存在的仓库）。
        async with PostgresClient.pool.acquire() as conn:
            await conn.execute(
                "UPDATE agents SET repo_url=NULL, git_identity_id=NULL, updated_at=now() WHERE id=$1",
                agent_id,
            )
    # 准备任务：内置逐仓；节点型走环境链路（_env_git_specs 按配置行重建）。
    if not node_id and rows:
        from user_platform.agent_git import provision_all_builtin

        asyncio.create_task(
            provision_all_builtin(agent_id, caller_owner=caller_owner),
            name=f"builtin-git-provision-update-{agent_id}",
        )
    elif node_id and env_id and ws_mode == "worktree":
        from user_platform import environment_service as _env_svc
        from user_platform.models_environment import TaskEnvironment as _Env

        _env_row = await _Env.get_or_none(id=_env_svc._uuid(env_id, field="env_id"))
        if _env_row is not None:
            plans = await _env_svc._env_git_specs(_env_row)
            if plans:
                await _Env.filter(id=_env_row.id).update(provision_state="provisioning")
                asyncio.create_task(
                    _env_svc._provision_environment_task(
                        env_id, node_id,
                        plans[0]["git"], plans[0].get("target_path") or "",
                        repos=[
                            # 主仓第一（节点按 repos[0] 区分主仓 worktree 名字）。
                            {"name": plans[0]["name"], "git": plans[0]["git"]},
                            *[
                                {"name": p["name"], "git": p["git"]}
                                for p in plans[1:]
                            ],
                        ],
                    ),
                    name=f"env-provision-{env_id}",
                )


async def _delete_agent_cascade(agent_id: int, *, caller: str | None = None) -> dict:
    """删除智能体的完整级联（单删与批量删共用）。

    D6 后 agents 行 = 环境，所以删除要清的远不止一行：

    1. 节点上的环境目录（``envs/<env_id>/``）——external 导入目录例外（那是操作者
       自己的 checkout，删绑定不删目录，删了就是数据损失）。best-effort：节点不在线
       只记日志继续，不阻断平台侧清理。
    2. 环境资源行（mc_task_environment_resources）+ 节点清单（..._installed）。
    3. agents 行本体。
    4. 技能绑定（mc_agent_sop_bindings）。
    5. MCP principal（usage_type=agent）——mcp_grants 由 DB 级联清。
    6. agent 身份 token（builtin_tool_tokens，target_type='agent'）。
    7. 本地工作目录 data/agents/<id>/（lubricant 记忆/工作区）。
    """
    from db import PostgresClient

    async with PostgresClient.pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT id, env_id, node_id, user_id, mcp_user_id, external_path FROM agents WHERE id=$1",
            agent_id,
        )
    if row is None:
        raise HTTPException(404, f"Agent {agent_id} not found")
    env_id = row.get("env_id")
    node_id = str(row.get("node_id") or "").strip()
    external_path = str(row.get("external_path") or "").strip()
    warnings: list[str] = []

    # 1) 节点环境目录（external 导入的目录是操作者的，绝不删）。
    if node_id and env_id and not external_path:
        try:
            from user_platform.nodes_service import nodes_service

            await nodes_service.manage_environment(node_id, str(env_id), "remove")
        except Exception as exc:  # noqa: BLE001
            warnings.append(f"节点环境目录未删除（{exc}）；节点恢复后可手动清理")
            logger.warning("[agent] node env dir remove failed agent=%s: %s", agent_id, exc)

    async with PostgresClient.pool.acquire() as conn:
        if env_id:
            await conn.execute(
                "DELETE FROM mc_task_environment_resources WHERE env_id=$1", env_id
            )
            await conn.execute(
                "DELETE FROM mc_task_environment_installed WHERE env_id=$1", env_id
            )
        result = await conn.execute("DELETE FROM agents WHERE id=$1", agent_id)
    if result.endswith("0"):
        raise HTTPException(404, f"Agent {agent_id} not found")

    # 3.5) 多 git 配置行（mc_agent_git_repos）：节点目录已随整树 remove（上一步）、
    # 内置目录将随 agent_root rmtree（第 7 步）——行删掉即可，无需逐仓同步。
    try:
        from user_platform.models_environment import AgentGitRepo

        await AgentGitRepo.filter(agent_id=agent_id).delete()
    except Exception as exc:  # noqa: BLE001
        logger.warning("[agent] delete git configs failed agent=%s: %s", agent_id, exc)

    # 4) 技能绑定。
    try:
        from user_platform.models_skill import AgentSopBinding

        await AgentSopBinding.filter(agent_id=agent_id).delete()
    except Exception as exc:  # noqa: BLE001
        logger.warning("[agent] delete skill bindings failed agent=%s: %s", agent_id, exc)

    # 5) MCP principal（含 grants 级联）。
    mcp_user_id = row.get("mcp_user_id")
    if mcp_user_id:
        try:
            import mcp_plugin_store

            await mcp_plugin_store.delete_mcp_principal(int(mcp_user_id))
        except Exception as exc:  # noqa: BLE001
            warnings.append("MCP principal 未删除，可在管理端手动清理")
            logger.warning("[agent] delete principal failed agent=%s: %s", agent_id, exc)

    # 6) agent 身份 token。
    try:
        import builtin_tool_store

        token_id = await builtin_tool_store.get_token_by_target("agent", str(agent_id))
        if token_id is not None:
            await builtin_tool_store.delete_token(token_id)
    except Exception as exc:  # noqa: BLE001
        logger.warning("[agent] delete identity token failed agent=%s: %s", agent_id, exc)

    # 7) 本地工作目录。
    try:
        import shutil

        from agent_service_v2.file_memory import agent_root

        shutil.rmtree(agent_root(agent_id), ignore_errors=True)
    except Exception as exc:  # noqa: BLE001
        logger.warning("[agent] rmtree agent dir failed agent=%s: %s", agent_id, exc)

    return {"ok": True, "id": agent_id, "warnings": warnings}


@router.delete("/agents/{agent_id}")
async def delete_agent(agent_id: int = Depends(_agent_id_from_path), caller: str | None = Depends(get_agent_caller)) -> dict:
    """删除智能体（级联清理：节点目录/环境资源/技能绑定/principal/token/本地目录）。

    权限=可管理：创建者与管理员（被授权使用者不可删）。"""
    await _require_agent_manage(agent_id, caller)
    return await _delete_agent_cascade(agent_id, caller=caller)


class BatchDeleteAgentsRequest(BaseModel):
    ids: list[str] = []


@router.post("/agents/batch-delete")
async def batch_delete_agents(
    request: BatchDeleteAgentsRequest, caller: str | None = Depends(get_agent_caller),
) -> dict:
    """批量删除智能体：逐个走完整级联，单项失败不影响其余。

    返回 ``deleted``（成功 id 列表）与 ``failed``（{id, error}），前端按此回显。
    """
    from db import PostgresClient
    if not PostgresClient.pool:
        raise HTTPException(503, "Database not available")
    if not request.ids:
        raise HTTPException(400, "未选择要删除的智能体")
    deleted: list[int] = []
    failed: list[dict] = []
    all_warnings: list[str] = []
    for raw in request.ids:
        try:
            agent_id = await _resolve_agent_int_id(raw)
        except HTTPException as exc:
            failed.append({"id": raw, "error": str(exc.detail)})
            continue
        except (TypeError, ValueError):
            failed.append({"id": raw, "error": "非法 id"})
            continue
        # 权限=可管理：创建者与管理员。
        try:
            await _require_agent_manage(agent_id, caller)
        except HTTPException as exc:
            failed.append({"id": agent_id, "error": str(exc.detail)})
            continue
        try:
            res = await _delete_agent_cascade(agent_id, caller=caller)
            deleted.append(agent_id)
            for w in res.get("warnings") or []:
                all_warnings.append(f"#{agent_id}: {w}")
        except HTTPException as exc:
            failed.append({"id": agent_id, "error": exc.detail})
        except Exception as exc:  # noqa: BLE001
            logger.exception("[agent] batch delete failed agent=%s", agent_id)
            failed.append({"id": agent_id, "error": str(exc)})
    return {
        "ok": not failed,
        "deleted": deleted,
        "failed": failed,
        "warnings": all_warnings,
    }


@router.post("/agents/{agent_id}/toggle")
async def toggle_agent(agent_id: int = Depends(_agent_id_from_path), caller: str | None = Depends(get_agent_caller)) -> dict:
    """切换 Agent 启用/停用。权限=可管理：创建者与管理员。"""
    await _require_agent_manage(agent_id, caller)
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


@router.post("/agents/{agent_id}/provision")
async def provision_agent_repo(
    agent_id: int = Depends(_agent_id_from_path), caller: str | None = Depends(get_agent_caller),
) -> dict:
    """重试智能体的仓库 clone（详情页「重试」按钮的落点）——多配置逐仓。

    只处理内置（lubricant）+ 绑了仓库的行；编辑器 runtime 的准备工作在环境侧
    （``POST /environments/{env_id}/provision``，节点 clone 链路），不在这里。
    已在准备中直接回现状，不重复起。返回 per-repo 明细（results）+ 聚合状态。
    """
    row = await _require_agent_manage(agent_id, caller)
    from db import PostgresClient
    if not PostgresClient.pool:
        raise HTTPException(503, "Database not available")
    provider = str(row.get("provider") or "lubricant").strip().lower()
    repo_url = str(row.get("repo_url") or "").strip()
    node_id = str(row.get("node_id") or "").strip()
    if provider != "lubricant" or not repo_url:
        raise HTTPException(400, "该智能体没有可准备的内置仓库")
    if str(row.get("provision_state") or "") == "provisioning":
        return {"ok": True, "provision_state": "provisioning"}
    # 节点型内置（provider=lubricant + node_id）：代码准备走环境链路（节点
    # envs/<env_id>/ 的多仓 clone，manageEnvironment 幂等），与编辑器同一份。
    # 服务端 data/agents clone 只属于无节点的内置行。
    if node_id:
        from user_platform import environment_service as _env_svc
        from user_platform.models_environment import TaskEnvironment as _Env

        env_id = str(row.get("env_id") or "").strip()
        if not env_id:
            raise HTTPException(400, "该智能体缺少运行身份（env_id），无法准备节点代码目录")
        _env_row = await _Env.get_or_none(id=_env_svc._uuid(env_id, field="env_id"))
        if _env_row is None:
            raise HTTPException(400, "未找到该智能体的环境行，无法准备节点代码目录")
        plans = await _env_svc._env_git_specs(_env_row)
        if not plans:
            return {"ok": True, "provision_state": str(getattr(_env_row, "provision_state", "") or "ready")}
        await _Env.filter(id=_env_row.id).update(provision_state="provisioning")
        asyncio.create_task(
            _env_svc._provision_environment_task(
                env_id, node_id,
                plans[0]["git"], plans[0].get("target_path") or "",
                repos=[{"name": p["name"], "git": p["git"]} for p in plans],
            ),
            name=f"env-provision-{env_id}",
        )
        return {"ok": True, "provision_state": "provisioning"}
    from user_platform.agent_git import provision_all_builtin
    from user_platform.models_environment import TaskEnvironment as _Env

    await _Env.filter(id=row["env_id"]).update(provision_state="provisioning")
    result = await provision_all_builtin(int(agent_id), caller_owner=str(row.get("user_id") or ""))
    await _Env.filter(id=row["env_id"]).update(
        provision_state=result.get("state") or "ready",
        provision_error=None if result.get("ok") else "；".join(
            r.get("error") or "" for r in result.get("results", []) if not r.get("ok")
        ) or None,
    )
    return {
        "ok": bool(result.get("ok")),
        "provision_state": result.get("state"),
        "error": result.get("error") or "",
        "results": result.get("results", []),
    }


class AgentAccessPatchRequest(BaseModel):
    access: str | None = None
    access_members: list[str] | None = None
    access_squad_id: str | None = None


@router.patch("/agents/{agent_id}/access")
async def update_agent_access(
    request: AgentAccessPatchRequest, agent_id: int = Depends(_agent_id_from_path), caller: str | None = Depends(get_agent_caller),
) -> dict:
    """详情页「访问权限」子 tab 的写入口（权限=可管理：创建者与管理员）。

    档位归一后落库：非 specific_people 清空成员表、非 specific_squad 清空小队绑定；
    小队只存 id（授权判定运行时现查成员，见 user_platform.agent_access）。"""
    from db import PostgresClient
    await _require_agent_manage(agent_id, caller)
    # 现值兜底：只传 access 或只传 access_members/access_squad_id 时按现档位合并。
    async with PostgresClient.pool.acquire() as conn:
        cur = await conn.fetchrow(
            "SELECT access, access_members, access_squad_id FROM agents WHERE id=$1", agent_id,
        )
    eff_access = (
        request.access if "access" in request.model_fields_set and request.access is not None
        else (cur["access"] if cur else None)
    )
    eff_members = (
        request.access_members
        if "access_members" in request.model_fields_set and request.access_members is not None
        else _jsonb_list(cur.get("access_members")) if cur else None
    )
    eff_squad = (
        request.access_squad_id
        if "access_squad_id" in request.model_fields_set
        else (cur.get("access_squad_id") if cur else None)
    )
    access_level, access_members_clean, access_squad = await _normalize_agent_access_checked(
        eff_access, eff_members, eff_squad,
    )
    if access_level == "specific_squad" and not access_squad:
        raise HTTPException(400, "指定小队需选择一个小队")
    async with PostgresClient.pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            UPDATE agents
            SET access=$2, access_members=$3::jsonb, access_squad_id=$4, updated_at=now()
            WHERE id=$1
            RETURNING access, access_members, access_squad_id
            """,
            agent_id,
            access_level,
            json.dumps(access_members_clean, ensure_ascii=False),
            access_squad,
        )
    if not row:
        raise HTTPException(404, f"Agent {agent_id} not found")
    return {
        "access": row["access"],
        "access_members": _jsonb_list(row.get("access_members")),
        "access_squad_id": str(row.get("access_squad_id") or "") or None,
    }


class AgentEnvVarsPatchRequest(BaseModel):
    main_model: str | None = None
    model_mapping: dict | None = None
    thinking: str | None = None
    metadata: dict | None = None


@router.patch("/agents/{agent_id}/env-vars")
async def update_agent_env_vars(
    request: AgentEnvVarsPatchRequest, agent_id: int = Depends(_agent_id_from_path), caller: str | None = Depends(get_agent_caller),
) -> dict:
    """详情页「通用设置」的写入口：主模型 / 映射 / 思考档位 / metadata（局部覆盖）。

    权限=可管理：创建者与管理员。"""
    from db import PostgresClient
    await _require_agent_manage(agent_id, caller)
    sets: list[str] = []
    args: list[Any] = [agent_id]
    idx = 2
    if request.main_model is not None:
        sets.append(f"main_model=${idx}")
        args.append(request.main_model.strip())
        idx += 1
    if request.model_mapping is not None:
        # 模型映射写边界收口（与创建/update_agent 同口径）：生效 provider + 父 Key
        # 取现库值合成——env-vars 端点不携带 provider/main_api_key_id，从行读。
        async with PostgresClient.pool.acquire() as conn:
            cur = await conn.fetchrow(
                "SELECT provider, main_api_key_id FROM agents WHERE id=$1", agent_id,
            )
        _ev_provider = str((cur or {}).get("provider") or "lubricant").strip().lower() or "lubricant"
        _ev_key = (cur or {}).get("main_api_key_id")
        _ev_norm = await _normalize_agent_model_mapping_checked(
            _ev_provider, request.model_mapping, _ev_key,
        )
        sets.append(f"model_mapping=${idx}::jsonb")
        args.append(json.dumps(_ev_norm, ensure_ascii=False))
        idx += 1
    if request.thinking is not None:
        eff = str(request.thinking).strip().lower()
        if eff not in ("", "low", "medium", "high", "xhigh"):
            raise HTTPException(400, "thinking 必须为 low/medium/high/xhigh 或空")
        sets.append(f"thinking=${idx}")
        args.append(eff)
        idx += 1
    if request.metadata is not None:
        # metadata 局部合并（已有键保留，传入键覆盖）。
        sets.append(f"metadata=${idx}::jsonb")
        async with PostgresClient.pool.acquire() as conn:
            cur = await conn.fetchrow("SELECT metadata FROM agents WHERE id=$1", agent_id)
        merged = _jsonb_dict(cur.get("metadata")) if cur else {}
        merged.update(request.metadata)
        args.append(json.dumps(merged, ensure_ascii=False))
        idx += 1
    if not sets:
        raise HTTPException(400, "No fields to update")
    sets.append("updated_at=now()")
    async with PostgresClient.pool.acquire() as conn:
        row = await conn.fetchrow(
            f"UPDATE agents SET {', '.join(sets)} WHERE id=$1 RETURNING *", *args,
        )
    if not row:
        raise HTTPException(404, f"Agent {agent_id} not found")
    result = await _agent_row_to_dict(row)
    return {
        "main_model": result.get("main_model"),
        "model_mapping": result.get("model_mapping"),
        "thinking": result.get("thinking"),
        "metadata": result.get("metadata"),
    }


class AgentCapabilitiesPatchRequest(BaseModel):
    instructions: str | None = None
    # 技能绑定集（全量替换语义：不在表内的旧绑定解绑）。
    skills: list[str] | None = None
    # MCP / 平台能力：服务 id 全集（grant_key=service）。平台能力（内置服务）与
    # 扩展 MCP 同一条 grants 通道——运行时 resolve_effective_services 只挂有
    # grant 行的服务，所以「勾了才有」，两段在 UI 上分开只是分类，不是两套机制。
    mcp_services: list[str] | None = None
    # 方法级授权（grant_key=tool，值 '<service>:<tool>'）：write/execute 类方法
    # 需显式勾选才放行（read 随 service 行。网关 _tool_grant_allowed 同口径）。
    # 全量替换语义；None = 不改。未勾选的服务其 tool 行由本端点一并清掉。
    tools: list[str] | None = None
    # 插件：资源池引用 id 全集（写 mc_task_environment_resources(kind=plugin)，
    # 按 agent 的 env_id 键——节点同步链路吃它）。
    plugins: list[str] | None = None
    # 资源直绑（独立授权域，空 = 该类能力无权限）：浏览器 / 设备资源行 id 全集。
    cdp_clients: list[str] | None = None
    devices: list[str] | None = None


@router.get("/capability-catalog")
async def get_capability_catalog(
    agent_id: str | None = None, caller: str | None = Depends(get_agent_caller),
) -> dict:
    """能力选择器的候选全集（向导创建 / 详情能力 tab 共用）。

    四块（与 UI 的四段一一对应）：

    * ``platform`` —— 平台能力：内置 MCP 服务（cdp-bridge / mail / device-control /
      kb / defect / testing / squad / worktask / automation / version / attachment /
      memory…）。**不是自动挂载**：运行时只挂 principal 有 grant 行的服务，所以
      这里必须可勾选，勾了才生效。
    * ``mcp`` —— 扩展 MCP：管理端配置与用户自配的非内置服务。
    * ``skills`` —— 技能目录：SOP 目录全量（``is_builtin`` 标记内置，内置恒生效）。
    * ``plugins`` —— 插件：资源池里调用者可见的 plugin 引用（节点侧安装）。

    ``selected`` 给已选状态（编辑已有智能体时回填）：平台/MCP 来自 principal
    的 service grants，技能来自 SOP 绑定表，插件来自 env 资源行。
    """
    import mcp_plugin_store

    reserved_scene = {"marketplace-status", "issue-workflow", "review-result"}
    memory_service_name = "memory"

    def _registry_tools(service_name: str) -> list[dict]:
        """运行期 registry 投影该服务的方法目录（name/description/kind）。

        与 mcp/api_principals._service_tools_for_grants 同源：网关判权就是按这些
        kind（read 随服务放行；write/execute 需 tool 行）。registry 未加载返回空。
        """
        try:
            from mcp_runtime.registry import registry

            plugin = registry.get(service_name)
        except Exception:  # noqa: BLE001 — registry 启动期不可用时退化为空目录
            plugin = None
        if plugin is None:
            return []
        return [
            {
                "name": t.name,
                "description": t.description or "",
                "kind": getattr(t, "kind", "read"),
            }
            for t in plugin.tools
        ]

    async def _summary(svc: dict, source: str) -> dict:
        tools_cache = svc.get("tools_cache") or []
        return {
            "id": int(svc["id"]),
            "name": str(svc.get("name") or ""),
            "display_name": svc.get("display_name") or svc.get("name") or "",
            "description": svc.get("description") or "",
            "source": source,
            "kind": svc.get("kind") or ("builtin" if svc.get("builtin") else "custom"),
            "tool_count": len(tools_cache) if isinstance(tools_cache, list) else 0,
            "enabled": bool(svc.get("enabled")),
            "required_param": svc.get("required_param") or "",
            "category": svc.get("category") or "",
            "tools": _registry_tools(str(svc.get("name") or "")),
        }

    try:
        all_services = await mcp_plugin_store.list_services()
    except Exception as exc:  # noqa: BLE001
        logger.warning("[agent] capability-catalog list_services failed: %s", exc)
        all_services = []

    # 已退役的孤儿 builtin 服务行（site-runner 等历史 seed、catalog 已不再声明）
    # 不进候选：它们运行时没有 adapter，勾了也挂不上。
    try:
        from mcp_builtin.catalog import BUILTIN_SERVICE_SPECS as _CATALOG_SPECS

        catalog_names = {spec.name for spec in _CATALOG_SPECS}
    except Exception:  # noqa: BLE001 — catalog 不可用时不过滤（保底不比现在更差）
        catalog_names = None

    platform_items: list[dict] = []
    mcp_items: list[dict] = []
    for svc in all_services:
        name = str(svc.get("name") or "")
        if name in reserved_scene:
            continue
        is_builtin = bool(svc.get("builtin")) or (svc.get("kind") or "stdio") == "builtin"
        if is_builtin:
            if catalog_names is not None and name not in catalog_names:
                continue
            platform_items.append(await _summary(svc, "builtin"))
            continue
        owner = svc.get("user_id")
        if owner is None:
            mcp_items.append(await _summary(svc, "admin"))
        elif caller is None or str(owner) == str(caller):
            mcp_items.append(await _summary(svc, "upstream"))
    # 记忆置顶：它是每个智能体的必选基础能力（内置恒挂、编辑器可选）。
    platform_items.sort(key=lambda s: (s["name"] != memory_service_name, s["name"]))

    # 技能目录：**全部可见技能**（内置 + 上传/自定义，按 global/team/user 可见域过滤）。
    # 2026-11-09 修：旧查询只列 source_type=builtin，导致上传导入的技能在能力面板
    # 完全不出现（绑定数据在库但候选列表里没有 → 看起来"没关联技能"）。内置只是
    # 展示标记（前端加「内置」徽标），勾选链路对两类技能完全一致。
    skills: list[dict] = []
    try:
        from user_platform.models_skill import AgentSkill as _AS

        visible_scopes: set[tuple[str, str]] = {("global", "global")}
        if caller is not None:
            visible_scopes.add(("user", str(caller)))
            try:
                from user_platform.deps import resolve_team_id

                team_id = await resolve_team_id(str(caller))
                if team_id:
                    visible_scopes.add(("team", str(team_id)))
            except Exception:  # noqa: BLE001 — 团队解析失败只影响 team 域可见性
                pass
        async for row in _AS.filter(enabled=True, is_deleted=False).order_by("name"):
            scope = (str(row.scope_type or "global"), str(row.scope_id or "global"))
            if scope not in visible_scopes:
                continue
            tags = row.admin_tags or []
            skills.append({
                "id": str(row.id),
                "name": row.name,
                "description": row.admin_description or row.description or "",
                "filename": f"{row.name}.md",
                "category": tags[0] if tags else "",
                "is_builtin": (row.source_type or "") == "builtin",
                "enabled": True,
            })
    except Exception as exc:  # noqa: BLE001
        logger.warning("[agent] capability-catalog skills failed: %s", exc)

    # 插件：资源池里调用者可见的 plugin 引用（节点侧安装，平台下发）。
    plugins: list[dict] = []
    if caller is not None:
        try:
            import resource_store
            from user_platform.deps import resolve_team_id
            from user_platform.resource_reference_service import _team_is_admin

            team_id = await resolve_team_id(str(caller))
            if team_id:
                rows = await resource_store.visible_references(
                    str(caller), team_id, resource_type="plugin",
                    is_admin=await _team_is_admin(str(caller), team_id),
                )
                plugins = [
                    {
                        "id": str(r.get("id")),
                        "name": r.get("display_name") or r.get("name") or "",
                        "description": r.get("description") or "",
                        "version": r.get("version") or "",
                    }
                    for r in rows
                ]
        except Exception as exc:  # noqa: BLE001
            logger.warning("[agent] capability-catalog plugins failed: %s", exc)

    selected = {"platform": [], "mcp": [], "skills": [], "plugins": [], "tools": [],
                "cdp_clients": [], "devices": []}
    # 资源型能力（CDP/设备）候选：owner 名下 enabled 的浏览器/设备。建智能体时
    # agent_id 还没有，按调用者本人取；编辑已有 agent 时按 agent owner 取。
    cdp_items: list[dict] = []
    device_items: list[dict] = []
    try:
        import builtin_tool_store
        from db import PostgresClient

        owner_uid: str | None = str(caller) if caller is not None else None
        if agent_id is not None and PostgresClient.pool:
            async with PostgresClient.pool.acquire() as conn:
                orow = await conn.fetchrow(
                    "SELECT user_id FROM agents WHERE id=$1", int(agent_id),
                )
            if orow and orow["user_id"] is not None:
                owner_uid = str(orow["user_id"])
        if owner_uid:
            for r in await builtin_tool_store.list_resources(
                resource_type="cdp_client", owner_user_id=owner_uid, enabled=True,
            ):
                cdp_items.append({
                    "id": str(r["id"]),
                    "name": (r.get("data") or {}).get("name") or f"浏览器 #{r['id']}",
                    "description": str((r.get("data") or {}).get("remark") or ""),
                })
            for r in await builtin_tool_store.list_resources(
                resource_type="device", owner_user_id=owner_uid, enabled=True,
            ):
                data = r.get("data") or {}
                device_items.append({
                    "id": str(r["id"]),
                    "name": data.get("name") or (r.get("device_id") or f"设备 #{r['id']}")[:16],
                    "description": str(data.get("model") or ""),
                })
    except Exception as exc:  # noqa: BLE001 — 候选取不到不影响其余段
        logger.warning("[agent] capability-catalog resources failed: %s", exc)
        cdp_items, device_items = [], []

    if agent_id is not None:
        agent_id = await _resolve_agent_int_id(agent_id)
        # 已选态 = 该智能体的配置（挂了哪些能力/MCP/技能/插件），仅创建者与管理员可见。
        await _require_agent_manage(int(agent_id), caller)
        from db import PostgresClient

        try:
            async with PostgresClient.pool.acquire() as conn:
                arow = await conn.fetchrow(
                    "SELECT mcp_user_id, env_id FROM agents WHERE id=$1", int(agent_id),
                )
            if arow:
                if arow.get("mcp_user_id"):
                    ids = await mcp_plugin_store.list_services_for_mcp_user(
                        int(arow["mcp_user_id"])
                    )
                    builtin_ids = {s["id"] for s in platform_items}
                    selected["platform"] = [i for i in ids if i in builtin_ids]
                    selected["mcp"] = [i for i in ids if i not in builtin_ids]
                    # 记忆恒挂（必选）：grant 缺行时也按已选回显（运行时强制挂载，
                    # 面板勾选态必须与实际生效一致）。
                    mem = next((s for s in platform_items if s["name"] == memory_service_name), None)
                    if mem and mem["id"] not in selected["platform"]:
                        selected["platform"].append(mem["id"])
                    # 方法级授权（write/execute 工具）：「service:tool」形式回显。
                    tool_grants = await mcp_plugin_store.get_principal_tool_grants(
                        int(arow["mcp_user_id"])
                    )
                    selected["tools"] = sorted(
                        tool_grants.get(mcp_plugin_store.GRANT_TOOL_KEY, set())
                    )
                if arow.get("env_id"):
                    async with PostgresClient.pool.acquire() as conn:
                        prows = await conn.fetch(
                            "SELECT resource_id FROM mc_task_environment_resources "
                            "WHERE env_id=$1 AND kind='plugin'",
                            arow["env_id"],
                        )
                    selected["plugins"] = [str(r["resource_id"]) for r in prows]
            from agent_service_v2.skill_runtime import list_bound_skill_ids

            selected["skills"] = [str(s) for s in await list_bound_skill_ids(int(agent_id))]
            # 资源直绑回显：浏览器/设备绑定是收窄集——空 = 默认全部（owner 名下
            # enabled 资源），非空才收窄；能力面板单独展示勾选。
            selected["cdp_clients"] = [
                str(r) for r in await mcp_plugin_store.list_cdp_client_binds_for_agent(int(agent_id))
            ]
            selected["devices"] = [
                str(r) for r in await mcp_plugin_store.list_device_binds_for_agent(int(agent_id))
            ]
        except Exception as exc:  # noqa: BLE001
            logger.warning("[agent] capability-catalog selected failed: %s", exc)

    return {
        "platform": platform_items,
        "mcp": mcp_items,
        "skills": skills,
        "plugins": plugins,
        "cdp_clients": cdp_items,
        "devices": device_items,
        "selected": selected,
    }


@router.patch("/agents/{agent_id}/capabilities")
async def update_agent_capabilities(
    request: AgentCapabilitiesPatchRequest, agent_id: int = Depends(_agent_id_from_path), caller: str | None = Depends(get_agent_caller),
) -> dict:
    """详情页/向导「能力」写入口：指令 + 技能 + 平台能力/MCP + 插件。

    平台能力与扩展 MCP 共用 principal 的 service grants（运行时只挂有 grant 行的
    服务）。记忆（memory）是必选基础能力：无论请求传什么，都保证它在 grants 里。
    权限=可管理：创建者与管理员。
    """
    from db import PostgresClient
    if not PostgresClient.pool:
        raise HTTPException(503, "Database not available")
    await _require_agent_manage(agent_id, caller)
    if request.instructions is not None:
        async with PostgresClient.pool.acquire() as conn:
            # RETURNING id：asyncpg fetchrow 对无 RETURNING 的 UPDATE 恒返回 None，
            # 下面的 `if not row` 会把每次正常保存误判成 404「Agent N not found」。
            row = await conn.fetchrow(
                "UPDATE agents SET instructions=$2, updated_at=now() "
                "WHERE id=$1 RETURNING id",
                agent_id, str(request.instructions),
            )
        if not row:
            raise HTTPException(404, f"Agent {agent_id} not found")
    if request.skills is not None:
        await set_agent_sops(agent_id, SetAgentSopsRequest(sop_ids=request.skills), caller)
    if request.mcp_services is not None or request.tools is not None:
        async with PostgresClient.pool.acquire() as conn:
            mrow = await conn.fetchrow(
                "SELECT mcp_user_id, user_id FROM agents WHERE id=$1", agent_id,
            )
        mcp_user_id = int(mrow["mcp_user_id"]) if mrow and mrow["mcp_user_id"] else None
        if mcp_user_id:
            import mcp_plugin_store
            owner_uid = str(mrow["user_id"]) if mrow and mrow["user_id"] else None
            # 现有 grants：service / tool / tool_kind / param 全在一张表。set_principal_grants
            # 是全量替换语义，所以必须把「不该动的行」显式回填，否则一次保存能力会把
            # 实例绑定（mail_account_id / device_id）冲掉。cdp_client_id param 行**排除**：
            # 浏览器绑定已直挂智能体（agent_cdp_client_bindings 直绑表），principal 上
            # 的 cdp_client_id 行是启动迁移前的历史残留，回填会把它复活成任务链路的
            # 实例收窄，造成「能力面板一保存、网页对话浏览器全变」的串台。
            existing = await mcp_plugin_store.list_principal_grants(mcp_user_id)
            param_rows = [
                {"grant_key": g["grant_key"], "grant_value": g["grant_value"]}
                for g in existing
                if g.get("grant_key") not in (
                    mcp_plugin_store.GRANT_SERVICE_KEY,
                    mcp_plugin_store.GRANT_TOOL_KEY,
                    mcp_plugin_store.GRANT_TOOL_KIND_KEY,
                    "cdp_client_id",
                )
            ]
            # service 行：请求显式传了才改；没传保留现有。
            if request.mcp_services is not None:
                service_ids = [str(v) for v in request.mcp_services]
                # 记忆必选：没勾也补上（与运行时 _with_mandatory_services 同口径）。
                try:
                    mem = await mcp_plugin_store.get_service_by_name("memory")
                    if mem and str(mem["id"]) not in service_ids:
                        service_ids.append(str(mem["id"]))
                except Exception:  # noqa: BLE001
                    logger.warning("[agent] mandatory memory grant lookup failed agent=%s", agent_id)
            else:
                service_ids = [
                    str(g["grant_value"]) for g in existing
                    if g.get("grant_key") == mcp_plugin_store.GRANT_SERVICE_KEY
                ]
            # tool 行：请求显式传了才改；没传保留现有。
            if request.tools is not None:
                tool_values = [str(v) for v in request.tools if str(v).strip()]
            else:
                tool_values = [
                    str(g["grant_value"]) for g in existing
                    if g.get("grant_key") == mcp_plugin_store.GRANT_TOOL_KEY
                ]
            payload = (
                [{"grant_key": mcp_plugin_store.GRANT_SERVICE_KEY, "grant_value": v} for v in service_ids]
                + [{"grant_key": mcp_plugin_store.GRANT_TOOL_KEY, "grant_value": v} for v in tool_values]
                + param_rows
            )
            await mcp_plugin_store.set_principal_grants(
                mcp_user_id, payload, owner_user_id=owner_uid,
            )
    if request.plugins is not None:
        await _set_agent_plugins(agent_id, request.plugins)
    # 资源直绑：浏览器 / 设备。空集 = 默认全部（owner 名下 enabled 资源），
    # 非空才是显式收窄（2026-11-23 改口径，device-control 与 cdp-bridge 同）。
    # CDP 勾了会顺带补 cdp-bridge service 行（service 行只表达「能用这个服务」），
    # 解绑不回收，避免误伤任务入口。
    if request.cdp_clients is not None:
        import mcp_plugin_store

        ids: list[int] = []
        for raw in request.cdp_clients:
            try:
                ids.append(int(str(raw).strip()))
            except (TypeError, ValueError):
                continue
        await mcp_plugin_store.set_agent_cdp_binds(agent_id, ids)
    if request.devices is not None:
        import mcp_plugin_store

        ids = []
        for raw in request.devices:
            try:
                ids.append(int(str(raw).strip()))
            except (TypeError, ValueError):
                continue
        await mcp_plugin_store.set_agent_device_binds(agent_id, ids)
    # 回能力 tab 的最新聚合（指令 + 资源 + 大脑）。
    from user_platform.service_agent_unified import agent_detail as _agent_detail
    detail = await _agent_detail(str(agent_id), caller)
    return (detail or {}).get("capabilities", {})


async def _set_agent_plugins(agent_id: int, plugin_ref_ids: list[str]) -> None:
    """全量替换智能体的插件集（写 mc_task_environment_resources kind='plugin'）。

    插件归环境（D6 后智能体就是环境）：节点同步链路按 ``agents.env_id`` 读这张表，
    所以这里按 env_id 落行；resource_id 存资源池引用 id（节点解析靠它）。删除行
    只做平台侧解绑——节点上的文件由下次同步 prune。
    """
    import uuid as _uuid

    from db import PostgresClient

    async with PostgresClient.pool.acquire() as conn:
        arow = await conn.fetchrow("SELECT env_id FROM agents WHERE id=$1", int(agent_id))
        if not arow or not arow.get("env_id"):
            return
        env_id = arow["env_id"]
        target: list[_uuid.UUID] = []
        for raw in plugin_ref_ids:
            try:
                target.append(_uuid.UUID(str(raw)))
            except (TypeError, ValueError):
                continue
        existing = await conn.fetch(
            "SELECT resource_id FROM mc_task_environment_resources "
            "WHERE env_id=$1 AND kind='plugin'",
            env_id,
        )
        existing_ids = {r["resource_id"] for r in existing}
        # 先删多余，再插新增（幂等；unique_together(env_id,kind,resource_id)）。
        for rid in existing_ids - set(target):
            await conn.execute(
                "DELETE FROM mc_task_environment_resources "
                "WHERE env_id=$1 AND kind='plugin' AND resource_id=$2",
                env_id, rid,
            )
        added = [rid for rid in target if rid not in existing_ids]
        if not added:
            return
        # 展示快照（名字/版本）从资源池引用取，页面不依赖二次解析。
        names: dict[str, tuple[str, str]] = {}
        try:
            import resource_store
            from user_platform.deps import resolve_team_id
            from user_platform.resource_reference_service import _team_is_admin

            owner = await conn.fetchval("SELECT user_id FROM agents WHERE id=$1", int(agent_id))
            team_id = await resolve_team_id(str(owner)) if owner else None
            if team_id:
                rows = await resource_store.visible_references(
                    str(owner), team_id, resource_type="plugin",
                    is_admin=await _team_is_admin(str(owner), team_id),
                )
                names = {
                    str(r.get("id")): (
                        r.get("display_name") or r.get("name") or "",
                        r.get("version") or "",
                    )
                    for r in rows
                }
        except Exception:  # noqa: BLE001 — 快照名只是展示，取不到不阻断落库
            names = {}
        for rid in added:
            label, version = names.get(str(rid), ("", ""))
            await conn.execute(
                """
                INSERT INTO mc_task_environment_resources(id, env_id, kind, resource_id, name, version, created_at)
                VALUES(gen_random_uuid(), $1, 'plugin', $2, $3, $4, now())
                ON CONFLICT (env_id, kind, resource_id) DO NOTHING
                """,
                env_id, rid, label, version,
            )
        await conn.execute(
            "UPDATE agents SET revision=COALESCE(revision,0)+1, updated_at=now() WHERE id=$1",
            int(agent_id),
        )


async def _agent_row_to_dict(row) -> dict:
    """把 agents 行转成 JSON 可序列化 dict（统一智能体口径）。"""
    d = dict(row)
    for key in ("created_at", "updated_at"):
        if key in d and d[key] is not None:
            d[key] = d[key].isoformat()
    d["main_api_key_id"] = d.get("main_api_key_id")
    d["main_model"] = d.get("main_model") or ""
    # 头像（旧行缺列时为 None）：lucide 预设名或图片 URL；空回落首字母。
    d["icon"] = (d.get("icon") or "").strip() or None
    # JSONB 列：asyncpg 无 codec 时返回 JSON 文本，统一归一。
    d["model_mapping"] = _jsonb_dict(d.get("model_mapping"))
    d["metadata"] = _jsonb_dict(d.get("metadata"))
    d["access_members"] = _jsonb_list(d.get("access_members"))
    d["access_squad_id"] = str(d.get("access_squad_id") or "") or None
    d["access"] = d.get("access") if d.get("access") in AGENT_ACCESS_LEVELS else "only_me"
    # 本体列（旧行缺列时给默认值）。
    d["node_id"] = d.get("node_id") or ""
    d["provider"] = d.get("provider") or "lubricant"
    d["project_id"] = d.get("project_id")
    d["env_id"] = d.get("env_id")
    # git 绑定（对外 id 一律 UUID 字符串）：详情页/向导回显用。
    d["git_identity_id"] = str(d.get("git_identity_id")) if d.get("git_identity_id") else None
    d["repo_url"] = d.get("repo_url") or None
    d["thinking"] = d.get("thinking") or ""
    # 多 git 配置：配置行列表（主仓第一）+ 聚合 provision 状态。
    d["git_configs"] = await _git_configs_for_agent(int(d["id"]))
    if d["git_configs"]:
        d["provision_state"] = _aggregate_provision_state(
            [str(c.get("provision_state") or "ready") for c in d["git_configs"]]
        )
    return d


async def _git_configs_for_agent(agent_id: int) -> list[dict]:
    """读出智能体的 git 配置行（主仓第一），转 JSON 形状；没配置返回空列表。"""
    from user_platform.models_environment import AgentGitRepo

    try:
        configs = list(await AgentGitRepo.filter(agent_id=int(agent_id)).order_by("created_at"))
    except Exception:  # noqa: BLE001 — 表还没建（迁移未跑）时按空处理
        return []
    configs.sort(key=lambda c: (not c.is_primary, c.created_at))
    # 注册表简介批量读（一次查询；任何失败只当没有简介）。
    repo_summaries: dict[str, dict] = {}
    try:
        from user_platform.models_environment import get_repo_summaries

        repo_summaries = await get_repo_summaries(
            [c.repo_id for c in configs if c.repo_id]
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("[agent] repo summaries fetch failed: %s", exc)
    return [
        {
            "id": str(c.id),
            "name": c.name,
            "repo_url": c.repo_url,
            "git_identity_id": str(c.git_identity_id) if c.git_identity_id else None,
            "branch": c.branch or None,
            "is_primary": bool(c.is_primary),
            "provision_state": c.provision_state or "ready",
            "provision_error": c.provision_error or None,
            "repo_id": str(c.repo_id) if c.repo_id else None,
            "description": (repo_summaries.get(str(c.repo_id)) or {}).get("description")
            or "",
            "description_state": (repo_summaries.get(str(c.repo_id)) or {}).get(
                "description_state"
            )
            or (None if not c.repo_id else "pending"),
        }
        for c in configs
    ]



async def _run_agent_task(task_id: str, request: AgentTaskRequest, caller: str | None = None) -> None:
    from agent_service_v2.agent_main import GenericAgent

    task_state = _TASKS[task_id]
    task_state.status = "running"
    try:
        # 旧 /task 诊断端点的 model/api_key 入参 → 统一 AgentConfig（model 映射到
        # main_model；api_key 列已退役，走 main_api_key_id 由调用方显式给）。
        # 2026-11-20 安全修复：非管理员调用方不允许由请求塑造文件系统面配置
        # （workspace_root / allowed_roots / denied_patterns）——这些字段决定
        # agent 能读写哪些路径，由外部请求任意指定等于任意文件读写。
        dump = request.model_dump(exclude_none=True, exclude={"prompt", "system_prompt", "max_turns"})
        if "model" in dump:
            dump["main_model"] = dump.pop("model")
        dump.pop("api_key", None)
        is_admin = caller is None
        if not is_admin:
            for unsafe in ("workspace_root", "allowed_roots", "denied_patterns"):
                if unsafe in dump:
                    logger.warning(
                        "[agent-task] 非管理员调用方（{}）请求指定 {}，已忽略（用安全缺省）",
                        caller, unsafe,
                    )
                    dump.pop(unsafe, None)
        config = AgentConfig.from_dict(dump)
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
# 协作式停止信号：abort 端点先置位 → agent_loop 每轮调 AI 前/code_run 等子进程时
# 检查它 → 命中即杀子进程树并 raise。与 _CONV_TASKS 同生命周期（_on_turn_done 清理）。
# cancel() 仍作为兜底：置位管「查得到就停」，cancel 管「卡在 await 里的那次」。
_CONV_STOPS: dict[str, asyncio.Event] = {}


async def _reconcile_orphaned_streaming(conv_id: str) -> None:
    """把「没有活任务却仍标记 streaming 的最后一条 assistant 消息」翻成 error。

    发生场景：进程重启 / run_agent 被 GC / SSE 客户端断开后任务丢失，但
    assistant 占位消息从未走到结尾的 update_message(status="done")。结果就是
    刷新页面看到一条永远在「思考中…」的空壳。这里在发送新消息或读取会话
    元数据时对账：只要本进程没有该会话的活任务，就把残留 streaming 标记为
    已中断，前端回灌时不再无限转圈，也不会卡住新一轮发送的 409 检查。
    """
    # 本进程仍有该会话的活任务 → 那条 streaming 是**真的**在跑，绝不能翻成 error
    # （否则刷新一次就把正在执行的回复标记成失败）。docstring 的「没有活任务」前提
    # 必须显式守住。
    live = _CONV_TASKS.get(conv_id)
    if live is not None and not live.done():
        return
    try:
        messages = await conversation_store.get_messages(conv_id)
    except Exception:  # noqa: BLE001 — 对账失败不能阻断主流程
        return
    # 找最后一条 assistant 且 status=streaming 的消息
    orphan_id = None
    for msg in reversed(messages):
        if msg.get("role") != "assistant":
            continue
        if msg.get("status") == "streaming":
            orphan_id = msg.get("id")
        break
    if orphan_id is None:
        return
    await conversation_store.update_message(
        orphan_id,
        status="error",
        error="任务未正常结束（进程重启或连接中断，已自动标记为中断）",
    )


class CreateConversationRequest(BaseModel):
    title: str = "新对话"
    system_prompt: str = ""
    model: str = ""
    llm_model_id: int | None = None
    agent_id: int | None = None
    node_id: str | None = None
    context: Literal["marketplace_admin"] | None = None
    reasoning_effort: str | None = None


class UpdateConversationRequest(BaseModel):
    title: str | None = None
    system_prompt: str | None = None
    model: str | None = None
    llm_model_id: int | None = None
    reasoning_effort: str | None = None
    # mode 是会话状态：一改即生效（后续轮/重试都沿用），不是单次请求参数。
    mode: str | None = None


class BatchDeleteConversationsRequest(BaseModel):
    ids: list[str] = Field(..., min_length=1, max_length=100)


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


class GoalConfig(BaseModel):
    """Optional configuration for goal mode (GA chapter6.6)."""
    objective: str = Field(..., min_length=1)
    budget_seconds: int = Field(..., ge=60)
    max_turns: int | None = Field(default=None, ge=1)


class RalphConfig(BaseModel):
    """Optional configuration for ralph mode (fresh child per round)."""
    objective: str = Field(..., min_length=1)
    max_rounds: int = Field(default=16, ge=1, le=64)


class SendMessageRequest(BaseModel):
    content: str = Field(..., min_length=1)
    max_turns: int | None = Field(default=None, ge=1)
    terminal_context: TerminalContext | None = None
    reasoning_effort: str | None = None
    # GA chapter6 execution modes. interact = one-shot Q&A (default).
    # plan = complex-task planning (plan_sop, plan.md). goal = open objective +
    # time budget driven by Guardian until budget/turns exhausted.
    # ralph = open objective driven round by round; each round is a FRESH bounded
    # agent loop carrying only the objective + the previous round's structured
    # report, until the report says complete/blocked or the round cap is hit.
    # auto = 与 interact 同样的执行流程，但审批全部自动放行：node_shell_exec /
    # code_run / 越界 file_write 三类审批卡都不弹，直接执行（审计仍记录）。
    # 等价于 Claude Code 的 bypassPermissions / Codex 的 danger-full-access，
    # 是用户显式选择的高权限模式。
    # supervisor = 监督模式：主 agent 不下场干活，只拆解 → 派子 agent → 按证据验收
    # → 返工（红线内联见 _SUPERVISOR_HINT，全文见 memory/sop/supervisor_sop.md）。
    # 等价于 GA 的 Conductor 模式 / 角色强制：委派是唯一合法动作。
    mode: Literal["interact", "plan", "goal", "ralph", "auto", "supervisor"] = "interact"
    goal_config: GoalConfig | None = None
    ralph_config: RalphConfig | None = None


class WorkflowDefRequest(BaseModel):
    """Workflow definition create/update. ``definition`` is the declarative graph
    (schema in agent/workflow_schema.py, engine in agent/graph_workflow.py); it
    is statically validated on save.

    ``name`` is the machine id (unique per owner); ``label`` is the Chinese
    display name the UI shows everywhere (required — the frontend gates it, and
    the store persists it as given). A workflow is an independent artifact
    owned by the caller — no agent binding."""
    name: str = Field(..., min_length=1, max_length=200)
    label: str = Field(default="", max_length=200)
    description: str = ""
    definition: dict[str, Any]
    # 归属项目（用户拍板：工作流是项目下的资产，列表按项目筛）。可空——旧调用方/后台建流不传。
    project_id: str | None = None
    # 服务重启时在跑的 run：默认重跑一遍（新的 run 记录，旧记录标 interrupted）。
    # 非幂等工作流（重复写文件/调接口）可显式关掉。
    retry_on_reboot: bool = True


class WorkflowUpdateRequest(BaseModel):
    definition: dict[str, Any]
    label: str | None = None
    description: str | None = None
    retry_on_reboot: bool | None = None
    # 换项目（可选；None = 不换）。非空时必须是对目标项目有写权限（403/404）。
    project_id: str | None = None


class WorkflowRunRequest(BaseModel):
    """Manual run: launch args exposed to the graph as $args.*.

    ``trigger_id`` 命名定义里声明的一个启动方式（triggers）：其 args 打底，
    这里显式给的 args 逐键覆盖。不传 = 默认 manual（无打底）。

    ``single_account_only``（运行弹框「只跑一个账号测试」）：account_list 扇出
    路径只跑**第一个**账号，$input.accounts = 单个账号对象（与定时逐账号扇出的
    单跑格式一致）——给用户测试定时调用、不用真跑 N 遍。

    ``pick_accounts``（运行弹框「选具体账号」）：account_list 按 username 白名单
    过滤解析出的账号——扇出只跑选中的账号，整体一次 $input.accounts = 选中数组。
    """
    args: dict[str, Any] = Field(default_factory=dict)
    version: int | None = None
    trigger_id: str | None = None
    single_account_only: bool = False
    pick_accounts: list[str] | None = None


class WorkflowPreparePreviewRequest(BaseModel):
    """数据准备（prepare）预览请求：跑一次 prepare.source，返回条数与样例。

    ``definition`` 给了 = 预览**草稿**（运行弹框里改完还没保存的也能预览）；
    不给 = 预览**已保存版本**。``args`` 供 prepare.source 里的 ``$args.*`` 解析。
    """
    definition: dict | None = None
    args: dict[str, Any] = Field(default_factory=dict)
    version: int | None = None


def _stream_headers() -> dict[str, str]:
    return {
        "Cache-Control": "no-cache",
        "Connection": "keep-alive",
        "X-Accel-Buffering": "no",
        "X-Agent-SSE-Version": "2",
    }


# ── 对话端点 ────────────────────────────────────────────────────────

async def _provision_marketplace_mcp(agent_id: int, caller: str | None) -> None:
    """Grant the reserved marketplace MCP only from the admin conversation flow."""
    if caller is not None:
        # C-side admin sessions resolve to a user id; verify the actual role.
        from user_platform.models import User

        user = await User.get_or_none(id=caller)
        if user is None or user.role != "admin" or user.is_deleted or user.is_blocked:
            raise HTTPException(403, "市场管理 Agent 仅管理员可用")
    from db import PostgresClient
    import mcp_plugin_store

    row = await PostgresClient.get_agent(agent_id)
    if not row or row.get("user_id") is not None:
        raise HTTPException(403, "市场管理只能使用管理员创建的平台 Agent")
    principal_id = row.get("mcp_user_id")
    if principal_id is None:
        # Agent principal 由服务启动对账保证；请求热路径不再隐式创建数据。
        raise HTTPException(503, "Agent MCP principal 尚未初始化，请重启服务完成启动对账")
    service = await mcp_plugin_store.get_service_by_name("marketplace-status")
    if not service or not service.get("enabled"):
        raise HTTPException(503, "市场管理 MCP 不可用")
    current = set(await mcp_plugin_store.list_services_for_mcp_user(int(principal_id)))
    if int(service["id"]) not in current:
        current.add(int(service["id"]))
        await mcp_plugin_store.set_services_for_mcp_user(int(principal_id), sorted(current))


@router.post("/conversations")
async def create_conversation(request: CreateConversationRequest, caller: str | None = Depends(get_agent_caller)) -> dict:
    """创建 Agent 对话（落库 + 注册进会话注册表）。

    - 节点对话必须选 Agent，且调用者须持有该节点绑定（403）。
    - 用户模式只能用自己的/团队共享的 Agent 开对话；市场管理对话会预置市场 MCP。
    - system_prompt/model 缺省跟随 Agent 主配置；场景预置（scene_context）一次性
      写进 system_prompt 并持久化 chat_settings。
    """
    _require_ch()
    from db import PostgresClient

    title = request.title
    system_prompt = request.system_prompt
    model = request.model
    llm_model_id = request.llm_model_id

    if request.node_id and not request.agent_id:
        raise HTTPException(status_code=400, detail="节点 AI 对话必须选择 Agent")

    # 用户模式：只能用自己的 Agent 或团队共享的 Agent 开对话；别人的私有 Agent → 404。
    # 不再放行 user_id IS NULL 的历史「平台 Agent」（那会让任意人拿它开对话、共享其记忆）。
    if caller is not None and request.agent_id:
        await _require_agent_access(int(request.agent_id), caller)

    if request.context == "marketplace_admin":
        if not request.agent_id:
            raise HTTPException(400, "市场管理对话必须选择 Agent")
        await _provision_marketplace_mcp(request.agent_id, caller)

    if request.node_id:
        if not await _caller_authorized_for_node(caller, request.node_id):
            raise HTTPException(status_code=403, detail="无权操作该节点")
        agent_row = await PostgresClient.get_agent(request.agent_id) if request.agent_id else None
        if not agent_row or not agent_row.get("enabled", True):
            raise HTTPException(status_code=400, detail="所选 Agent 不可用")
        # 模型配置校验：编辑器型 = 映射（model_mapping 非空即可，main 缺省由任务侧
        # 归一）；内置/未配映射 = 单模型 main_model。只看 main_model 会把「只配了
        # 映射」的编辑器型智能体挡在对话之外。
        _prov = str(agent_row.get("provider") or "lubricant").strip().lower() or "lubricant"
        _mapping = _jsonb_dict(agent_row.get("model_mapping"))
        if not agent_row.get("main_api_key_id") or (
            _prov == "lubricant" and not agent_row.get("main_model")
        ) or (_prov != "lubricant" and not _mapping and not agent_row.get("main_model")):
            raise HTTPException(status_code=400, detail="所选 Agent 未配置网关 API Key 或模型")

    # 模型跟随 Agent 的主网关模型（main_model）；对话级不再引用旧 agent_llm_models。
    # request.model 若显式给出则作为对话级覆盖（须是该 Agent 网关 key 允许的模型名）。
    if request.agent_id and (not system_prompt or not model or not title):
        agent = await PostgresClient.get_agent(request.agent_id)
        if agent:
            system_prompt = system_prompt or agent.get("instructions") or ""
            model = model or agent.get("main_model") or ""
            title = title or agent.get("display_name") or agent.get("name") or "新对话"

    # 场景预置统一走 scene_context：按入口入参（node_id / context）归一出场景，
    # 稳定身份键 + 场景规则一次性写进对话 system_prompt，后续轮次不再重复追加。
    # 易变的每轮事实（终端 cwd/最近输出）不在这里，见 send_message 的 terminal_context。
    # node 场景顺带解析宿主 shell（POSIX/PowerShell），让场景规则告知模型命令语法。
    node_flavor = ""
    if request.node_id:
        node_flavor = await _node_shell_flavor(request.node_id)
    scene = scene_context.normalize(
        node_id=request.node_id, context=request.context, node_shell_flavor=node_flavor or None,
    )
    system_prompt = scene_context.append_prompt(system_prompt, scene)

    chat_settings: dict[str, Any] = scene_context.persist(scene)
    if request.reasoning_effort is not None:
        chat_settings["reasoning_effort"] = _normalize_reasoning_effort(request.reasoning_effort)
    conv = await conversation_store.create_conversation(
        title=title,
        system_prompt=system_prompt,
        model=model,
        agent_id=request.agent_id,
        llm_model_id=llm_model_id,
        user_id=caller,
        chat_settings=chat_settings or None,
    )
    # 建会话即入列注册表（= 实例添加的显式时机）。
    conversation_state.register(conv)
    return conv


@router.get("/conversations")
async def list_conversations(
    limit: int = Query(50, ge=1, le=100),
    cursor: str | None = None,
    agent_id: str | None = None,
    node_id: str | None = None,
    search: str | None = None,
    paged: bool = False,
    caller: str | None = Depends(get_agent_caller),
) -> Any:
    """列出当前调用者的 Agent 对话（kind='agent'）。

    paged=false 简单列表；paged=true 游标分页，支持 agent_id/node_id/search 过滤
    （游标非法 → 400）。agent_id 兼容 env UUID 与旧 int。
    """
    _require_ch()
    if not paged:
        return await conversation_store.list_conversations_for_caller(caller, limit=limit, kind="agent")
    if agent_id is not None and not str(agent_id).isdigit():
        agent_id = await _resolve_agent_int_id(agent_id)
    elif agent_id is not None:
        agent_id = int(agent_id)
    try:
        return await conversation_store.list_conversations_for_caller_paged(
            caller, limit=limit, kind="agent", cursor=cursor, agent_id=agent_id,
            node_id=node_id, search=search,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/chats")
async def list_chats_unified(
    caller: str | None = Depends(get_agent_caller),
    limit: int = Query(60, ge=1, le=200),
    provider: str | None = Query(None, description="按 provider 过滤：claude/codex/lubricant/agent"),
    source: str | None = Query(None, description="按来源过滤：task=编程会话 | agent=Agent 会话"),
    search: str | None = Query(None, description="按标题模糊匹配"),
) -> dict:
    """D5 会话合并：`/chats` 统一列表（编程会话 Run + Agent 会话混排）。

    两类会话归一到同一行形状，前端一张表渲染：

    * ``source="task"``   —— ``mc_tasks``（编程会话 = Run，provider 即编辑器）；
    * ``source="agent"``  —— ``agent_conversations``（存量 Agent 会话，**只读**，
      Q1 拍板保留可查；新会话一律走 mc_tasks，本来源不再增长新业务语义）。

    过滤：``provider``（task 行取列值；agent 行恒 "agent"——存量 conversation
    无 provider 列，lubricant 转正后新会话经 mc_tasks 才有真 provider）；
    ``source``；``search``（标题子串）。两侧各取 ``limit`` 条后按 updated_at
    归并排序再截断——不追求精确分页，列表页以「最近活跃」为主。
    """
    _require_ch()
    search_needle = (search or "").strip().lower()

    # ── 来源 1：mc_tasks（编程会话 Run）────────────────────────────────
    task_rows: list[dict] = []
    try:
        from user_platform.models_task import ProjectTask, Task

        query = Task.all()
        if caller:  # None = 管理员模式看全量
            query = query.filter(user_id=uuid.UUID(caller))
        query = query.filter(deleted_at__isnull=True)
        if provider and provider != "agent":
            query = query.filter(provider=provider)
        if source and source != "agent":
            pass  # source=task 时不过滤（agent 行下面按 source 跳过）
        rows = await query.order_by("-last_active_at").limit(limit)
        project_by_task: dict[str, str] = {}
        if rows:
            bindings = await ProjectTask.filter(task_id__in=[r.id for r in rows]).order_by("created_at")
            for b in bindings:
                project_by_task.setdefault(str(b.task_id), str(b.project_id) if b.project_id else "")
        for t in rows:
            title = (t.title or t.content or "").strip()
            if search_needle and search_needle not in title.lower():
                continue
            task_rows.append({
                "id": str(t.id),
                "source": "task",
                "kind": "coding",
                "title": title[:200] or "(未命名会话)",
                "provider": t.provider or "",
                "status": t.status,
                "workspace_state": t.workspace_state,
                "runtime_stage": t.runtime_stage,
                "project_id": project_by_task.get(str(t.id)) or None,
                "issue_id": str(t.issue_id) if t.issue_id else None,
                "agent_id": None,
                "created_at": t.created_at.isoformat() if t.created_at else None,
                "updated_at": t.last_active_at.isoformat() if t.last_active_at else None,
                "detail_path": f"/coding/task/{t.id}",
            })
    except Exception as exc:  # noqa: BLE001 — 会话列表是聚合展示面，单侧故障不拖垮整页
        logger.warning("[chats] mc_tasks 侧聚合失败: {}", exc)

    # ── 来源 2：agent_conversations（存量 Agent 会话，只读）────────────
    agent_rows: list[dict] = []
    if (source or "") != "task" and (not provider or provider == "agent"):
        try:
            convs = await conversation_store.list_conversations_for_caller(caller, limit=limit, kind="agent")
            for c in convs:
                title = str(c.get("title") or "").strip()
                if search_needle and search_needle not in title.lower():
                    continue
                agent_id = c.get("agent_id")
                agent_rows.append({
                    "id": str(c.get("id") or ""),
                    "source": "agent",
                    "kind": "agent",
                    "title": title[:200] or "(未命名对话)",
                    "provider": "agent",
                    "status": str(c.get("run_status") or c.get("status") or ""),
                    "workspace_state": None,
                    "runtime_stage": None,
                    "project_id": None,
                    "issue_id": None,
                    "agent_id": agent_id,
                    "created_at": c.get("created_at"),
                    "updated_at": c.get("updated_at"),
                    "detail_path": f"/agent-mode/chat?agentId={agent_id}&conversationId={c.get('id')}"
                        if agent_id else "/agent-mode/conversations",
                })
        except Exception as exc:  # noqa: BLE001
            logger.warning("[chats] agent_conversations 侧聚合失败: {}", exc)

    merged = sorted(
        (r for r in (*task_rows, *agent_rows)
         if not source or r["source"] == source),
        key=lambda r: r.get("updated_at") or "",
        reverse=True,
    )[:limit]
    return {"rows": merged, "total": len(merged)}


@router.get("/conversations/{conv_id}/meta")
async def get_conversation_meta(conv_id: str, caller: str | None = Depends(get_agent_caller)) -> dict:
    """读取对话元数据（刷新页面恢复会话用）。

    顺手对账残留 streaming 占位（翻成 error），并归一 run_state 供前端恢复
    「上次在重试/报错」的显示。
    """
    _require_ch()
    conv = await conversation_store.get_conversation_owned(caller, conv_id)
    if not conv:
        raise HTTPException(status_code=404, detail="conversation not found")
    # 刷新页面读会话元数据时顺手对账残留 streaming：进程重启/断线后留下的
    # 永久 streaming 占位消息会被翻成 error，前端回灌不再无限转圈。
    await _reconcile_orphaned_streaming(conv_id)
    # 会话运行状态：库内存的是 JSON 串，这里归一成对象再透出（None = 上一轮已
    # 正常完结），前端据此恢复「上次在重试/报错」的显示，而不是只有一个转圈。
    conv["run_state"] = run_state.restore(conv)
    return conv


@router.get("/conversations/{conv_id}/messages")
async def list_conversation_messages(
    conv_id: str,
    limit: int = Query(7, ge=1, le=50),
    cursor: int | None = None,
    caller: str | None = Depends(get_agent_caller),
) -> dict:
    """按用户轮取对话消息分页（timeline 视图，游标翻页）。"""
    _require_ch()
    if await conversation_store.get_conversation_owned(caller, conv_id) is None:
        raise HTTPException(status_code=404, detail="conversation not found")
    return await conversation_store.get_messages_page_by_user_turns(conv_id, limit=limit, cursor=cursor, timeline=True)


@router.get("/conversations/{conv_id}")
async def get_conversation(conv_id: str, caller: str | None = Depends(get_agent_caller)) -> dict:
    """取一条对话的完整快照（元数据 + 全量消息历史）。"""
    _require_ch()
    conv = await conversation_store.get_conversation_owned(caller, conv_id)
    if not conv:
        raise HTTPException(status_code=404, detail="conversation not found")
    messages = await conversation_store.get_messages(conv_id, timeline=True)
    return {"conversation": conv, "messages": messages}


@router.delete("/conversations/{conv_id}")
async def delete_conversation(conv_id: str, caller: str | None = Depends(get_agent_caller)) -> dict:
    """删除对话（破坏性操作）。

    归属校验后删除；运行中的会话任务先协作式停止再 cancel；回收会话注册表实例。
    """
    _require_ch()
    # 归属校验：用户只能删自己的对话
    if await conversation_store.get_conversation_owned(caller, conv_id) is None:
        raise HTTPException(status_code=404, detail="conversation not found")
    # 如果有正在运行的任务，先取消（协作式停止 + cancel，与 abort 端点同口径）
    task = _CONV_TASKS.pop(conv_id, None)
    if task and not task.done():
        ev = _CONV_STOPS.pop(conv_id, None)
        if ev is not None:
            ev.set()
        task.cancel()
    else:
        _CONV_STOPS.pop(conv_id, None)
    deleted = await conversation_store.delete_conversation(conv_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="conversation not found")
    # 回收会话注册表实例（与删除同生命周期点，否则内存泄漏）。
    conversation_state.evict(conv_id)
    return {"deleted": True}


async def _batch_delete_conversations(conv_ids: list[str], caller: str | None) -> dict:
    """批量删除会话：逐条做归属校验后删除，未找到/无权的 id 一律归入 not_found，
    不区分两者以免泄漏存在性（与单删的 get_conversation_owned→404 口径一致）。
    运行中的会话任务同样要先取消（与单删一致）。
    """
    deleted = 0
    not_found: list[str] = []
    for conv_id in conv_ids:
        if await conversation_store.get_conversation_owned(caller, conv_id) is None:
            not_found.append(conv_id)
            continue
        task = _CONV_TASKS.pop(conv_id, None)
        if task and not task.done():
            ev = _CONV_STOPS.pop(conv_id, None)
            if ev is not None:
                ev.set()
            task.cancel()
        else:
            _CONV_STOPS.pop(conv_id, None)
        if await conversation_store.delete_conversation(conv_id):
            deleted += 1
            conversation_state.evict(conv_id)
        else:
            not_found.append(conv_id)
    return {"deleted": deleted, "not_found": not_found}


@router.post("/conversations/batch-delete")
async def batch_delete_conversations(
    request: BatchDeleteConversationsRequest, caller: str | None = Depends(get_agent_caller)
) -> dict:
    """批量删除 Agent 对话：未找到/无权的 id 一律归入 not_found（不区分两者）。"""
    _require_ch()
    return await _batch_delete_conversations(request.ids, caller)


@router.patch("/conversations/{conv_id}")
async def update_conversation(conv_id: str, request: UpdateConversationRequest, caller: str | None = Depends(get_agent_caller)) -> dict:
    """部分更新对话。

    title/system_prompt 等内容字段走 store；mode/reasoning_effort/model 等运行时
    状态经会话注册表统一写（内存 → 写穿 → 广播，当轮立即生效）。切到 auto 会把
    本会话在途 pending 审批一次性放行并广播 approval_resolved。
    """
    _require_ch()
    current = await conversation_store.get_conversation_owned(caller, conv_id)
    if current is None:
        raise HTTPException(status_code=404, detail="conversation not found")
    fields = {k: v for k, v in request.model_dump(exclude_none=True).items()}
    from agent_service_v2 import conversation_state
    # 运行时状态（mode/reasoning_effort/model）经会话注册表统一写（内存 → 写穿 →
    # 广播，切 auto 同轮立即生效）；title/system_prompt 等内容字段仍走 store。
    runtime_patch: dict[str, Any] = {}
    if "reasoning_effort" in fields:
        runtime_patch["reasoning_effort"] = _normalize_reasoning_effort(fields.pop("reasoning_effort"))
    if "mode" in fields:
        mode = str(fields.pop("mode") or "").strip().lower()
        if mode:
            runtime_patch["mode"] = mode
    if "model" in fields:
        runtime_patch["model"] = fields.pop("model")
    if not fields and not runtime_patch:
        raise HTTPException(status_code=400, detail="no fields to update")
    conv: dict | None = None
    if fields:
        conv = await conversation_store.update_conversation(conv_id, **fields)
        if not conv:
            raise HTTPException(status_code=404, detail="conversation not found")
    if runtime_patch:
        st = await conversation_state.update(conv_id, **runtime_patch)
        # 回填最新运行时值进返回体：PATCH 后前端即读即显，不能拿 store 的旧行。
        if conv is None:
            conv = await conversation_store.get_conversation(conv_id)
        if conv is not None and st is not None:
            conv = dict(conv)
            conv["model"] = st.model
            cs = conv.get("chat_settings")
            cs = dict(cs) if isinstance(cs, dict) else {}
            cs["mode"] = st.mode
            if st.reasoning_effort is None:
                cs.pop("reasoning_effort", None)
            else:
                cs["reasoning_effort"] = st.reasoning_effort
            conv["chat_settings"] = cs
    # 切到 auto：把本会话在途 pending 审批一次性放行（立即生效，不等下一轮）。
    # 逐条广播 approval_resolved，让已挂卡的各端把旧卡翻成「已允许」。
    if runtime_patch.get("mode") == "auto":
        from user_platform.node_client.approvals import (
            approval_registry, publish_approval_resolved,
        )
        for action in approval_registry.allow_pending(conv_id):
            await publish_approval_resolved(
                conv_id, action.confirmation_id, "allow", tool_name=action.tool_name,
            )
    return conv


@router.post("/conversations/{conv_id}/compact")
async def compact_conversation(
    conv_id: str, caller: str | None = Depends(get_agent_caller)
) -> dict:
    """手动压缩上下文：LLM 摘要历史 → 落一条 <history_summary> 标记消息。

    供 web Agent/聊天页 token 卡的「压缩」按钮与 /compact 调用。压缩产物落库，
    后续轮次 rebuild 历史时以最后一条摘要为 cutoff（见 context_manager），
    让压缩跨轮生效。鉴权走会话归属（get_conversation_owned）。
    """
    _require_ch()
    conv = await conversation_store.get_conversation_owned(caller, conv_id)
    if conv is None:
        raise HTTPException(status_code=404, detail="conversation not found")
    from agent_service_v2.compact_service import compact_conversation as _compact

    return await _compact(conv_id, agent_id=conv.get("agent_id") or 0)


@router.post("/conversations/{conv_id}/attachments")
async def upload_agent_conversation_attachment(
    conv_id: str,
    request: Request,
    filename: str = Query(..., min_length=1, max_length=255),
    caller: str | None = Depends(get_agent_caller),
) -> dict:
    """把一个文件落到该 Agent 的工作区，供运行时用 file 工具读取。

    浏览器不选路径：服务端剥掉目录、加 uuid 前缀，统一收进
    ``<workspace_root>/.chat-attachments/<conv_id>/``。返回的相对路径可直接
    追加到消息正文，Agent 用 read_file 之类的工具读。
    """
    _require_ch()
    conv = await conversation_store.get_conversation_owned(caller, conv_id)
    if not conv:
        raise HTTPException(status_code=404, detail="conversation not found")

    raw = await _read_attachment_body(request)
    agent_id = conv.get("agent_id")
    if agent_id:
        # GA-style default is the per-Agent directory. Respect an explicit
        # non-legacy DB workspace for future node binding; otherwise compute
        # data/agents/<id>/ so uploads land where file_read can see them.
        from agent_service_v2.file_memory import agent_root
        from db import PostgresClient

        workspace_root = str(agent_root(int(agent_id)))
    else:
        # Non-Agent conversations retain the legacy shared fallback.
        workspace_root = "agent/workspace"

    relative, target = _attachment_target(workspace_root, conv_id, filename)
    target.write_bytes(raw)
    return {"path": relative, "filename": target.name, "size": len(raw)}


@router.post("/chat/conversations/{conv_id}/attachments")
async def upload_chat_conversation_attachment(
    conv_id: str,
    request: Request,
    filename: str = Query(..., min_length=1, max_length=255),
    caller: str | None = Depends(get_agent_caller),
) -> dict:
    """把一个文件落到非 Agent 会话的兜底工作区，并按类型给出可直接发给 LLM 的形态。

    聊天没有 Agent 工作区也没有文件工具，所以内容必须随消息一起进模型：
    图片回 ``data_url``（OpenAI ``image_url`` content part），文本类回 ``text``，
    其余二进制只回落盘路径（模型读不到内容，前端只在正文标注文件名）。
    """
    _require_ch()
    conv = await conversation_store.get_conversation_owned(caller, conv_id)
    if not conv:
        raise HTTPException(status_code=404, detail="conversation not found")

    raw = await _read_attachment_body(request)
    relative, target = _attachment_target("agent/workspace", conv_id, filename)
    target.write_bytes(raw)

    mime = (
        (request.headers.get("content-type") or "").split(";")[0].strip()
        or mimetypes.guess_type(target.name)[0]
        or "application/octet-stream"
    )
    result: dict[str, Any] = {"path": relative, "filename": target.name, "size": len(raw), "mime": mime}
    if mime.startswith("image/"):
        result["data_url"] = f"data:{mime};base64,{base64.b64encode(raw).decode('ascii')}"
    elif mime.startswith("text/") or mime in _TEXTUAL_MIMES:
        try:
            result["text"] = raw.decode("utf-8")
        except UnicodeDecodeError:
            # 声称是文本但解不出 UTF-8：当二进制处理，不猜编码。
            pass
    return result


def _apply_subagent_event(subagents: list[dict[str, Any]], etype: str, event: dict) -> None:
    """子 agent 事件聚合——已统一到 ``agent.turn_writer``，本模块不再使用。

    保留为 shim 以兼容可能的外部引用（测试 monkeypatch 等）；直接转发。
    """
    from agent_service_v2.turn_writer import _apply_subagent_event as _impl
    _impl(subagents, etype, event)


async def _start_conversation_turn(
    *,
    conv: dict,
    conv_id: str,
    assistant_msg_id: int,
    user_input: str,
    caller: str | None,
    mode: str | None,
    goal_config: Any,
    ralph_config: Any = None,
    terminal_context: Any,
    max_turns: int | None,
    turn_reasoning_effort: str | None,
    resume_from: dict | None = None,
) -> dict[str, Any]:
    """异步启动一轮 agent 运行，事件走 conversation_hub 广播，立即返回占位结果。

    send_message 与 retry_message 共用本函数：前者新建 user+assistant 占位后调用，
    后者复用既有失败 assistant 消息（reset 为 streaming）后调用。事件消费改由
    GET /conversations/{id}/events（或外部中继）接管，三端同一条序列。

    ``resume_from``（重试续跑）：传入被重试 assistant 消息的**未清空**行。续跑把
    它已完成的工具调用与结果原样保留——既作为模型上下文（模型看到自己做到哪了，
    不会把一堆工具调用从头重跑），也作为 ``ConversationTurnWriter`` 的种子（收尾
    落库时旧进度 + 新进度一起写回）。非续跑路径行为不变。
    """
    from db import PostgresClient

    # 一个 turn 的事件流 → 投影 + 事件日志的唯一实现。原先 api 与 cdp 各抄一份
    # collected_* 累积逻辑并已漂移（CDP 漏 subagent 聚合、checkpoint 漏 subagents），
    # 现统一到 ConversationTurnWriter；本地 collected_* 一律取消，引用改 writer.*。
    writer = ConversationTurnWriter(
        conversation_id=conv_id,
        assistant_msg_id=assistant_msg_id,
        resume_from=resume_from,
        attachment_owner=caller,
        turn_number=0,
    )
    # 本回合的协作式停止信号：注入 tools.context 后由 agent_loop 每轮检查、
    # code_run 等子进程时赛跑。abort 端点置位它 + task.cancel() 双保险。
    stop_event = asyncio.Event()
    _CONV_STOPS[conv_id] = stop_event
    # （resume_from 的种子已并入 ConversationTurnWriter 构造函数。）

    async def on_event(event: dict):
        """一轮事件 → 累积/记帧/落库统一交给 writer，这里只做广播与运行状态翻译。

        ``writer.handle`` 返回已富化（message_id + offset）的帧，发起方与旁观方
        消费同一条序列；内容累积、事件日志记帧、投影节流落库都在 writer 内。
        """
        out = await writer.handle(event)
        await conversation_hub.publish(conv_id, out)
        # 会话运行状态：翻译成状态枚举并更新 ConversationState（改内存 → 写穿
        # run_status/run_status_info → 推 conversation_state 事件），与 cdp 同口径。
        try:
            from agent_service_v2 import run_state as _run_state
            await _run_state.apply(conv_id, out)
        except Exception as exc:  # noqa: BLE001 — 状态显示失败绝不影响对话
            logger.debug("[run_state] failed conv=%s: %s", conv_id, exc)

    async def run_agent():
        agent = None
        try:
            from agent_service_v2.agent_main import GenericAgent
            from agent_service_v2.agent_loop import agent_runner_loop, BaseHandler as _BH

            # Agent 配置一律由 GenericAgent 按 agent_id 从 DB 加载（含网关秘钥绑定
            # main_api_key_id/main_model 与 owner），不再手工预建 config —— 预建 config
            # 会让 _ensure_config 提前返回、跳过 DB 加载，导致网关列/owner 缺失。
            agent_id = conv.get("agent_id")
            agent_system_prompt = ""
            agent_row = None
            if agent_id:
                agent_row = await PostgresClient.get_agent(agent_id)
                if agent_row:
                    agent_system_prompt = agent_row.get("instructions") or ""
            # system_prompt：对话级覆盖优先，否则用 Agent 当前配置
            effective_system_prompt = conv.get("system_prompt") or agent_system_prompt or ""

            # 构建历史消息上下文。
            # rebuild_history_messages 把落库的展示态 tool_calls 归一成 OpenAI 线
            # 形状并补出配对的 role=tool，与在途轮次同形；旧的非标准 tool_results
            # 字段在那里被消费掉，不再上行。
            history = await conversation_store.get_messages(conv_id)
            if resume_from is not None:
                # 续跑：不跳过被重试的那条 assistant——它已完成的 tool_calls/结果
                # 要作为上下文回带给模型（否则模型看不到自己做到哪了，从头重跑）。
                # 末尾补一条 user「继续」指令——agent_runner_loop 在给了
                # initial_messages 时不会再自动追加 user_input，这条必须显式加。
                initial_messages = rebuild_history_messages(
                    history,
                    skip_msg_id=None,
                    system_prompt=effective_system_prompt,
                )
                initial_messages.append({"role": "user", "content": user_input})
            else:
                initial_messages = rebuild_history_messages(
                    history,
                    skip_msg_id=assistant_msg_id,
                    system_prompt=effective_system_prompt,
                )

            # 终端上下文作为本轮 system 上下文注入（不污染持久 system_prompt）：
            # 让 AI 感知管理员当前所在目录与最近终端输出，回答更贴合现场。仅本轮生效，
            # 不写入消息表，刷新或下一轮不带 terminal_context 时自然消失。
            tc = terminal_context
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
            # scene= 从 chat_settings 还原（建会话时 persist 写入），让场景绑定的 MCP
            # 服务把完整方法/参数说明内联进本轮 system_prompt，首轮不必先 file_read SOP。
            scene = scene_context.from_chat_settings(conv.get("chat_settings"))

            # ── 节点派发（无判断：所有智能体对话一律走节点上的 lubricant 服务）──
            # 用户口径：智能体链路直接走节点，不再按 provider/node_id/mode 判断。
            # 服务端进程内路径原样保留在下方（灰度双轨，确认节点链路稳定后再删）。
            # node_id 为空的智能体在节点路径内报错（没有节点无处执行）。
            from agent_service_v2 import conversation_node

            _turn_error = await conversation_node.run_node_conversation_turn(
                conv=conv,
                conv_id=conv_id,
                assistant_msg_id=assistant_msg_id,
                user_input=user_input,
                caller=caller,
                agent_row=agent_row or {},
                effective_system_prompt=effective_system_prompt,
                initial_messages=initial_messages,
                mode=mode,
                on_event=on_event,
                max_turns=max_turns,
            )
            # 终态落库与进程内路径同口径：content 用 writer 累积全文；节点轮
            # 出错（agent_turn_completed 非 completed / error 帧 / runtime 退出）
            # 落 error，前端据此渲染失败态而不是空气泡。
            await conversation_store.update_message(
                assistant_msg_id,
                content=writer.content,
                tool_calls=writer.tool_calls or None,
                tool_results=writer.tool_results or None,
                media=writer.media or None,
                status="error" if _turn_error else "done",
                error=_turn_error or None,
                model=str(conv.get("model") or "").strip() or str((agent_row or {}).get("main_model") or "").strip(),
                usage=writer.usage or None,
                reasoning=writer.reasoning,
                subagents=writer.subagents or None,
            )
            # 落库之后才发 end（与进程内路径同序）：订阅端收到 end 会重拉消息，
            # 先 end 后落库会让它读到 streaming 旧行（气泡卡「思考中」）。
            await conversation_hub.publish(conv_id, {"type": "end"})
            return

            # ── 进程内路径（保留，当前不可达）──────────────────────────────
            # 灰度期双轨：上面节点派发无条件接管全部对话轮。待用户确认节点链路
            # 稳定后整体删除本段（GenericAgent 构造 → 审批批次 → agent_runner_loop
            # → plan/goal/ralph 驱动 → 终态落库）。
            agent = GenericAgent(
                agent_id=agent_id,
                tools=_build_tool_registry(agent_id, owner_user_id=caller),
                run_as_caller=caller,
                scene=scene,
                conversation_id=conv_id,
                # 配置注入（Phase 2.1）：agent_row 已读过，传进去跳过 _ensure_config
                # 的重复 SELECT。行缺列（旧库未迁移）时 _apply_agent_row 按 dict.get
                # 兜底，与 DB 懒加载路径同一实现。
                agent_row=agent_row,
                # 会话级模型覆盖：聊天页允许对「绑了 Key 但未配 main_model」的智能体
                # 在输入区现选模型（也用于已配主模型会话的切模型）。空串 = 跟随
                # Agent 的 main_model（_ensure_llm 内兜底）。
                model_override=str(conv.get("model") or "").strip(),
            )
            # 配置先解析：审批超时是 per-Agent 配置，下面建 node shell / code_run 两个
            # 审批批次时都要用。_ensure_config 幂等（已解析则直接返回缓存）。
            config = await agent._ensure_config()
            # 轮数上限的唯一真相源：请求级 max_turns（本次覆盖）> Agent 行 max_turns
            #（config 已解析：行没配 → DEFAULT_MAX_TURNS）> 固定默认。handler 与 loop
            # 都用这个变量，杜绝历史上「两处 or 链表达式不同、值可能不一致」的 bug。
            eff_max_turns = max_turns or config.max_turns
            # 技能激活（/名字 标记）：只看**当前这条消息**（不扫历史），命中后把技能
            # 的基础信息（名字、说明、正文位置）追加到这条用户消息本身——用了才
            # 生效、下一条不提就自然结束；不进 system prompt、不逐轮注入。
            # initial_messages 里最后一条 user 就是本轮输入（send_message 已先落库，
            # rebuild 时跳过了 assistant 占位）。失败只降级为无技能，绝不阻断发送。
            try:
                from agent_service_v2.skill_slash import (
                    append_to_last_user,
                    build_skill_message_suffix,
                    collect_activated_skills,
                )

                activated = await collect_activated_skills(
                    agent_id=agent_id,
                    mcp_user_id=getattr(config, "mcp_user_id", None),
                    current_text=user_input,
                )
                append_to_last_user(initial_messages, build_skill_message_suffix(activated))
            except Exception as exc:  # noqa: BLE001 — 技能推导失败不影响本轮发送
                logger.warning("[skill] activation failed agent=%s: %s", agent_id, exc)
            approval_timeout = int(getattr(config, "approval_timeout_seconds", 0) or 0)
            # auto 执行模式：会话运行时状态的派生属性。审批批次传**取值回调**而非快照
            # bool —— 回合中途用户切 auto，同回合后续审批立即走 auto（历史 bug 是这里
            # 收 bool，切档只影响下一回合）。ConversationState 在 send/retry 前 load。
            from agent_service_v2 import conversation_state
            _cstate = await conversation_state.load(conv_id, conv)
            if (mode or "").strip().lower() and (mode or "").strip().lower() != _cstate.mode:
                await conversation_state.update(conv_id, mode=mode)
                _cstate = conversation_state.peek(conv_id) or _cstate
            auto_approve = _cstate.auto_approve
            is_auto = lambda: bool((conversation_state.peek(conv_id) or _cstate).auto_approve)
            node_id = ((conv.get("chat_settings") or {}).get("node_id") or "").strip()
            node_shell_batch = None
            if node_id:
                from user_platform.node_client.tools import register_node_shell_exec

                # 终端绑定：命令注入浏览器当前连着的那个 PTY，工作目录用页面正在看的
                # 目录（模型不自己选 cwd）。没有 terminal_id 时工具直接报错，不退回
                # 独立 host_exec —— 否则用户看不到命令与输出，违背「像用户输入一样」。
                tctx = terminal_context
                shell_flavor = await _node_shell_flavor(node_id)
                # Persistent authorization is owned by this execution node and is
                # shared by every caller. A lookup failure is fail-closed: use no
                # allow-list and keep the normal one-time confirmation flow.
                auto_allow_keys: set[str] | None = None
                try:
                    from user_platform.shell_approval_service import list_node_auto_allow_keys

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
                    timeout_seconds=approval_timeout,
                    auto_approve=is_auto,
                )
            # 注入事件出口：子 agent spawn 时把 subagent_* 事件透传回主对话 SSE 流。
            agent.set_event_sink(on_event)
            llm = await agent._ensure_llm()
            # 对话级模型覆盖（conv.model 与 Agent 主模型不同）：复用主 Agent 的网关 key，
            # 仅换模型名 —— fork 保留同一 api_key，计费/归属仍归主 key。
            conv_model = conv.get("model")
            if conv_model and conv_model != getattr(llm, "model", None):
                llm = llm.fork(model=conv_model)
            if turn_reasoning_effort is not None:
                llm = llm.fork(
                    thinking_enabled=bool(turn_reasoning_effort),
                    reasoning_effort=turn_reasoning_effort,
                )
            # 本轮实际生效的模型，随 assistant 消息落库供历史回放标注
            effective_model = getattr(llm, "model", "") or ""
            tools, resource_block = await agent._ensure_resources()
            # 协作式停止信号注入：必须在这里（_ensure_resources 之后）——它会经
            # _ensure_tools 新建 ToolRegistry/ToolContext，早设会被那次重建抹掉。
            # 之后到 loop 结束再无 context 重建点。
            tools.context.stop_event = stop_event
            tools.context.conversation_id = conv_id
            from agent_service_v2.code_run_approval import CodeRunApprovalBatch
            from agent_service_v2.file_write_approval import FileWriteApprovalBatch
            from agent_service_v2.workflow_approval import WorkflowApprovalBatch

            code_run_batch = CodeRunApprovalBatch(
                conversation_id=conv_id,
                agent_id=int(agent_id or 0),
                caller=caller,
                emit=on_event,
                timeout_seconds=approval_timeout,
                auto_approve=is_auto,
            )
            tools.set_code_run_approval(code_run_batch)
            # 越界写入审批：file_write/file_patch 撞 allowed_roots / denied_patterns
            # 时弹一张卡（工作区内写入不经过它，行为不变）。与 code_run 同一批预扫，
            # 合并进 _prepare_tool_batch；无人值守入口不挂它 → fail closed。
            file_write_batch = FileWriteApprovalBatch(
                conversation_id=conv_id,
                agent_id=int(agent_id or 0),
                caller=caller,
                emit=on_event,
                security=tools.context.security,
                timeout_seconds=approval_timeout,
                auto_approve=is_auto,
            )
            tools.set_file_write_approval(file_write_batch)
            # 工作流定义写审批：create/update/delete 弹一张卡（图能执行 code_run/
            # 写文件/驱动浏览器）。读与运行态（list/get/run/runs/run_status/cancel）
            # 不进卡。无人值守入口不挂它 → fail closed。
            workflow_batch = WorkflowApprovalBatch(
                conversation_id=conv_id,
                agent_id=int(agent_id or 0),
                caller=caller,
                emit=on_event,
                timeout_seconds=approval_timeout,
                auto_approve=is_auto,
            )
            tools.set_workflow_approval(workflow_batch)
            if resource_block:
                effective_system_prompt = f"{effective_system_prompt}\n\n{resource_block}".strip()
            # The history was assembled before resource initialization. Refresh or
            # insert its system message so the first LLM call sees the Skill index.
            if effective_system_prompt:
                if initial_messages and initial_messages[0].get("role") == "system":
                    initial_messages[0]["content"] = effective_system_prompt
                else:
                    initial_messages.insert(0, {"role": "system", "content": effective_system_prompt})
            # show_file merged into ask_user; no longer a standalone tool.
            handler = _BH(tools_registry=tools, max_turns=eff_max_turns)

            # GA chapter6 execution modes.
            mode_eff = (mode or "interact").lower()
            goal_state_file = ""
            if mode_eff == "plan":
                from agent_service_v2.plan_mode import PlanModeManager
                plan_mgr = PlanModeManager(int(agent_id or 0))
                # Key the plan by conversation id so it persists across turns
                # instead of fragmenting per user message.
                plan_session = plan_mgr.create(
                    task_name=f"conv-{conv_id}",
                    objective=user_input.strip() or "complex task",
                )
                plan_hint = (
                    "\n\n[Plan Mode] Read memory/sop/plan_sop.md and follow the "
                    "five-phase flow (explore → plan → user-confirm via ask_user → "
                    f"execute → verify with a subagent). The plan file is "
                    f"{plan_session.plan_path}; "
                    "file_read it to resume, fill in steps, and mark them "
                    "[ ]/[D]/[P]/[✓]/[✗]/[FIX] as you progress."
                )
                effective_system_prompt = (effective_system_prompt or "") + plan_hint
                if initial_messages and initial_messages[0].get("role") == "system":
                    initial_messages[0]["content"] = effective_system_prompt
                else:
                    initial_messages.insert(0, {"role": "system", "content": effective_system_prompt})
            elif mode_eff == "goal":
                goal = goal_config
                if goal is None:
                    raise HTTPException(400, "goal mode requires goal_config")
                from agent_service_v2.guardian import Guardian
                guardian = Guardian(agent_id=int(agent_id or 0))
                await guardian.start_goal_mode(
                    objective=goal.objective,
                    budget_seconds=goal.budget_seconds,
                    # goal 模式的阶段上限与内层轮数上限：请求级 goal.max_turns 优先，
                    # 否则沿用本轮统一值（请求级 > Agent 行 > 固定默认）。
                    max_turns=goal.max_turns or eff_max_turns,
                )
                goal_hint = (
                    f"\n\n[Goal Mode] Objective: {goal.objective}. Budget: "
                    f"{goal.budget_seconds}s. Read memory/sop/goal_mode_sop.md. "
                    f"Alternate creation/inspection/improvement phases; execute "
                    f"meaningful work each turn, do not merely report progress; "
                    f"if blocked ask the user via ask_user."
                )
                effective_system_prompt = (effective_system_prompt or "") + goal_hint
                if initial_messages and initial_messages[0].get("role") == "system":
                    initial_messages[0]["content"] = effective_system_prompt
                else:
                    initial_messages.insert(0, {"role": "system", "content": effective_system_prompt})
                goal_state_file = "temp/goal_state.json"

            elif mode_eff == "ralph":
                ralph = ralph_config
                if ralph is None:
                    raise HTTPException(400, "ralph mode requires ralph_config")
                from agent_service_v2.guardian import Guardian as _Guardian
                guardian = _Guardian(agent_id=int(agent_id or 0))
                await guardian.start_ralph_mode(
                    objective=ralph.objective,
                    max_rounds=ralph.max_rounds,
                )
                ralph_hint = (
                    f"\n\n[Ralph Mode] Objective: {ralph.objective}. Round cap: "
                    f"{ralph.max_rounds}. You are driven round-by-round as a fresh "
                    f"worker; each round carries only the objective and the previous "
                    f"round's structured handoff. End every round with the strict JSON "
                    f"report described in your round prompt (continue/complete/blocked). "
                    f"The workspace is the source of truth — confirm any handoff "
                    f"against it before acting."
                )
                effective_system_prompt = (effective_system_prompt or "") + ralph_hint
                if initial_messages and initial_messages[0].get("role") == "system":
                    initial_messages[0]["content"] = effective_system_prompt
                else:
                    initial_messages.insert(0, {"role": "system", "content": effective_system_prompt})
                goal_state_file = "temp/ralph_state.json"

            elif mode_eff == "supervisor":
                # 监督模式：只注入红线（_SUPERVISOR_HINT 常量与 cdp 链路共用，防漂移），
                # 不加 Guardian、不加驱动循环——spawn_subagent 是前台一次性，模型按
                # 红线自己拆解/派子/验收即可；循环等暴露了需求再做（Phase 2）。
                effective_system_prompt = (effective_system_prompt or "") + _SUPERVISOR_HINT
                if initial_messages and initial_messages[0].get("role") == "system":
                    initial_messages[0]["content"] = effective_system_prompt
                else:
                    initial_messages.insert(0, {"role": "system", "content": effective_system_prompt})

            async def _prepare_tool_batch(tool_calls: list[dict]) -> None:
                await code_run_batch.prepare(tool_calls)
                await file_write_batch.prepare(tool_calls)
                await workflow_batch.prepare(tool_calls)
                if node_shell_batch is not None:
                    await node_shell_batch.prepare(tool_calls)

            final_content = ""
            async for item in agent_runner_loop(
                llm,
                system_prompt=effective_system_prompt,
                user_input=user_input,
                handler=handler,
                tools_schema=tools.get_schema(),
                max_turns=eff_max_turns,
                on_event=on_event,
                initial_messages=initial_messages if initial_messages else None,
                on_tool_batch=_prepare_tool_batch,
                auto_compact=config.auto_compact,
            ):
                final_content = item.get("data", final_content)

            # Goal mode: drive continuation prompts from Guardian until the budget
            # is exhausted (next_goal_prompt returns the wrap-up, then None).
            if mode_eff == "goal":
                # Drive Guardian continuations until it emits one wrap-up prompt.
                # Each continuation is a fresh bounded Agent loop; Guardian owns
                # the overall goal budget/phase count.
                wrapped_up = False
                while True:
                    cont = await guardian.next_goal_prompt()
                    if cont is None:
                        break
                    wrapped_up = "[GOAL MODE WRAP-UP]" in cont
                    async for item in agent_runner_loop(
                        llm,
                        system_prompt=effective_system_prompt,
                        user_input=cont,
                        handler=handler,
                        tools_schema=tools.get_schema(),
                        max_turns=eff_max_turns,
                        on_event=on_event,
                        initial_messages=None,
                        on_tool_batch=_prepare_tool_batch,
                        auto_compact=config.auto_compact,
                    ):
                        final_content = item.get("data", final_content)
                    if wrapped_up:
                        break
                # Independent verification before marking done: a fresh agent (no
                # inherited context) re-checks the wrap-up's claims and attempts to
                # refute them. Refuted → the verifier's problems are appended to the
                # final message so the user sees the goal was not independently
                # confirmed; failure to verify → not verified (never silently done).
                try:
                    from agent_service_v2.ralph import verify_goal_completion
                    ver = await verify_goal_completion(
                        agent, goal.objective, [str(final_content or "")],
                    )
                    if ver.get("verified"):
                        final_content = (final_content or "") + (
                            "\n\n[Goal verification] Verified by an independent agent."
                        )
                    else:
                        problems = (ver.get("report") or {}).get("problems") or []
                        if not problems and ver.get("error"):
                            problems = [ver["error"]]
                        detail = " ".join(problems[:5]) or "the independent verifier could not confirm the claims."
                        final_content = (final_content or "") + (
                            "\n\n[Goal verification] NOT verified by an independent agent: " + detail
                        )
                except Exception:  # noqa: BLE001 - verification must never block goal completion
                    pass
                try:
                    await guardian.mark_goal_done(budget_exhausted=wrapped_up)
                    # Mirror the final state after status transition.
                    from agent_service_v2.file_memory import agent_root
                    import json as _json
                    state = await guardian.get_goal_status()
                    if state:
                        gpath = agent_root(int(agent_id)) / "temp" / "goal_state.json"
                        gpath.parent.mkdir(parents=True, exist_ok=True)
                        gpath.write_text(_json.dumps(state, ensure_ascii=False, default=str), encoding="utf-8")
                except Exception:  # noqa: BLE001
                    pass

            # Ralph mode: drive FRESH rounds from Guardian until the round cap is
            # hit (next_ralph_round returns None) or the report says complete or
            # blocked. Each round is its own bounded agent loop with a FRESH
            # handler — no inherited context, only objective + previous handoff
            # (ralph's defining trait vs goal, which reuses one handler).
            if mode_eff == "ralph":
                from agent_service_v2.guardian import Guardian as _Guardian
                ralph_guard = _Guardian(agent_id=int(agent_id or 0))
                ralph_rounds = 0
                ralph_report: dict | None = None
                ralph_outcome = "max_rounds"
                while True:
                    step = await ralph_guard.next_ralph_round()
                    if step is None:
                        break
                    ralph_rounds = step["round"]
                    # Fresh handler per round — ralph's whole point: a child that
                    # inherits no prior context, only objective + structured handoff.
                    round_handler = _BH(
                        tools_registry=tools,
                        max_turns=eff_max_turns,
                    )
                    round_text = ""
                    async for item in agent_runner_loop(
                        llm,
                        system_prompt=effective_system_prompt,
                        user_input=step["prompt"],
                        handler=round_handler,
                        tools_schema=tools.get_schema(),
                        max_turns=eff_max_turns,
                        on_event=on_event,
                        initial_messages=None,
                        on_tool_batch=_prepare_tool_batch,
                        auto_compact=config.auto_compact,
                    ):
                        round_text = item.get("data", round_text)
                    # Parse + validate the strict report; a bad one ends the loop
                    # loudly rather than inventing a status.
                    try:
                        from agent_service_v2.ralph import parse_round_report
                        ralph_report = parse_round_report(str(round_text or ""))
                    except ValueError as exc:
                        ralph_outcome = "round_failed"
                        ralph_report = None
                        final_content = (
                            (final_content or "")
                            + f"\n\n[Ralph] Round {step['round']} failed to produce a valid report: {exc}"
                        )
                        break
                    await ralph_guard.record_ralph_report(ralph_report)
                    if ralph_report["status"] in ("complete", "blocked"):
                        ralph_outcome = ralph_report["status"]
                        break
                # Terminal outcome summary appended to the final message.
                try:
                    from agent_service_v2.ralph import format_round_outcome
                    final_content = (
                        (final_content or "") + "\n\n"
                        + format_round_outcome(ralph_outcome, ralph_rounds, ralph_report)
                    )
                except Exception:  # noqa: BLE001
                    pass
                try:
                    await ralph_guard.mark_ralph_done(outcome=ralph_outcome)
                    from agent_service_v2.file_memory import agent_root
                    import json as _json
                    state = await ralph_guard.get_ralph_state()
                    if state:
                        gpath = agent_root(int(agent_id)) / "temp" / "ralph_state.json"
                        gpath.parent.mkdir(parents=True, exist_ok=True)
                        gpath.write_text(_json.dumps(state, ensure_ascii=False, default=str), encoding="utf-8")
                except Exception:  # noqa: BLE001
                    pass

            # 更新 assistant 消息为完成状态，并持久化工具调用供历史回放。
            # content 用累积全文（writer.content）而非只取末轮 final_content：
            # 多轮工具调用中模型的中间叙述也是用户要看的历史，末轮只有最终回答。
            await conversation_store.update_message(
                assistant_msg_id,
                content=writer.content or final_content,
                tool_calls=writer.tool_calls or None,
                tool_results=writer.tool_results or None,
                media=writer.media or None,
                status="done",
                model=effective_model,
                usage=writer.usage or None,
                reasoning=writer.reasoning,
                subagents=writer.subagents or None,
            )
            await conversation_hub.publish(conv_id, {"type": "end"})
        except asyncio.CancelledError:
            await conversation_store.update_message(
                assistant_msg_id,
                media=writer.media or None,
                status="error",
                error="已中止",
                reasoning=writer.reasoning,
                subagents=writer.subagents or None,
            )
            # 事件走 on_event 同一条链路（publish + run_state.apply）：aborted 映射
            # STATUS_ABORTED，随后的 end 收敛到 WAITING_INPUT——直接 publish 裸事件
            # 会绕过 run_state，状态徽章停在「处理中」。CancelledError 重入时收尾
            # 是尽力而为，不阻断 abort 流程。
            try:
                await on_event({"type": "aborted", "message": "已中止"})
                await on_event({"type": "end"})
            except Exception:  # noqa: BLE001 — 收尾失败不能盖掉中止本身
                pass
        except ApprovalDenied:
            # 用户主动拒绝不是故障：正常结束本轮，不发 error 事件，也绝不把 denied
            # 工具结果喂回模型继续跑。审批卡已由 resolveApproval 翻成「已拒绝」。
            # on_tool_batch 在 tool_call 事件之前抛出，所以这里没有悬空的 running 工具卡；
            # 已流出的前置正文仍完整落库。
            await conversation_store.update_message(
                assistant_msg_id,
                content=writer.content,
                tool_calls=writer.tool_calls or None,
                tool_results=writer.tool_results or None,
                media=writer.media or None,
                status="done",
                model=effective_model,
                usage=writer.usage or None,
                reasoning=writer.reasoning,
                subagents=writer.subagents or None,
            )
            await conversation_hub.publish(conv_id, {"type": "end"})
        except ApprovalTimeout as timeout_exc:
            # 审批超时：本轮就此结束，不把「被拒绝」喂回模型跑下一轮。已流出的正文/
            # 工具调用由 writer 的检查点落过库，刷新后能看到停在哪一步。
            error_text = str(timeout_exc)
            await conversation_store.update_message(
                assistant_msg_id,
                content=writer.content,
                tool_calls=writer.tool_calls or None,
                tool_results=writer.tool_results or None,
                media=writer.media or None,
                status="error",
                error=error_text,
                reasoning=writer.reasoning,
                subagents=writer.subagents or None,
            )
            await conversation_hub.publish(conv_id, {"type": "error", "message": error_text})
            await conversation_hub.publish(conv_id, {"type": "end"})
        except Exception as e:
            error_text = "".join(traceback.format_exception_only(type(e), e)).strip()
            await conversation_store.update_message(
                assistant_msg_id,
                media=writer.media or None,
                status="error",
                error=error_text,
                reasoning=writer.reasoning,
                subagents=writer.subagents or None,
            )
            await conversation_hub.publish(conv_id, {"type": "error", "message": error_text})
            await conversation_hub.publish(conv_id, {"type": "end"})
        finally:
            try:
                manager = getattr(agent, "_mcp_manager", None)
                if manager is not None:
                    await manager.close()
            except Exception:
                pass

    task = asyncio.create_task(run_agent())
    _CONV_TASKS[conv_id] = task
    # busy 标记：回合进行中禁止空闲 sweep 回收实例（turn 内审批读活状态依赖它）。
    conversation_state.set_busy(conv_id, True)
    # 旧实现里 _CONV_TASKS 由 SSE event_generator 的 finally 摘除；现在事件改走
    # conversation_hub 扇出、POST 不再持有连接，摘除必须跟着任务生命周期走。
    task.add_done_callback(
        lambda t, cid=conv_id: _on_turn_done(cid, t)
    )
    return {"assistant_message_id": assistant_msg_id, "status": "streaming"}


def _on_turn_done(conv_id: str, t: asyncio.Task) -> None:
    """回合任务结束：摘除 _CONV_TASKS（本任务仍是当前任务时才摘）+ 清 busy 标记。"""
    if _CONV_TASKS.get(conv_id) is t:
        _CONV_TASKS.pop(conv_id, None)
    # 停止信号与任务同生命周期回收，避免 _CONV_STOPS 随会话数增长泄漏。
    _CONV_STOPS.pop(conv_id, None)
    conversation_state.set_busy(conv_id, False)


def _conversation_events_response(conv_id: str) -> StreamingResponse:
    """对话事件订阅流：首帧权威快照，其后实时增量，终态自动收口。

    - 首帧 ``snapshot``：``get_messages`` 的全量权威状态（快照即权威，客户端渲染
      以它为基底）。
    - 之后逐帧转发 conversation_hub 广播的实时事件（content/reasoning 带 offset，
      工具卡按 id 幂等）。
    - 终态帧（done/error）之后补一帧 ``end`` 并收口——客户端据此重订阅拿下一轮。
      连接的存续、重连、历史补拉全部是客户端的职责，服务端不记任何订阅状态。

    快照在**订阅之后**读取：快照已含的增量靠 offset 去重（前缀性质），快照没含的
    在环形缓冲里一定还有……不，本模块刻意不缓存事件——缺的段由客户端整页重拉。
    """

    async def event_stream():
        queue = conversation_hub.subscribe(conv_id)
        try:
            messages = await conversation_store.get_messages(conv_id, timeline=True)
            # 首帧快照：连接此刻的权威状态。订阅在读取之前完成，两者之间到达的增量
            # 靠 offset 与快照前缀对齐，不会出现「订阅到了但快照里没有」的缺口。
            yield f"data: {json.dumps({'type': 'snapshot', 'messages': messages}, ensure_ascii=False)}\n\n"
            while True:
                event = await queue.get()
                if event.get("type") == "end":
                    # 一轮收口：关连接。发起方的读循环就此退出（loading 落定）；
                    # 旁观方重订阅拿下一轮（快照先给全量，无状态可丢）。
                    yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
                    break
                yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
        finally:
            conversation_hub.unsubscribe(conv_id, queue)

    return StreamingResponse(event_stream(), media_type="text/event-stream", headers=_stream_headers())


@router.get("/conversations/{conv_id}/events")
async def stream_conversation_events(
    conv_id: str,
    caller: str | None = Depends(get_agent_caller),
) -> StreamingResponse:
    """订阅一条对话的实时事件流（多订阅者：发起方与旁观方同一条序列）。"""
    _require_ch()
    conv = await conversation_store.get_conversation_owned(caller, conv_id)
    if not conv:
        raise HTTPException(status_code=404, detail="conversation not found")
    return _conversation_events_response(conv_id)


@router.post("/conversations/{conv_id}/messages")
async def send_message(conv_id: str, request: SendMessageRequest, caller: str | None = Depends(get_agent_caller)):
    """发送一条用户消息并启动一轮 agent 运行（立即返回，事件走 SSE 订阅）。

    落 user 消息 + streaming assistant 占位后异步执行；已有运行中任务 → 409；
    对账残留 streaming 占位。mode/reasoning_effort 是会话状态，发送时落进会话
    注册表，重试/后续轮沿用。首条消息自动用输入截断做标题。
    """
    _require_ch()
    from db import PostgresClient

    # 检查对话存在 + 归属
    conv = await conversation_store.get_conversation_owned(caller, conv_id)
    if not conv:
        raise HTTPException(status_code=404, detail="conversation not found")
    node_id = ((conv.get("chat_settings") or {}).get("node_id") or "").strip()
    # 运行时状态（mode/reasoning_effort）统一经会话注册表写：改内存 + 写穿 DB + 广播，
    # 单一写入口（不再直改 chat_settings——绕过内存态正是「切 auto 要等下一轮才生效」
    # 的根因）。本轮显式给了 reasoning_effort 就落库，否则沿用会话已存值。
    from agent_service_v2 import conversation_state
    _cstate = await conversation_state.load(conv_id, conv)
    if request.reasoning_effort is not None:
        turn_reasoning_effort = _normalize_reasoning_effort(request.reasoning_effort)
        await conversation_state.update(conv_id, reasoning_effort=turn_reasoning_effort)
    else:
        turn_reasoning_effort = (
            _normalize_reasoning_effort(_cstate.reasoning_effort)
            if _cstate.reasoning_effort is not None
            else None
        )
    # mode 是会话状态：发送时把本轮 mode 落进注册表，重试/后续轮沿用。否则前端即使
    # PATCH 了、这里又被 request.mode 默认值 interact 覆盖回去。
    if request.mode and request.mode != _cstate.mode:
        await conversation_state.update(conv_id, mode=request.mode)
    if node_id and not await _caller_authorized_for_node(caller, node_id):
        raise HTTPException(status_code=403, detail="无权操作该节点")

    # 检查是否已有运行中的任务
    existing = _CONV_TASKS.get(conv_id)
    if existing and not existing.done():
        raise HTTPException(status_code=409, detail="a task is already running for this conversation")
    # 本进程没有该会话的活任务，却可能残留一条 streaming 的 assistant 占位消息
    # （进程重启或连接中断造成）。对账成 error，避免刷新后永远「思考中」并解除
    # 下一轮发送被残留状态卡住的情况。
    await _reconcile_orphaned_streaming(conv_id)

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

    return await _start_conversation_turn(
        conv=conv,
        conv_id=conv_id,
        assistant_msg_id=assistant_msg_id,
        user_input=request.content,
        caller=caller,
        mode=request.mode,
        goal_config=request.goal_config,
        ralph_config=request.ralph_config,
        terminal_context=request.terminal_context,
        max_turns=request.max_turns,
        turn_reasoning_effort=turn_reasoning_effort,
    )


@router.post("/conversations/{conv_id}/messages/{message_id}/retry")
async def retry_message(
    conv_id: str,
    message_id: int,
    caller: str | None = Depends(get_agent_caller),
):
    """重试一条失败的 assistant 消息：复位同 id 消息为 streaming，用其前一条 user
    消息内容重跑一轮 agent。只允许重试最后一条 assistant 消息（避免重放历史中间
    轮破坏上下文）；mode 固定 interact，不带 terminal_context/goal（goal 模式的
    失败轮不支持重试，请重新发起）。
    """
    _require_ch()

    # 校验对话存在 + 归属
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
    await _reconcile_orphaned_streaming(conv_id)

    # 定位目标消息：必须是 assistant、status in {error,streaming}、且是最后一条 assistant
    history = await conversation_store.get_messages(conv_id)
    target = None
    last_assistant_id = None
    for msg in history:
        if msg.get("role") == "assistant":
            last_assistant_id = msg["id"]
            if msg["id"] == int(message_id):
                target = msg
    if target is None:
        raise HTTPException(status_code=404, detail="message not found in this conversation")
    if target.get("role") != "assistant":
        raise HTTPException(status_code=400, detail="只能重试 assistant 消息")
    if target.get("status") not in ("error", "streaming"):
        raise HTTPException(status_code=400, detail="只能重试失败或中断的消息")
    if last_assistant_id != int(message_id):
        raise HTTPException(status_code=400, detail="只能重试最后一条 assistant 消息")

    # 取前一条 user 消息，拼成续跑指令文本（旧的「上一条 user」不清空已做的工作）。
    prior_user = ""
    for msg in history:
        if msg["id"] == int(message_id):
            break
        if msg.get("role") == "user":
            prior_user = msg.get("content") or ""
    if not prior_user.strip():
        raise HTTPException(status_code=400, detail="无法重试：上一条用户消息为空")
    user_input = "请从刚才中断的地方继续完成任务（前面的工具调用与结果仍在上下文中）。"

    # 复位同一条 assistant 消息为 streaming，但**保留**已完成的正文/工具调用/结果，
    # 让续跑不从头再来。model/usage/reasoning 由本轮重跑覆盖。
    await conversation_store.update_message(
        int(message_id),
        status="streaming",
        error=None,
    )
    await conversation_store.touch_conversation(conv_id)

    # 重试沿用会话已存的 reasoning_effort / mode（mode 是会话状态，切了 auto 就该
    # 在重试时生效，而不是硬编码 interact 把用户又拽回审批）。从会话注册表读活状态。
    from agent_service_v2 import conversation_state
    _cstate = await conversation_state.load(conv_id, conv)
    turn_reasoning_effort = (
        _normalize_reasoning_effort(_cstate.reasoning_effort)
        if _cstate.reasoning_effort is not None
        else None
    )
    resume_mode = _cstate.mode or "interact"

    return await _start_conversation_turn(
        conv=conv,
        conv_id=conv_id,
        assistant_msg_id=int(message_id),
        user_input=user_input,
        caller=caller,
        mode=resume_mode,
        goal_config=None,
        terminal_context=None,
        max_turns=None,
        turn_reasoning_effort=turn_reasoning_effort,
        resume_from=target,
    )



# node_shell_exec 命中需确认命令时，工具在 approval_registry 上挂起 future；
# 这两个端点让管理员批准/拒绝，并支持断线重连后查 pending。


async def _caller_authorized_for_node(caller: str | None, node_id: str) -> bool:
    """管理员（caller=None）可用任意节点；用户模式必须持有该节点绑定。"""
    if not node_id:
        return False
    if caller is None:
        return True  # 管理员
    try:
        from user_platform.nodes_service import nodes_service
        binding = await nodes_service.user_can_use_node(str(caller), node_id)
        return binding is not None
    except Exception:  # noqa: BLE001 — 授权失败按拒绝处理
        return False


async def _node_shell_flavor(node_id: str) -> str:
    """Derive the terminal shell from trusted node telemetry, failing closed."""
    try:
        from user_platform.node_client.client import get_local_node_client
        from user_platform.shell_approval_service import infer_node_shell_flavor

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
        from user_platform.node_client.client import get_local_node_client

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
    """裁决一条一次性审批（allow/deny）。

    会话归属 + command_hash 比对（防止批准到被改写的命令）双闸门；已裁决/过期 →
    409。节点审批还需调用者仍持有节点绑定、节点在线且支持终端。裁决后广播给本
    会话全部订阅者，让其他端挂着的同一张卡跟着翻状态。
    """
    _require_ch()
    from user_platform.node_client.approvals import approval_registry

    conv = await conversation_store.get_conversation_owned(caller, conv_id)
    if not conv:
        raise HTTPException(status_code=404, detail="conversation not found")

    action = approval_registry.get(confirmation_id)
    if action is None or action.conversation_id != conv_id:
        raise HTTPException(status_code=404, detail="confirmation not found")
    if action.resolved is not None:
        raise HTTPException(status_code=409, detail=f"confirmation already {action.resolved}")
    # 过期（尚未被 reap）的审批不能被放行：晚到的一次点击不该把已过期审批批下来。
    if action.is_expired():
        raise HTTPException(status_code=409, detail="confirmation already expired")

    # Re-validate the caller is still authorized for this node (a binding may
    # have been revoked since the conversation started) and that the command the
    # admin is approving is the one that produced the prompt (hash match).
    #
    # 节点门只对真正绑了节点的审批（node_shell_exec）生效。code_run 在服务端本地
    # 执行、没有节点，建 action 时 node_id="";此时归属已由上面的
    # get_conversation_owned + action.conversation_id == conv_id 把住，跳过节点校验。
    # 否则 _caller_authorized_for_node 里 `if not node_id: return False` 会让每个
    # code_run 审批都吃 403，卡片点不动、只能干等超时。
    if action.node_id:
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
    # 广播给本会话全部订阅者，让别的端挂着的同一张卡跟着翻状态。
    from user_platform.node_client.approvals import publish_approval_resolved
    await publish_approval_resolved(
        conv_id, confirmation_id, result, tool_name=resolved.tool_name,
    )
    return {"ok": True, "confirmation_id": confirmation_id, "result": result}


@router.get("/conversations/{conv_id}/approvals")
async def list_approvals(
    conv_id: str, caller: str | None = Depends(get_agent_caller)
) -> dict:
    """Pending confirmations for a conversation (reconnect recovery)."""
    _require_ch()
    from user_platform.node_client.approvals import approval_registry

    conv = await conversation_store.get_conversation_owned(caller, conv_id)
    if not conv:
        raise HTTPException(status_code=404, detail="conversation not found")
    approval_registry.reap_expired()
    pending = [a.to_dict() for a in approval_registry.list_pending(conv_id)]
    return {"approvals": pending}


@router.post("/conversations/{conv_id}/abort")
async def abort_conversation(conv_id: str, caller: str | None = Depends(get_agent_caller)) -> dict:
    """中止对话正在运行的一轮 agent（协作式停止 + cancel 双保险）。

    无活任务时对账残留 streaming 占位，返回 aborted=false。
    """
    _require_ch()
    if await conversation_store.get_conversation_owned(caller, conv_id) is None:
        raise HTTPException(status_code=404, detail="conversation not found")
    task = _CONV_TASKS.get(conv_id)
    if task and not task.done():
        # 协作式停止先于 cancel：置位后，正在跑的 code_run 子进程会立刻被杀树、
        # agent_loop 下一轮不再调 AI；cancel 兜底打断卡在 await 里的那次。
        ev = _CONV_STOPS.get(conv_id)
        if ev is not None:
            ev.set()
        # 节点派发路径：还要让节点侧停真跑（cancel 帧 → runner abort →
        # /lubricant/cancel）。尽力而为：句柄缺失（重启后）或节点离线时由
        # task.cancel() 收尾桥接协程，节点侧那轮随流断开自行终止。
        try:
            from agent_service_v2.conversation_node import abort_node_conversation
            await abort_node_conversation(conv_id)
        except Exception:  # noqa: BLE001 — 停止尽力而为，绝不阻断 abort 流程
            pass
        task.cancel()
        return {"aborted": True}
    # 本进程没有活任务却可能残留一条 streaming 占位消息（进程重启/任务句柄
    # 丢失）。点暂停时对账掉它，前端那个「思考中」气泡才不会永远转圈。
    await _reconcile_orphaned_streaming(conv_id)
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
    usage: dict | None = None


async def _get_chat_conversation_or_404(conv_id: str, caller: str | None) -> dict:
    _require_ch()
    conv = await conversation_store.get_conversation_owned(caller, conv_id)
    if not conv or conv.get("kind") != "chat":
        raise HTTPException(status_code=404, detail="conversation not found")
    return conv


@router.post("/chat/conversations")
async def create_chat_conversation(request: CreateChatConversationRequest, caller: str | None = Depends(get_agent_caller)) -> dict:
    """新建操练场/聊天对话（kind='chat'，与 Agent 会话隔离，仅持久化）。"""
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
async def list_chat_conversations(
    limit: int = Query(50, ge=1, le=100),
    cursor: str | None = None,
    paged: bool = False,
    caller: str | None = Depends(get_agent_caller),
) -> Any:
    """列出当前调用者的聊天对话（kind='chat'）。paged=true 时走游标分页。"""
    _require_ch()
    if not paged:
        return await conversation_store.list_conversations_for_caller(caller, limit=limit, kind="chat")
    try:
        return await conversation_store.list_conversations_for_caller_paged(
            caller, limit=limit, kind="chat", cursor=cursor,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/chat/conversations/{conv_id}/meta")
async def get_chat_conversation_meta(conv_id: str, caller: str | None = Depends(get_agent_caller)) -> dict:
    """读取聊天对话元数据（kind='chat'，归属只校验调用者）。"""
    _require_ch()
    return await _get_chat_conversation_or_404(conv_id, caller)


@router.get("/chat/conversations/{conv_id}/messages")
async def list_chat_conversation_messages(
    conv_id: str,
    limit: int = Query(7, ge=1, le=50),
    cursor: int | None = None,
    caller: str | None = Depends(get_agent_caller),
) -> dict:
    """按用户轮取聊天对话消息分页（timeline 视图，游标翻页）。"""
    _require_ch()
    await _get_chat_conversation_or_404(conv_id, caller)
    return await conversation_store.get_messages_page_by_user_turns(conv_id, limit=limit, cursor=cursor, timeline=True)


@router.get("/chat/conversations/{conv_id}")
async def get_chat_conversation(conv_id: str, caller: str | None = Depends(get_agent_caller)) -> dict:
    """取一条聊天对话的完整快照（元数据 + 全量消息历史）。"""
    _require_ch()
    conv = await _get_chat_conversation_or_404(conv_id, caller)
    messages = await conversation_store.get_messages(conv_id, timeline=True)
    return {"conversation": conv, "messages": messages}


@router.delete("/chat/conversations/{conv_id}")
async def delete_chat_conversation(conv_id: str, caller: str | None = Depends(get_agent_caller)) -> dict:
    """删除聊天对话并回收其会话注册表实例。"""
    _require_ch()
    await _get_chat_conversation_or_404(conv_id, caller)
    deleted = await conversation_store.delete_conversation(conv_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="conversation not found")
    conversation_state.evict(conv_id)
    return {"deleted": True}


@router.post("/chat/conversations/batch-delete")
async def batch_delete_chat_conversations(
    request: BatchDeleteConversationsRequest, caller: str | None = Depends(get_agent_caller)
) -> dict:
    """批量删除聊天对话：未找到/无权的 id 一律归入 not_found（不区分两者）。"""
    _require_ch()
    return await _batch_delete_conversations(request.ids, caller)


@router.patch("/chat/conversations/{conv_id}")
async def update_chat_conversation(conv_id: str, request: UpdateChatConversationRequest, caller: str | None = Depends(get_agent_caller)) -> dict:
    """部分更新聊天对话（标题/系统提示词/模型/chat_settings）。"""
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
    """追加一条聊天消息（前端驱动发送的落库入口）。

    首条用户消息自动取输入截断做标题；聊天会话无会话级流，实时信号就是
    「消息变了」——广播 message_appended 让旁观端重拉历史。
    """
    conv = await _get_chat_conversation_or_404(conv_id, caller)
    msg = await conversation_store.add_message(
        conv_id, request.role, request.content, status=request.status, error=request.error,
        media=request.media, model=request.model, usage=request.usage,
    )
    await conversation_store.touch_conversation(conv_id)
    # 首条用户消息自动取标题
    if conv.get("title") == "新对话" and request.role == "user" and request.content:
        title = request.content[:30] + ("..." if len(request.content) > 30 else "")
        await conversation_store.update_conversation(conv_id, title=title)
    # 聊天会话没有会话级流（/chat/send 是无状态 POST-SSE，不绑 conv_id），所以
    # 这里的实时信号就是「消息变了」：旁观端收到后重拉历史即可，形态与快照对齐。
    await realtime.publish("chat", conv_id, {"type": "message_appended", "message": msg})
    return msg


@router.delete("/chat/conversations/{conv_id}/messages/{message_id}")
async def delete_chat_message(conv_id: str, message_id: int, caller: str | None = Depends(get_agent_caller)) -> dict:
    """删除一条聊天消息（软删）。前端驱动聊天重试失败轮时用来清掉残留的
    error assistant 消息，使历史回放与重发上下文干净。
    """
    await _get_chat_conversation_or_404(conv_id, caller)
    deleted = await conversation_store.delete_message(int(message_id))
    if not deleted:
        raise HTTPException(status_code=404, detail="message not found")
    await realtime.publish("chat", conv_id, {"type": "message_deleted", "message_id": int(message_id)})
    return {"deleted": True}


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
    reasoning_effort: str | None = None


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
        from user_platform.routes import resolve_system_api_key_for_user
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


async def _resolve_caller_derived_key(api_key_id: int, caller: str) -> dict | None:
    """通过根 Key 的授权解析 task/editor/copy 派生 Key。

    分组系统 Key 的 ``user_id`` 为 NULL；由它派生的子 Key 也没有个人 owner，且
    分组授权查询只返回根 Key，因此普通的 owner / group 两条路径都无法命中子 Key。
    这里沿 ``parent_id`` 上溯到根，再用完全相同的个人归属/分组授权规则校验根；
    通过后返回子 Key 本身，使子 Key 自己的模型范围与 disabled 状态继续生效。
    """
    from db import PostgresClient

    child = await PostgresClient.get_api_key_by_id(api_key_id)
    if not child or not child.get("parent_id"):
        return None

    root = child
    # 写入侧会把派生链拍平到根；循环上限仅防御历史脏数据或意外环。
    seen = {int(child["id"])}
    for _ in range(8):
        parent_id = root.get("parent_id")
        if not parent_id:
            break
        parent_id = int(parent_id)
        if parent_id in seen:
            return None
        seen.add(parent_id)
        parent = await PostgresClient.get_api_key_by_id(parent_id)
        if not parent:
            return None
        root = parent
    else:
        return None

    root_id = int(root["id"])
    if str(root.get("user_id") or "") == str(caller):
        return child
    if await _resolve_group_system_key(root_id, caller):
        return child
    return None


async def _caller_is_admin(caller: str) -> bool:
    """C 端 session 调用者是否为平台管理员（``User.role == "admin"``）。

    只做「是否放宽到全平台 Key」的判定：查不到 / 查询异常一律按**非**管理员处理，
    失败时收紧而不是放宽。
    """
    try:
        from user_platform.models import User

        user = await User.get_or_none(id=caller)
    except Exception:
        return False
    if user is None:
        return False
    return bool(
        user.role == "admin"
        and not getattr(user, "is_deleted", False)
        and not getattr(user, "is_blocked", False)
    )


async def _resolve_caller_api_key(api_key_id: int, caller: str | None) -> dict:
    """按调用者解析 api_key_id → 含明文 key 的行；无权/不存在 → 403。

    普通用户依次检查个人 Key、分组系统根 Key，以及根 Key 对调用者已授权的
    task/editor/copy 派生 Key；以上都不命中且调用者是平台管理员（role==admin）时，
    放宽到全平台任意 Key。

    2026-11-20 安全修复：``caller is None`` 不再直接走 ``get_api_key_by_id``
    管理员路径（原来调用方只要不传 caller 就能按 id 直取全平台任意 Key 的明文）。
    改为按请求身份解析：C 端 session cookie → 该用户；应急管理员 Bearer → 映射到
    真实管理员用户（``_ensure_emergency_admin``）再按归属校验。都解析不出 →
    403 fail closed。

    管理员判定放在用户域查找**之后**：管理员用自己的 Key 走原路径，不多付一次
    User 查询；只有越出用户域时才查 role。
    """
    from db import PostgresClient
    if caller is None:
        # 请求身份解析（fail closed）：session cookie 优先，其次应急管理员映射。
        caller = await _resolve_user_from_session()
    if caller is None:
        try:
            from user_platform.deps import _ensure_emergency_admin

            caller = str((await _ensure_emergency_admin()).id)
        except Exception as exc:  # noqa: BLE001 — 身份解析失败按无权收口
            raise HTTPException(
                status_code=403, detail="无权使用该 API Key（调用者身份不可解析）"
            ) from exc
    row = await PostgresClient.get_api_key_by_id_for_user(api_key_id, caller)
    if not row:
        row = await _resolve_group_system_key(api_key_id, caller)
    if not row:
        row = await _resolve_caller_derived_key(api_key_id, caller)
    if not row and await _caller_is_admin(caller):
        row = await PostgresClient.get_api_key_by_id(api_key_id)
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
    from rate_limiter import ModelClientPool
    # 白/黑名单与自定义模型成员裁剪都由 get_models_response 收口，这里只补 description。
    resp = await ModelClientPool.get_models_response(api_key=key_row["key"])
    all_models = resp.get("data", []) if isinstance(resp, dict) else []
    out = []
    for m in all_models:
        if not m.get("id"):
            continue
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

    场景保留服务（marketplace-status / issue-workflow / review-result）不在选择器里
    露出：它们只由对应场景的对话临时获权（见 ``agent_main._collect_service_tokens``
    的 scene.capabilities 门禁），普通 Agent 不应能勾选。
    """
    import mcp_plugin_store

    # 场景保留：只在对应场景的对话里临时签发身份，不进 MCP 选择器。
    reserved_scene_services = {"marketplace-status", "issue-workflow", "review-result"}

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
    # user_platform user_id（UUID）不是同一个用户模型。此处 admin 段不做按用户授权过滤，
    # 返回所有 user_id IS NULL 且 enabled 的管理端服务；per-user 授权在此处无意义。
    for svc in all_services:
        name = str(svc.get("name") or "")
        if name in reserved_scene_services:
            continue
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


def _gateway_base_url() -> str:
    """LLM 网关调用地址：填了地址走服务器；开了子进程走本机端口；
    都空 = 网关内嵌本进程，返回空。"""
    from service_flags import gateway_url
    return gateway_url()


async def _gateway_http_json(base_url: str, endpoint: str, body: dict, api_key: str, *, stream: bool = False, timeout_s: int = 600):
    """HTTP 直调独立 LLM 网关（LLM_GATEWAY_URL 模式）。

    与进程内 dispatch_entry 的等价点：同一 OpenAI 兼容端点、同一明文 key
    （鉴权/限流/计费/请求日志在网关侧闭环）。返回：
    - stream=True  → (status, aiohttp 响应对象) 由调用方透传 SSE
    - stream=False → (status, json dict 或 bytes)
    """
    import aiohttp

    url = base_url.rstrip("/") + endpoint
    timeout = aiohttp.ClientTimeout(total=timeout_s, sock_connect=15)
    session = aiohttp.ClientSession(timeout=timeout)
    try:
        resp = await session.post(
            url,
            json=body,
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        )
        if stream:
            return resp.status, resp, session  # 调用方负责关闭 session/resp
        ctype = (resp.headers.get("content-type") or "").lower()
        if "audio" in ctype or "octet-stream" in ctype:
            data = await resp.read()
        else:
            data = await resp.json(content_type=None)
        return resp.status, data, session
    except Exception:
        await session.close()
        raise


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
    if request.reasoning_effort is not None:
        effort = _normalize_reasoning_effort(request.reasoning_effort)
        if effort:
            body["reasoning_effort"] = effort

    _gw_url = _gateway_base_url()
    if _gw_url:
        # 网关独立部署：HTTP 直调（key 白名单语义在网关侧生效）。
        status, payload, session = await _gateway_http_json(
            _gw_url, "/v1/chat/completions", body, api_key, stream=bool(request.stream)
        )
        try:
            if status != 200:
                detail = payload if isinstance(payload, dict) else {"detail": str(payload)[:300]}
                raise HTTPException(status_code=status, detail=detail)
            if request.stream:
                async def event_stream():
                    try:
                        async for chunk in payload.content:
                            yield chunk
                    finally:
                        await session.close()
                return StreamingResponse(event_stream(), media_type="text/event-stream", headers=_stream_headers())
            return payload
        except HTTPException:
            await session.close()
            raise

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
    _gw_url = _gateway_base_url()
    if _gw_url:
        # 网关独立部署：HTTP 直调（image/video 返回 JSON；tts 返回二进制转 b64）。
        status, payload, session = await _gateway_http_json(
            _gw_url, endpoint_map[request.mode], body, api_key
        )
        await session.close()
        if status != 200:
            detail = payload if isinstance(payload, dict) else {"detail": str(payload)[:300]}
            raise HTTPException(status_code=status, detail=detail)
        if request.mode == "tts":
            import base64 as _b64
            if isinstance(payload, (bytes, bytearray)):
                audio_b64 = _b64.b64encode(bytes(payload)).decode("ascii")
                return {"audio": audio_b64, "content_type": _main._audio_content_type(request.response_format or "mp3")}
            return {"audio": None, "raw": payload}
        return payload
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




def _ensure_scheduler_running(requested_enabled: bool | None) -> None:
    """见 agent.runner.ensure_scheduler_running：开了调度意图就幂等拉起调度器。

    仍被 /agents CRUD 的 per-agent 定时开关调用（scheduler_enabled）。工作流的 cron
    走独立调度器，不经过这里。
    """
    from agent_service_v2.runner import ensure_scheduler_running

    ensure_scheduler_running(requested_enabled)


# ---------------------------------------------------------------------------
# Workflow endpoints (user-scoped: a workflow is an **independent artifact**
# owned by a user. An agent — like the UI and cron — can only *launch* a run;
# how the run executes is decided by the workflow's own steps, each of which
# names its own resources (browser clients, MCP service, target agent).
# ---------------------------------------------------------------------------

async def _resolve_workflow_access(
    def_id: int, caller: str | None, *, allow_system: bool = False,
    need_write: bool = False,
) -> dict:
    """Load a workflow def and verify the caller may access it.

    访问口径（2026-11-13 起，工作流归属项目）：
    * 归属项目非空（``workflow_defs.project_id``）：项目成员可读（owner/read_write/
      read_only）；写（need_write=True）要求 read_write 及以上。项目经理判定复用
      ``ProjectService._access_role``，不发明第二套口径。
    * 归属项目为空（个人域，历史数据 + 系统 def）：仅 ``user_id`` owner 与管理员。
    * 系统 def（``is_system=true``，user_id=NULL）：``allow_system`` 放行**只读**；
      写路径仅在管理员（caller=None）时传 ``allow_system=True``，普通用户 404。

    无权与不存在同为 404（不泄露存在性）；有读无写为 403。
    """
    from db import PostgresClient

    if not PostgresClient.pool:
        raise HTTPException(status_code=503, detail="database unavailable")
    async with PostgresClient.pool.acquire() as conn:
        row = await conn.fetchrow("SELECT * FROM workflow_defs WHERE id=$1", def_id)
    if not row:
        raise HTTPException(status_code=404, detail="workflow not found")
    d = dict(row)
    owner = d.get("user_id")
    from agent_service_v2 import workflow_store

    if workflow_store.is_system_def(d) and not allow_system:
        raise HTTPException(status_code=404, detail="workflow not found")

    project_id = d.get("project_id")
    if project_id:
        role = await _project_role_for_caller(project_id, caller)
        if role is None:
            raise HTTPException(status_code=404, detail="workflow not found")
        if need_write and role not in ("owner", "read_write"):
            raise HTTPException(status_code=403, detail="仅项目管理员可以修改工作流")
        # 项目内成员可读；写按角色。owner 本人始终可读。
        return d

    if caller is not None and owner is not None and str(owner) != str(caller):
        raise HTTPException(status_code=404, detail="workflow not found")
    return d


async def _project_role_for_caller(project_id: Any, caller: str | None) -> str | None:
    """工作流项目归属的调用者角色（None=无权；caller=None 管理员视为 owner）。

    复用 ProjectService._access_role（owner/read_write/read_only + 平台管理员特权）。
    """
    if caller is None:
        return "owner"
    pid = str(project_id or "").strip()
    if not pid:
        return None
    try:
        from user_platform.models_project import Project
        from user_platform.project_service import _maybe_uuid, project_service

        project = await Project.get_or_none(id=_maybe_uuid(pid))
        if project is None:
            return None
        return await project_service._access_role(project, str(caller), None)
    except Exception as exc:  # noqa: BLE001 — 判定失败按无权收口
        logger.debug("[workflow] project role read failed %s: %s", pid, exc)
        return None


async def _require_workflow_project_write(project_id: str | None, caller: str | None) -> None:
    """创建/导入/改归属项目时校验：项目必须存在且调用者有写权限（read_write+）。

    ``project_id`` 为空 = 个人域（历史调用方/后台建流），不校验（保持兼容）。
    """
    if not project_id:
        return
    role = await _project_role_for_caller(project_id, caller)
    if role is None:
        raise HTTPException(status_code=404, detail="project not found")
    if role not in ("owner", "read_write"):
        raise HTTPException(status_code=403, detail="仅项目管理员可以在该项目下创建/移动工作流")


@router.get("/workflows")
async def list_workflows(
    caller: str | None = Depends(get_agent_caller),
    project_id: str | None = None,
    include_system: bool = True,
) -> list[dict]:
    """Workflows the caller owns (latest version each), with node counts.

    ``project_id`` 非空时只返回归属该项目的（工作流归项目，用户拍板）。
    平台自持的系统 def（``is_system=true``）在**不带项目过滤**时默认附进
    返回并打 ``"system": true`` 标记——工作流页要把「系统：任务生命周期」
    展示出来（带系统徽章、不可删除）。带 project_id 过滤时不附加。
    ``include_system=False`` 可显式排除（给只要用户资产的调用方）。
    """
    from agent_service_v2 import workflow_store

    if project_id:
        # 项目口径：项目成员可见项目内**所有人的**工作流（归属项目的资产，不是个人私产）。
        role = await _project_role_for_caller(project_id, caller)
        if role is None:
            return []
        rows = await workflow_store.list_project_defs(project_id)
    else:
        rows = await workflow_store.list_defs(caller)
    if include_system and not project_id:
        try:
            rows = list(rows) + await workflow_store.list_system_defs()
        except Exception:  # noqa: BLE001 — 系统 def 查询失败时照常返回用户列表
            pass
    out = []
    for r in rows:
        item = dict(r)
        if workflow_store.is_system_def(item):
            item["system"] = True
        defn = item.get("definition")
        if isinstance(defn, str):
            try:
                item["definition"] = json.loads(defn)
            except ValueError:
                pass
        for key in ("created_at", "updated_at", "next_run_at", "last_run_at"):
            if item.get(key) is not None:
                item[key] = str(item[key])
        item["node_count"] = len((item.get("definition") or {}).get("nodes") or [])
        out.append(item)
    return out


@router.post("/workflows")
async def create_workflow(request: WorkflowDefRequest, caller: str | None = Depends(get_agent_caller)) -> dict:
    """Create a workflow owned by the caller.

    带 ``project_id`` 时项目必须存在且调用者对该项目有写权限（404/403）；
    不带 = 个人域（历史调用方/后台建流兼容）。
    """
    from agent_service_v2 import workflow_store

    await _require_workflow_project_write(request.project_id, caller)
    try:
        row = await workflow_store.create_def(
            request.name, request.description, request.definition,
            user_id=await _resolve_agent_owner(caller) if caller is not None else None,
            label=request.label,
            retry_on_reboot=request.retry_on_reboot,
            project_id=request.project_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:  # noqa: BLE001
        detail = str(exc)
        if "WorkflowDefError" in type(exc).__name__ or "definition" in detail.lower():
            raise HTTPException(status_code=400, detail=f"definition invalid: {detail}")
        raise HTTPException(status_code=500, detail=detail)
    return {"id": row["id"], "version": row["version"], "name": row["name"], "label": row.get("label", "")}


class WorkflowImportRequest(BaseModel):
    """JSON 文件导入：整包搬运可移植字段（不含 id/版本/归属/运行记录）。"""
    name: str = Field(..., min_length=1, max_length=200)
    label: str = Field(default="", max_length=200)
    description: str = ""
    definition: dict[str, Any]
    retry_on_reboot: bool = True
    # 导入落位项目（可选；校验同创建）
    project_id: str | None = None


@router.post("/workflows/import")
async def import_workflow(request: WorkflowImportRequest, caller: str | None = Depends(get_agent_caller)) -> dict:
    """导入一个工作流 JSON → 在调用者名下新建 v1（后端做全图静态校验）。"""
    return await create_workflow(
        WorkflowDefRequest(
            name=request.name, label=request.label, description=request.description,
            definition=request.definition, retry_on_reboot=request.retry_on_reboot,
            project_id=request.project_id,
        ),
        caller=caller,
    )


@router.get("/workflows/export/{def_id}")
async def export_workflow(def_id: int, version: int | None = None, caller: str | None = Depends(get_agent_caller)) -> dict:
    """导出为可移植 JSON（kind/name/label/description/definition）。

    归属、版本、定时、运行记录**不可移植**——换环境就是换所有者与运行身份；
    导入端据此新建 v1。
    """
    from agent_service_v2 import workflow_store

    await _resolve_workflow_access(def_id, caller)
    row = await workflow_store.get_def(def_id, version=version)
    if not row:
        raise HTTPException(status_code=404, detail="workflow version not found")
    return {
        "kind": "workflow",
        "name": row["name"],
        "label": row.get("label") or "",
        "description": row.get("description") or "",
        "definition": row["definition"],
    }


# 静态子路径必须在 /workflows/{def_id} 之前声明：def_id 是 int 路径参数，
# "options"/"accounts"/"export" 落到那条路由会 422 而不是命中这里。
@router.get("/workflows/options")
async def workflow_options(caller: str | None = Depends(get_agent_caller)) -> dict:
    """步骤编辑器的一次性选项包：agent 列表（run_session）、MCP 服务+方法
    （run_mcp）、浏览器客户端（web）、cache 固定前缀。

    全部按调用者身份取，不与 agent 相关：工作流是用户资产。
    """
    from db import PostgresClient

    agents: list[dict] = []
    services: list[dict] = []
    browsers: list[dict] = []
    if PostgresClient.pool:
        team_id = await _resolve_team_id_safe(caller) if caller else None
        for row in await PostgresClient.list_agents_for_caller(caller, team_id):
            agents.append({
                "id": row["id"],
                "name": row.get("name") or "",
                "display_name": row.get("display_name") or row.get("name") or "",
                "enabled": bool(row.get("enabled", True)),
            })
        import mcp_plugin_store

        try:
            all_services = await mcp_plugin_store.list_services()
        except Exception as exc:  # noqa: BLE001 — MCP 不可用不该拦编辑器打开
            logger.warning("[workflow] options list_services failed: %s", exc)
            all_services = []
        enabled_services = [s for s in all_services if s.get("enabled")]
        try:
            usable = await mcp_plugin_store.usable_service_ids(
                user_id=caller, services=enabled_services,
            )
        except Exception:  # noqa: BLE001
            usable = {int(s["id"]) for s in enabled_services if s.get("id") is not None}
        for svc in enabled_services:
            sid = svc.get("id")
            if sid is None or int(sid) not in usable:
                continue
            methods = []
            cache = svc.get("tools_cache") or []
            if isinstance(cache, list):
                for m in cache:
                    if isinstance(m, dict) and m.get("name"):
                        methods.append({
                            "name": m["name"],
                            "description": m.get("description") or "",
                            "input_schema": m.get("input_schema") or {},
                        })
            services.append({
                "name": svc.get("name") or "",
                "display_name": svc.get("display_name") or svc.get("name") or "",
                "description": svc.get("description") or "",
                "methods": methods,
            })
        try:
            import builtin_tool_store

            for resource in await builtin_tool_store.list_resources(
                "cdp_client", owner_user_id=caller, enabled=True,
            ):
                cid = builtin_tool_store.cdp_client_id_of(resource)
                if cid:
                    browsers.append({
                        "client_id": cid,
                        "name": resource.get("name") or cid,
                        "enabled": bool(resource.get("enabled", True)),
                    })
        except Exception as exc:  # noqa: BLE001
            logger.warning("[workflow] options cdp clients failed: %s", exc)

    from agent_service_v2.workflow_schema import CACHE_KEY_PREFIX, NODE_KINDS

    # 模型库存（model 类入参的候选）：与 Agent 编辑器同源（脱敏、仅启用）。
    models: list[dict] = []
    if PostgresClient.pool:
        try:
            for r in await PostgresClient.list_agent_llm_models(enabled_only=True):
                models.append({
                    "id": r.get("id"),
                    "model_name": r.get("model_name") or "",
                    "display_name": r.get("display_name") or r.get("model_name") or "",
                    "config_name": r.get("config_name") or "",
                })
        except Exception:  # noqa: BLE001 — 模型列表拉不到不该拦编辑器
            logger.warning("[workflow] options models failed", exc_info=True)

    # 代理池（http 步骤 / proxy 入参）：按归属过滤——非管理员只见到 owner_user_id
    # 为自己的条目（url/凭据从不暴露，只回 id/name/mode）。拉不到就空列表，不拦编辑器。
    proxies: list[dict] = []
    try:
        import admin as _admin

        all_proxies = _admin._read_proxies()
        for p in all_proxies:
            if caller is not None and str(p.get("owner_user_id") or "") not in ("", caller):
                continue
            proxies.append({
                "id": str(p.get("id") or ""),
                "name": str(p.get("name") or ""),
                "mode": str(p.get("mode") or "network"),
            })
    except Exception:  # noqa: BLE001 — 代理池读不到不该拦编辑器
        logger.warning("[workflow] options proxies failed", exc_info=True)

    return {
        "node_kinds": list(NODE_KINDS),
        "cache_key_prefix": CACHE_KEY_PREFIX,
        "agents": agents,
        "mcp_services": services,
        "browsers": browsers,
        "models": models,
        "proxies": proxies,
    }


@router.get("/workflows/accounts")
async def workflow_account_options(url: str = Query(...), caller: str | None = Depends(get_agent_caller)) -> dict:
    """入参来源「密钥账户列表」预览：按 url 的站点返回账号列表。

    只回账号元数据（id/domain/username/url），**绝不回密码**——密码的解密出口
    是浏览器密码管理页的二次鉴权路径，工作流拿不到也不该拿。
    """
    from urllib.parse import urlparse

    host = urlparse(url).hostname or ""
    if not host:
        raise HTTPException(status_code=400, detail="url 无效（无法解析站点）")
    if caller is None:
        return {"ok": True, "accounts": []}
    import browser_password_store

    rows = await browser_password_store.list_passwords(str(caller), domain=host)
    return {
        "ok": True,
        "accounts": [
            {"id": r["id"], "domain": r["domain"], "username": r["username"], "url": r.get("url") or ""}
            for r in rows
        ],
    }


@router.get("/workflows/notify-channels")
async def workflow_notify_channels(caller: str | None = Depends(get_agent_caller)) -> list[dict]:
    """结束节点「通知方式」的候选：当前用户（含其团队）的启用通知渠道。

    只回 meta（id/name/kind），**绝不回 webhook_url/secret**。渠道的新建/编辑在
    通知设置页做，这里只给多选。
    """
    if caller is None:
        return []
    from user_platform.notify_dispatch import list_owner_channels

    return await list_owner_channels(str(caller))


@router.get("/workflows/{def_id}")
async def get_workflow(def_id: int, version: int | None = None, caller: str | None = Depends(get_agent_caller)) -> dict:
    """读取工作流定义；不传 version 取最新版，传了取指定历史版本。

    对系统 def 放行只读（allow_system=True，且仅 caller=None 管理员）——临时
    排障用，前端深链 ``/workflow?defId=<系统def_id>`` 可直读。写路径不放行。
    """
    from agent_service_v2 import workflow_store

    d = await _resolve_workflow_access(def_id, caller, allow_system=True)
    row = await workflow_store.get_def(def_id, version=version)
    if not row:
        raise HTTPException(status_code=404, detail="workflow version not found")
    if workflow_store.is_system_def(d):
        row = dict(row)
        row["system"] = True
    return row


@router.patch("/workflows/{def_id}")
async def update_workflow(def_id: int, request: WorkflowUpdateRequest, caller: str | None = Depends(get_agent_caller)) -> dict:
    """保存工作流定义（产生新版本）；启动方式（triggers，含定时）随定义一起保存。

    保存后幂等重载该 def 的调度 job，避免「编辑完定时没生效」；重载失败不影响保存。

    系统 def 仅管理员（caller=None）可改：写新版本但 is_system/归属列不变
    （update_def 按家族派生，天然保留）。普通用户 404。
    """
    from agent_service_v2 import workflow_store

    await _resolve_workflow_access(def_id, caller, allow_system=caller is None, need_write=True)
    # 换项目：目标项目必须存在且调用者有写权限；当前归属项目的角色已在上面校验
    if request.project_id:
        await _require_workflow_project_write(request.project_id, caller)
    try:
        row = await workflow_store.update_def(
            def_id, request.definition, description=request.description, label=request.label,
            retry_on_reboot=request.retry_on_reboot, project_id=request.project_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    # 管理员改了系统 def：打上「已定制」标记，启动注入不再用代码内置定义覆盖。
    if caller is None:
        try:
            from db import PostgresClient

            if PostgresClient.pool:
                async with PostgresClient.pool.acquire() as conn:
                    await conn.execute(
                        "UPDATE workflow_defs SET customized = TRUE WHERE id = $1 AND is_system = TRUE",
                        int(row["id"]),
                    )
        except Exception:  # noqa: BLE001 — 标记失败不影响保存本身
            pass
    # 启动方式（triggers，含定时）随定义一起保存。保存后幂等重载该 def 的 job——
    # 调度器仍按旧 job 注册着（reload_def 才会指向最新定义），否则「编辑完定时没生效」。
    try:
        from agent_service_v2.workflow_scheduler import get_workflow_scheduler

        sched = get_workflow_scheduler()
        sched.start()
        await sched.reload_def(def_id)
    except Exception:  # noqa: BLE001 - 重载失败不影响保存本身
        pass
    return {"id": row["id"], "version": row["version"], "name": row["name"], "label": row.get("label", "")}


@router.delete("/workflows/{def_id}")
async def delete_workflow(def_id: int, caller: str | None = Depends(get_agent_caller)) -> dict:
    """删除工作流（项目 read_write 及以上；个人域仍 owner-only）。"""
    """删除工作流（破坏性操作）：删定义行并按家族口径清掉调度器里全部版本名的 cron job。"""
    from agent_service_v2 import workflow_store

    await _resolve_workflow_access(def_id, caller, need_write=True)
    ok = await workflow_store.delete_def(def_id)
    # 行删了，调度器里注册着的 cron job 不会自己消失——不摘掉就是「删掉的工作流继续按
    # 定时点火」（点火时定义已不存在，只剩错误日志）。remove 走家族口径，
    # 同工作流所有版本行名下的 job 一起清。
    try:
        from agent_service_v2.workflow_scheduler import get_workflow_scheduler

        await get_workflow_scheduler().remove(def_id)
    except Exception:  # noqa: BLE001 - 摘 job 失败不影响删除本身
        pass
    return {"deleted": bool(ok)}


@router.post("/workflows/{def_id}/prepare-preview")
async def workflow_prepare_preview(
    def_id: int, request: WorkflowPreparePreviewRequest,
    caller: str | None = Depends(get_agent_caller),
) -> dict:
    """跑一次数据准备（prepare.source），返回**将要遍历的条数 + 前几条样例**。

    不建 run、不动图——只执行那一个取数步骤，给运行弹框「将遍历出的 N 条数据」
    一个真实数字。``definition`` 传了就用草稿（没保存的编辑也预览得到）。
    没有 prepare 段 → ``enabled=false``（前端不显示这块）。取数失败 → 400 带原文。
    """
    from agent_service_v2 import workflow_store, workflow_service
    from agent_service_v2.workflow_schema import WorkflowDefError, validate_def

    access = await _resolve_workflow_access(def_id, caller)
    definition = request.definition or workflow_store._loads(access.get("definition"))
    if not isinstance(definition, dict):
        raise HTTPException(status_code=400, detail="definition 不是对象")
    prepare = definition.get("prepare")
    if not isinstance(prepare, dict):
        return {"enabled": False, "count": 0, "items": [], "mode": "", "as": "item"}
    try:
        validate_def(definition)
    except WorkflowDefError as exc:
        raise HTTPException(status_code=400, detail=f"定义校验未通过：{exc}") from exc

    owner = access.get("user_id")
    owner_str = str(owner) if owner else caller
    try:
        items = await workflow_service._run_prepare(
            access, definition, owner_str, caller, request.args or {},
        )
    except WorkflowDefError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {
        "enabled": True,
        "count": len(items),
        # 样例只回前 5 条并截断单条体积——预览是给人看条数的，不是搬运整张表。
        "items": items[:5],
        "mode": prepare.get("mode") or "",
        "as": prepare.get("as") or "item",
    }


@router.post("/workflows/{def_id}/run")
async def run_workflow_endpoint(def_id: int, request: WorkflowRunRequest, caller: str | None = Depends(get_agent_caller)) -> dict:
    """手动跑一次工作流。后台执行，立即返回 run_id；进度走 GET /workflows/{def_id}/runs/{run_id}。

    ``trigger_id`` 命名定义里声明的某个启动方式（cron）：其 ``params`` 解析成本次的
    ``$input.*``。``account_list`` + ``multiple=true`` 会**整图按账号扇出 N 遍**——
    此时返回多条 ``run_ids``（``run_id`` 取第一条，兼容旧前端）。
    """
    from agent_service_v2 import workflow_store, workflow_service

    access = await _resolve_workflow_access(def_id, caller)
    try:
        run_ids = await workflow_service.start_and_run_multi(
            def_id,
            args=request.args,
            version=request.version,
            trigger="manual",
            caller=caller,
            trigger_id=request.trigger_id,
            single_account_only=request.single_account_only,
            pick_accounts=request.pick_accounts,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {
        "run_id": run_ids[0] if run_ids else 0,
        "run_ids": run_ids,
        "def_id": def_id,
        "version": access.get("version"),
    }


@router.get("/workflows/{def_id}/runs")
async def list_workflow_runs(def_id: int, limit: int = 50, caller: str | None = Depends(get_agent_caller)) -> list[dict]:
    """列出该工作流的运行记录（最近在前，limit 上限截断）。"""
    from agent_service_v2 import workflow_store

    await _resolve_workflow_access(def_id, caller)
    return await workflow_store.list_runs(def_id, limit=limit)


@router.get("/workflows/{def_id}/runs/{run_id}")
async def get_workflow_run(def_id: int, run_id: int, caller: str | None = Depends(get_agent_caller)) -> dict:
    """单条运行记录全字段：节点级日志（status/output/error/decision/duration）+
    变量快照。前端拿 run_id 渲染节点时间线。"""
    from agent_service_v2 import workflow_store

    await _resolve_workflow_access(def_id, caller)
    run = await workflow_store.get_run(run_id, family_of=def_id)
    if not run:
        raise HTTPException(status_code=404, detail="run not found")
    return run


@router.post("/workflows/{def_id}/runs/{run_id}/cancel")
async def cancel_workflow_run(def_id: int, run_id: int, caller: str | None = Depends(get_agent_caller)) -> dict:
    """取消 run：本地 task 打断 + 跨进程取消信号（工作进程心跳轮询到即打断）。

    跨进程/排队中的 run 也能取消（置 DB ``cancel_requested``），不再像旧实现那样
    只有本进程在跑的才有效。
    """
    from agent_service_v2 import workflow_service

    await _resolve_workflow_access(def_id, caller)
    return {"run_id": run_id, "cancelled": await workflow_service.cancel_run_async(run_id)}


class WorkflowScheduleRequest(BaseModel):
    """兼容旧前端：定时已改为定义内的「启动方式（triggers）」。此请求体不再读取。"""
    cron_expression: str | None = None
    enabled: bool = True


@router.post("/workflows/{def_id}/reload-schedule")
async def reload_workflow_schedule(def_id: int, caller: str | None = Depends(get_agent_caller)) -> dict:
    """按定义里声明的启动方式重载该工作流的定时 job（保存定义后调用）。

    定时配置本身随 definition 一起保存（PATCH /workflows/{def_id}），本端点只负责
    让调度器**立刻**反映最新定义——保存后幂等重载，避免「编辑完定时没生效」。
    """
    await _resolve_workflow_access(def_id, caller)
    from agent_service_v2.workflow_scheduler import get_workflow_scheduler

    sched = get_workflow_scheduler()
    sched.start()
    await sched.reload_def(def_id)
    return {"def_id": def_id, "reloaded": True}


@router.patch("/workflows/{def_id}/schedule")
async def set_workflow_schedule(
    def_id: int, request: WorkflowScheduleRequest, caller: str | None = Depends(get_agent_caller),
) -> dict:
    """已废弃：定时改为定义内的启动方式。保留端点只为旧前端不 404——不做任何写入，
    返回提示，真正改定时请保存 definition（PATCH /workflows/{def_id}）。"""
    await _resolve_workflow_access(def_id, caller)
    raise HTTPException(
        status_code=410,
        detail="定时已改为定义内的「启动方式（triggers）」，请保存工作流定义来改定时",
    )


# ---------------------------------------------------------------------------
# Guardian mode endpoints (Goal Mode + Autonomous Mode)
# ---------------------------------------------------------------------------

class GoalModeRequest(BaseModel):
    objective: str = Field(..., min_length=1)
    budget_seconds: int = Field(..., ge=60)
    max_turns: int = 50


class AutonomousRequest(BaseModel):
    enabled: bool


async def _require_agent_access(agent_id: int, caller: str | None) -> None:
    """goal-mode/对话等**使用**端点的归属校验：按统一访问口径（agent_can_use）判定。

    管理员（caller=None）放行。owner / entire_workspace / specific_people（命中
    access_members）/ specific_squad（现查小队成员）。**同团队隐式放行已废除**。
    """
    if caller is None:
        return
    from db import PostgresClient
    if not PostgresClient.pool:
        raise HTTPException(503, "Database not available")
    row = await PostgresClient.get_agent(agent_id)
    if not row:
        raise HTTPException(404, f"Agent {agent_id} not found")
    from user_platform.agent_access import agent_can_use

    if not await agent_can_use(dict(row), caller):
        # 使用面按 404 收口（不泄露智能体存在性）。
        raise HTTPException(404, f"Agent {agent_id} not found")


async def _require_agent_manage(agent_id: int, caller: str | None) -> dict:
    """配置面（能力/设置/访问权限）鉴权：仅创建者与管理员，可使用者 → 403。

    与使用面的差别：被授权用户**能使用但从不能看/改配置**。返回 agent 行。
    """
    from db import PostgresClient
    if not PostgresClient.pool:
        raise HTTPException(503, "Database not available")
    row = await PostgresClient.get_agent(agent_id)
    if not row:
        raise HTTPException(404, f"Agent {agent_id} not found")
    from user_platform.agent_access import agent_can_manage

    if not await agent_can_manage(dict(row), caller):
        raise HTTPException(403, "仅创建者与管理员可查看或修改该智能体配置")
    return dict(row)


@router.post("/agents/{agent_id}/goal-mode")
async def start_goal_mode(
    request: GoalModeRequest, agent_id: int = Depends(_agent_id_from_path), caller: str | None = Depends(get_agent_caller)
) -> dict:
    """Start a goal-mode run for the agent."""
    await _require_agent_access(agent_id, caller)
    from agent_service_v2.guardian import Guardian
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
async def stop_goal_mode(
    agent_id: int = Depends(_agent_id_from_path), caller: str | None = Depends(get_agent_caller)
) -> dict:
    """Stop active goal mode for the agent."""
    await _require_agent_access(agent_id, caller)
    from agent_service_v2.guardian import Guardian
    guardian = Guardian(agent_id=agent_id)
    stopped = await guardian.stop_goal_mode()
    return {"agent_id": agent_id, "stopped": stopped}


@router.get("/agents/{agent_id}/goal-mode/status")
async def goal_mode_status(
    agent_id: int = Depends(_agent_id_from_path), caller: str | None = Depends(get_agent_caller)
) -> dict:
    """Get the latest goal-mode state for the agent."""
    await _require_agent_access(agent_id, caller)
    from agent_service_v2.guardian import Guardian
    guardian = Guardian(agent_id=agent_id)
    status = await guardian.get_goal_status()
    return status or {"agent_id": agent_id, "status": "idle"}


# ── 仓库描述（手填 + AI 识别，挂注册表 mc_git_repos）────────────────────


class RepoDescriptionIn(BaseModel):
    description: str


class RepoGenerateByUrlIn(BaseModel):
    """按 URL 触发 AI 识别（不要求绑定行已存在）。"""
    repo_url: str
    # true（默认）＝智能体识别（预下发 + 派会话 + git.set_repo_description 回写）；
    # false＝旧平台 LLM 链路（远端 README 抓取，公开仓库）。
    use_agent: bool = True


class RepoGenerateRowIn(BaseModel):
    """按绑定行触发 AI 识别。"""
    use_agent: bool = True


async def _repo_row_or_404(agent_id: int, repo_row_id: str):
    """按绑定行 UUID 读行并确认归该 agent；不存在/不归 → 404。"""
    from user_platform.models_environment import AgentGitRepo

    try:
        row = await AgentGitRepo.get_or_none(id=str(repo_row_id or "").strip())
    except Exception:  # noqa: BLE001 — 非法 UUID 形状
        row = None
    if row is None or int(row.agent_id) != int(agent_id):
        raise HTTPException(404, "仓库绑定不存在")
    return row


@router.get("/agents/{agent_id}/git-repos")
async def list_agent_git_repos(
    agent_id: int = Depends(_agent_id_from_path), caller: str | None = Depends(get_agent_caller)
) -> dict:
    """智能体的仓库绑定列表（含注册表简介与状态）：前端描述编辑区轮询用。

    使用面接口：可使用者即可读（描述是对话/派活的一部分）。
    """
    await _require_agent_access(agent_id, caller)
    return {"repos": await _git_configs_for_agent(agent_id)}


@router.put("/agents/{agent_id}/git-repos/{repo_row_id}/description")
async def set_repo_description(
    request: RepoDescriptionIn,
    agent_id: int = Depends(_agent_id_from_path),
    repo_row_id: str = "",
    caller: str | None = Depends(get_agent_caller),
) -> dict:
    """手填仓库描述：写注册表人工描述（manual 状态，AI 永不覆盖）。

    配置面接口：仅创建者与管理员可改。
    """
    await _require_agent_manage(agent_id, caller)
    row = await _repo_row_or_404(agent_id, repo_row_id)
    from user_platform.repo_summary_service import set_manual_description

    repo_id = row.repo_id
    if not repo_id:
        # 绑定行还没挂上注册表（后台挂接尚未跑完）：就地补一次（同步，best-effort）。
        from user_platform.models_environment import AgentGitRepo, find_or_create_repo

        try:
            reg, _ = await find_or_create_repo(row.repo_url)
            repo_id = reg.id
            await AgentGitRepo.filter(id=row.id).update(repo_id=reg.id)
            row.repo_id = reg.id
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(503, f"注册表暂不可用，请稍后再试：{exc}")
    result = await set_manual_description(repo_id, request.description)
    if not result.get("ok"):
        raise HTTPException(400, {"empty_description": "描述不能为空",
                                  "invalid_repo_id": "仓库标识非法",
                                  "repo_not_found": "注册表行不存在"}.get(
                                      result.get("error"), result.get("error") or "写入失败"))
    return {
        "repo_id": str(repo_id),
        "description": result.get("description") or "",
        "description_state": result.get("state") or "manual",
    }


@router.post("/agents/{agent_id}/git-repos/{repo_row_id}/generate-description")
async def generate_repo_description(
    request: RepoGenerateRowIn | None = None,
    agent_id: int = Depends(_agent_id_from_path),
    repo_row_id: str = "",
    caller: str | None = Depends(get_agent_caller),
) -> dict:
    """触发 AI 识别仓库描述：**主链路＝智能体识别**（默认）。

    预下发仓库到该智能体执行环境 → 派识别会话 → 智能体读本地副本后经
    ``git.set_repo_description`` 回写（后台 fire-and-forget，provisioning 可能
    慢）。``use_agent=false`` 才走旧的平台 LLM 链路（远端 README 抓取，公开
    仓库；远端返回登录页 HTML 直接判 failed）。

    立即返回 ``{"status": "generating"}``，前端随后轮询
    ``GET /agents/{id}/git-repos`` 看 description_state 变化。
    """
    agent_row = await _require_agent_manage(agent_id, caller)
    row = await _repo_row_or_404(agent_id, repo_row_id)
    use_agent = bool(request.use_agent) if request is not None else True
    from user_platform.repo_summary_service import (
        expire_stale_generating,
        schedule_repo_summary,
        schedule_via_agent,
    )

    repo_id = row.repo_id
    if not repo_id:
        from user_platform.models_environment import AgentGitRepo, find_or_create_repo

        try:
            reg, _ = await find_or_create_repo(row.repo_url)
            repo_id = reg.id
            await AgentGitRepo.filter(id=row.id).update(repo_id=reg.id)
            row.repo_id = reg.id
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(503, f"注册表暂不可用，请稍后再试：{exc}")
    try:
        await expire_stale_generating()  # 超时 generating 先收口，允许重派
    except Exception:  # noqa: BLE001 — 兜底收口失败不阻塞触发
        pass
    from types import SimpleNamespace

    repo_ref = SimpleNamespace(id=repo_id, repo_url_normalized=row.repo_url)
    if use_agent:
        scheduled = schedule_via_agent(agent_row, repo_ref)
        if not scheduled:
            return {"status": "generating", "scheduled": False, "mode": "agent"}
        return {"status": "generating", "scheduled": True, "mode": "agent"}
    scheduled = schedule_repo_summary(repo_id, force=True)
    if not scheduled:
        # 无事件循环/无 PG 池/同仓库在跑：状态照报，前端轮询自然收敛。
        return {"status": "generating", "scheduled": False, "mode": "platform"}
    return {"status": "generating", "scheduled": True, "mode": "platform"}


@router.post("/agents/{agent_id}/git-repos/generate-description")
async def generate_repo_description_by_url(
    request: "RepoGenerateByUrlIn",
    agent_id: int = Depends(_agent_id_from_path),
    caller: str | None = Depends(get_agent_caller),
) -> dict:
    """按仓库 URL 触发 AI 识别。

    ``use_agent=true``（默认）＝智能体识别：预下发 + 派会话 + ``git.set_repo_
    description`` 回写。**该智能体必须已有同 URL 的仓库绑定**（草稿行未保存
    时先保存仓库配置，否则 400——智能体识别需要绑定行才能预下发与鉴权上报）。

    ``use_agent=false``：旧平台 LLM 链路（远端 README 抓取，公开仓库）。

    立即返回 ``{"status": "generating", "repo_id"}``；前端轮询
    ``GET /agents/{id}/git-repos/description?repo_url=...``（未保存行）
    或现有 ``GET /agents/{id}/git-repos``（已保存行）看状态变化。
    """
    await _require_agent_manage(agent_id, caller)
    repo_url = str(request.repo_url or "").strip()
    if not repo_url:
        raise HTTPException(400, "repo_url 不能为空")
    from user_platform.models_environment import find_or_create_repo
    from user_platform.repo_summary_service import (
        expire_stale_generating,
        schedule_repo_summary,
        schedule_via_agent,
    )

    try:
        reg, _created = await find_or_create_repo(repo_url, trigger_summary=False)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(503, f"注册表暂不可用，请稍后再试：{exc}")
    if request.use_agent:
        # 智能体识别必须有绑定行（预下发按绑定 clone、回写按绑定鉴权）。
        from user_platform.repo_summary_service import find_agent_repo_binding

        if await find_agent_repo_binding(agent_id, repo_url) is None:
            raise HTTPException(
                400, "该智能体还没有绑定这个仓库：请先保存仓库配置再 AI 识别"
            )
        agent_row = await _require_agent_manage(agent_id, caller)
        try:
            await expire_stale_generating()
        except Exception:  # noqa: BLE001
            pass
        from types import SimpleNamespace

        repo_ref = SimpleNamespace(id=reg.id, repo_url_normalized=reg.repo_url_normalized)
        scheduled = schedule_via_agent(agent_row, repo_ref)
        if not scheduled:
            return {"status": "generating", "repo_id": str(reg.id),
                    "scheduled": False, "mode": "agent"}
        return {"status": "generating", "repo_id": str(reg.id),
                "scheduled": True, "mode": "agent"}
    scheduled = schedule_repo_summary(reg.id, force=True)
    if not scheduled:
        # 无事件循环/无 PG 池/同仓库在跑：状态照报，前端轮询自然收敛。
        return {"status": "generating", "repo_id": str(reg.id), "scheduled": False,
                "mode": "platform"}
    return {"status": "generating", "repo_id": str(reg.id), "scheduled": True,
            "mode": "platform"}


@router.get("/agents/{agent_id}/git-repos/description")
async def get_repo_description_by_url(
    agent_id: int = Depends(_agent_id_from_path),
    repo_url: str = Query(""),
    caller: str | None = Depends(get_agent_caller),
) -> dict:
    """按仓库 URL 查询注册表简介（给未保存绑定行的轮询用）。

    归一 URL 后查 ``mc_git_repos``：命中返回 ``{repo_id, description,
    description_state}``；没挂上/不存在返回 404（前端继续按 generating 轮询
    自然收敛）。已保存行继续用现有 ``GET /agents/{id}/git-repos``。
    """
    await _require_agent_manage(agent_id, caller)
    from user_platform.models_environment import GitRepoRegistry, normalize_repo_url

    normalized = normalize_repo_url(repo_url)
    if not normalized:
        raise HTTPException(400, "仓库地址无法归一（空或非 http(s)/git@ 形态）")
    row = await GitRepoRegistry.get_or_none(repo_url_normalized=normalized)
    if row is None:
        raise HTTPException(404, "仓库尚未挂上注册表")
    return {
        "repo_id": str(row.id),
        "description": row.description or "",
        "description_state": row.description_state or "pending",
    }


# autonomous 端点已随 D6 统一智能体收敛移除（autonomous/reflect 后台 worker 下线，
# 无人值守统一走工作流调度）。
# ── 附件资源访问（agent 产出文件的外部访问层）──────────────────────
# show_file 工具产出 attachment_id（工作区文件）或 url（公网）；消息 media part
# 只存 id/url；各端用登录态在这里解析成可下载/预览 URL。鉴权收口在 attachment_store
# .get_for_owner：按 owner_user_id 精确匹配，未认领/非本人/已 purge → 404/410。
# to_public_dict 已带 renewable 字段，不暴露物理路径。

@router.get("/attachments/{attachment_id}")
async def get_attachment_meta_endpoint(
    attachment_id: int, caller: str | None = Depends(get_agent_caller),
) -> dict:
    """附件元信息（不含文件字节）。purged 返回 410；过期仍可读元信息以便续期。"""
    if caller is None:
        raise HTTPException(status_code=403, detail="仅登录用户可访问附件")
    import attachment_store
    row = await attachment_store.get_for_owner(attachment_id, caller, include_purged=True)
    if not row:
        raise HTTPException(status_code=404, detail="附件不存在或无权访问")
    if row.get("status") == "purged":
        raise HTTPException(status_code=410, detail="附件已被清理")
    d = attachment_store.to_public_dict(row)
    d["download_url"] = f"/agent/attachments/{attachment_id}/content"
    d["thumbnail_url"] = f"/agent/attachments/{attachment_id}/thumbnail"
    # 同时签发短时签名 URL，前端/mobile 优先用签名 URL 访问，不再依赖登录态。
    import attachment_signing
    signed_content = attachment_signing.sign_attachment_url(attachment_id, "content")
    signed_thumb = attachment_signing.sign_attachment_url(attachment_id, "thumbnail")
    if signed_content:
        d["content_url"] = signed_content
    if signed_thumb:
        d["thumbnail_url"] = signed_thumb
    return d


@router.get("/attachments/{attachment_id}/content")
async def get_attachment_content_endpoint(
    attachment_id: int,
    caller: str | None = Depends(get_agent_caller),
    exp: int | None = Query(None),
    sig: str | None = Query(None),
):
    """流式返回附件文件内容。图片/PDF/文本 inline 预览，其余下载。

    鉴权优先级：带 ``exp``+``sig`` 且签名校验通过 → 签名 URL 即凭证，免登录态，
    按 id 取行；否则回退到登录态 owner 校验（旧客户端/管理端兼容）。
    """
    import attachment_store
    import attachment_signing
    signed_ok = exp is not None and attachment_signing.verify_attachment_token(attachment_id, "content", int(exp), sig)
    if signed_ok:
        row = await attachment_store.get_active_by_id(attachment_id)
        if not row:
            # 签名有效但附件不存在/已清理：与登录态 404 一致，不暴露归属。
            raise HTTPException(status_code=404, detail="附件不存在或无权访问")
    else:
        if caller is None:
            raise HTTPException(status_code=403, detail="仅登录用户可访问附件")
        row = await attachment_store.get_for_owner(attachment_id, caller)
        if not row:
            raise HTTPException(status_code=404, detail="附件不存在或无权访问")
    status = row.get("status")
    if status == "purged":
        raise HTTPException(status_code=410, detail="附件已被清理")
    if status == "expired":
        raise HTTPException(status_code=410, detail="附件已过期，需续期后访问")
    path = attachment_store.object_path(row)
    if not path:
        raise HTTPException(status_code=410, detail="附件内容不可用（可能已被清理）")
    import os as _os
    if not _os.path.isfile(path):
        raise HTTPException(status_code=410, detail="附件文件不存在")
    mime = row.get("mime_type") or "application/octet-stream"
    name = row.get("name") or f"attachment-{attachment_id}"
    # 媒体安全：SVG 一律强制下载（同源 inline SVG 可执行脚本/引用外部资源）；
    # 声称 image/* 的文件按 magic-byte 校验真实类型，不符则回退 octet-stream
    # + attachment，避免扩展名/MIME 欺骗触发 inline 渲染。
    svg = attachment_store.is_svg_attachment(row, path)
    detected = attachment_store.detect_image_kind(path)
    if svg:
        return FileResponse(
            path,
            media_type="image/svg+xml",
            filename=name,
            content_disposition_type="attachment",  # type: ignore[arg-type]
            headers={
                "X-Content-Type-Options": "nosniff",
                "Cache-Control": "private, max-age=300",
            },
        )
    declared_image = (mime or "").startswith("image/")
    if declared_image and detected and detected != "image/svg+xml":
        mime = detected
    elif declared_image and (not detected or detected == "image/svg+xml"):
        # 声称是图但字节不是 raster：不 inline，按二进制下载。
        mime = "application/octet-stream"
    inline_prefixes = ("image/", "text/", "application/pdf", "application/json")
    disposition = "inline" if any(mime.startswith(p) for p in inline_prefixes) else "attachment"
    headers = {"X-Content-Type-Options": "nosniff"}
    if disposition == "inline" and mime.startswith("image/"):
        headers["Cache-Control"] = "private, max-age=300"
    return FileResponse(
        path,
        media_type=mime,
        filename=name,
        content_disposition_type=disposition,  # type: ignore[arg-type]
        headers=headers,
    )


@router.get("/attachments/{attachment_id}/thumbnail")
async def get_attachment_thumbnail_endpoint(
    attachment_id: int,
    caller: str | None = Depends(get_agent_caller),
    exp: int | None = Query(None),
    sig: str | None = Query(None),
):
    """图片附件缩略：直接回原图 inline（够轻量）；非图片返回 404，前端自然不渲染。

    与 content 端点同：签名 URL 验证通过即放行（免登录态），否则回退 owner 校验。
    缩略图签名与 content 不可互换（域分离 kind 区分）。
    """
    import attachment_store
    import attachment_signing
    signed_ok = exp is not None and attachment_signing.verify_attachment_token(attachment_id, "thumbnail", int(exp), sig)
    if signed_ok:
        row = await attachment_store.get_active_by_id(attachment_id)
        if not row:
            raise HTTPException(status_code=404, detail="附件不存在或无权访问")
    else:
        if caller is None:
            raise HTTPException(status_code=403, detail="仅登录用户可访问附件")
        row = await attachment_store.get_for_owner(attachment_id, caller)
        if not row:
            raise HTTPException(status_code=404, detail="附件不存在或无权访问")
    status = row.get("status")
    if status == "purged":
        raise HTTPException(status_code=410, detail="附件已被清理")
    if status == "expired":
        raise HTTPException(status_code=410, detail="附件已过期，需续期后访问")
    mime = row.get("mime_type") or ""
    if not mime.startswith("image/"):
        raise HTTPException(status_code=404, detail="非图片附件无缩略图")
    path = attachment_store.object_path(row)
    if not path:
        raise HTTPException(status_code=410, detail="附件内容不可用")
    import os as _os
    if not _os.path.isfile(path):
        raise HTTPException(status_code=410, detail="附件文件不存在")
    # SVG 与非 raster 不给缩略 inline：前者同源可执行，后者扩展名/MIME 可能欺骗；
    # 前端 raster-only 预览取不到图时自然回退附件卡，不强行 inline 任何内容。
    if attachment_store.is_svg_attachment(row, path):
        raise HTTPException(status_code=404, detail="非图片附件无缩略图")
    detected = attachment_store.detect_image_kind(path)
    if not detected or detected == "image/svg+xml":
        raise HTTPException(status_code=404, detail="非图片附件无缩略图")
    return FileResponse(
        path,
        media_type=detected,
        content_disposition_type="inline",  # type: ignore[arg-type]
        headers={
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, max-age=300",
        },
    )


@router.post("/attachments/{attachment_id}/renew")
async def renew_attachment_endpoint(
    attachment_id: int, caller: str | None = Depends(get_agent_caller),
) -> dict:
    """续期 +30 天（仅 owner）。purged 返回 410 不可续；active/expired 都可续。"""
    if caller is None:
        raise HTTPException(status_code=403, detail="仅登录用户可续期附件")
    import attachment_store
    # 带 include_purged 取本人附件：purged 也能命中以便返回 410 而非 404。
    owned = await attachment_store.get_for_owner(attachment_id, caller, include_purged=True)
    if not owned:
        raise HTTPException(status_code=404, detail="附件不存在或无权访问")
    if owned.get("status") == "purged":
        raise HTTPException(status_code=410, detail="附件已被清理，无法续期")
    row = await attachment_store.renew(attachment_id, caller)
    if not row:
        # 理论上不会到这（上面已确认 owner 且非 purged），兜底防越权。
        raise HTTPException(status_code=403, detail="无权续期该附件")
    d = attachment_store.to_public_dict(row)
    d["renewable"] = True
    return d
