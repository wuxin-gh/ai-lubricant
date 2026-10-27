"""Squad 服务层（骨架）。

对齐 Multica Squad：一个 squad = 一组 agent + 成员，由 **leader agent** 领头；
把任务 assign 给 squad 时，leader 收到并决定派给谁。

框架批次（2026-10-27）：**只出签名 + TODO，不接真业务**。所有函数当前抛
``NotImplementedError``，调用方（routes_squad）不应对外暴露可用状态，直到
TODO 接上真实存储与派发。
"""
from __future__ import annotations

import uuid
from typing import Any

from .models_squad import (
    Squad,
    SQUAD_MEMBER_TYPE_AGENT,
    SQUAD_MEMBER_TYPE_MEMBER,
    normalize_members,
)

__all__ = ["create", "list_squads", "get", "update", "add_member", "remove_member", "assign_to_squad"]


def _gen_code() -> str:
    """项目内发号占位：当前用随机短码，接真业务时换成按 project 自增。"""
    return "SQD-" + uuid.uuid4().hex[:6].upper()


async def create(
    *,
    project_id: Any,
    name: str,
    leader_agent_id: int,
    description: str = "",
    members: list[dict[str, str]] | None = None,
    created_by: Any,
) -> Squad:
    """新建小队。

    TODO(实现)：
    - 校验 ``leader_agent_id`` 必须是 ``members`` 里 type=agent 的一员；否则抛
      ``ValueError``（leader 不在组里 = 无法路由，见 assign_to_squad）。
    - 校验 ``leader_agent_id`` 对应的 agents 行存在且 enabled（跨表查询）。
    - ``members`` 过 ``normalize_members`` 归一；空则默认只含 leader。
    - 发号（``_gen_code`` 目前是随机短码，接业务时改成按 project 自增）。
    """
    raise NotImplementedError("service_squad.create: 框架占位，待接真业务")


async def list_squads(*, project_id: Any, enabled_only: bool = True) -> list[Squad]:
    """列出项目下的小队。

    TODO(实现)：``Squad.filter(project_id=project_id)``；``enabled_only`` 时
    再加 ``enabled=True``（对齐环境的生命周期闸门惯例）。
    """
    raise NotImplementedError("service_squad.list_squads: 框架占位，待接真业务")


async def get(squad_id: Any) -> Squad | None:
    """按 id 取一个小队（不存在返回 None，由路由层转 404）。"""
    raise NotImplementedError("service_squad.get: 框架占位，待接真业务")


async def update(
    squad_id: Any,
    *,
    name: str | None = None,
    description: str | None = None,
    leader_agent_id: int | None = None,
    enabled: bool | None = None,
) -> Squad:
    """改小队属性。

    TODO(实现)：改 ``leader_agent_id`` 时同样校验新 leader 仍在 ``members`` 内。
    """
    raise NotImplementedError("service_squad.update: 框架占位，待接真业务")


async def add_member(squad_id: Any, *, member_type: str, member_id: str) -> Squad:
    """加一个成员（member 或 agent）到小队。

    TODO(实现)：``member_type`` 取 ``SQUAD_MEMBER_TYPES``；去重；写回 members JSONB。
    """
    raise NotImplementedError("service_squad.add_member: 框架占位，待接真业务")


async def remove_member(squad_id: Any, *, member_type: str, member_id: str) -> Squad:
    """从小队移除一个成员。

    TODO(实现)：不允许移除 leader 本身（先改 leader 或直接删 squad）。
    """
    raise NotImplementedError("service_squad.remove_member: 框架占位，待接真业务")


async def assign_to_squad(*, squad_id: Any, task_id: Any, requester_id: Any) -> dict[str, Any]:
    """把任务派给小队 —— **leader agent 醒来做路由**（Multica 语义核心）。

    预期流程（TODO 实现）：
    1. 取 squad，校验 enabled；
    2. 生成一个「路由 run」派给 leader agent：把 task 的描述 + squad 成员清单
       作为上下文，让 leader 决定派给哪个成员（agent）或自己接；
    3. leader 的决策回写任务的 assignee（任务层 Issue 落地前，此处只回 dict，
       不落库——见 memory models_work_task 的 TODO）。
    4. 返回 ``{"routed_to": {...}, "run_id": ..., "reason": ...}``。

    当前直接抛 NotImplementedError：路由依赖 leader 会话，leader 会话依赖
    agent→编辑器抽象（方案B），二者未落地前无法真跑。
    """
    raise NotImplementedError("service_squad.assign_to_squad: 框架占位，待接真业务")