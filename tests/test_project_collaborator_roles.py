"""项目成员三档角色矩阵测试（创建者 > 管理者 > 成员）。

覆盖（用户定版 2026-10-30）：
* 创建项目自动把创建者写入成员表为 owner 行；
* 成员管理权限按 rank 严格比较：创建者可管管理者/成员，管理者只管成员，
  管理者碰创建者一律拒绝；
* 创建者行不可删除、不可改角色；owner 身份不能直接指派（只能转嫁）；
* transfer_ownership：仅创建者可调、目标必须是现有成员、转嫁后双向换角色；
* 非成员管理操作（is_team_shared）管理者与创建者等价。

无 PG 依赖（sqlite::memory:，Tortoise 建表）。
运行：``python -m pytest tests/test_project_collaborator_roles.py -q``
"""
from __future__ import annotations

import os
import sys
import uuid

import pytest
import pytest_asyncio

_proj = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _proj not in sys.path:
    sys.path.insert(0, _proj)


@pytest_asyncio.fixture
async def tortoise_db():
    from tortoise import Tortoise

    await Tortoise.init(
        db_url="sqlite::memory:",
        modules={
            "user_platform": [
                "user_platform.models",
                "user_platform.models_git",
                "user_platform.models_project",
            ]
        },
    )
    await Tortoise.generate_schemas()
    try:
        yield
    finally:
        await Tortoise.close_connections()


async def _make_project(owner: str, name: str = "proj"):
    from user_platform.models_project import Project

    return await Project.create(
        id=uuid.uuid4(), user_id=uuid.UUID(owner), name=name
    )


class _FakeRequest:
    """audit_user_action 用到的请求属性（审计 best-effort，失败被吞）。"""
    client = None
    headers: dict = {}
    cookies: dict = {}


# ── 创建者自动成为成员 ─────────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_create_project_adds_creator_as_owner(tortoise_db):
    from user_platform import project_service
    from user_platform.models_project import ProjectCollaborator

    creator = str(uuid.uuid4())
    data = await project_service.project_service.create_project(creator, {"name": "p1"})
    row = await ProjectCollaborator.get_or_none(
        project_id=uuid.UUID(data["id"]), user_id=uuid.UUID(creator)
    )
    assert row is not None and row.role == "owner"


# ── 管理者只能操作成员，碰不到创建者 ───────────────────────────────────────
@pytest.mark.asyncio
async def test_admin_can_manage_member_but_not_creator(tortoise_db):
    from user_platform import project_service
    from user_platform.models_project import ProjectCollaborator

    creator, admin, member = (str(uuid.uuid4()) for _ in range(3))
    proj = await _make_project(creator)
    await ProjectCollaborator.create(
        id=uuid.uuid4(), project_id=proj.id, user_id=uuid.UUID(creator), role="owner"
    )
    await ProjectCollaborator.create(
        id=uuid.uuid4(), project_id=proj.id, user_id=uuid.UUID(admin), role="read_write"
    )
    svc = project_service.project_service

    # 管理员可以加成员、改成员角色。
    added = await svc.add_collaborator(admin, str(proj.id), member, "read_only")
    assert added is not None and added["role"] == "read_only"
    assert await svc.add_collaborator(admin, str(proj.id), member, "read_write") is not None

    # 同级严格不可管：成员被提成管理员后，管理员不能再改其角色或移除。
    assert await svc.add_collaborator(admin, str(proj.id), member, "read_only") is None
    assert await svc.remove_collaborator(admin, str(proj.id), member) is False

    # 管理员可以移除普通成员（严格高于才可操作）。
    member2 = str(uuid.uuid4())
    assert await svc.add_collaborator(admin, str(proj.id), member2, "read_only") is not None
    assert await svc.remove_collaborator(admin, str(proj.id), member2) is True

    # 管理员不能改创建者角色、不能移除创建者。
    with pytest.raises(ValueError, match="cannot_modify_creator"):
        await svc.add_collaborator(admin, str(proj.id), creator, "read_only")
    assert await svc.remove_collaborator(admin, str(proj.id), creator) is False
    row = await ProjectCollaborator.get(project_id=proj.id, user_id=uuid.UUID(creator))
    assert row.role == "owner"


# ── 创建者可操作管理者；创建者行不可删 ─────────────────────────────────────
@pytest.mark.asyncio
async def test_creator_can_manage_admin(tortoise_db):
    from user_platform import project_service
    from user_platform.models_project import ProjectCollaborator

    creator, admin = str(uuid.uuid4()), str(uuid.uuid4())
    proj = await _make_project(creator)
    await ProjectCollaborator.create(
        id=uuid.uuid4(), project_id=proj.id, user_id=uuid.UUID(admin), role="read_write"
    )
    svc = project_service.project_service

    # 创建者把管理员降为成员（rank 严格大于才可操作）。
    updated = await svc.add_collaborator(creator, str(proj.id), admin, "read_only")
    assert updated is not None and updated["role"] == "read_only"
    # 创建者不能移除自己（owner 行不可删）。
    assert await svc.remove_collaborator(creator, str(proj.id), creator) is False


# ── owner 身份不能直接指派 ─────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_cannot_assign_owner_directly(tortoise_db):
    from user_platform import project_service

    creator, other = str(uuid.uuid4()), str(uuid.uuid4())
    proj = await _make_project(creator)
    with pytest.raises(ValueError, match="cannot_assign_owner"):
        await project_service.project_service.add_collaborator(
            creator, str(proj.id), other, "owner"
        )


# ── 转嫁创建者身份 ────────────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_transfer_ownership(tortoise_db):
    from user_platform import project_service
    from user_platform.models_project import Project, ProjectCollaborator

    creator, successor = str(uuid.uuid4()), str(uuid.uuid4())
    proj = await _make_project(creator)
    await ProjectCollaborator.create(
        id=uuid.uuid4(), project_id=proj.id, user_id=uuid.UUID(creator), role="owner"
    )
    await ProjectCollaborator.create(
        id=uuid.uuid4(), project_id=proj.id, user_id=uuid.UUID(successor), role="read_only"
    )
    svc = project_service.project_service

    # 非创建者不能转嫁。
    assert await svc.transfer_ownership(successor, str(proj.id), creator) is False
    # 目标不在成员表中不能转嫁。
    assert await svc.transfer_ownership(creator, str(proj.id), str(uuid.uuid4())) is False

    assert await svc.transfer_ownership(creator, str(proj.id), successor) is True
    updated = await Project.get(id=proj.id)
    assert str(updated.user_id) == successor
    t = await ProjectCollaborator.get(project_id=proj.id, user_id=uuid.UUID(successor))
    o = await ProjectCollaborator.get(project_id=proj.id, user_id=uuid.UUID(creator))
    assert t.role == "owner"
    assert o.role == "read_write"


# ── 非成员管理操作管理者等价创建者 ────────────────────────────────────────
@pytest.mark.asyncio
async def test_admin_equals_creator_outside_member_management(tortoise_db):
    from user_platform import project_service
    from user_platform.models_project import Project, ProjectCollaborator

    creator, admin = str(uuid.uuid4()), str(uuid.uuid4())
    proj = await _make_project(creator)
    await ProjectCollaborator.create(
        id=uuid.uuid4(), project_id=proj.id, user_id=uuid.UUID(admin), role="read_write"
    )
    svc = project_service.project_service

    # 团队共享开关（项目配置，非成员管理）：管理者可改。
    assert await svc.update_project(
        admin, str(proj.id), {"is_team_shared": True}
    ) is True
    updated = await Project.get(id=proj.id)
    assert updated.is_team_shared is True


# ── 添加成员：邮箱未注册则带密码建号 ──────────────────────────────────────
@pytest.mark.asyncio
async def test_add_member_creates_user_with_password(tortoise_db):
    """走路由层：未注册邮箱 + password → 建号（role=individual）并加入项目。"""
    from user_platform.models import User
    from user_platform.models_project import ProjectCollaborator
    from user_platform.routes_project import _ProjectMemberReq, add_project_member
    from user_platform.models_project import Project

    creator = str(uuid.uuid4())
    proj = await _make_project(creator)
    await ProjectCollaborator.create(
        id=uuid.uuid4(), project_id=proj.id, user_id=uuid.UUID(creator), role="owner"
    )
    owner_user = await User.create(
        id=uuid.UUID(creator), name="owner", email="owner@example.com", role="individual"
    )

    body = _ProjectMemberReq(email="newbie@example.com", role="member", password="secret123")
    res = await add_project_member(str(proj.id), body, _FakeRequest(), owner_user)
    assert res["created"] is True
    assert res["role"] == "member"
    new_user = await User.get(email="newbie@example.com")
    assert new_user.password and new_user.role == "individual"
    row = await ProjectCollaborator.get(project_id=proj.id, user_id=new_user.id)
    assert row.role == "read_only"


@pytest.mark.asyncio
async def test_add_member_existing_email_no_password_needed(tortoise_db):
    """已注册邮箱：无需密码，直接加入；返回 created=False。"""
    from user_platform.models import User
    from user_platform.models_project import ProjectCollaborator
    from user_platform.routes_project import _ProjectMemberReq, add_project_member

    creator = str(uuid.uuid4())
    proj = await _make_project(creator)
    await ProjectCollaborator.create(
        id=uuid.uuid4(), project_id=proj.id, user_id=uuid.UUID(creator), role="owner"
    )
    owner_user = await User.create(
        id=uuid.UUID(creator), name="owner", email="owner@example.com", role="individual"
    )
    await User.create(
        id=uuid.uuid4(), name="old", email="old@example.com", role="individual",
        password="existinghash",
    )

    body = _ProjectMemberReq(email="old@example.com", role="admin")
    res = await add_project_member(str(proj.id), body, _FakeRequest(), owner_user)
    assert res["created"] is False
    assert res["role"] == "admin"


@pytest.mark.asyncio
async def test_add_member_weak_password_rejected(tortoise_db):
    """未注册邮箱缺密码 / 弱密码 → 400（不得建号）。"""
    from fastapi import HTTPException
    from user_platform.models import User
    from user_platform.models_project import ProjectCollaborator
    from user_platform.routes_project import _ProjectMemberReq, add_project_member

    creator = str(uuid.uuid4())
    proj = await _make_project(creator)
    await ProjectCollaborator.create(
        id=uuid.uuid4(), project_id=proj.id, user_id=uuid.UUID(creator), role="owner"
    )
    owner_user = await User.create(
        id=uuid.UUID(creator), name="owner", email="owner@example.com", role="individual"
    )

    with pytest.raises(HTTPException) as ei:
        await add_project_member(
            str(proj.id),
            _ProjectMemberReq(email="weak@example.com", role="member", password="123"),
            _FakeRequest(),
            owner_user,
        )
    assert ei.value.status_code == 400
    assert await User.get_or_none(email="weak@example.com") is None