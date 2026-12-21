"""小队归属校验（项目维度）—— 堵「知道 squad_id 就能读/改/派活」。

口径（2026-11-13 定版）：
- 小队归属项目（mc_squad.project_id NOT NULL）；权限复用 ProjectService._access_role
  的既有三档（owner / read_write / read_only，None=无权）。
- 读：项目内任一角色；写（改属性/加删成员/改角色/派活）：read_write 及以上；
- 无项目访问权与小队不存在同为 404（不泄露存在性）；有读无写为 403。
"""
import os
import sys
import uuid
from pathlib import Path

import pytest
import pytest_asyncio
from tortoise import Tortoise

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "server"))

os.environ.setdefault("AI_LUBRICANT_COMPAT_ENABLED", "true")

import user_platform.service_squad as ss


@pytest_asyncio.fixture
async def squad_db():
    await Tortoise.init(
        db_url="sqlite://:memory:",
        modules={"user_platform": ["user_platform.models_squad"]},
    )
    await Tortoise.generate_schemas()
    try:
        yield
    finally:
        await Tortoise.close_connections()


def _stub(monkeypatch, role):
    """把项目角色判定钉成给定角色（None = 无权）。"""
    async def _role(project_id, actor):
        return role
    monkeypatch.setattr(ss, "_project_role", _role)

    async def _agent_row(agent_id):
        return {"id": agent_id, "display_name": f"a{agent_id}", "instructions": "", "mcp_user_id": 0}
    monkeypatch.setattr(ss, "_resolve_agent_row", _agent_row)


def _mk(**kw):
    base = dict(project_id=uuid.uuid4(), name="T队", leader_agent_id=7,
                created_by=uuid.uuid4(), members=[{"type": "agent", "id": "7"}])
    base.update(kw)
    return base


@pytest.mark.asyncio
async def test_create_requires_write_role(squad_db, monkeypatch):
    _stub(monkeypatch, None)
    with pytest.raises(ss.SquadError, match="access denied"):
        await ss.create(**_mk(), actor="u-1")
    _stub(monkeypatch, "read_only")
    with pytest.raises(ss.SquadError, match="insufficient project role"):
        await ss.create(**_mk(), actor="u-1")
    _stub(monkeypatch, "read_write")
    squad = await ss.create(**_mk(), actor="u-1")
    assert squad.id


@pytest.mark.asyncio
async def test_read_allowed_for_any_project_role_write_not(squad_db, monkeypatch):
    _stub(monkeypatch, "read_write")
    squad = await ss.create(**_mk(), actor="u-1")
    sid = str(squad.id)

    # read_only：可读
    _stub(monkeypatch, "read_only")
    got = await ss.get_squad_for_actor(sid, "u-2")
    assert got is not None and str(got.id) == sid
    rows = await ss.list_squads(project_id=squad.project_id, actor="u-2")
    assert len(rows) == 1

    # read_only：写被拒（403 口径）
    with pytest.raises(ss.SquadError, match="insufficient project role"):
        await ss.update(sid, name="改名", actor="u-2")
    with pytest.raises(ss.SquadError, match="insufficient project role"):
        await ss.add_member(sid, member_type="agent", member_id="21", actor="u-2")
    with pytest.raises(ss.SquadError, match="insufficient project role"):
        await ss.remove_member(sid, member_type="agent", member_id="21", actor="u-2")
    with pytest.raises(ss.SquadError, match="insufficient project role"):
        await ss.assign_to_squad(squad_id=sid, task_id="t-1", requester_id="u-2", actor="u-2")


@pytest.mark.asyncio
async def test_no_project_access_is_not_found(squad_db, monkeypatch):
    _stub(monkeypatch, "read_write")
    squad = await ss.create(**_mk(), actor="u-1")
    sid = str(squad.id)

    _stub(monkeypatch, None)
    assert await ss.get_squad_for_actor(sid, "stranger") is None
    assert await ss.list_squads(project_id=squad.project_id, actor="stranger") == []
    with pytest.raises(ss.SquadError, match="access denied"):
        await ss.update(sid, name="x", actor="stranger")
    with pytest.raises(ss.SquadError, match="access denied"):
        await ss.assign_to_squad(squad_id=sid, task_id="t", requester_id="stranger", actor="stranger")


@pytest.mark.asyncio
async def test_emergency_admin_actor_none_is_owner(squad_db, monkeypatch):
    """actor=None（应急管理员 Bearer）在 `_project_role` 短路返回 owner：能建、能改。"""
    async def _agent_row(agent_id):
        return {"id": agent_id, "display_name": f"a{agent_id}", "instructions": "", "mcp_user_id": 0}

    monkeypatch.setattr(ss, "_resolve_agent_row", _agent_row)
    # 直接调真实实现：actor=None 走短路分支（不触库），不会因测试库未注册项目模型而失败
    assert await ss._project_role(uuid.uuid4(), None) == "owner"
    squad = await ss.create(**_mk(), actor=None)
    assert squad.id
    updated = await ss.update(str(squad.id), name="管理员改名", actor=None)
    assert updated.name == "管理员改名"


def test_routes_pass_actor_and_map_errors():
    """源码断言：路由把 user.id 传进 service；404/403 映射存在；create 不再用 user.id 兜底。"""
    src = (Path(__file__).resolve().parents[1] / "user_platform/routes_squad.py").read_text(encoding="utf-8")
    assert src.count("actor=str(user.id)") >= 6
    assert 'if "not found" in msg or "access denied" in msg' in src
    assert "insufficient project role" in src
    # create 的项目兜底已删（以前把 user.id 当 project_id 落库）
    assert 'payload.project_id or (str(user.id)' not in src
    assert 'detail="project_id 必填"' in src


@pytest.mark.asyncio
async def test_create_no_longer_defaults_project_to_user_id(squad_db, monkeypatch):
    """服务层不再把 created_by 兜成 project_id 的脏数据来源（author 校验拦在前面）。"""
    _stub(monkeypatch, None)
    with pytest.raises(ss.SquadError):
        await ss.create(**_mk(project_id=""), actor="u-1")
