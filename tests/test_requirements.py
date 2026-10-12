"""需求（主脊）测试 —— 需求 CRUD + 各表 requirement_id 挂接 + requirement.trace。

sqlite 内存，模式照 ``tests/test_assets_model.py``。
"""
from __future__ import annotations

import os
import sys
import uuid

import pytest
import pytest_asyncio

_PROJ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _PROJ not in sys.path:
    sys.path.insert(0, _PROJ)

from testing_platform.assets import models as am  # noqa: E402
from testing_platform.assets import service as svc  # noqa: E402


@pytest_asyncio.fixture
async def tortoise_db():
    from tortoise import Tortoise

    await Tortoise.init(
        db_url="sqlite::memory:",
        modules={
            "testing_platform": [
                "testing_platform.assets.models",
                "testing_platform.defects.models",
                "testing_platform.projects.models",
            ],
        },
    )
    await Tortoise.generate_schemas()
    try:
        yield
    finally:
        await Tortoise.close_connections()


def _project() -> uuid.UUID:
    return uuid.uuid4()


@pytest.mark.asyncio
async def test_requirement_crud_and_code(tortoise_db):
    pid = _project()
    r = await svc.create_requirement(
        project_id=pid,
        title="空库存下单返回 409",
        description="下单时库存为 0 应拒绝",
        acceptance_criteria=[{"text": "返回 HTTP 409"}],
        priority="P0",
        module="下单",
    )
    assert r.code.startswith("REQ-")
    assert r.status == "draft"
    assert r.acceptance_criteria == [{"text": "返回 HTTP 409"}]

    got = await svc.get_requirement(r.id)
    assert got.title == "空库存下单返回 409"

    # 改需求走变更门
    with pytest.raises(svc.ChangeReasonRequiredError):
        await svc.update_requirement(r.id, title="新标题")
    updated = await svc.update_requirement(r.id, title="新标题", change_reason="澄清")
    assert updated.title == "新标题"

    listed = await svc.list_requirements(pid)
    assert [x.code for x in listed] == [r.code]

    await svc.delete_requirement(r.id)
    assert len(await svc.list_requirements(pid)) == 0


@pytest.mark.asyncio
async def test_requirement_code_autoincrement(tortoise_db):
    pid = _project()
    r1 = await svc.create_requirement(project_id=pid, title="A")
    r2 = await svc.create_requirement(project_id=pid, title="B")
    assert r1.code == "REQ-0001"
    assert r2.code == "REQ-0002"


@pytest.mark.asyncio
async def test_entities_link_to_requirement(tortoise_db):
    """用例/场景/接口都带 requirement_id 挂到需求。"""
    pid = _project()
    req = await svc.create_requirement(project_id=pid, title="登录")

    case = await svc.create_case(
        project_id=pid, title="登录-正确密码", confirm_source="doc",
        created_by=uuid.uuid4(), requirement_id=req.id,
    )
    assert str(case.requirement_id) == str(req.id)

    scenario = await svc.create_scenario(
        project_id=pid, name="登录流", requirement_id=req.id,
    )
    assert str(scenario.requirement_id) == str(req.id)

    transport = await svc.create_transport(
        project_id=pid, code="endpoint_post_login", requirement_id=req.id,
    )
    assert str(transport.requirement_id) == str(req.id)

    # 未挂需求的实体 requirement_id 为空
    case2 = await svc.create_case(
        project_id=pid, title="未挂", confirm_source="doc", created_by=uuid.uuid4(),
    )
    assert case2.requirement_id is None


@pytest.mark.asyncio
async def test_bug_links_to_requirement(tortoise_db):
    from testing_platform.defects import service as dsvc

    pid = _project()
    req = await svc.create_requirement(project_id=pid, title="支付")
    bug_id = await dsvc.create_bug_from_failure(
        title="支付超时", project_id=pid, requirement_id=req.id,
    )
    bug = await dsvc.get_bug(bug_id)
    assert bug["requirement_id"] == str(req.id)
    assert bug["code"].startswith("BUG-")


@pytest.mark.asyncio
async def test_requirement_delete_nulls_children(tortoise_db):
    """删需求：挂到它的用例 requirement_id 置空，用例本身不删。"""
    pid = _project()
    req = await svc.create_requirement(project_id=pid, title="X")
    case = await svc.create_case(
        project_id=pid, title="C", confirm_source="doc",
        created_by=uuid.uuid4(), requirement_id=req.id,
    )
    await svc.delete_requirement(req.id)
    fresh = await svc.get_case(case.id)
    assert fresh.requirement_id is None


@pytest.mark.asyncio
async def test_requirement_trace_and_radial_graph(tortoise_db):
    """requirement.trace 聚合产出；project.radial_graph 分层数据。"""
    from testing_platform.projects import service as psvc
    from testing_platform.surface import methods as m

    proj = await psvc.create_project(name="平台回归")
    pid = proj.id
    req = await svc.create_requirement(project_id=pid, title="下单")
    await svc.create_case(
        project_id=pid, title="空库存", confirm_source="doc",
        created_by=uuid.uuid4(), requirement_id=req.id,
    )
    await svc.create_transport(project_id=pid, code="endpoint_post_orders", requirement_id=req.id)

    trace = await m.requirement_trace({"requirement_id": str(req.id)})
    assert trace["requirement"]["code"] == req.code
    assert len(trace["cases"]) == 1
    assert len(trace["transports"]) == 1

    radial = await m.project_radial_graph({"project_id": str(pid)})
    assert radial["project"]["id"] == str(pid)
    assert len(radial["requirements"]) == 1
    # 产出叶子都挂在需求上
    assert all(lf["requirement_id"] == str(req.id) for lf in radial["leaves"])
    assert {lf["type"] for lf in radial["leaves"]} == {"case", "transport"}
