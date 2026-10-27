"""D15 测试平台整合——版本资产聚合层测试（15-testing-integration.md）。

覆盖：
1. ``version_bridge.build_test_execution_work_task_payload`` 纯函数（无 DB）：
   载荷形状、type=test_execution、test_refs 三键、缺 id 报错。
2. ``version_bridge.collect_version_assets`` 版本资产只读聚合（sqlite::memory:）：
   建一个版本 + 挂 version_id 的五类资产（需求/用例/场景/测试点/缺陷）+ 一条
   **别的版本**的资产（证明过滤），断言 counts 与五列表只含本版本、且不含他版本行。
3. ``generation.models.ensure_testpoint_version_column`` 幂等扩列（sqlite 临时表）：
   补齐 version_id + 二次调用返回 [] + 旧数据保留。

为什么 sqlite 而不是 PG：与 ``tests/test_generation_models.py`` 同款——聚合器与
扩列函数都是纯 DB 读写，无需 PG 特性；`:memory:` 跑得快、无外部依赖。

运行：``python -m pytest tests/test_version_bridge.py -q``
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


# ── 1) 纯函数：WorkTask 载荷构造（不依赖 DB）──────────────────────

def test_work_task_payload_shape():
    from testing_platform.version_bridge import (
        TEST_EXECUTION_TASK_TYPE, build_test_execution_work_task_payload,
    )

    run_id = str(uuid.uuid4())
    gen_id = str(uuid.uuid4())
    ver_id = str(uuid.uuid4())
    p = build_test_execution_work_task_payload(
        test_task_run={"id": run_id, "code": "TRUN-0007", "title": "登录回归"},
        gen_run_id=gen_id,
        version_id=ver_id,
        created_by=str(uuid.uuid4()),
    )
    assert p["type"] == TEST_EXECUTION_TASK_TYPE == "test_execution"
    assert p["title"] == "登录回归"
    refs = p["custom_props"]["test_refs"]
    assert refs["test_task_run_id"] == run_id
    assert refs["gen_run_id"] == gen_id
    assert refs["version_id"] == ver_id
    assert p["labels"] == ["testing"]


def test_work_task_payload_title_fallback_and_missing_id():
    from testing_platform.version_bridge import (
        VersionAssetError, build_test_execution_work_task_payload,
    )

    # 无 title → 回退用 code 拼
    p = build_test_execution_work_task_payload(
        test_task_run={"id": str(uuid.uuid4()), "code": "TRUN-0009"}
    )
    assert "TRUN-0009" in p["title"]

    # 缺 id → 响亮报错（不是静默造一个）
    with pytest.raises(VersionAssetError):
        build_test_execution_work_task_payload(test_task_run={"code": "TRUN-0009"})


# ── 2) 聚合器：版本资产只读投影（sqlite）─────────────────────────

@pytest_asyncio.fixture
async def version_db():
    from tortoise import Tortoise

    await Tortoise.init(
        db_url="sqlite::memory:",
        modules={
            "testing_platform": [
                "testing_platform.projects.models",
                "testing_platform.assets.models",
                "testing_platform.generation.models",
                "testing_platform.defects.models",
            ],
        },
    )
    await Tortoise.generate_schemas()
    try:
        yield
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_collect_version_assets_isolation(version_db):
    from testing_platform.assets.models import TestCase, TestRequirement, TestScenario
    from testing_platform.defects.models import TestBug
    from testing_platform.generation.models import TestTestpoint
    from testing_platform.projects.models import TestProjectVersion
    from testing_platform.version_bridge import VersionNotFoundError, collect_version_assets

    project_id = uuid.uuid4()
    v1 = await TestProjectVersion.create(
        project_id=project_id, version_code="v1.0", name="首版",
        repos=[], is_initial=True, status="draft",
    )
    v2 = await TestProjectVersion.create(
        project_id=project_id, version_code="v2.0", name="次版",
        repos=[], is_initial=False, status="draft",
    )

    # v1 挂五类资产各 2 条；v2 挂 1 条需求（隔离证明）
    for i in range(2):
        await TestRequirement.create(
            project_id=project_id, code=f"REQ-{i}", title=f"需求{i}",
            version_id=v1.id, status="active",
        )
        await TestCase.create(
            project_id=project_id, code=f"TC-{i}", title=f"用例{i}",
            confirm_source="manual", version_id=v1.id, created_by=uuid.uuid4(),
        )
        await TestScenario.create(
            project_id=project_id, code=f"SC-{i}", name=f"场景{i}",
            version_id=v1.id, status="draft",
        )
        await TestTestpoint.create(
            project_id=project_id, code=f"TP-{i}", title=f"测试点{i}",
            version_id=v1.id, status="confirmed",
        )
        await TestBug.create(
            project_id=project_id, code=f"BUG-{i}", title=f"缺陷{i}",
            version_id=v1.id, status="open", severity="major",
        )
    await TestRequirement.create(
        project_id=project_id, code="REQ-OTHER", title="别的版本需求",
        version_id=v2.id, status="active",
    )

    doc = await collect_version_assets(v1.id)
    assert doc["version"]["version_code"] == "v1.0"
    assert doc["counts"] == {
        "requirements": 2, "cases": 2, "scenarios": 2, "testpoints": 2, "bugs": 2,
    }, doc["counts"]
    # 五列表只含本版本
    for key in ("requirements", "cases", "scenarios", "testpoints", "bugs"):
        codes = {r["code"] for r in doc[key]}
        assert "REQ-OTHER" not in codes, f"{key} 混入他版本行"
        assert len(doc[key]) == 2
    # 投影字段齐全
    assert doc["requirements"][0]["title"].startswith("需求")

    # 版本不存在 → 响亮报错
    with pytest.raises(VersionNotFoundError):
        await collect_version_assets(uuid.uuid4())


# ── 3) 幂等扩列：testpoint.version_id（sqlite 临时表）────────────

async def _create_testpoint_table(conn):
    await conn.execute_script(
        """
        CREATE TABLE IF NOT EXISTS mc_test_testpoint (
            id           TEXT PRIMARY KEY,
            code         TEXT NOT NULL,
            project_id   TEXT NOT NULL,
            requirement_id TEXT,
            title        TEXT NOT NULL,
            status       TEXT NOT NULL DEFAULT 'confirmed'
        )
        """
    )


@pytest_asyncio.fixture
async def raw_db():
    from tortoise import Tortoise

    await Tortoise.init(
        db_url="sqlite::memory:",
        modules={"testing_platform": ["testing_platform.generation.models"]},
    )
    try:
        yield
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_ensure_testpoint_version_column_idempotent(raw_db):
    from tortoise import Tortoise

    from testing_platform.generation import models as gm

    conn = Tortoise.get_connection("default")
    await _create_testpoint_table(conn)
    # 存量行（无 version_id）
    old_id = str(uuid.uuid4())
    await conn.execute_script(
        f"INSERT INTO mc_test_testpoint (id, code, project_id, title) "
        f"VALUES ('{old_id}', 'TP-0001', '{uuid.uuid4()}', '老测试点')"
    )

    first = await gm.ensure_testpoint_version_column(conn)
    assert first == ["version_id"], first
    # 幂等：二次不补
    assert await gm.ensure_testpoint_version_column(conn) == []

    cols = {r["name"] for r in await conn.execute_query_dict("PRAGMA table_info(mc_test_testpoint)")}
    assert "version_id" in cols
    # 旧数据保留
    rows = await conn.execute_query_dict(
        f"SELECT title FROM mc_test_testpoint WHERE id = '{old_id}'"
    )
    assert rows and rows[0]["title"] == "老测试点"
    # 新列可写
    new_id = str(uuid.uuid4())
    vid = str(uuid.uuid4())
    await conn.execute_script(
        f"UPDATE mc_test_testpoint SET version_id = '{vid}' WHERE id = '{old_id}'"
    )
    got = await conn.execute_query_dict(
        f"SELECT version_id FROM mc_test_testpoint WHERE id = '{old_id}'"
    )
    assert got[0]["version_id"] == vid