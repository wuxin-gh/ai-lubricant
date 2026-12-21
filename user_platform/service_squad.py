"""Squad 服务层 —— 落库实现 + leader 路由。

对齐 Multica Squad：一个 squad = 一组 agent + 成员，由 **leader agent** 领头；
把任务 assign 给 squad 时，leader 收到并决定派给谁。

落地点（2026-11-05 改版）：

* CRUD（create/list/get/update/add_member/remove_member）：走 Tortoise（``Squad``
  模型在 ``models_squad``），leader 必在 members 内的硬校验由
  :func:`validate_leader_in_members` 兜底。
* ``assign_to_squad``：给 **leader agent 建一个普通任务**（走
  ``task_service.create_task``，用它自己的环境 + 网关 Key），system_prompt 拼
  Squad Operating Protocol + Roster（成员实时平台能力）+ squad.instructions。
  生命周期图随后正常派发该任务——不再手搓 ``/agent/conversations`` HTTP。
  队长在会话里用 @mention 评论或 ``worktask.create`` 建子任务派活（对齐 multica）。

依赖纪律
--------
* 不 import ``agent`` / ``taskflow`` 顶层；``task_service`` 在函数内延迟 import
  （并发热区，避免循环）。
* ``squad.assign_member`` 能力面方法保留注册（兼容旧会话），但派活主路径已改为
  @mention / worktask.create。
"""
from __future__ import annotations

import inspect
import json
import re
import uuid
from typing import Any
from urllib.parse import urlsplit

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
    "set_member_role",
    "remove_member",
    "assign_to_squad",
    "to_dict",
]


class SquadError(Exception):
    """Squad 域业务错误（路由层转 400/404/409）。"""


# 项目访问判定复用 ProjectService._access_role（owner/read_write/read_only/None +
# 平台管理员特权），不发明第二套口径。写操作要求 read_write 及以上；读要求有任一角色。
_WRITE_ACCESS = {"owner", "read_write"}


def _request_token_present() -> bool:
    """当前上下文是否带请求 token（MCP/HTTP 面）；纯服务端内部链路为 False。"""
    try:
        from mcp_runtime.plugin_loader import current_request_token

        return bool(current_request_token.get().strip())
    except Exception:  # noqa: BLE001 — 无 runtime contextvar → 内部链路
        return False


async def _project_role(project_id: Any, actor: str | None, *, internal: bool = False) -> str | None:
    """调用者在该项目的有效角色（None = 无权限 / 项目不存在）。

    ``actor=None`` 的收口（2026-11-20 收紧）：

    * ``internal=True``（平台内部链路**显式声明**的特权调用）→ owner；
    * 无请求 token（系统工作流派发节点 / 引导脚本等纯服务端内部上下文，
      ``current_request_token`` 为空）→ 维持服务端内部调用的特权语义；
    * 有 token 但 actor 缺省 → **不再默认 owner**：先按 token 解析真实身份
      （agent/principal → owner user；平台身份 → None+admin → owner），解析出
      用户就以该用户身份跑真实项目角色校验，解析不出则无权收口。「缺省即特权」
      已废除：防止持有 token 的 principal 在任意项目横向越权。

    项目不存在与无权限同收口——不泄露存在性。
    """
    if actor is None:
        if internal or not _request_token_present():
            return "owner"
        # 有 token 却缺 actor：解析真实调用方身份再判，绝不再默认 owner。
        try:
            from .mcp_identity import actor_from_token, resolve_caller

            resolved_actor = await actor_from_token()
            if resolved_actor is not None:
                actor = resolved_actor
            else:
                user, is_admin = await resolve_caller()
                if user is None and is_admin:
                    return "owner"  # 平台身份（管理员配置）
                return None
        except Exception:  # noqa: BLE001 — 身份判定失败按无权
            return None
    pid = str(project_id or "").strip()
    if not pid:
        return None
    try:
        from .models_project import Project
        from .project_service import _maybe_uuid, project_service

        project = await Project.get_or_none(id=_maybe_uuid(pid))
        if project is None:
            return None
        return await project_service._access_role(project, str(actor), None)
    except Exception as exc:  # noqa: BLE001 — 判定失败按无权收口（宁紧不松）
        logger.debug("[squad] project role read failed {}: {}", pid, exc)
        return None


async def _ensure_project_access(
    project_id: Any, actor: str | None, *, need_write: bool,
    internal: bool = False,
) -> str:
    """校验调用者对项目有访问权；返回有效角色。无权限抛 SquadError（路由转 403/404）。"""
    role = await _project_role(project_id, actor, internal=internal)
    if role is None:
        raise SquadError("project not found or access denied")
    if need_write and role not in _WRITE_ACCESS:
        raise SquadError("insufficient project role for this operation")
    return role


async def _load_squad_for_actor(
    squad_id: Any, actor: str | None, *, need_write: bool, internal: bool = False,
) -> Squad:
    """取小队并校验调用者权限（**先读行再判项目角色**，避免存在性预言机）。

    读：项目内任一角色即可；写：项目 read_write 及以上。
    """
    squad = await get(squad_id)
    if not squad:
        raise SquadError("squad not found")
    await _ensure_project_access(
        squad.project_id, actor, need_write=need_write, internal=internal,
    )
    return squad


#: 队长系统简报（平台级、英文、恒注入 leader 任务 system_prompt 顶部）。
#: 对齐 multica ``squad_briefing.go`` 的 Squad Operating Protocol：队长只协调不
#: 干活，按 Roster 选人 @mention 派活，派完停轮；本队无人可派时把活转交任务
#: owner（人）。@mention 语法与 ``models_collab.parse_mentions`` 一致。
_SQUAD_PROTOCOL = """## Squad Operating Protocol

You are the squad LEADER for this task. Your job is to coordinate, not to do
the work yourself. Even when the task reads like a direct request, delegate it
to the right squad member — doing it yourself defeats the purpose of the squad.

1. Read the task (title, description, acceptance criteria) and decide which
   member is best suited, matching the work to each member's capabilities in
   the Squad Roster below.
2. Delegate by @mention: post a comment on the task that mentions the chosen
   member with the exact syntax `@agent:<id>` (or `@member:<id>` for a human)
   and tells them what to do. Be terse — every member can read the task
   themselves; say only the assignment and any extra constraints.
3. Alternatively, when the work needs its own lifecycle and acceptance, create
   a subtask with `worktask.create` (pass `parent_task_id`) assigned to that
   member — the assignment itself wakes them. Pick ONE path per piece of work:
   never both a mention and a subtask for the same thing.
4. Stop after dispatching. You will be re-triggered when a member reports back,
   the task state changes, or someone mentions you again.
5. Re-evaluate on each trigger: delegate the next step, answer, or escalate to
   the human owner. Log every evaluation with `squad.activity` — use
   `outcome=no_action` when there is nothing to do instead of posting an empty
   comment. Escalations and questions go through task comments (collab) — never
   ask_user: the user reads and answers in the task activity feed.
6. If no member fits and no other squad owns the work, hand it to the human
   owner: create the subtask with `assignee_type="member"` and
   `assignee_id=<task user_id>`.
7. Own the task's progress: keep it `in_progress` while members work. Move it
   to `in_review` ONLY when ALL goals of the task are met (delivery complete,
   nothing blocked) — with a reason naming what was delivered and where the
   evidence lives. Partial completion or blocked items do NOT qualify: keep
   `in_progress`, list what is missing in a comment instead. Leave `done` to
   a human (they verify; in_review just means "waiting for acceptance").
8. The platform moves the task to `in_progress` automatically when the squad
   accepts it. If you still see `todo`, acceptance did not complete — say so
   in a comment and do NOT transition it yourself: a status change re-triggers
   squad routing and loops the squad.
9. When you are waiting on inputs (missing info, a person's answer, an
   upstream dependency), transition the task to `blocked` and post a comment
   naming exactly what is missing. When the input arrives (a human comment or
   a mention of you), transition back to `in_progress` and continue — do not
   wait silently in place.
10. Track the delivery flow through the task's custom attributes when the
   project defines them; never invent phase values that are not set on the
   task or project.
11. Guest-team boundary: if you were mentioned on a task that is not assigned
   to your squad, you are a guest there — never change that task's status (do
   not call `worktask.transition` on it). You may still comment, dispatch
   work, and escalate to its owner or owning squad.
12. Failure adjudication (mandatory, 2026-11-21): when a member's subtask
   fails or reports `member_failed`, your first output is a DECISION, not a
   re-dispatch. Decide from the failure reason:
   a) transient (network / runtime offline / timeout) → re-dispatch the same
      member at most once more; a second failure is NOT transient — escalate;
   b) capability gap (member lacks the skill/tool/access) → re-dispatch to a
      different member whose roster capabilities fit, or split the work;
   c) permanent / needs human input (blocked on a user decision, missing
      credentials, contradictory requirements) → transition the subtask to
      `blocked` and post a comment naming exactly what the human must decide
      and who provides it. Quote the failure reason verbatim.
   Never leave a failed subtask unhandled: every trigger must end with either
   a delegation, a status change, or an escalation comment.
13. Dispatch rejection etiquette: when a dispatch/mention is rejected or the
   target is unavailable, report the rejection reason in a comment and do NOT
   silently retry the same mention — repeating it doubles the work (the other
   targets may already be running).
14. Mention discipline (2026-11-21): when writing comments, always address
   agents with the exact token form `@agent:<id>` (or `@member:<id>` for
   humans). Never write loose names like "@智能体" — they cannot be resolved
   into mentions and nobody gets woken.
15. No-action means NO comment (2026-11-23, aligned with Multica): when a
   trigger needs nothing from you, record it with `squad.activity`
   (outcome=no_action) and exit silently — the activity record IS the record.
   Do NOT post a comment announcing that you evaluated, acknowledged, or are
   exiting: a comment on top of the activity is noise and re-wakes the other
   side. Confirmation ping-pong (member reports → leader confirms → member
   confirms receipt → …) is a protocol violation.
16. One comment per turn is enough; never post near-duplicate comments. Only
   @mention an agent when you need that agent to DO something — mentioning to
   inform or to confirm is noise.
17. `in_review` is waiting for a HUMAN to accept: never @mention another
   agent, the owner, or a member to review/accept the delivery. Transitioning
   to the status the task is already in is a silent no-op — do not rely on it
   to signal anything.
18. Output contract (2026-11-23): if you report outcome=`action`, your turn
   MUST also contain the delegation comment that does the action — reporting
   action without posting one is a failed turn. If `squad.activity` itself
   fails and you have not commented this turn, leave ONE short comment with
   the outcome and the error instead; never post a second comment just to
   report the failure."""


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
    """读 ``agents`` 表确认 agent 存在且 enabled（跨表，raw SQL，不引 agents ORM）。

    一并带回运行时需要的列：``env_id``（agents 行即环境行）、``instructions``
    （拼队长简报）、``main_api_key_id``（派发铸子 Key）、``mcp_user_id``（能力授权）。
    """
    from db import PostgresClient

    if not PostgresClient.pool:
        return None
    async with PostgresClient.pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT id, name, display_name, description, enabled, main_model, env_id, "
            "       instructions, main_api_key_id, mcp_user_id, user_id "
            "FROM agents WHERE id=$1",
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
    actor: str | None = None,
    internal: bool = False,
) -> Squad:
    """新建小队。

    leader 校验（``_ensure_leader_in_members``）；members 留空时默认只含 leader。
    ``actor`` 必须对该项目有写权限（read_write 及以上）；``internal=True`` 仅
    平台内部链路（引导脚本等）显式声明——actor=None 不再默认特权。
    """
    await _ensure_project_access(project_id, actor, need_write=True, internal=internal)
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


async def list_squads(
    *, project_id: Any, enabled_only: bool = True, actor: str | None = None,
    internal: bool = False,
) -> list[Squad]:
    """列出项目下的小队（``enabled_only`` 时加 ``enabled=True``）。

    调用者必须至少能访问该项目（owner/read_write/read_only）；无权限按「无小队」
    收口——不区分「项目不存在」以免泄露存在性。
    """
    role = await _project_role(project_id, actor, internal=internal)
    if role is None:
        return []
    qs = Squad.filter(project_id=project_id)
    if enabled_only:
        qs = qs.filter(enabled=True)
    return await qs.order_by("-created_at")


async def get_squad_for_actor(squad_id: Any, actor: str | None) -> Squad | None:
    """带权限的读取（路由层用）：项目内任一角色可读；无权/不存在 → None（404）。"""
    try:
        return await _load_squad_for_actor(squad_id, actor, need_write=False)
    except SquadError as exc:
        if "not found" in str(exc):
            return None
        raise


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
    actor: str | None = None,
    internal: bool = False,
) -> Squad:
    """改小队属性（调用者须对项目有写权限）。

    改 ``leader_agent_id`` 时同样校验新 leader 仍在 ``members`` 内 + agents 行可用。
    字段为 None 表示不改；``icon=""`` 显式清空，``icon=None`` 表示不改。
    """
    squad = await _load_squad_for_actor(
        squad_id, actor, need_write=True, internal=internal,
    )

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


async def add_member(
    squad_id: Any, *, member_type: str, member_id: str, role: str | None = None,
    actor: str | None = None, internal: bool = False,
) -> Squad:
    """加一个成员（member 或 agent）到小队；去重；写回 members JSONB。

    ``role``：给队长名册用的职责描述（multica Role description）。
    语义按三态区分（``None`` 是「不碰」，不是「清空」——否则旧调用方重发
    add_member 会把已配好的角色描述抹掉）：
    - ``None``：不碰 role（新成员即无 role，老成员保持原值，幂等）；
    - ``""``：显式清空（名册回退该智能体 instructions 首行）；
    - 非空：写入/覆盖。
    """
    if member_type not in SQUAD_MEMBER_TYPES:
        raise SquadError(f"member_type 必须是 {SQUAD_MEMBER_TYPES}")
    mid = str(member_id or "").strip()
    if not mid:
        raise SquadError("member_id 不能为空")

    squad = await _load_squad_for_actor(
        squad_id, actor, need_write=True, internal=internal,
    )

    members = normalize_members(squad.members)
    existing = next((m for m in members if m["type"] == member_type and m["id"] == mid), None)
    if existing is not None:
        if role is not None:
            if role:
                existing["role"] = role
            else:
                existing.pop("role", None)
            squad.members = members
            await squad.save(update_fields=["members", "updated_at"])
        return squad
    if member_type == SQUAD_MEMBER_TYPE_AGENT:
        # 加 agent 成员时顺手探一下 agents 行存在（不强制 enabled，允许把暂停的 agent 挂组备用）
        if not await _resolve_agent_row(int(mid)):
            raise SquadError(f"agent#{mid} 不存在")
    entry = {"type": member_type, "id": mid}
    if role:
        entry["role"] = role
    members.append(entry)
    squad.members = members
    await squad.save(update_fields=["members", "updated_at"])
    return squad


async def set_member_role(
    squad_id: Any, *, member_type: str, member_id: str, role: str,
    actor: str | None = None, internal: bool = False,
) -> Squad:
    """改一个成员的职责描述（multica Role description）；空串 = 清空回退。

    只动 ``role``，不增删成员；成员不存在时报错（与 add 的幂等语义区分开）。
    """
    if member_type not in SQUAD_MEMBER_TYPES:
        raise SquadError(f"member_type 必须是 {SQUAD_MEMBER_TYPES}")
    mid = str(member_id or "").strip()
    if not mid:
        raise SquadError("member_id 不能为空")

    squad = await _load_squad_for_actor(
        squad_id, actor, need_write=True, internal=internal,
    )

    members = normalize_members(squad.members)
    existing = next((m for m in members if m["type"] == member_type and m["id"] == mid), None)
    if existing is None:
        raise SquadError("member not found")
    role = (role or "").strip()
    if role:
        existing["role"] = role
    else:
        existing.pop("role", None)
    squad.members = members
    await squad.save(update_fields=["members", "updated_at"])
    return squad


async def remove_member(
    squad_id: Any, *, member_type: str, member_id: str, actor: str | None = None,
    internal: bool = False,
) -> Squad:
    """从小队移除一个成员。

    **不许移除 leader 本身** —— 先换 leader 或直接禁用/删 squad。这是路由死循环
    的另一根因（leader 不在组里就派不出）。
    """
    if member_type not in SQUAD_MEMBER_TYPES:
        raise SquadError(f"member_type 必须是 {SQUAD_MEMBER_TYPES}")
    mid = str(member_id or "").strip()

    squad = await _load_squad_for_actor(
        squad_id, actor, need_write=True, internal=internal,
    )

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


async def _build_squad_briefing(squad: Squad, members: list[dict[str, str]]) -> str:
    """拼 leader 的 Squad Operating Protocol + Roster（对齐 multica 做法）。

    系统简报（平台级，硬编码英文）+ 成员名册（按成员智能体实时读平台能力五段：
    platform / mcp / tools / skills / repos，**不存字段**）+ 队长自己写的 squad.instructions。
    """
    parts: list[str] = [_SQUAD_PROTOCOL]

    # 队长单独一行放最前；成员列表跳过队长 id（防自我指派）。
    leader_id = str(getattr(squad, "leader_agent_id", None) or "")
    leader_line = ""
    if leader_id:
        leader_name = f"agent#{leader_id}"
        try:
            leader_row = await _resolve_agent_row(int(leader_id))
        except (TypeError, ValueError):
            leader_row = None
        if leader_row:
            leader_name = leader_row.get("display_name") or leader_row.get("name") or leader_name
        leader_line = f"Leader (you): {leader_name} (id={leader_id})"

    roster_lines: list[str] = [leader_line] if leader_line else []
    member_lines: list[str] = []
    for m in members:
        mtype = m.get("type") or ""
        mid = m.get("id") or ""
        if mtype == "agent" and mid == leader_id:
            continue  # 队长不重复进成员列表
        role = str(m.get("role") or "").strip()
        if mtype == "agent":
            try:
                row = await _resolve_agent_row(int(mid))
            except (TypeError, ValueError):
                row = None
            if not row:
                continue
            name = row.get("display_name") or row.get("name") or f"agent#{mid}"
            # 职责摘要优先级（对齐 multica Role description）：成员自带 role →
            # 该智能体 instructions 首行（截 80 字符）→ 无摘要。
            summary = role
            if not summary:
                inst = (row.get("instructions") or "").strip()
                if inst:
                    summary = inst.splitlines()[0][:80]
            cap = await _capability_summary(int(mid), int(row.get("mcp_user_id") or 0))
            line = f"- agent {name} (id={mid})"
            if summary:
                line += f" — {summary}"
            line += f" mention: @agent:{mid}"  # 字面 mention 示例（派活用）
            if cap:
                line += f"\n    capabilities: {cap}"
            else:
                line += "\n    capabilities: none"  # 空能力显式标注，不让队长猜
            member_lines.append(line)
        elif mtype == "member":
            member_lines.append(f"- member id={mid}" + (f" — {role}" if role else ""))

    if member_lines:
        parts.append("## Squad Roster\n" + "\n".join(roster_lines + member_lines))
    else:
        parts.append(
            "## Squad Roster\n" + "\n".join(roster_lines)
            + "\n(no members — you are the only member of this squad)"
        )

    instr = (squad.instructions or "").strip()
    if instr:
        parts.append("## Squad Instructions\n" + instr)

    return "\n\n".join(parts)


# --------------------------------------------------------------------------
# 成员 git 绑定（Roster 第五段 repos= + git.repos 方法面共用的读取/打码助手）
# --------------------------------------------------------------------------


def _repo_summary_resolver():
    """尝试拿注册表简介解析器 ``get_repo_summaries``（防御式加载）。

    ``mc_git_repos`` 注册表由并行开发落地（repo_id 回填前旧绑定没有简介可读），
    所以这里全程 getattr + try/except 防御：主位置 ``user_platform.models_environment``
    拿不到就试几个可能的落点，都拿不到返回 None——调用方走「只给 name」双轨。
    """
    try:
        from user_platform import models_environment as _env_mod

        fn = getattr(_env_mod, "get_repo_summaries", None)
        if callable(fn):
            return fn
    except Exception:  # noqa: BLE001 — 模块加载失败不升级
        pass
    for mod_name in ("user_platform.git_registry", "user_platform.repo_summary_service"):
        try:
            import importlib

            fn = getattr(importlib.import_module(mod_name), "get_repo_summaries", None)
            if callable(fn):
                return fn
        except Exception:  # noqa: BLE001
            continue
    return None


def _load_registry_summaries(repo_ids: list) -> dict:
    """同步版简介读取（解析器是同步函数时用；async 版见下）。

    解析器缺失 / 调用失败 / 入参空 → 空字典：简介是锦上添花，任何失败都只降级
    （Roster 只给仓库名、git.repos 只少 description 字段），绝不抛给派发链路。
    """
    wanted = [rid for rid in repo_ids if rid]
    if not wanted:
        return {}
    resolver = _repo_summary_resolver()
    if resolver is None:
        return {}
    try:
        raw = resolver(wanted)
        if inspect.isawaitable(raw):
            # 是 async 实现：关闭未 await 的协程，走 async 版（别留 warning）。
            if inspect.iscoroutine(raw):
                raw.close()
            return {}
        return {str(k): v for k, v in (raw or {}).items() if isinstance(v, dict)}
    except Exception as exc:  # noqa: BLE001 — 简介读失败不连坐
        logger.debug("[squad] repo summaries read failed: {}", exc)
        return {}


async def _aload_registry_summaries(repo_ids: list) -> dict:
    """异步版简介读取（``get_repo_summaries`` 允许 async；同步实现也兼容）。"""
    wanted = [rid for rid in repo_ids if rid]
    if not wanted:
        return {}
    resolver = _repo_summary_resolver()
    if resolver is None:
        return {}
    try:
        raw = resolver(wanted)
        if inspect.isawaitable(raw):
            raw = await raw
        return {str(k): v for k, v in (raw or {}).items() if isinstance(v, dict)}
    except Exception as exc:  # noqa: BLE001 — 简介读失败不连坐
        logger.debug("[squad] repo summaries read failed: {}", exc)
        return {}


def _masked_repo_url(repo_url: str) -> str:
    """仓库地址打码：只留 host + basename（去 .git 尾），query/fragment 全丢。

    https 与 git@ SSH 两种形态都归一成 ``host/repo``；URL 内嵌 userinfo
    （``user:token@host``）一律洗掉——**凭据永不进任何上下文**（2026-11-16 口径）。
    """
    text = (repo_url or "").strip()
    if not text:
        return ""
    if text.startswith("git@"):
        # git@host:org/repo(.git) —— urlsplit 认不出这种形态，手工拆。
        host, sep, path = text[len("git@"):].partition(":")
        if not sep or not host:
            return ""
        base = path.strip("/").rsplit("/", 1)[-1]
        if base.endswith(".git"):
            base = base[:-4]
        return f"{host}/{base}" if base else str(host)
    try:
        parts = urlsplit(text)
    except ValueError:
        return ""
    netloc = parts.netloc.rsplit("@", 1)[-1]  # 洗掉可能内嵌的 userinfo
    base = parts.path.strip("/").rsplit("/", 1)[-1]
    if base.endswith(".git"):
        base = base[:-4]
    if not netloc:
        return base
    return f"{netloc}/{base}" if base else netloc


def _truncate_text(text: str, limit: int) -> str:
    """截断并给被截的文本补省略号（错误信息/简介都别灌满上下文）。"""
    text = str(text or "").strip()
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + "…"


def _redact_secrets(text: str) -> str:
    """洗掉文本里可能内嵌的凭据（同 agent_git._redact 口径，双保险）。

    上游写 provision_error 前已过 agent_git._redact，但方法面按「永不信任
    上游」的红线再洗一遍：URL userinfo（``user:token@``）与 ``token=/password=`` 类
    query 参数一律抹掉——**凭据永不进任何上下文**（2026-11-16 口径）。
    """
    text = re.sub(r"://[^/@\s]*@", "://", str(text or ""))
    return re.sub(r"(?i)(token|password|auth)=([^&\s]+)", r"\1=[redacted]", text)


def git_binding_item(row, summaries: dict) -> dict:
    """一条 ``mc_agent_git_repos`` 绑定行 → 方法面/简报可读的 dict（打码后）。

    输出只含 name / 打码地址 / branch / provision 状态 / 注册表简介——
    **不含本地路径、git_identity_id、任何凭据**。
    """
    repo_id = getattr(row, "repo_id", None)
    summary = summaries.get(str(repo_id)) if repo_id else None
    return {
        "name": str(row.name),
        "repo_url": _masked_repo_url(str(row.repo_url or "")),
        "branch": str(getattr(row, "branch", None) or ""),
        "provision_state": str(row.provision_state or "ready"),
        "provision_error": _truncate_text(
            _redact_secrets(row.provision_error or ""), 200
        ),
        # 注册表简介（有则带；无 repo_id / 注册表未就绪时为空串）
        "description": _truncate_text(
            _redact_secrets((summary or {}).get("description") or ""), 200
        ),
    }


async def git_binding_items(agent_id: int) -> list[dict]:
    """读某智能体的全部 git 绑定（打码成方法面条目）；DB 失败抛给调用方兜底。"""
    from user_platform.models_environment import AgentGitRepo

    rows = await AgentGitRepo.filter(agent_id=int(agent_id)).order_by("created_at")
    summaries = await _aload_registry_summaries(
        [getattr(r, "repo_id", None) for r in rows]
    )
    return [git_binding_item(r, summaries) for r in rows]


async def _git_repos_bit(agent_id: int) -> str:
    """Roster 第五段（``repos=name1（简介）,name2``）——只报绑了什么 + 干什么。

    双轨兼容（注册表由并行开发逐步落地）：
    * 绑定行有 repo_id 且注册表简介可读 → ``name（简介截 60 字）``；
    * repo_id 未回填 / 注册表未就绪 → 只给 name；
    * 没绑定 / 读失败 → 空串（该成员不出现 repos= 段，不影响派发）。

    队长口径：只需要「成员绑了什么仓库、它是干什么的」来决策派活；
    本地路径不进队长上下文，凭据永不进任何上下文。
    """
    try:
        items = await git_binding_items(int(agent_id))
    except Exception as exc:  # noqa: BLE001 — 绑定读失败不影响派发
        logger.debug("[squad] git repos read failed agent={}: {}", agent_id, exc)
        return ""
    if not items:
        return ""
    labels = []
    for item in items:
        label = item["name"]
        desc = str(item.get("description") or "").strip()
        if desc:
            label = f"{label}（{desc[:60]}）"
        labels.append(label)
    return "repos=" + ",".join(labels)


async def _capability_summary(agent_id: int, principal_id: int) -> str:
    """读 agent 的平台能力五段，拼成简报里一行可读的能力清单（不落库）。"""
    bits: list[str] = []
    try:
        if principal_id:
            import mcp_plugin_store

            service_ids = await mcp_plugin_store.list_services_for_mcp_user(int(principal_id))
            all_services = {int(s["id"]): s for s in await mcp_plugin_store.list_services()}
            builtin_ids = {
                int(s["id"]) for s in all_services.values()
                if bool(s.get("builtin")) or (s.get("kind") or "") == "builtin"
            }
            platform_names = sorted(
                (all_services[i].get("name") or f"svc#{i}") for i in service_ids if i in builtin_ids
            )
            mcp_names = sorted(
                (all_services[i].get("name") or f"svc#{i}") for i in service_ids if i not in builtin_ids
            )
            if platform_names:
                bits.append("platform=" + ",".join(platform_names))
            if mcp_names:
                bits.append("mcp=" + ",".join(mcp_names))
            tool_grants = await mcp_plugin_store.get_principal_tool_grants(int(principal_id))
            tools = sorted(tool_grants.get(mcp_plugin_store.GRANT_TOOL_KEY, set()))
            if tools:
                # 名字展开到 20 个，超了带总数——leader 排活时得知道有哪些工具。
                tools_line = "tools=" + ",".join(tools[:20])
                if len(tools) > 20:
                    tools_line += f"…共{len(tools)}个"
                bits.append(tools_line)
    except Exception as exc:  # noqa: BLE001 — 能力读失败不让派发挂
        logger.debug("[squad] capability read failed agent={}: {}", agent_id, exc)
    try:
        from agent_service_v2.skill_runtime import list_for_agent

        # list_for_agent = 绑定 id → 目录行的现成查询（enabled + 未删过滤），
        # 直接复用拿名字；只读无副作用，读失败兜底不影响简报。
        skill_info = await list_for_agent(agent_id)
        skill_names = [
            str(s.get("name") or "")
            for s in (skill_info.get("available") or [])
            if s.get("name")
        ]
        if skill_names:
            skills_line = "skills=" + ",".join(skill_names[:20])
            if len(skill_names) > 20:
                skills_line += f"…共{len(skill_names)}个"
            bits.append(skills_line)
    except Exception:
        pass
    # 第五段 repos=：成员绑了什么仓库 + 它是干什么的（注册表简介）。放在最后，
    # 内部全兜底——没绑定/读失败都不出现这一段，不影响前四段与派发。
    try:
        repos_bit = await _git_repos_bit(agent_id)
        if repos_bit:
            bits.append(repos_bit)
    except Exception:
        pass
    return "; ".join(bits)


async def _dispatch_to_leader(
    *,
    leader_agent_id: int,
    squad: Squad,
    briefing: str,
    user_message: str,
    caller_user_id: Any,
    task_id: Any,
    title: str = "",
) -> dict[str, Any]:
    """唤醒队长：走 ``agent_dispatch.start_agent_brief`` 的正常派发路径。

    队长用自己那一行（agents=环境行）的 env/Key/模型起会话；简报（Protocol +
    Roster + squad.instructions）作为 system_prompt 前置，队长自身
    instructions 保留在后（对齐 multica「briefing 追加到 Instructions」）。
    """
    from .agent_dispatch import start_agent_brief
    from .service_work_task import WorkTaskService

    leader_row = await _resolve_agent_row(int(leader_agent_id))
    if not leader_row:
        raise SquadError(f"leader agent#{leader_agent_id} 不存在")
    if not leader_row.get("enabled", True):
        raise SquadError(f"leader agent#{leader_agent_id} 已禁用")

    try:
        out = await start_agent_brief(
            agent_id=int(leader_agent_id),
            owner_user_id=str(leader_row.get("user_id") or caller_user_id or ""),
            content=user_message,
            title=title or f"Squad 路由 {task_id}",
            system_prompt=briefing,
            extra={"issue_id": str(task_id), "squad_id": str(squad.id)},
        )
    except RuntimeError as exc:
        raise SquadError(str(exc)) from exc

    # 会话挂回任务（详情页可见 + 反查），失败不影响队长已跑起来这件事。
    # 归属校验（2026-11-21 修）：只挂 start_session（为本任务新起）的会话——
    # deduped 命中异任务在途会话时挂进来会串执行记录（同 service_collab /
    # service_work_task_wakeup 的修复口径）。
    out_action = str(out.get("action") or "")
    session_id = str(out.get("session_id") or "")
    svc = WorkTaskService()
    if session_id and out_action == "start_session":
        try:
            await svc.attach_session(task_id=str(task_id), session_id=session_id)
        except Exception as exc:  # noqa: BLE001
            logger.debug("[squad] attach leader session failed: {}", exc)

    # system_dispatch.session_id 回写：squad 路由此前只盖 routed 指纹、session_id
    # 留空，排障/进度页看不到 leader 会话。经 record_dispatch 的 CAS 合并回写
    # （读 custom_props → 合并 → version 条件更新，撞车内部重读重试）；assignee
    # 指纹/routed/notified/note 一律沿用现值，只补 session_id。任何失败只记
    # 一次日志——回写绝不能影响派发结果。历史数据不回填。
    try:
        cur = await svc.get_unscoped(str(task_id))
        prev_sd = dict((cur.get("custom_props") or {}).get("system_dispatch") or {})
        await svc.record_dispatch(
            task_id=str(task_id),
            assignee_type=cur.get("assignee_type"),
            assignee_id=cur.get("assignee_id"),
            # deduped 命中的是别任务的会话，不落 system_dispatch（同归属校验）。
            session_id=session_id if out_action == "start_session" else "",
            routed=bool(prev_sd.get("routed")),
            notified=bool(prev_sd.get("notified")),
            note=str(prev_sd.get("note") or ""),
        )
        done = dict(
            ((await svc.get_unscoped(str(task_id))).get("custom_props") or {})
            .get("system_dispatch") or {}
        )
        if done.get("session_id") != session_id:
            # CAS 连续冲突（record_dispatch 内部重试后仍被并发覆盖）→ 只记日志。
            logger.warning(
                "[squad] system_dispatch.session_id writeback lost race task={} session={}",
                task_id, session_id,
            )
    except Exception as exc:  # noqa: BLE001 — 回写失败不影响派发结果
        logger.warning("[squad] system_dispatch.session_id writeback failed task={}: {}", task_id, exc)

    return {"session_id": session_id, "run_started": True}


async def _mark_accepted_in_progress(task_id: Any) -> bool:
    """squad 受理后把 ``todo`` 任务行级推进到 ``in_progress``（不触发工作流 wake）。

    **为什么不调 ``WorkTaskService.transition``**：dispatch 节点本身就跑在系统
    工作流 run 内部，transition 末尾的 ``wake_lifecycle`` 会唤醒同一任务上等待中
    的其它 run，与本次派发叠加成重复唤醒；且 ``decide_dispatch(squad, in_progress)``
    仍返回 ``route_to_squad``，任何按 dispatch 决定办事的调用方都会再进一次
    ``assign_to_squad`` —— 成环。这里只做与 transition 等价的**行级**更新
    （status/status_category/version/updated_at + reviews 审计），不唤醒图，
    不产生派发决定。``backlog`` 是停车场（语义不同），不自动流转。

    归属闸门：``assign_to_squad`` 入口已用 ``_task_project_guard`` 校验任务归属
    项目与小队一致；此处 update 的 filter 再补 ``user_id``/``project_id`` 条件
    作并发防御——若受理期间任务被并发改派到别的项目/owner，CAS 不命中，本次
    受理流转安全落空。幂等：只有当前 status=='todo' 才动；version CAS 撞车
    （并发别人先改了）返回 False，不抛——受理流转是增强保障，失败不影响 leader
    已派发这件事。
    """
    from tortoise.exceptions import DoesNotExist

    if not task_id:
        return False
    try:
        from .models_work_task import WorkTask, category_of
        from .service_work_task import _utcnow

        try:
            row = await WorkTask.get_or_none(id=uuid.UUID(str(task_id)))
        except (TypeError, ValueError):
            return False
        if row is None or row.status != "todo":
            return False
        now = _utcnow()
        # reviews 轨迹已退役（2026-11-23）：状态事实统一落 activity 表。
        updated = await WorkTask.filter(
            id=row.id,
            version=row.version,
            user_id=row.user_id,
            project_id=row.project_id,
        ).update(
            status="in_progress",
            status_category=category_of("in_progress"),
            version=row.version + 1,
            updated_at=now,
        )
        if updated:
            logger.info("[squad] 受理自动流转 todo→in_progress task={}", task_id)
            try:
                from .service_task_activity import record_activity as _record_activity

                await _record_activity(
                    task_id=row.id,
                    action="status_changed",
                    actor_type="system",
                    actor_id="",
                    details={"from": "todo", "to": "in_progress", "reason": "squad 受理自动流转"},
                    created_at=now,
                )
            except Exception as exc:  # noqa: BLE001
                logger.debug("[squad] record accept activity failed: {}", exc)
        return bool(updated)
    except DoesNotExist:  # 极端竞态下被删
        return False
    except Exception as exc:  # noqa: BLE001 — 受理流转是保障，不炸派发主路径
        logger.debug("[squad] accept transition skipped task={}: {}", task_id, exc)
        return False


async def _task_project_guard(task_id: Any, squad: Squad) -> str | None:
    """受理/派发前的任务归属闸门：确认任务存在且项目与小队一致。

    - 任务不存在 / id 非法 → SquadError（路由转 404/400）；
    - 任务挂了项目且与 squad.project_id 不一致 → SquadError（越权派发）；
    - 任务未挂项目（存量可空）→ 放行，返回 None。
    返回任务 project_id（str）或 None。
    """
    from .models_work_task import WorkTask

    try:
        tid = uuid.UUID(str(task_id))
    except (TypeError, ValueError):
        raise SquadError(f"task_id 不是合法 UUID: {task_id}")
    row = await WorkTask.get_or_none(id=tid)
    if row is None:
        raise SquadError("task not found")
    if row.project_id and str(row.project_id) != str(squad.project_id):
        raise SquadError("task does not belong to squad's project")
    return str(row.project_id) if row.project_id else None


async def assign_to_squad(
    *, squad_id: Any, task_id: Any, requester_id: Any, actor: str | None = None,
    internal: bool = False,
) -> dict[str, Any]:
    """把任务派给小队 —— **唤醒 leader agent 做路由**（Multica 语义核心）。

    流程（2026-11-05 改造，见 ``_dispatch_to_leader``）：

    1. 取 squad，校验 enabled + leader 在 members 内 + agents 行可用。
    2. 拼队长简报：Squad Operating Protocol + Roster（成员实时平台能力）+
       squad.instructions。
    3. 给 leader agent 建一个**普通任务**（用自己的环境 + 网关 Key），唤醒消息
       只给任务 id + 「先用 worktask 工具读任务」，不再塞简报/属性快照（对齐
       multica 口径：队长自己读）。
    4. 队长在会话里用 @mention 评论或 ``worktask.create`` 建子任务派活。
    5. 返回 ``{squad_id, task_id, leader_agent_id, session_id, run_started}``。
    ``actor`` 须对 squad 所在项目有写权限（``internal=True`` 仅平台内部链路
    显式声明特权）；任务必须存在且归属同一项目。
    """
    squad = await _load_squad_for_actor(
        squad_id, actor, need_write=True, internal=internal,
    )
    if not squad.enabled:
        raise SquadError("squad 已禁用")

    # 归属闸门：任务必须存在，且项目与小队一致（任务未挂项目时放行——存量任务
    # 可空；挂了项目就不许跨项目派）。
    await _task_project_guard(task_id, squad)

    members = normalize_members(squad.members)
    await _ensure_leader_in_members(members, int(squad.leader_agent_id))

    briefing = await _build_squad_briefing(squad, members)

    message = (
        f"Task id: {task_id}" + chr(10) * 2
        + "Start by reading the task (title, description, comments, custom attributes) "
        "with the worktask tools, then dispatch per the Squad Operating Protocol."
    )

    dispatch = await _dispatch_to_leader(
        leader_agent_id=int(squad.leader_agent_id),
        squad=squad,
        briefing=briefing,
        user_message=message,
        caller_user_id=requester_id,
        task_id=task_id,
        title=f"Squad 路由 #{task_id}",
    )

    # 受理流转硬保障：任务还在 todo 就推进到 in_progress（backlog 语义不动）。
    # 放在派发**成功之后**做——派发失败（SquadError 上抛）就不再改状态，避免
    # 「任务已 in_progress 但 leader 根本没被唤醒」的假受理。
    accepted = await _mark_accepted_in_progress(task_id)

    return {
        "squad_id": str(squad.id),
        "task_id": str(task_id),
        "leader_agent_id": squad.leader_agent_id,
        "leader_conv_id": dispatch["session_id"],  # 兼容旧字段名（现是任务/会话 id）
        "session_id": dispatch["session_id"],
        "run_started": dispatch["run_started"],
        "reason": "leader 任务已建并派发，等待其 @mention 或建子任务派活",
        "accepted_transition": accepted,
    }


async def _resolve_caller_identity() -> tuple[int | None, str | None]:
    """请求 token → (agent_id, user_id)；解析不出返回 (None, None)。

    agent 身份令牌：agent_id = agents.id，user_id = 该 agent 的归属用户（可能为
    空 = 平台 Agent）。principal 令牌：user_id = mcp_users.owner_user_id（平台级
    principal 为空）。身份只认请求 token —— 方法参数里的身份声明一律不采信。
    """
    try:
        from mcp_runtime.plugin_loader import current_request_token

        token = current_request_token.get().strip()
    except Exception:  # noqa: BLE001 — 纯 HTTP 面无 contextvar → 无身份
        return None, None
    if not token:
        return None, None
    try:
        import builtin_tool_store

        resolved = await builtin_tool_store.resolve_token(token) or {}
    except Exception:  # noqa: BLE001 — 解析失败按无身份
        logger.debug("[squad] caller token resolve failed")
        return None, None
    kind = resolved.get("kind")
    meta = resolved.get("token") or {}
    if kind == "identity" and meta.get("target_type") == "agent":
        target_id = str(meta.get("target_id") or "")
        if target_id.isdigit():
            agent_id = int(target_id)
            try:
                row = await _resolve_agent_row(agent_id)
            except Exception:  # noqa: BLE001
                row = None
            owner = str((row or {}).get("user_id") or "") or None
            return agent_id, owner
        return None, None
    if kind == "principal":
        target = resolved.get("target") or {}
        tid = target.get("id")
        if tid is None:
            return None, None
        try:
            from db import PostgresClient

            if not PostgresClient.pool:
                return None, None
            owner = await PostgresClient.pool.fetchval(
                "SELECT owner_user_id::text FROM mcp_users WHERE id=$1", int(tid),
            )
        except Exception:  # noqa: BLE001
            return None, None
        # 2026-11-23：agent 任务会话的 token 是 principal 票（mcp_users.token），
        # 不反查 agent 的话 squad.activity 永远 forbidden（leader 校验拿 None）。
        from .agent_identity import agent_id_for_principal

        agent_id = await agent_id_for_principal(tid)
        return agent_id, (str(owner) if owner else None)
    return None, None


async def _task_squad_for_caller(
    task: dict[str, Any], *, squad_id: Any | None, agent_id: int | None,
) -> Squad | None:
    """定位一条任务所属的小队（leader 决策的归属校验用）。

    解析顺序：显式 squad_id → 任务 assignee 本身是 squad → 调用方 agent 在任务
    项目下担任 leader 的 squad（唯一时）。解析不出 / 有歧义 → None。
    """
    if squad_id:
        try:
            squad = await get(squad_id)
        except Exception:  # noqa: BLE001
            return None
        # 任务显式指派给某 squad 时，声明的小队必须与之一致（防借他人小队越权改派）。
        if (
            squad is not None
            and str(task.get("assignee_type") or "") == "squad"
            and str(task.get("assignee_id") or "") not in ("", str(squad.id))
        ):
            return None
        return squad
    if str(task.get("assignee_type") or "") == "squad" and task.get("assignee_id"):
        try:
            squad = await get(task.get("assignee_id"))
        except Exception:  # noqa: BLE001
            squad = None
        if squad is not None:
            return squad
    project_id = task.get("project_id")
    if agent_id is not None and project_id:
        try:
            rows = await Squad.filter(
                project_id=project_id, leader_agent_id=int(agent_id),
            ).limit(2)
        except Exception:  # noqa: BLE001
            return None
        if len(rows) == 1:
            return rows[0]
    return None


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
    效果：把 ``mc_work_task.assignee_type/assignee_id`` 改成 leader 选的成员——
    走任务层 ``WorkTaskService.update``（与改派同一条链路：口径校验 + 收口旧
    run / 起 assigned 事件重派），失败按工具口径返回 ``{"ok": False, "error"}``
    不抛异常。
    """
    try:
        from testing_platform.surface.methods import register_method
    except Exception as exc:  # noqa: BLE001
        logger.debug("[squad] surface 未就绪，squad.assign_member 暂不注册: {}", exc)
        return

    @register_method(
        "squad.assign_member",
        kind="write",
        description="（遗留兼容路径，正常派活走 @mention 评论或 worktask.create，叠加使用会双重唤醒）"
                    "把任务的 assignee 改成选中的成员：仅限任务所属小队的 leader（按调用方令牌身份校验）。",
        params_schema={
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "description": "待派发的任务 id"},
                "squad_id": {"type": "string", "description": "小队 id（可选；缺省按任务归属反查）"},
                "member_type": {"type": "string", "enum": list(SQUAD_MEMBER_TYPES)},
                "member_id": {"type": "string", "description": "成员 id（agent=int id str；member=用户 UUID；必须已在小队名册内）"},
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
        try:
            task_uuid = uuid.UUID(task_id)
        except (TypeError, ValueError):
            return {"ok": False, "error": f"task_id 不是合法 UUID: {task_id}"}

        from .service_work_task import TaskError, WorkTaskService

        # 能力面方法只收 params、没有会话级 user 上下文：先按 id 反查任务行拿
        # 归属 user_id（复用系统工作流 dispatch 节点同款 get_unscoped），再走
        # ``WorkTaskService.update`` 的统一改派口径——assignee_type 枚举校验
        # （ASSIGNEE_TYPES）+ 收口旧 run、起 assigned 事件按新 assignee 重派。
        svc = WorkTaskService()
        try:
            task = await svc.get_unscoped(task_id)
        except TaskError as exc:
            return {"ok": False, "error": str(exc)}

        # 越权闸门（2026-11-20）：get_unscoped 反查 owner 只解决「读哪行」，不解决
        # 「谁在改」。调用方身份必须来自请求 token：agent 身份令牌 → 必须是该任务
        # 所属小队的 leader；principal 令牌（已登录用户）→ 必须对该任务项目有写
        # 权限。member_id 必须在小队名册内（leader 名单是事实源，防凭空指派）。
        agent_id, caller_user = await _resolve_caller_identity()
        squad = await _task_squad_for_caller(
            task, squad_id=params.get("squad_id"), agent_id=agent_id,
        )
        if squad is None:
            return {"ok": False, "error": "task 未指派给小队，无法定位归属小队"}
        if agent_id is not None:
            if int(squad.leader_agent_id) != int(agent_id):
                return {"ok": False, "error": "forbidden: 调用方不是该任务所属小队的 leader"}
        elif caller_user is not None:
            try:
                await _ensure_project_access(
                    squad.project_id, caller_user, need_write=True,
                )
            except SquadError as exc:
                return {"ok": False, "error": f"forbidden: {exc}"}
        else:
            return {"ok": False, "error": "forbidden: 调用方身份无法解析（需要 agent 身份令牌或登录态）"}
        roster_ids = {
            (m.get("type"), m.get("id"))
            for m in normalize_members(squad.members)
        }
        if (member_type, member_id) not in roster_ids:
            return {
                "ok": False,
                "error": f"forbidden: {member_type}#{member_id} 不在该小队名册内",
            }

        try:
            out = await svc.update(
                user_id=str(task.get("user_id") or ""),
                task_id=str(task_uuid),
                fields={"assignee_type": member_type, "assignee_id": member_id},
            )
        except TaskError as exc:  # 含 VersionConflict / 枚举校验失败
            logger.info(
                "[squad.assign_member] 任务层拒绝改派 task={} → {}#{}: {}",
                task_id, member_type, member_id, exc,
            )
            return {"ok": False, "error": str(exc)}
        except Exception as exc:  # noqa: BLE001 — 工具方法不抛：失败落 error 串
            logger.warning(
                "[squad.assign_member] 改派失败 task={} → {}#{}: {}: {}",
                task_id, member_type, member_id, type(exc).__name__, exc,
            )
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

        logger.info(
            "[squad.assign_member] leader 决策落库：task={} → {}#{}（reason={!r}）",
            task_id, member_type, member_id, reason,
        )
        return {
            "ok": True,
            "updated": True,
            "task_id": task_id,
            "member_type": member_type,
            "member_id": member_id,
            "assignee": {
                "assignee_type": out.get("assignee_type"),
                "assignee_id": out.get("assignee_id"),
            },
            "lifecycle_started": bool(out.get("lifecycle_run")),
            "reason": reason,
        }

    @register_method(
        "squad.activity",
        kind="write",
        # 队长的每轮评估记录：每次被唤醒后把自己这轮的判断（推进/不动/失败）落到任务动态上。
        description="队长每轮评估记录（每轮被唤醒后的评估落点）：把本轮判断"
                    "（action=已推进 / no_action=无需动作 / failed=失败）落到任务动态。"
                    "无事可做时用 no_action 记录，不要发空评论。仅限该任务所属小队的 leader 调用。",
        params_schema={
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "description": "任务 id"},
                "outcome": {"type": "string", "enum": ["action", "no_action", "failed"],
                            "description": "本轮评估结果：action=已推进 / no_action=无需动作 / failed=失败"},
                "reason": {"type": "string", "description": "一句话理由"},
            },
            "required": ["task_id", "outcome", "reason"],
        },
        returns_schema={"type": "object"},
    )
    async def _squad_activity(params: dict[str, Any]) -> dict[str, Any]:
        task_id = str(params.get("task_id") or "")
        outcome = str(params.get("outcome") or "").strip().lower()
        reason = str(params.get("reason") or "").strip()
        if outcome not in ("action", "no_action", "failed") or not task_id or not reason:
            return {"ok": False, "error": "invalid params"}

        # 归属闸门（2026-11-20）：先确认任务存在，再校验调用方是该任务所属小队的
        # leader（身份只认请求 token）——防对任意 task_id 注入伪造的平台动态。
        from .service_work_task import TaskError, WorkTaskService

        try:
            task = await WorkTaskService().get_unscoped(task_id)
        except TaskError as exc:
            return {"ok": False, "error": str(exc)}
        except (TypeError, ValueError) as exc:  # get_unscoped 内 uuid.UUID(...) 抛
            return {"ok": False, "error": f"task_id 不是合法 UUID: {task_id} ({exc})"}
        agent_id, _caller_user = await _resolve_caller_identity()
        squad = await _task_squad_for_caller(task, squad_id=None, agent_id=agent_id)
        if squad is None or agent_id is None or int(squad.leader_agent_id) != int(agent_id):
            return {"ok": False, "error": "forbidden: 调用方不是该任务所属小队的 leader"}

        # 2026-11-23：squad.activity 从「机器格式系统评论」改为 activity 行
        # ``squad_evaluated``——队长评估是结构化事实，不是给人看的话。读侧
        # (progress recent_activity) 相应改为合并 comments+activity 双源。
        try:
            from .service_task_activity import record_activity as _record_activity

            await _record_activity(
                task_id=task_id,
                action="squad_evaluated",
                actor_type="agent",
                actor_id=str(agent_id),
                details={"outcome": outcome, "reason": reason},
            )
            return {"ok": True, "task_id": task_id, "outcome": outcome}
        except Exception as exc:  # noqa: BLE001 — 动态记录失败不影响主流程
            logger.debug("[squad.activity] write failed task={}: {}", task_id, exc)
            return {"ok": False, "error": str(exc)}
