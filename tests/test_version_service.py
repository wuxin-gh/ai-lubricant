"""D8 版本容器 的行为测试（sqlite::memory:，无 PG、无外网）。

运行：``.venv/Scripts/python.exe -m pytest tests/test_version_service.py -q``

覆盖（docs/refactor/08-version-project.md 验收）：
1. 版本表落库（sqlite_master 实证：mc_version / mc_version_doc）。
2. create：发号 V-0001、code 冲突拒绝、status 校验。
3. list/get/update：过滤、owner 制（非 owner 改拒绝）。
4. default_version_for：active 优先。
5. **聚合 collect(version_id)** 真跑：挂 version_id 的 WorkTask + mc_tasks 会话
   + 文档边都出现在返回里，counts 正确；无测试桥接时测试桶为空不炸。
6. link_doc 幂等。
"""
from __future__ import annotations

import uuid
import sys
import pathlib

import pytest
import pytest_asyncio

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from tortoise import Tortoise  # noqa: E402

from user_platform import service_version  # noqa: E402
from user_platform.models_version import Version, VersionDocLink  # noqa: E402


@pytest_asyncio.fixture
async def ver_db():
    """sqlite::memory:，注册版本域 + work_task + 会话模型。"""
    await Tortoise.init(
        db_url="sqlite::memory:",
        modules={
            "user_platform": [
                "user_platform.models_work_task",
                "user_platform.models_task",
                "user_platform.models_version",
            ],
        },
    )
    await Tortoise.generate_schemas()
    try:
        yield
    finally:
        await Tortoise.close_connections()


async def _mk_version(user_id, project_id, **kw):
    return await service_version.create(
        user_id=str(user_id), project_id=str(project_id),
        name=kw.get("name", "登录重构"), code=kw.get("code"), status=kw.get("status", "active"),
    )


@pytest.mark.asyncio
async def test_tables_created(ver_db):
    """版本容器两张表存在且可查（create→count 实证）。"""
    assert await Version.all().count() == 0
    assert await VersionDocLink.all().count() == 0


@pytest.mark.asyncio
async def test_create_autocode_and_conflict(ver_db):
    uid, pid = uuid.uuid4(), uuid.uuid4()
    v1 = await _mk_version(uid, pid)
    assert v1["code"] == "V-0001"
    assert v1["status"] == "active"
    v2 = await _mk_version(uid, pid, name="第二版")
    assert v2["code"] == "V-0002"
    # 显式重复 code 拒绝
    with pytest.raises(service_version.VersionError):
        await _mk_version(uid, pid, code="V-0001")


@pytest.mark.asyncio
async def test_list_get_update_owner(ver_db):
    uid, pid = uuid.uuid4(), uuid.uuid4()
    v = await _mk_version(uid, pid)
    vid = v["id"]

    rows = await service_version.list_versions(project_id=str(pid))
    assert len(rows) == 1

    got = await service_version.get(vid)
    assert got["id"] == vid

    # owner 更新成功
    upd = await service_version.update(vid, user_id=str(uid), name="改名")
    assert upd["name"] == "改名"

    # 非 owner 拒绝
    with pytest.raises(service_version.VersionError):
        await service_version.update(vid, user_id=str(uuid.uuid4()), name="越权")

    # status 校验
    with pytest.raises(service_version.InvalidVersionStatus):
        await service_version.update(vid, user_id=str(uid), status="bogus")


@pytest.mark.asyncio
async def test_default_version_skips_closed(ver_db):
    uid, pid = uuid.uuid4(), uuid.uuid4()
    await _mk_version(uid, pid, name="旧", status="archived")
    a = await _mk_version(uid, pid, name="active版", status="active")
    default = await service_version.default_version_for(str(pid))
    assert default["id"] == a["id"]
    # 无版本项目返回 None
    assert await service_version.default_version_for(str(uuid.uuid4())) is None


@pytest.mark.asyncio
async def test_collect_aggregates_tasks_sessions_docs(ver_db):
    """聚合真跑：WorkTask + mc_tasks + 文档边都进返回，counts 正确。"""
    from user_platform.models_work_task import WorkTask
    from user_platform.models_task import Task as SessionModel

    uid, pid = uuid.uuid4(), uuid.uuid4()
    v = await _mk_version(uid, pid)
    vid = uuid.UUID(v["id"])

    # 挂该版本的 WorkTask ×2
    for i in range(2):
        await WorkTask.create(
            id=uuid.uuid4(), code=f"WT-000{i}", user_id=uid, title=f"任务{i}",
            version_id=vid, created_by=uid,
        )
    # 挂该版本的会话 ×1
    await SessionModel.create(
        id=uuid.uuid4(), user_id=uid, kind="develop", content="", provider="claude",
        version_id=vid,
    )
    # 文档边 ×1
    await service_version.link_doc(
        version_id=str(vid), doc_id=str(uuid.uuid4()), kind="requirement", created_by=str(uid)
    )

    result = await service_version.collect(str(vid), limit=50)
    assert result["version"]["id"] == str(vid)
    assert result["counts"]["tasks"] == 2
    assert result["counts"]["sessions"] == 1
    assert result["counts"]["docs"] == 1
    assert len(result["tasks"]) == 2
    assert len(result["sessions"]) == 1
    assert result["sessions"][0]["provider"] == "claude"
    assert len(result["docs"]) == 1
    # 无测试桥接（test_version_id NULL）→ 测试桶为空且不炸
    assert result["requirements"] == [] and result["bugs"] == []


@pytest.mark.asyncio
async def test_link_doc_idempotent(ver_db):
    uid, pid = uuid.uuid4(), uuid.uuid4()
    v = await _mk_version(uid, pid)
    did = str(uuid.uuid4())
    a = await service_version.link_doc(version_id=v["id"], doc_id=did, created_by=str(uid))
    b = await service_version.link_doc(version_id=v["id"], doc_id=did, created_by=str(uid))
    assert a["id"] == b["id"]
    assert (await VersionDocLink.filter(version_id=uuid.UUID(v["id"])).count()) == 1