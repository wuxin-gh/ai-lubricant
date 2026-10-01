"""资产域（``01-asset-model.md``）：用例 / 场景 / 步骤 / 标签 的落库。

本包是 AI 测试平台资产侧的一等事实源（design §19「场景的唯一事实源是数据库」）：

* :mod:`~testing_platform.assets.models` —— Tortoise 模型 + 等价 DDL
  （``mc_test_*`` 表，``create_tables_via_pg()`` 兜底，模式同 knowledge）。
* :mod:`~testing_platform.assets.service` —— 异步 CRUD：code 自增、多对多
  链接、``get_scenario_full`` 组装引擎文档、``update_*`` 走 change_reason 变更门。
* :mod:`~testing_platform.assets.loader` —— ``PgScenarioLoader``，引擎
  ``ScenarioLoader`` 协议的 PG 实现，把场景喂给 ``ScenarioExecutor``。

对外表面::

    from testing_platform.assets import create_case, create_scenario, PgScenarioLoader
    case = await create_case(project_id=pid, title="...", confirm_source="doc", created_by=me)
    doc  = await get_scenario_full("SCN-0001")
    result = await ScenarioExecutor(PgScenarioLoader()).execute("SCN-0001", ctx)
"""
from __future__ import annotations

from .loader import PgScenarioLoader
from .models import (
    DDL,
    CASE_AUTOMATION_STATUSES,
    CASE_CONFIRM_SOURCES,
    CASE_STATUSES,
    CHANGE_ENTITY_TYPES,
    SCENARIO_EXEC_MODES,
    SCENARIO_STATUSES,
    STEP_TYPES,
    TAG_CATEGORIES,
    TestCase,
    TestCaseScenario,
    TestCaseTag,
    TestChangeRecord,
    TestScenario,
    TestScenarioStep,
    TestTag,
    create_tables_via_pg,
)
from .service import (
    AssetNotFoundError,
    AssetValidationError,
    CASE_CODE_PREFIX,
    CASE_EDITABLE_FIELDS,
    ChangeReasonRequiredError,
    SCENARIO_CODE_PREFIX,
    SCENARIO_EDITABLE_FIELDS,
    create_case,
    create_scenario,
    create_steps,
    create_tag,
    get_case,
    get_scenario,
    get_scenario_full,
    link_case_scenario,
    list_case_scenarios,
    list_case_tags,
    list_cases,
    list_changes,
    list_scenarios,
    list_steps,
    list_tags,
    record_change,
    tag_case,
    unlink_case_scenario,
    untag_case,
    update_case,
    update_scenario,
)

__all__ = [
    "AssetNotFoundError",
    "AssetValidationError",
    "CASE_AUTOMATION_STATUSES",
    "CASE_CODE_PREFIX",
    "CASE_CONFIRM_SOURCES",
    "CASE_EDITABLE_FIELDS",
    "CASE_STATUSES",
    "CHANGE_ENTITY_TYPES",
    "ChangeReasonRequiredError",
    "DDL",
    "PgScenarioLoader",
    "SCENARIO_CODE_PREFIX",
    "SCENARIO_EDITABLE_FIELDS",
    "SCENARIO_EXEC_MODES",
    "SCENARIO_STATUSES",
    "STEP_TYPES",
    "TAG_CATEGORIES",
    "TestCase",
    "TestCaseScenario",
    "TestCaseTag",
    "TestChangeRecord",
    "TestScenario",
    "TestScenarioStep",
    "TestTag",
    "create_case",
    "create_scenario",
    "create_steps",
    "create_tag",
    "create_tables_via_pg",
    "get_case",
    "get_scenario",
    "get_scenario_full",
    "link_case_scenario",
    "list_case_scenarios",
    "list_case_tags",
    "list_cases",
    "list_changes",
    "list_scenarios",
    "list_steps",
    "list_tags",
    "record_change",
    "tag_case",
    "unlink_case_scenario",
    "untag_case",
    "update_case",
    "update_scenario",
]