"""统一智能体访问判定（可使用 / 可管理）——产品口径 2026-11-03 定版。

三层语义必须劈开（此前混成一个「可见」）：

* **可使用** = 列表可见 = 能对话/派活 = 详情页只看「概览 + 工作」两个 tab。
  **仅**由智能体自身的 ``access`` 设置决定：``only_me``（默认，仅创建者）/
  ``entire_workspace``（全员）/ ``specific_people``（``access_members`` 名单命中）/
  ``specific_squad``（绑定 ``access_squad_id`` 那个小队，判定时**现查**小队
  ``members`` 是否含使用者——不快照名单，小队进人/退人即时生效）。
* **可管理** = 能看/改「能力 + 设置」两个 tab 及其全部配置接口。仅创建者与管理员。
  可使用 ≠ 可管理：被授权者看不到指令/模型映射/能力挂载这些配置。
* **管理员**（应急 Bearer ``caller=None``，或 ``mc_users.role=admin`` 的 C 端账号）：
  单点可打开、可编辑任意智能体，但**列表与常人同口径**（自己的 + 可使用的），
  没有全量豁免。

「同团队隐式可见」已废除：团队归属不是访问权限设置，不在判定里出现。
"""
from __future__ import annotations

import json
from typing import Any

# 配置类字段——「可使用但不可管理」的视图里一律清空（形状保留，值不给）。
_CONFIG_CLEAN: dict[str, Any] = {
    "instructions": "",
    "model_mapping": {},
    "thinking": "",
    "metadata": {},
    "access_members": [],
    "main_model": "",
}


def _as_list(raw: Any) -> list:
    """JSONB 列归一成 list（asyncpg 无 codec 时回 JSON 文本）。非法值 → 空表。"""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            return []
    return list(raw) if isinstance(raw, (list, tuple)) else []


async def is_squad_member(squad_id: str, user_id: str) -> bool:
    """使用者是否该小队的成员（``mc_squad.members`` 里 ``type=member`` 且 id 命中）。

    查不到小队 / 表未建 / 任何异常都按「不是成员」收口（宁紧不松：判定失效不等于放行）。
    """
    sid = str(squad_id or "").strip()
    uid = str(user_id or "").strip()
    if not sid or not uid:
        return False
    try:
        from db import PostgresClient

        if not PostgresClient.pool:
            return False
        async with PostgresClient.pool.acquire() as conn:
            raw = await conn.fetchval("SELECT members FROM mc_squad WHERE id::text = $1", sid)
    except Exception:  # noqa: BLE001
        return False
    for m in _as_list(raw):
        if isinstance(m, dict) and str(m.get("type") or "") == "member" and str(m.get("id") or "") == uid:
            return True
    return False


async def squad_exists(squad_id: str) -> bool:
    """保存指定小队授权前的存在性校验（不存在 → 调用方 400，别静默存个死 id）。"""
    sid = str(squad_id or "").strip()
    if not sid:
        return False
    try:
        from db import PostgresClient

        if not PostgresClient.pool:
            return False
        async with PostgresClient.pool.acquire() as conn:
            row = await conn.fetchval("SELECT 1 FROM mc_squad WHERE id::text = $1", sid)
        return bool(row)
    except Exception:  # noqa: BLE001
        return False


async def is_admin_user(user_id: str) -> bool:
    """C 端账号是否管理员（``mc_users.role = 'admin'``）。

    只认这个来源——应急管理员 Bearer 走 ``caller is None`` 分支，不进这里。
    """
    uid = str(user_id or "").strip()
    if not uid:
        return False
    try:
        from db import PostgresClient

        if not PostgresClient.pool:
            return False
        async with PostgresClient.pool.acquire() as conn:
            role = await conn.fetchval("SELECT role FROM mc_users WHERE id::text = $1", uid)
        return str(role or "") == "admin"
    except Exception:  # noqa: BLE001
        return False


async def resolve_caller_uid(caller: str | None) -> str:
    """把调用者归一成真实 uid：应急管理员 Bearer（None）→ emergency admin 的 uid。

    列表过滤必须用它——``agent_can_use(row, None)`` 的 None 语义是「单点可达任意」，
    直接传进列表过滤会把管理员又放成全量。解析失败抛原异常（调用方 401/503 收口）。
    """
    if caller is not None:
        return str(caller)
    from user_platform.deps import _ensure_emergency_admin

    admin = await _ensure_emergency_admin()
    return str(admin.id)


async def agent_can_use(row: dict, caller: str | None) -> bool:
    """可使用判定（= 列表可见 = 能打开详情用 = 能对话/派活）。"""
    if caller is None:
        # 应急管理员 Bearer：单点可达任意智能体。
        return True
    uid = str(caller)
    if str(row.get("user_id") or "") == uid:
        return True
    access = str(row.get("access") or "only_me")
    if access == "entire_workspace":
        return True
    if access == "specific_people":
        return uid in [str(x) for x in _as_list(row.get("access_members"))]
    if access == "specific_squad":
        return await is_squad_member(str(row.get("access_squad_id") or ""), uid)
    return False


async def agent_can_manage(row: dict, caller: str | None) -> bool:
    """可管理判定（= 看/改能力与设置）。创建者与管理员，仅此两者。"""
    if caller is None:
        return True
    if str(row.get("user_id") or "") == str(caller):
        return True
    return await is_admin_user(str(caller))


def strip_agent_config(d: dict) -> dict:
    """原地清掉配置字段（列表行 / 单查行共用；形状保留、值不给）。

    ``model`` 是展示列（回落 provider 名），由调用方自己算，这里只清 ``main_model``。
    """
    for key, empty in _CONFIG_CLEAN.items():
        if key in d:
            d[key] = dict(empty) if isinstance(empty, dict) else (list(empty) if isinstance(empty, list) else empty)
    return d
