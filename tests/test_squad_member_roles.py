"""小队成员职责描述（role）—— multica Role description 对齐。

锁四件事：
1. ``normalize_members`` 保留 role、同 (type,id) 去重、非法条目丢弃；
2. 名册（Squad Roster）职责摘要优先级：成员 role → 成员 instructions 首行 → 无摘要；
3. ``set_member_role``：写入/清空/成员不存在报错；
4. ``add_member`` 的 role 三态：None 不碰已有 role（旧调用方重发不抹配置）、
   空串清空、非空写入。
"""
import asyncio
import sys
from pathlib import Path

import pytest
import pytest_asyncio
from tortoise import Tortoise

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "server"))

import os

os.environ.setdefault("AI_LUBRICANT_COMPAT_ENABLED", "true")

import uuid

from user_platform.models_squad import normalize_members
import user_platform.service_squad as ss


@pytest_asyncio.fixture
async def squad_db():
    """sqlite::memory:，注册 squad 模型（同 test_system_work_task_flow 的 wt_db 手法）。

    权限判定（项目角色）在 service 层走 ProjectService；本文件聚焦小队 CRUD 语义，
    monkeypatch 掉 `_project_role` 让用例不依赖项目表。
    """
    await Tortoise.init(
        db_url="sqlite://:memory:",
        modules={"user_platform": ["user_platform.models_squad"]},
    )
    await Tortoise.generate_schemas()
    try:
        yield
    finally:
        await Tortoise.close_connections()


def test_normalize_members_preserves_role_and_dedupes():
    rows = normalize_members([
        {"type": "agent", "id": "24", "role": "扫描存量代码反推真实行为"},
        {"type": "agent", "id": "24", "role": "重复条目第一条生效"},
        {"type": "agent", "id": "30"},                     # 无 role
        {"type": "agent", "id": "30", "role": "同 key 去重"},
        {"type": "member", "id": "u-1", "role": "  "},     # 空白 role 视为无
        {"type": "bot", "id": "x"},                        # 非法 type
        {"type": "agent", "id": ""},                       # 非法 id
        "not-a-dict",
    ])
    assert rows == [
        {"type": "agent", "id": "24", "role": "扫描存量代码反推真实行为"},
        {"type": "agent", "id": "30"},
        {"type": "member", "id": "u-1"},
    ]


def test_briefing_roster_prefers_role_over_first_line(monkeypatch):
    """role 在 → 用 role；role 缺 → 回退 instructions 首行截 80 字。"""
    async def fake_agent_row(agent_id):
        return {
            "id": agent_id,
            "display_name": f"agent-{agent_id}",
            "instructions": f"You are agent {agent_id}. " + "x" * 200,
            "mcp_user_id": 0,
        }

    async def fake_cap(agent_id, principal_id):
        return "platform=collab"

    monkeypatch.setattr(ss, "_resolve_agent_row", fake_agent_row)
    monkeypatch.setattr(ss, "_capability_summary", fake_cap)

    class FakeSquad:
        instructions = ""

    briefing = asyncio.run(ss._build_squad_briefing(FakeSquad(), [
        {"type": "agent", "id": "24", "role": "扫描存量代码反推真实行为"},
        {"type": "agent", "id": "30"},
        {"type": "member", "id": "u-1", "role": "产品负责人"},
        {"type": "member", "id": "u-2"},
    ]))
    assert "- agent agent-24 (id=24) — 扫描存量代码反推真实行为" in briefing
    # 回退：instructions 首行截 80
    first_line = f"You are agent 30. " + "x" * 200
    assert f"- agent agent-30 (id=30) — {first_line[:80]}" in briefing
    assert "- member id=u-1 — 产品负责人" in briefing
    assert "- member id=u-2" in briefing
    assert "capabilities: platform=collab" in briefing


@pytest.mark.asyncio
async def test_set_member_role_write_and_clear(squad_db, monkeypatch):
    async def fake_agent_row(agent_id):
        return {"id": agent_id, "display_name": f"a{agent_id}", "instructions": "", "mcp_user_id": 0}

    monkeypatch.setattr(ss, "_resolve_agent_row", fake_agent_row)

    async def _owner_role(project_id, actor):
        return "owner"
    monkeypatch.setattr(ss, "_project_role", _owner_role)
    uid = uuid.uuid4()
    squad = await ss.create(
        project_id=uuid.uuid4(), name="探索队", leader_agent_id=41,
        created_by=uid,
        members=[{"type": "agent", "id": "41"}, {"type": "agent", "id": "24", "role": "旧描述"}],
    )
    # 写入
    await ss.set_member_role(str(squad.id), member_type="agent", member_id="24", role="新描述")
    rows = normalize_members((await ss.get(squad.id)).members)
    assert next(m for m in rows if m["id"] == "24")["role"] == "新描述"
    # 清空 → 回退
    await ss.set_member_role(str(squad.id), member_type="agent", member_id="24", role="")
    rows = normalize_members((await ss.get(squad.id)).members)
    assert "role" not in next(m for m in rows if m["id"] == "24")
    # 不存在的成员 → 报错
    with pytest.raises(ss.SquadError, match="member not found"):
        await ss.set_member_role(str(squad.id), member_type="agent", member_id="99", role="x")


@pytest.mark.asyncio
async def test_add_member_role_triple_state(squad_db, monkeypatch):
    """add_member 的 role 三态：None 不碰已有 role；空串清空；非空写入。"""
    async def fake_agent_row(agent_id):
        return {"id": agent_id, "display_name": f"a{agent_id}", "instructions": "", "mcp_user_id": 0}

    monkeypatch.setattr(ss, "_resolve_agent_row", fake_agent_row)

    async def _owner_role(project_id, actor):
        return "owner"
    monkeypatch.setattr(ss, "_project_role", _owner_role)
    uid = uuid.uuid4()
    squad = await ss.create(
        project_id=uuid.uuid4(), name="测试队", leader_agent_id=7,
        created_by=uid,
        members=[{"type": "agent", "id": "7"}, {"type": "agent", "id": "13", "role": "已配描述"}],
    )
    sid = str(squad.id)
    # 旧调用方不带 role 重发 add（幂等路径）→ 不抹已有 role
    await ss.add_member(sid, member_type="agent", member_id="13")
    rows = normalize_members((await ss.get(sid)).members)
    assert next(m for m in rows if m["id"] == "13")["role"] == "已配描述"
    # 显式清空
    await ss.add_member(sid, member_type="agent", member_id="13", role="")
    rows = normalize_members((await ss.get(sid)).members)
    assert "role" not in next(m for m in rows if m["id"] == "13")
    # 非空写入 + 新成员带 role
    await ss.add_member(sid, member_type="agent", member_id="13", role="再写一次")
    await ss.add_member(sid, member_type="agent", member_id="21", role="测试分析")
    rows = normalize_members((await ss.get(sid)).members)
    assert next(m for m in rows if m["id"] == "13")["role"] == "再写一次"
    assert next(m for m in rows if m["id"] == "21")["role"] == "测试分析"
