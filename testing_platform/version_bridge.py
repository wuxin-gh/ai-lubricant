"""版本资产只读聚合（D15，15-testing-integration.md §3.1/§3.5）。

**本模块是「版本 → 测试资产」的只读投影层**：给定 ``version_id``，把该版本
切片下的 需求 / 用例 / 场景 / 测试点 / 缺陷 五类资产聚合成一个文档，供
``/versions/:id`` 详情页的测试 tab 渲染。**只读、不搬数据**——资产本体仍归
``testing_platform`` 各子域（assets / generation / defects），本模块只做查询。

为什么放顶层而不是 projects/
----------------------------
聚合要 import 四个子域的 model（assets / generation / defects），放
``projects/`` 会让「项目/版本 CRUD」包依赖整个测试域；放顶层作为**桥接层**
（``version_bridge``）依赖方向更干净：projects（版本定义）← 本模块（聚合）
← 各资产子域。前端 /versions 页（D8 领地）通过 surface 方法
``project.version.assets`` 消费本模块，不直接 import。

version_id 关联现状（D15 盘点结论，2026-10-27）
------------------------------------------------
资产表带 ``version_id``（→ ``mc_test_project_version``，裸 UUID 无 FK）：

====== ===================== ==========================
表     model                 状态
====== ===================== ==========================
需求   TestRequirement       原有
用例   TestCase              原有
场景   TestScenario          原有
接口   TestApi               原有
缺陷   TestBug               原有（defects/models.py）
生成链 TestGenRun            原有
测试点 TestTestpoint         **D15 本次补齐**（generation/models.py DDL+model+幂等扩列）
====== ===================== ==========================

WorkTask 连接（15 §3.2，A2 领地边界）
------------------------------------
平台任务层 ``mc_work_task``（user_platform，**A2 领地，本模块不改**）尚无
``type`` 列。两层连接点约定：

- WorkTask.type 取值 ``test_execution``（**待 A2 在 mc_work_task.type 上扩**；
  本模块只提供 :func:`build_test_execution_work_task_payload` 纯函数构造载荷）；
- WorkTask ``custom_props.test_refs`` 挂
  ``{"test_task_run_id": ..., "gen_run_id": ...}``——与 taskflow ``refs`` 的
  ``gen_run_id`` 模式同构（26 号文已裁：共用正常数据表 + 额外字段标识）。
"""
from __future__ import annotations

import uuid as _uuid
from typing import Any, Mapping, Optional

__all__ = [
    "VersionAssetError",
    "VersionNotFoundError",
    "collect_version_assets",
    "build_test_execution_work_task_payload",
    "TEST_EXECUTION_TASK_TYPE",
]


class VersionAssetError(Exception):
    """版本资产聚合的领域错误基类。"""


class VersionNotFoundError(VersionAssetError, LookupError):
    """版本不存在。"""


#: WorkTask.type 的测试执行取值（**待 A2 在 mc_work_task.type 上扩列**）。
TEST_EXECUTION_TASK_TYPE = "test_execution"


def _as_uuid(value: Any, *, field: str) -> _uuid.UUID:
    try:
        return _uuid.UUID(str(value))
    except (TypeError, ValueError):
        raise VersionAssetError(f"{field} 不是合法 UUID：{value!r}") from None


async def collect_version_assets(version_id: Any, *, limit: int = 200) -> dict:
    """聚合一个版本切片下的全部测试资产（**只读**）。

    :param version_id: ``mc_test_project_version.id``
    :param limit: 每类资产的条目上限（默认 200；count 不受限，列表截断）。
    :returns: ``{version, counts, requirements, cases, scenarios, testpoints, bugs}``
        —— ``version`` 是版本行摘要（id/code/name/status/repositories）；
        各列表按 code 排序、截断到 ``limit``；``counts`` 是**全量计数**（不截断），
        面板徽章数据源。

    五张表全部按 ``version_id`` 等值过滤——version_id 本就是各资产的切片键
    （见模块 docstring 的盘点表），测试点列由 D15 本次补齐。
    """
    from tortoise.exceptions import DoesNotExist

    from .assets.models import TestCase, TestRequirement, TestScenario
    from .defects.models import TestBug
    from .generation.models import TestTestpoint
    from .projects.models import TestProjectVersion

    vid = _as_uuid(version_id, field="version_id")
    try:
        version = await TestProjectVersion.get(id=vid)
    except DoesNotExist:
        raise VersionNotFoundError(f"version 不存在：{version_id!r}") from None

    def _project(row: Any) -> dict:
        """每类资产的只读投影——只取列表渲染要的字段，不搬运全文（Tiptap 正文
        等大字段留在各自详情接口）。"""
        return {
            "id": str(row.id),
            "code": row.code,
            "title": getattr(row, "title", None) or getattr(row, "name", None),
            "status": row.status,
            "created_at": str(row.created_at) if row.created_at else None,
        }

    # 缺陷的字段名与资产不同（open_status 而非 status）；其余四类同名。
    bugs = await TestBug.filter(version_id=vid).order_by("code").limit(limit)
    bug_rows = [
        {
            "id": str(b.id), "code": b.code, "title": b.title,
            "status": b.status if hasattr(b, "status") else None,
            "severity": getattr(b, "severity", None),
            "created_at": str(b.created_at) if b.created_at else None,
        }
        for b in bugs
    ]

    requirement_rows = [ _project(r) for r in
        await TestRequirement.filter(version_id=vid).order_by("code").limit(limit) ]
    case_rows = [ _project(r) for r in
        await TestCase.filter(version_id=vid).order_by("code").limit(limit) ]
    scenario_rows = [ _project(r) for r in
        await TestScenario.filter(version_id=vid).order_by("code").limit(limit) ]
    testpoint_rows = [ _project(r) for r in
        await TestTestpoint.filter(version_id=vid).order_by("code").limit(limit) ]

    return {
        "version": {
            "id": str(version.id),
            "project_id": str(version.project_id),
            "version_code": version.version_code,
            "name": version.name,
            "status": version.status,
            "is_initial": version.is_initial,
        },
        "counts": {
            "requirements": await TestRequirement.filter(version_id=vid).count(),
            "cases": await TestCase.filter(version_id=vid).count(),
            "scenarios": await TestScenario.filter(version_id=vid).count(),
            "testpoints": await TestTestpoint.filter(version_id=vid).count(),
            "bugs": await TestBug.filter(version_id=vid).count(),
        },
        "requirements": requirement_rows,
        "cases": case_rows,
        "scenarios": scenario_rows,
        "testpoints": testpoint_rows,
        "bugs": bug_rows,
    }


def build_test_execution_work_task_payload(
    *,
    test_task_run: Mapping[str, Any],
    gen_run_id: Optional[Any] = None,
    version_id: Optional[Any] = None,
    title: Optional[str] = None,
    created_by: Any = None,
) -> dict:
    """构造「测试执行」WorkTask 的**创建载荷**（纯函数，不写库）。

    两层任务（``mc_test_task_run`` 环节层 / ``mc_work_task`` 平台任务层）的
    连接约定：WorkTask ``type=test_execution``、``custom_props.test_refs`` 挂
    测试域行 id。**type 列扩展在 A2 领地**（``user_platform/models_work_task.py``
    ——本模块不改它的文件），载荷按最终形状构造，A2 service 落库时直接消费。

    :param test_task_run: ``mc_test_task_run`` 行（id/code/title 至少其一）。
    :returns: ``{type, title, custom_props.test_refs, labels}`` ——与 WorkTask
        字段一一对应的 kwargs 子集。
    """
    run_id = str(test_task_run.get("id") or "")
    if not run_id:
        raise VersionAssetError("test_task_run.id 必填（WorkTask ↔ 测试任务连接键）")
    refs: dict[str, Any] = {"test_task_run_id": run_id}
    if gen_run_id:
        refs["gen_run_id"] = str(gen_run_id)
    if version_id:
        refs["version_id"] = str(version_id)
    return {
        "type": TEST_EXECUTION_TASK_TYPE,
        "title": title or str(test_task_run.get("title") or f"测试执行 {test_task_run.get('code') or run_id}"),
        "custom_props": {"test_refs": refs},
        "labels": ["testing"],
        "created_by": str(created_by) if created_by else None,
    }
