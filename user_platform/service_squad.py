"""Squad 服务层 —— 落库实现 + leader 路由。

对齐 Multica Squad：一个 squad = 一组 agent + 成员，由 **leader agent** 领头；
把任务 assign 给 squad 时，leader 收到并决定派给谁。

落地点（2026-10-27 A3 批次）：

* CRUD（create/list/get/update/add_member/remove_member）：走 Tortoise（``Squad``
  模型在 ``models_squad``），leader 必在 members 内的硬校验由
  :func:`validate_leader_in_members` 兜底。
* ``assign_to_squad``：起 leader 会话 → 用 ``squad.assign_member`` 能力面方法让
  leader 决定派谁 → 把决策落成任务子项（``assignee_id`` 改成 leader 选中的成员）。
  leader 会话经 **进程内 ASGITransport 直连** agent router 的
  ``/agent/conversations``（prefix=/agent）+ ``/agent/conversations/{id}/messages``，
  失败回环 HTTP（``127.0.0.1:8001``）。调用形态对齐
  ``mcp_runtime/sse_gateway._agent_internal_request`` 的既有同进程回环写法。

依赖纪律
--------
* 不 import ``agent`` / ``taskflow`` / ``task_service``（并发热区）—— 会话派发走
  ASGI 进程内直连，不反向 import。
* ``squad.assign_member`` 能力面方法注册在 ``testing_platform.surface``（A6 领地，
  未挂载前 leader 会话里 leader 拿不到工具；此处先落 ``register_squad_method``
  注册函数，A6 挂载 surface 时调一行即可——见 ``__init__.py`` 的 TODO）。
"""
from __future__ import annotations

import json
import uuid
from typing import Any

from loguru import logger
from tortoise.exceptions import DoesNotExist, IntegrityError

from .models_squad import (
    ADDITIVE_COLUMNS,
    SQUAD_MEMBER_TYPE_AGENT,
    SQUAD_MEMBER_TYPE_MEMBER,
    SQUAD_MEMBER_TYPES,
    Squad,
    normalize_members,
    validate_leader_in_members,
)

__all__ = [
    "SquadError",
    "create",
    "list_squads",
    "get",
    "update",
    "add_member",
    "remove_member",
    "assign_to_squad",
    "to_dict",
]


class SquadError(Exception):
    """Squad 域业务错误（路由层转 400/404/409）。"""


# --------------------------------------------------------------------------
# 内部工具
# --------------------------------------------------------------------------


def _gen_code() -> str:
    """项目内发号占位：随机短码（接业务时换按 project 自增序号，与 work-task 同口径）。"""
    return "SQD-" + uuid.uuid4().hex[:6].upper()


def to_dict(squad: Squad, *, include_members: bool = True) -> dict[str, Any]:
    """``Squad`` ORM 行 → API dict。``members`` 始终归一过 ``normalize_members``。"""
    return {
        "id": str(squad.id),
        "code": squad.code,
        "project_id": str(squad.project_id),
        "name": squad.name,
        "description": squad.description or "",
        "instructions": squad.instructions or "",
        "owner_user_id": str(squad.owner_user_id) if squad.owner_user_id else None,
        "icon": squad.icon or None,
        "leader_agent_id": squad.leader_agent_id,
        "members": normalize_members(squad.members) if include_members else None,
        "member_count": len(normalize_members(squad.members)),
        "enabled": squad.enabled,
        "created_by": str(squad.created_by),
        "created_at": squad.created_at.isoformat() if squad.created_at else None,
        "updated_at": squad.updated_at.isoformat() if squad.updated_at else None,
    }


async def _resolve_agent_row(agent_id: int) -> dict[str, Any] | None:
    """读 ``agents`` 表确认 agent 存在且 enabled（跨表，raw SQL，不引 agents ORM）。"""
    from db import PostgresClient

    if not PostgresClient.pool:
        return None
    async with PostgresClient.pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT id, name, display_name, enabled, main_model FROM agents WHERE id=$1",
            int(agent_id),
        )
    return dict(row) if row else None


async def _ensure_leader_in_members(members: list[dict[str, str]], leader_agent_id: int) -> None:
    """硬校验：leader 必须是 members 里 type=agent 的一员 + agents 行存在且 enabled。

    校验失败的根因都是路由死循环（leader 不在组里 / agent 已禁用），抛 SquadError。
    """
    if not validate_leader_in_members(members, leader_agent_id):
        raise SquadError(f"leader agent#{leader_agent_id} 必须是 members 里 type=agent 的一员")
    agent_row = await _resolve_agent_row(int(leader_agent_id))
    if not agent_row:
        raise SquadError(f"leader agent#{leader_agent_id} 不存在")
    if not agent_row.get("enabled", True):
        raise SquadError(f"leader agent#{leader_agent_id} 已禁用")


# --------------------------------------------------------------------------
# CRUD
# --------------------------------------------------------------------------


async def create(
    *,
    project_id: Any,
    name: str,
    leader_agent_id: int,
    created_by: Any,
    description: str = "",
    instructions: str = "",
    members: list[dict[str, str]] | None = None,
    owner_user_id: Any | None = None,
    icon: str | None = None,
) -> Squad:
    """新建小队。

    leader 校验（``_ensure_leader_in_members``）；members 留空时默认只含 leader。
    """
    name = (name or "").strip()
    if not name:
        raise SquadError("name 不能为空")
    try:
        lid = int(leader_agent_id)
    except (TypeError, ValueError):
        raise SquadError("leader_agent_id 必须是整数")

    members_norm = normalize_members(members) if members else []
    if not members_norm:
        members_norm = [{"type": SQUAD_MEMBER_TYPE_AGENT, "id": str(lid)}]
    await _ensure_leader_in_members(members_norm, lid)

    owner = owner_user_id if owner_user_id is not None else created_by

    for _attempt in range(3):  # code 唯一冲突重试
        code = _gen_code()
        try:
            return await Squad.create(
                code=code,
                project_id=project_id,
                name=name,
                description=description or None,
                instructions=instructions or None,
                icon=(icon or "").strip() or None,
                owner_user_id=owner,
                leader_agent_id=lid,
                members=members_norm,
                enabled=True,
                created_by=created_by,
            )
        except IntegrityError:
            continue
    raise SquadError("发号冲突，重试失败")


async def list_squads(*, project_id: Any, enabled_only: bool = True) -> list[Squad]:
    """列出项目下的小队（``enabled_only`` 时加 ``enabled=True``）。"""
    qs = Squad.filter(project_id=project_id)
    if enabled_only:
        qs = qs.filter(enabled=True)
    return await qs.order_by("-created_at")


async def get(squad_id: Any) -> Squad | None:
    """按 id 取小队（不存在返回 None，路由层转 404）。"""
    try:
        return await Squad.get(id=squad_id)
    except DoesNotExist:
        return None


async def update(
    squad_id: Any,
    *,
    name: str | None = None,
    description: str | None = None,
    instructions: str | None = None,
    leader_agent_id: int | None = None,
    owner_user_id: Any | None = None,
    enabled: bool | None = None,
    icon: str | None = None,
) -> Squad:
    """改小队属性。

    改 ``leader_agent_id`` 时同样校验新 leader 仍在 ``members`` 内 + agents 行可用。
    字段为 None 表示不改；``icon=""`` 显式清空，``icon=None`` 表示不改。
    """
    squad = await get(squad_id)
    if not squad:
        raise SquadError("squad not found")

    patch: dict[str, Any] = {}
    if name is not None:
        name = name.strip()
        if not name:
            raise SquadError("name 不能为空")
        patch["name"] = name
    if description is not None:
        patch["description"] = description or None
    if instructions is not None:
        patch["instructions"] = instructions or None
    if owner_user_id is not None:
        patch["owner_user_id"] = owner_user_id
    if enabled is not None:
        patch["enabled"] = bool(enabled)
    if icon is not None:
        patch["icon"] = icon.strip() or None
    if leader_agent_id is not None:
        try:
            lid = int(leader_agent_id)
        except (TypeError, ValueError):
            raise SquadError("leader_agent_id 必须是整数")
        members_norm = normalize_members(squad.members)
        await _ensure_leader_in_members(members_norm, lid)
        patch["leader_agent_id"] = lid
    if patch:
        await squad.update_from_dict(patch).save()
    return squad


async def add_member(squad_id: Any, *, member_type: str, member_id: str) -> Squad:
    """加一个成员（member 或 agent）到小队；去重；写回 members JSONB。"""
    if member_type not in SQUAD_MEMBER_TYPES:
        raise SquadError(f"member_type 必须是 {SQUAD_MEMBER_TYPES}")
    mid = str(member_id or "").strip()
    if not mid:
        raise SquadError("member_id 不能为空")

    squad = await get(squad_id)
    if not squad:
        raise SquadError("squad not found")

    members = normalize_members(squad.members)
    if any(m["type"] == member_type and m["id"] == mid for m in members):
        return squad  # 已存在，幂等
    if member_type == SQUAD_MEMBER_TYPE_AGENT:
        # 加 agent 成员时顺手探一下 agents 行存在（不强制 enabled，允许把暂停的 agent 挂组备用）
        if not await _resolve_agent_row(int(mid)):
            raise SquadError(f"agent#{mid} 不存在")
    members.append({"type": member_type, "id": mid})
    squad.members = members
    await squad.save(update_fields=["members", "updated_at"])
    return squad


async def remove_member(squad_id: Any, *, member_type: str, member_id: str) -> Squad:
    """从小队移除一个成员。

    **不许移除 leader 本身** —— 先换 leader 或直接禁用/删 squad。这是路由死循环
    的另一根因（leader 不在组里就派不出）。
    """
    if member_type not in SQUAD_MEMBER_TYPES:
        raise SquadError(f"member_type 必须是 {SQUAD_MEMBER_TYPES}")
    mid = str(member_id or "").strip()

    squad = await get(squad_id)
    if not squad:
        raise SquadError("squad not found")

    if member_type == SQUAD_MEMBER_TYPE_AGENT:
        try:
            if int(mid) == int(squad.leader_agent_id):
                raise SquadError("不能移除 leader 本身（先换 leader 或禁用小队）")
        except (TypeError, ValueError):
            pass

    members = normalize_members(squad.members)
    remaining = [m for m in members if not (m["type"] == member_type and m["id"] == mid)]
    if len(remaining) == len(members):
        return squad  # 不存在，幂等
    squad.members = remaining
    await squad.save(update_fields=["members", "updated_at"])
    return squad


# --------------------------------------------------------------------------
# leader 路由（assign_to_squad）
# --------------------------------------------------------------------------


async def _dispatch_to_leader(
    *,
    leader_agent_id: int,
    system_prompt: str,
    user_message: str,
    caller_user_id: Any,
    title: str,
) -> dict[str, Any]:
    """起一轮 leader 会话：建会话 + 发首条消息（进程内 ASGITransport 直连 agent router）。

    失败回环 HTTP（``127.0.0.1:8001``）。调用形态对齐
    ``mcp_runtime/sse_gateway._agent_internal_request``。返回 ``{conv_id, run_started}``。
    """
    import httpx
    from fastapi.applications import FastAPI  # type: ignore

    base_url = "http://internal"
    create_path = "/agent/conversations"
    msg_path_tpl = "/agent/conversations/{conv_id}/messages"
    headers: dict[str, str] = {"Content-Type": "application/json"}
    if caller_user_id is not None:
        # agent/api.get_agent_caller 从 Authorization 头取 caller；用户态走 Bearer uid。
        headers["Authorization"] = f"Bearer {caller_user_id}"
    create_body = {
        "title": title,
        "agent_id": int(leader_agent_id),
        "system_prompt": system_prompt,
        "context": "squad_leader",
    }

    app_obj: Any | None = None
    try:
        from main import app as app_obj  # 同进程 FastAPI 实例
    except Exception:  # noqa: BLE001
        app_obj = None

    async def _asgi_call(method: str, path: str, body: dict) -> tuple[int, Any]:
        transport = httpx.ASGITransport(app=app_obj) if app_obj is not None else None
        if transport is not None:
            async with httpx.AsyncClient(transport=transport, base_url=base_url, timeout=30) as client:
                r = await client.request(method, path, headers=headers, json=body)
                try:
                    return r.status_code, r.json()
                except Exception:  # noqa: BLE001
                    return r.status_code, None
        # 回环 HTTP 兜底
        import aiohttp
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as session:
            async with session.request(
                method, f"http://127.0.0.1:8001{path}", headers=headers, json=body
            ) as r:
                try:
                    return r.status, await r.json()
                except Exception:  # noqa: BLE001
                    return r.status, None

    if app_obj is None and not isinstance(app_obj, FastAPI):
        logger.debug("[squad] main.app 未取到，leader 派发走回环 HTTP")

    status, conv = await _asgi_call("POST", create_path, create_body)
    if status != 200 or not isinstance(conv, dict) or "id" not in conv:
        raise SquadError(f"建 leader 会话失败: status={status} body={conv}")
    conv_id = conv["id"]

    msg_body = {"content": user_message, "mode": "interact"}
    status2, msg_resp = await _asgi_call("POST", msg_path_tpl.format(conv_id=conv_id), msg_body)
    # send_message 成功返回 200；409 = 已有运行中任务（leader 上轮没跑完）
    if status2 not in (200, 409):
        raise SquadError(f"leader 首条消息发送失败: status={status2} body={msg_resp}")

    return {"conv_id": conv_id, "run_started": status2 == 200}


async def assign_to_squad(
    *, squad_id: Any, task_id: Any, requester_id: Any, task_brief: str | None = None
) -> dict[str, Any]:
    """把任务派给小队 —— **leader agent 醒来做路由**（Multica 语义核心）。

    流程：
    1. 取 squad，校验 enabled + leader 在 members 内 + agents 行可用。
    2. 用 squad.instructions 拼成 leader 的 system_prompt；task 的简报 + 成员清单
       作为首条 user 消息。leader 用 ``squad.assign_member`` 能力面方法决定派谁。
    3. 起 leader 会话（``_dispatch_to_leader``）。
    4. leader 的决策回写任务的 assignee（任务层 Issue 落地前——A2 域——此处只回
       dict，不直接改 ``mc_work_task``，留 ``update_task_assignee`` 回调 seam）。
    5. 返回 ``{routed_to, run_id, leader_conv_id, reason}``。

    leader 派不出（无人可派）由 leader 自己在会话里说明，超时回退 owner 是 D12
    收件箱联动（未落地，留 TODO）。
    """
    squad = await get(squad_id)
    if not squad:
        raise SquadError("squad not found")
    if not squad.enabled:
        raise SquadError("squad 已禁用")

    members = normalize_members(squad.members)
    await _ensure_leader_in_members(members, int(squad.leader_agent_id))

    # 拼 leader 的 brief
    sys_prompt = (squad.instructions or "").strip()
    if not sys_prompt:
        sys_prompt = (
            "你是小队的 leader。收到一个任务，根据成员清单决定派给谁（或自己接）。"
            "用 squad.assign_member(task_id, member_type, member_id) 工具落决策。"
        )
    member_lines = "\n".join(f"- [{m['type']}] {m['id']}" for m in members)
    brief = (
        f"任务 #{task_id} 待派发。\n\n"
        f"任务简报：{task_brief or '（未提供）'}\n\n"
        f"小队成员（leader 是 agent#{squad.leader_agent_id}）：\n{member_lines}\n\n"
        "请决定派给谁，调用 squad.assign_member 落决策。"
    )

    dispatch = await _dispatch_to_leader(
        leader_agent_id=int(squad.leader_agent_id),
        system_prompt=sys_prompt,
        user_message=brief,
        caller_user_id=requester_id,
        title=f"Squad 路由 #{task_id}",
    )

    return {
        "squad_id": str(squad.id),
        "task_id": str(task_id),
        "leader_agent_id": squad.leader_agent_id,
        "leader_conv_id": dispatch["conv_id"],
        "run_started": dispatch["run_started"],
        "routed_to": None,  # leader 在会话里调 squad.assign_member 后由该工具回写（见 register_squad_method）
        "reason": "leader 会话已起，等待其调用 squad.assign_member",
        "inbox_notify_todo": "D12 收件箱未落地：leader 决策通知进成员收件箱待实现",
    }


# --------------------------------------------------------------------------
# squad.assign_member 能力面方法注册（leader 在会话里调它落决策）
# --------------------------------------------------------------------------


def register_squad_method() -> None:
    """注册 ``squad.assign_member`` 能力面方法（leader 用它落「派给谁」的决策）。

    注册机制同 ``kb/methods.py`` 的 ``@register_method``——HTTP + MCP 双通道。
    **A6 在 ``testing_platform.surface.__init__`` 挂载时调一行本函数即可**，未挂载
    前 leader 会话里看不到该工具（leader 仍可在文本里说出决策，但落不了库）。

    工具签名：
        squad.assign_member(task_id: str, member_type: "member"|"agent", member_id: str)
    效果：把 ``mc_work_task.assignee_type/assignee_id`` 改成 leader 选的成员。
    任务层 service（A2）的 ``update_assignee`` 接口落地前，本工具只记日志 + 返回 ok。
    """
    try:
        from testing_platform.surface.methods import register_method
    except Exception as exc:  # noqa: BLE001
        logger.debug("[squad] surface 未就绪，squad.assign_member 暂不注册: {}", exc)
        return

    @register_method(
        "squad.assign_member",
        kind="write",
        description="小队 leader 落「派给谁」的决策：把任务的 assignee 改成选中的成员。",
        params_schema={
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "description": "待派发的任务 id"},
                "member_type": {"type": "string", "enum": list(SQUAD_MEMBER_TYPES)},
                "member_id": {"type": "string", "description": "成员 id（agent=int id str；member=用户 UUID）"},
                "reason": {"type": "string", "description": "leader 的决策理由（可选）"},
            },
            "required": ["task_id", "member_type", "member_id"],
        },
        returns_schema={"type": "object"},
    )
    async def _squad_assign_member(params: dict[str, Any]) -> dict[str, Any]:
        task_id = str(params.get("task_id") or "")
        member_type = str(params.get("member_type") or "").strip().lower()
        member_id = str(params.get("member_id") or "").strip()
        reason = str(params.get("reason") or "")
        if member_type not in SQUAD_MEMBER_TYPES or not task_id or not member_id:
            return {"ok": False, "error": "invalid params"}

        # TODO(A2 接口): 调 service_work_task.update_assignee(task_id, member_type, member_id)
        # 任务层 update_assignee 落地前，只记日志 + 返回 ok（决策已记，但任务行未改）。
        logger.info(
            "[squad.assign_member] leader 决策：task={} → {}#{}（reason={!r}）—— 任务层 update_assignee 未接，仅记日志",
            task_id, member_type, member_id, reason,
        )
        return {"ok": True, "task_id": task_id, "member_type": member_type, "member_id": member_id, "reason": reason}
