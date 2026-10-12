"""资产域 CRUD 服务（``01-asset-model.md`` §1–§4 + design §15.12 变更门）。

全异步、纯 service 层函数（无类状态），供 designer/coder 工作流与页面共用：

* **code 自动生成** —— ``TC-0001`` / ``SCN-0001``，按 ``project_id`` 内现有
  同前缀 code 的 max+1（§2/§3「稳定 ID」）。
* **多对多链接** —— :func:`link_case_scenario`（§2.1，``is_primary`` 单主场景）、
  :func:`tag_case`（§2.2）。
* **组装** —— :func:`get_scenario_full` 把场景 + 步骤拼成引擎
  ``ScenarioLoader`` 需要的文档形态（steps 按 ``seq`` 排序、``local_vars``/``flow``
  展平）。这是 :class:`testing_platform.assets.loader.PgScenarioLoader` 的唯一读取路径。
* **变更门** —— 所有 ``update_*`` 必须带 ``change_reason``，否则抛
  :class:`ChangeReasonRequiredError`；通过则写 ``mc_test_change_record``
  （``field_changes`` = 字段级 diff），并递增 ``version``（design §15.12
  「唯一的版本机制」）。

枚举取值集中在 :mod:`testing_platform.assets.models`（``*_STATUSES`` 等），
不在此重复硬编码。
"""
from __future__ import annotations

import json as _json
import uuid as _uuid
from typing import Any, Iterable, Mapping, Optional, Sequence

from tortoise.exceptions import DoesNotExist

from .models import (
    CASE_AUTOMATION_STATUSES,
    CASE_CONFIRM_SOURCES,
    CASE_ORIGINS,
    CASE_PRIORITIES,
    CASE_STATUSES,
    CASE_TEST_TYPES,
    CHANGE_ENTITY_TYPES,
    CUSTOM_TOOL_SCOPES,
    CUSTOM_TOOL_STATUSES,
    ENV_VARIABLE_TYPES,
    ENVIRONMENT_STATUSES,
    METHOD_MODULE_KINDS,
    METHOD_MODULE_STATUSES,
    REQUIREMENT_ORIGINS,
    REQUIREMENT_STATUSES,
    SCENARIO_STATUSES,
    STEP_TYPES,
    TAG_CATEGORIES,
    TRANSPORT_KINDS,
    TRANSPORT_STATUSES,
    TestCase,
    TestCaseScenario,
    TestCaseTag,
    TestChangeRecord,
    TestCustomTool,
    TestCustomToolVersion,
    TestDataset,
    TestEnvVariable,
    TestEnvironment,
    TestMethod,
    TestMethodModule,
    TestRequirement,
    TestScenario,
    TestScenarioStep,
    TestTag,
    TestTransport,
)

CASE_CODE_PREFIX = "TC-"
SCENARIO_CODE_PREFIX = "SCN-"
REQUIREMENT_CODE_PREFIX = "REQ-"

#: 关联表中「主场景」互斥：同一用例同时只能有一条 is_primary=true。
_PRIMARY_MARKER = "is_primary"


class AssetValidationError(ValueError):
    """入参不合法（枚举越界、缺必填、引用不存在）。

    继承 ``ValueError``：调用方可按标准值错误处理，无需再学一套新基类。
    """


class ChangeReasonRequiredError(AssetValidationError):
    """变更门未过：``update_*`` 未提供 ``change_reason``（design §15.12）。"""


class AssetNotFoundError(LookupError):
    """实体不存在。loader 负责翻译成引擎的 ``ScenarioNotFoundError``。"""


# ── 小工具 ──────────────────────────────────────────────────────
def _as_uuid(value: Any, *, field: str) -> _uuid.UUID:
    """把 str/UUID 归一为 UUID；非法即报错（不静默变 None）。"""
    if isinstance(value, _uuid.UUID):
        return value
    try:
        return _uuid.UUID(str(value))
    except (ValueError, TypeError, AttributeError) as exc:
        raise AssetValidationError(f"{field} 不是合法 UUID：{value!r}") from exc


def _maybe_uuid(value: Any, *, field: str) -> Optional[_uuid.UUID]:
    if value is None or value == "":
        return None
    return _as_uuid(value, field=field)


def _validate_enum(value: Any, allowed: Sequence[str], *, field: str, required: bool) -> Any:
    if value is None:
        if required:
            raise AssetValidationError(f"{field} 必填（可选值：{'/'.join(allowed)}）")
        return None
    if value not in allowed:
        raise AssetValidationError(f"{field}={value!r} 不在允许集合 {list(allowed)} 内")
    return value


def _jsonify(value: Any) -> Any:
    """JSONB 可写形态：UUID/datetime 等转字符串，容器递归。"""
    if isinstance(value, (_uuid.UUID,)):
        return str(value)
    if isinstance(value, Mapping):
        return {str(k): _jsonify(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_jsonify(v) for v in value]
    if isinstance(value, (int, float, bool, str)) or value is None:
        return value
    return str(value)


async def _next_code(model: Any, project_id: Any, prefix: str) -> str:
    """``prefix`` + 4 位递增（TC-0001 / SCN-0001），**按 project 内 max+1**。

    解析所有同前缀 code 取数值最大者再 +1 —— 不能用 ``order_by("-code")``，
    字典序下 ``TC-9999`` > ``TC-10000``，位数一涨就会撞号。
    """
    pid = _as_uuid(project_id, field="project_id")
    codes = await model.filter(project_id=pid).values_list("code", flat=True)
    numbers: list[int] = []
    for code in codes:
        if isinstance(code, str) and code.startswith(prefix):
            tail = code[len(prefix):]
            if tail.isdigit():
                numbers.append(int(tail))
    return f"{prefix}{(max(numbers) + 1) if numbers else 1:04d}"


# ── 标签（§1）────────────────────────────────────────────────────
async def create_tag(
    *,
    project_id: Any,
    name: str,
    category: str,
    code: Optional[str] = None,
    description: Optional[str] = None,
) -> TestTag:
    """建标签。``category`` 固定四类；``code`` 缺省取 ``name``（稳定 ID）。"""
    if not name:
        raise AssetValidationError("标签 name 必填")
    return await TestTag.create(
        project_id=_as_uuid(project_id, field="project_id"),
        code=code or name,
        name=name,
        category=_validate_enum(category, TAG_CATEGORIES, field="category", required=True),
        description=description,
    )


async def list_tags(project_id: Any, *, category: Optional[str] = None) -> list[TestTag]:
    """按项目列标签（可按 category 收窄）。"""
    qs = TestTag.filter(project_id=_as_uuid(project_id, field="project_id"))
    if category:
        qs = qs.filter(category=category)
    return await qs.order_by("category", "code")


# ── 用例（§2）────────────────────────────────────────────────────
async def create_case(
    *,
    project_id: Any,
    title: str,
    confirm_source: str,
    created_by: Any,
    intent: Optional[str] = None,
    preconditions: Optional[Mapping[str, Any]] = None,
    expected: Optional[Mapping[str, Any]] = None,
    steps: Optional[Sequence[Mapping[str, Any]]] = None,
    dataset_id: Optional[Any] = None,
    confirm_ref: Optional[Mapping[str, Any]] = None,
    origin: str = "manual",
    priority: Optional[str] = None,
    module: Optional[str] = None,
    feature: Optional[str] = None,
    version_id: Optional[Any] = None,
    requirement_id: Optional[Any] = None,
    test_type: Optional[str] = None,
    automation_status: str = "not_automated",
    status: str = "draft",
) -> TestCase:
    """建用例（业务视角：数据 + 步骤说明 + 场景引用 + 标签）。

    ``confirm_source`` 必填（§2 创建依据，过确认门）；``code`` 自动 ``TC-xxxx``。
    ``steps`` 是自然语言测试步骤说明（业务视角），与场景的可执行步骤分层。
    ``module`` 是分组维度；``version_id`` 关联版本（图谱/用例按版本过滤）。
    """
    if not title:
        raise AssetValidationError("用例 title 必填")
    return await TestCase.create(
        project_id=_as_uuid(project_id, field="project_id"),
        code=await _next_code(TestCase, project_id, CASE_CODE_PREFIX),
        title=title,
        intent=intent,
        preconditions=dict(preconditions or {}),
        expected=dict(expected or {}),
        steps=_clean_case_steps(steps),
        dataset_id=_maybe_uuid(dataset_id, field="dataset_id"),
        confirm_source=_validate_enum(
            confirm_source, CASE_CONFIRM_SOURCES, field="confirm_source", required=True
        ),
        confirm_ref=dict(confirm_ref or {}),
        origin=_validate_enum(origin or "manual", CASE_ORIGINS, field="origin", required=False)
        or "manual",
        priority=_validate_enum(priority, CASE_PRIORITIES, field="priority", required=False)
        if priority is not None
        else None,
        module=module,
        feature=feature,
        version_id=_maybe_uuid(version_id, field="version_id"),
        requirement_id=_maybe_uuid(requirement_id, field="requirement_id"),
        test_type=_validate_enum(test_type, CASE_TEST_TYPES, field="test_type", required=False)
        if test_type is not None
        else None,
        automation_status=_validate_enum(
            automation_status, CASE_AUTOMATION_STATUSES, field="automation_status", required=False
        )
        or "not_automated",
        status=_validate_enum(status, CASE_STATUSES, field="status", required=False) or "draft",
        created_by=_as_uuid(created_by, field="created_by"),
    )


async def get_case(case_id: Any) -> TestCase:
    try:
        return await TestCase.get(id=_as_uuid(case_id, field="case_id"))
    except DoesNotExist:
        raise AssetNotFoundError(f"用例不存在：{case_id!r}") from None


async def list_cases(project_id: Any, *, status: Optional[str] = None) -> list[TestCase]:
    qs = TestCase.filter(project_id=_as_uuid(project_id, field="project_id"))
    if status:
        qs = qs.filter(status=status)
    return await qs.order_by("code")


# ── 需求（主脊）─────────────────────────────────────────────────
async def create_requirement(
    *,
    project_id: Any,
    title: str,
    description: Optional[str] = None,
    acceptance_criteria: Optional[Sequence[Any]] = None,
    priority: Optional[str] = None,
    module: Optional[str] = None,
    version_id: Optional[Any] = None,
    origin: str = "manual",
    source_ref: Optional[Mapping[str, Any]] = None,
    status: str = "draft",
    created_by: Any = None,
) -> TestRequirement:
    """建需求（主脊）。``code`` 自动 ``REQ-xxxx``（项目内自增）。"""
    if not title:
        raise AssetValidationError("需求 title 必填")
    pid = _as_uuid(project_id, field="project_id")
    return await TestRequirement.create(
        project_id=pid,
        code=await _next_code(TestRequirement, pid, REQUIREMENT_CODE_PREFIX),
        title=title,
        description=description,
        acceptance_criteria=list(acceptance_criteria or []),
        priority=_validate_enum(priority, CASE_PRIORITIES, field="priority", required=False)
        if priority is not None
        else None,
        module=module,
        version_id=_maybe_uuid(version_id, field="version_id"),
        origin=_validate_enum(origin or "manual", REQUIREMENT_ORIGINS, field="origin", required=False)
        or "manual",
        source_ref=dict(source_ref or {}),
        status=_validate_enum(status, REQUIREMENT_STATUSES, field="status", required=False) or "draft",
        created_by=_maybe_uuid(created_by, field="created_by"),
    )


async def get_requirement(requirement_id: Any) -> TestRequirement:
    try:
        return await TestRequirement.get(id=_as_uuid(requirement_id, field="requirement_id"))
    except DoesNotExist:
        raise AssetNotFoundError(f"需求不存在：{requirement_id!r}") from None


async def list_requirements(
    project_id: Any, *, version_id: Optional[Any] = None, status: Optional[str] = None
) -> list[TestRequirement]:
    qs = TestRequirement.filter(project_id=_as_uuid(project_id, field="project_id"))
    if version_id:
        qs = qs.filter(version_id=_as_uuid(version_id, field="version_id"))
    if status:
        qs = qs.filter(status=status)
    return await qs.order_by("code")


REQUIREMENT_EDITABLE_FIELDS: tuple[str, ...] = (
    "title",
    "description",
    "acceptance_criteria",
    "priority",
    "module",
    "version_id",
    "origin",
    "source_ref",
    "status",
)


async def update_requirement(
    requirement_id: Any,
    *,
    change_reason: Optional[str] = None,
    propagation: Optional[Mapping[str, Any]] = None,
    rollback_ref: Optional[Any] = None,
    **values: Any,
) -> TestRequirement:
    """改需求（变更门强制）。"""
    requirement = await get_requirement(requirement_id)
    clean = _normalize_requirement_values(values)
    return await _apply_update(
        requirement,
        entity_type="requirement",
        allowed=REQUIREMENT_EDITABLE_FIELDS,
        values=clean,
        change_reason=change_reason,
        propagation=propagation,
        rollback_ref=rollback_ref,
    )


def _normalize_requirement_values(values: Mapping[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in values.items():
        if key == "status":
            value = _validate_enum(value, REQUIREMENT_STATUSES, field=key, required=True)
        elif key == "priority" and value is not None:
            value = _validate_enum(value, CASE_PRIORITIES, field=key, required=True)
        elif key == "origin":
            value = _validate_enum(value or "manual", REQUIREMENT_ORIGINS, field=key, required=False) or "manual"
        elif key == "acceptance_criteria":
            value = list(value or [])
        elif key == "source_ref":
            value = dict(value or {})
        elif key == "version_id":
            value = _maybe_uuid(value, field=key)
        out[key] = value
    return out


async def delete_requirement(requirement_id: Any) -> None:
    """删需求：把挂到它的产出（用例/场景/接口/缺陷）的 ``requirement_id`` 置空，再删需求行。

    不级联删产出——产出本身仍然有效，只是不再归属某个需求（前端显示为「未关联需求」）。
    """
    requirement = await get_requirement(requirement_id)
    rid = requirement.id
    await TestCase.filter(requirement_id=rid).update(requirement_id=None)
    await TestScenario.filter(requirement_id=rid).update(requirement_id=None)
    await TestTransport.filter(requirement_id=rid).update(requirement_id=None)
    try:
        from ..defects.models import TestBug as _B

        await _B.filter(requirement_id=rid).update(requirement_id=None)
    except Exception:  # noqa: BLE001 —— 缺陷域可选（表未建时忽略）
        pass
    await requirement.delete()


# ── 场景（§3）────────────────────────────────────────────────────
async def create_scenario(
    *,
    project_id: Any,
    name: str,
    purpose: Optional[str] = None,
    transport_id: Optional[Any] = None,
    env_id: Optional[Any] = None,
    version_id: Optional[Any] = None,
    requirement_id: Optional[Any] = None,
    local_vars: Optional[Mapping[str, Any]] = None,
    flow: Optional[Mapping[str, Any]] = None,
    status: str = "draft",
    code: Optional[str] = None,
) -> TestScenario:
    """建场景（实现视角：步骤集合 + 局部变量）。``code`` 自动 ``SCN-xxxx``。

    ``exec_mode`` 三模**已停用**（用户定版：执行语义下沉到步骤类型
    ai_judge/agent_action/agent_workflow）——不再写入，列走模型默认值。
    """
    if not name:
        raise AssetValidationError("场景 name 必填")
    return await TestScenario.create(
        project_id=_as_uuid(project_id, field="project_id"),
        code=code or await _next_code(TestScenario, project_id, SCENARIO_CODE_PREFIX),
        name=name,
        purpose=purpose,
        transport_id=_maybe_uuid(transport_id, field="transport_id"),
        env_id=_maybe_uuid(env_id, field="env_id"),
        version_id=_maybe_uuid(version_id, field="version_id"),
        requirement_id=_maybe_uuid(requirement_id, field="requirement_id"),
        local_vars=dict(local_vars or {}),
        flow=dict(flow or {}),
        status=_validate_enum(status, SCENARIO_STATUSES, field="status", required=False) or "draft",
    )


async def get_scenario(scenario_id: Any) -> TestScenario:
    """按 UUID 主键或 ``SCN-xxxx`` code 取场景（前置场景常以 code 引用）。"""
    lookup: dict[str, Any]
    try:
        lookup = {"id": _as_uuid(scenario_id, field="scenario_id")}
    except AssetValidationError:
        lookup = {"code": str(scenario_id)}
    try:
        return await TestScenario.get(**lookup)
    except DoesNotExist:
        raise AssetNotFoundError(f"场景不存在：{scenario_id!r}") from None


async def list_scenarios(project_id: Any, *, status: Optional[str] = None) -> list[TestScenario]:
    qs = TestScenario.filter(project_id=_as_uuid(project_id, field="project_id"))
    if status:
        qs = qs.filter(status=status)
    return await qs.order_by("code")


# ── 步骤（§4）────────────────────────────────────────────────────
async def create_steps(scenario_id: Any, steps: Sequence[Mapping[str, Any]]) -> list[TestScenarioStep]:
    """批量建步骤（§4）。

    每个 step 支持 ``step_key`` / ``seq`` / ``name`` / ``description`` / ``type``
    / ``params`` / ``post_checks`` / ``on_error`` / ``enabled``。

    * ``step_key`` 必填且场景内唯一（被 ``flow`` 引用）。
    * ``seq`` 缺省续接场景内现有最大 seq（步长 10）——顺序唯一真相，不靠插入顺序。
    * ``post_checks`` **必填 ≥1** 由校验器负责，本层不强制（模型层不重复规则）。
    """
    scenario = await get_scenario(scenario_id)
    if not steps:
        return []

    existing = await TestScenarioStep.filter(scenario_id=scenario.id).values_list("seq", "step_key")
    existing_seqs = [row[0] for row in existing if isinstance(row[0], int)]
    existing_keys = {str(row[1]) for row in existing if row[1] is not None}
    next_seq = (max(existing_seqs) if existing_seqs else 0) + 10

    seen_keys: set[str] = set()
    rows: list[TestScenarioStep] = []
    for index, raw in enumerate(steps):
        step = dict(raw)
        step_key = str(step.get("step_key") or "").strip()
        if not step_key:
            raise AssetValidationError(f"steps[{index}] 缺少 step_key")
        if step_key in seen_keys or step_key in existing_keys:
            raise AssetValidationError(f"step_key 重复：{step_key!r}（场景内必须唯一）")
        seen_keys.add(step_key)
        step_type = step.get("type")
        if step_type is None:
            raise AssetValidationError(f"steps[{index}]（{step_key}）缺少 type")
        _validate_enum(step_type, STEP_TYPES, field=f"steps[{index}].type", required=True)

        seq = step.get("seq")
        if seq is None:
            seq = next_seq
            next_seq += 10
        elif isinstance(seq, bool) or not isinstance(seq, int):
            raise AssetValidationError(f"steps[{index}].seq 必须是整数：{seq!r}")

        enabled = step.get("enabled", True)
        if not isinstance(enabled, bool):
            raise AssetValidationError(f"steps[{index}].enabled 必须是布尔值：{enabled!r}")

        rows.append(
            TestScenarioStep(
                scenario_id=scenario.id,
                step_key=step_key,
                seq=int(seq),
                name=step.get("name"),
                description=step.get("description"),
                type=step_type,
                params=dict(step.get("params") or {}),
                pre_cond=list(step.get("pre_cond") or []),
                post_checks=list(step.get("post_checks") or []),
                post_cond=list(step.get("post_cond") or []),
                on_error=step.get("on_error"),
                enabled=enabled,
            )
        )

    new_seqs = [r.seq for r in rows]
    if len(set(new_seqs)) != len(new_seqs):
        raise AssetValidationError("steps 内 seq 重复（顺序唯一真相，必须互异）")
    clash = sorted(set(new_seqs) & set(existing_seqs))
    if clash:
        raise AssetValidationError(f"seq 与场景现有步骤冲突：{clash}（seq 是唯一顺序真相）")

    await TestScenarioStep.bulk_create(rows)
    # Tortoise 1.1.7 的 bulk_create 不返回实例；返回我们构造好的 rows
    # （已带 seq/step_key 等业务字段，供调用方免二次查询）。
    return rows


async def list_steps(scenario_id: Any) -> list[TestScenarioStep]:
    """场景步骤，按 ``seq`` 升序（唯一顺序真相）。"""
    scenario = await get_scenario(scenario_id)
    return await TestScenarioStep.filter(scenario_id=scenario.id).order_by("seq")


# ── 多对多链接（§2.1 / §2.2）─────────────────────────────────────
async def link_case_scenario(
    case_id: Any,
    scenario_id: Any,
    *,
    is_primary: bool = False,
    order: int = 0,
) -> TestCaseScenario:
    """用例↔场景关联（§2.1，幂等：重复链接返回既有行）。

    ``is_primary=True`` 时清掉同用例其它行的主场景标记——「默认执行」只允许一个。
    """
    case = await get_case(case_id)
    scenario = await get_scenario(scenario_id)
    if not isinstance(order, int):
        raise AssetValidationError(f"order 必须是整数：{order!r}")

    link = await TestCaseScenario.filter(case_id=case.id, scenario_id=scenario.id).first()
    if link is None:
        link = await TestCaseScenario.create(
            case_id=case.id,
            scenario_id=scenario.id,
            is_primary=bool(is_primary),
            order=order,
        )
    else:
        link.is_primary = bool(is_primary)
        link.order = order
        await link.save()

    if is_primary:
        await (
            TestCaseScenario.filter(case_id=case.id)
            .exclude(id=link.id)
            .update(**{_PRIMARY_MARKER: False})
        )
    return link


async def unlink_case_scenario(case_id: Any, scenario_id: Any) -> int:
    """解除用例↔场景关联，返回删除行数。"""
    case = await get_case(case_id)
    scenario = await get_scenario(scenario_id)
    return await TestCaseScenario.filter(case_id=case.id, scenario_id=scenario.id).delete()


async def tag_case(case_id: Any, tag_id: Any) -> TestCaseTag:
    """用例↔标签（§2.2，幂等：重复打标返回既有行）。"""
    case = await get_case(case_id)
    try:
        tag = await TestTag.get(id=_as_uuid(tag_id, field="tag_id"))
    except DoesNotExist:
        raise AssetNotFoundError(f"标签不存在：{tag_id!r}") from None
    link, _created = await TestCaseTag.get_or_create(case_id=case.id, tag_id=tag.id)
    return link


async def untag_case(case_id: Any, tag_id: Any) -> int:
    case = await get_case(case_id)
    tag = await TestTag.get(id=_as_uuid(tag_id, field="tag_id"))
    return await TestCaseTag.filter(case_id=case.id, tag_id=tag.id).delete()


async def list_case_tags(case_id: Any) -> list[TestTag]:
    """用例的标签列表（供任务按 category 组合选例）。"""
    case = await get_case(case_id)
    links = await TestCaseTag.filter(case_id=case.id)
    tag_ids = [link.tag_id for link in links]
    if not tag_ids:
        return []
    return await TestTag.filter(id__in=tag_ids).order_by("category", "code")


async def list_case_scenarios(case_id: Any) -> list[TestCaseScenario]:
    case = await get_case(case_id)
    return await TestCaseScenario.filter(case_id=case.id).order_by("order", "scenario_id")


async def list_case_scenarios_full(case_id: Any) -> list[dict[str, Any]]:
    """用例↔场景关联 + 场景详情（§2.1）。

    :func:`list_case_scenarios` 只返链接行（``TestCaseScenario``）；本函数把
    关联行与 ``mc_test_scenario`` join 起来，每项同时携带链接语义
    （``id/case_id/scenario_id/is_primary/order``）与场景展示字段
    （``code/name/status``），供用例详情抽屉一次取全（免二次查场景列表）。
    场景已删时场景字段置 ``None``（关联行仍在，不报错）。
    """
    case = await get_case(case_id)
    links = await TestCaseScenario.filter(case_id=case.id).order_by("order", "scenario_id")
    if not links:
        return []
    scenario_ids = [link.scenario_id for link in links]
    scenarios = await TestScenario.filter(id__in=scenario_ids)
    by_id = {row.id: row for row in scenarios}
    documents: list[dict[str, Any]] = []
    for link in links:
        scenario = by_id.get(link.scenario_id)
        documents.append(
            {
                "id": str(link.id),
                "case_id": str(link.case_id),
                "scenario_id": str(link.scenario_id),
                "is_primary": bool(link.is_primary),
                "order": int(link.order or 0),
                "code": scenario.code if scenario else None,
                "name": scenario.name if scenario else None,
                "status": scenario.status if scenario else None,
            }
        )
    return documents


# ── 组装：引擎可读的场景文档 ─────────────────────────────────────
def _step_document(step: TestScenarioStep) -> dict[str, Any]:
    """步骤行 → 引擎 step dict（``executor._normalize_steps`` 可读）。

    只出 §4.1 的通用字段；``post_cond`` 不落列（本表无该字段），故不伪造。
    """
    return {
        "id": str(step.id),
        "step_key": step.step_key,
        "seq": step.seq,
        "name": step.name,
        "description": step.description or "",
        "type": step.type,
        "params": dict(step.params or {}),
        "pre_cond": list(step.pre_cond or []),
        "post_checks": list(step.post_checks or []),
        "post_cond": list(step.post_cond or []),
        "on_error": step.on_error,
        "enabled": bool(step.enabled),
    }


async def get_scenario_full(scenario_id: Any) -> dict[str, Any]:
    """场景 + 步骤 → 引擎 ``ScenarioLoader`` 需要的文档形态。

    * ``steps`` 按 ``seq`` 升序（顺序唯一真相）；
    * ``local_vars`` / ``flow`` 直接展平为 dict（JSONB 原样，供引擎读取）；
    * 另附 ``case_ids``（引用该场景的用例，§2.1 反向），供执行期填
      ``ExecutionContext.case_refs``。
    """
    scenario = await get_scenario(scenario_id)
    steps = await TestScenarioStep.filter(scenario_id=scenario.id).order_by("seq")
    links = await TestCaseScenario.filter(scenario_id=scenario.id).order_by("order")

    return {
        "id": str(scenario.id),
        "code": scenario.code,
        "project_id": str(scenario.project_id),
        "name": scenario.name,
        "purpose": scenario.purpose,
        "transport_id": str(scenario.transport_id) if scenario.transport_id else None,
        "env_id": str(scenario.env_id) if scenario.env_id else None,
        "local_vars": dict(scenario.local_vars or {}),
        "flow": dict(scenario.flow or {}),
        "exec_mode": scenario.exec_mode,
        "status": scenario.status,
        "version": scenario.version,
        "case_ids": [str(link.case_id) for link in links],
        "steps": [_step_document(step) for step in steps],
    }


# ── 变更门（design §15.12）───────────────────────────────────────
async def record_change(
    entity_type: str,
    entity_id: Any,
    *,
    change_reason: str,
    field_changes: Optional[Mapping[str, Any]] = None,
    propagation: Optional[Mapping[str, Any]] = None,
    rollback_ref: Optional[Any] = None,
) -> TestChangeRecord:
    """写一条变更记录。``change_reason`` 为空即变更门拦截。"""
    _validate_enum(entity_type, CHANGE_ENTITY_TYPES, field="entity_type", required=True)
    if not change_reason or not str(change_reason).strip():
        raise ChangeReasonRequiredError("change_reason 必填（一切变更 → 变更门，design 十八）")
    return await TestChangeRecord.create(
        entity_type=entity_type,
        entity_id=_as_uuid(entity_id, field="entity_id"),
        change_reason=str(change_reason).strip(),
        field_changes=_jsonify(dict(field_changes or {})),
        propagation=_jsonify(dict(propagation or {})),
        rollback_ref=_jsonify(rollback_ref) if rollback_ref is not None else None,
    )


async def _apply_update(
    instance: Any,
    *,
    entity_type: str,
    allowed: Iterable[str],
    values: Mapping[str, Any],
    change_reason: Optional[str],
    propagation: Optional[Mapping[str, Any]] = None,
    rollback_ref: Optional[Any] = None,
) -> Any:
    """update 通用流程：变更门 → 白名单校验 → 赋值（先取 old 算 diff）→
    ``version+1`` → 落 ``mc_test_change_record``。"""
    if not change_reason or not str(change_reason).strip():
        raise ChangeReasonRequiredError(
            f"{entity_type}.update 必须提供 change_reason（design §15.12 变更门）"
        )
    allowed_set = set(allowed)
    unknown = [key for key in values if key not in allowed_set]
    if unknown:
        raise AssetValidationError(
            f"{entity_type} 不允许修改字段：{unknown}（可改：{sorted(allowed_set)}）"
        )
    if not values:
        raise AssetValidationError(f"{entity_type} update 未提供任何字段")

    # 字段级 diff：赋值前抓 old，只留真变了的字段（design §15.12 field_changes）
    field_changes: dict[str, dict[str, Any]] = {}
    for key, new_value in values.items():
        old_value = getattr(instance, key)
        if old_value != new_value:
            field_changes[key] = {"from": _jsonify(old_value), "to": _jsonify(new_value)}
        setattr(instance, key, new_value)

    instance.version = int(instance.version or 1) + 1
    await instance.save()

    await record_change(
        entity_type,
        instance.id,
        change_reason=change_reason,
        field_changes=field_changes,
        propagation=propagation,
        rollback_ref=rollback_ref,
    )
    return instance


def _clean_case_steps(steps: Optional[Sequence[Mapping[str, Any]]]) -> list[dict[str, Any]]:
    """用例步骤说明归一：每项 ``{seq, action, expected}``（自然语言，非可执行）。

    丢弃全空行；``seq`` 缺省按顺序补 1,2,3…；只保留这三个键（前端行模型对齐）。
    """
    if not steps:
        return []
    out: list[dict[str, Any]] = []
    for i, raw in enumerate(steps):
        if not isinstance(raw, Mapping):
            continue
        action = str(raw.get("action") or "").strip()
        expected = str(raw.get("expected") or "").strip()
        if not action and not expected:
            continue
        seq = raw.get("seq")
        try:
            seq = int(seq) if seq is not None else len(out) + 1
        except (TypeError, ValueError):
            seq = len(out) + 1
        out.append({"seq": seq, "action": action, "expected": expected})
    return out


CASE_EDITABLE_FIELDS: tuple[str, ...] = (
    "title",
    "intent",
    "preconditions",
    "expected",
    "steps",
    "dataset_id",
    "confirm_source",
    "confirm_ref",
    "origin",
    "priority",
    "module",
    "feature",
    "version_id",
    "requirement_id",
    "test_type",
    "automation_status",
    "status",
)

SCENARIO_EDITABLE_FIELDS: tuple[str, ...] = (
    "name",
    "purpose",
    "transport_id",
    "env_id",
    "version_id",
    "requirement_id",
    "local_vars",
    "flow",
    "status",
)


async def update_case(
    case_id: Any,
    *,
    change_reason: Optional[str] = None,
    propagation: Optional[Mapping[str, Any]] = None,
    rollback_ref: Optional[Any] = None,
    **values: Any,
) -> TestCase:
    """改用例（§17.1 ``case.update``：必填 change_reason，触发传导）。"""
    case = await get_case(case_id)
    clean = _normalize_case_values(values)
    return await _apply_update(
        case,
        entity_type="case",
        allowed=CASE_EDITABLE_FIELDS,
        values=clean,
        change_reason=change_reason,
        propagation=propagation,
        rollback_ref=rollback_ref,
    )


async def update_scenario(
    scenario_id: Any,
    *,
    change_reason: Optional[str] = None,
    propagation: Optional[Mapping[str, Any]] = None,
    rollback_ref: Optional[Any] = None,
    **values: Any,
) -> TestScenario:
    """改场景（§17.1 ``scenario.update``：记录原因；AI 改完须重过校验门 + 重跑）。"""
    scenario = await get_scenario(scenario_id)
    clean = _normalize_scenario_values(values)
    return await _apply_update(
        scenario,
        entity_type="scenario",
        allowed=SCENARIO_EDITABLE_FIELDS,
        values=clean,
        change_reason=change_reason,
        propagation=propagation,
        rollback_ref=rollback_ref,
    )


def _normalize_case_values(values: Mapping[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in values.items():
        if key == "confirm_source":
            value = _validate_enum(value, CASE_CONFIRM_SOURCES, field=key, required=True)
        elif key == "status":
            value = _validate_enum(value, CASE_STATUSES, field=key, required=True)
        elif key == "automation_status":
            value = _validate_enum(value, CASE_AUTOMATION_STATUSES, field=key, required=True)
        elif key == "priority" and value is not None:
            value = _validate_enum(value, CASE_PRIORITIES, field=key, required=True)
        elif key == "test_type" and value is not None:
            value = _validate_enum(value, CASE_TEST_TYPES, field=key, required=True)
        elif key == "origin":
            value = _validate_enum(value or "manual", CASE_ORIGINS, field=key, required=False) or "manual"
        elif key == "steps":
            value = _clean_case_steps(value)
        elif key in {"preconditions", "expected", "confirm_ref"}:
            value = dict(value or {})
        elif key in {"dataset_id", "version_id", "requirement_id"}:
            value = _maybe_uuid(value, field=key)
        out[key] = value
    return out


def _normalize_scenario_values(values: Mapping[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in values.items():
        if key == "exec_mode":
            # 三模已停用（执行语义下沉到步骤类型）——静默丢弃，不写库、不报错。
            continue
        if key == "status":
            value = _validate_enum(value, SCENARIO_STATUSES, field=key, required=True)
        elif key in {"local_vars", "flow"}:
            value = dict(value or {})
        elif key in {"transport_id", "env_id", "version_id", "requirement_id"}:
            value = _maybe_uuid(value, field=key)
        out[key] = value
    return out


async def list_changes(
    entity_type: str,
    entity_id: Any,
) -> list[TestChangeRecord]:
    """某实体的变更历史（版本真相；可据此重建任意时刻状态）。"""
    return await TestChangeRecord.filter(
        entity_type=entity_type, entity_id=_as_uuid(entity_id, field="entity_id")
    ).order_by("-created_at")


# ── 传输层 / 接口管理（design §15.4）──────────────────────────
async def create_transport(
    *,
    project_id: Any,
    code: str,
    kind: str = "http",
    description: Optional[str] = None,
    module: Optional[str] = None,
    requirement_id: Optional[Any] = None,
    auth: Optional[Mapping[str, Any]] = None,
    common_headers: Optional[Mapping[str, Any]] = None,
    common_params: Optional[Mapping[str, Any]] = None,
    path_rewrite: Optional[Mapping[str, Any]] = None,
    status: str = "draft",
) -> TestTransport:
    """建传输层（接口管理）。``code`` 是稳定 ID（接口导入用 ``endpoint_<method>_<path>``）。"""
    if not code:
        raise AssetValidationError("传输层 code 必填")
    return await TestTransport.create(
        project_id=_as_uuid(project_id, field="project_id"),
        code=str(code),
        kind=_validate_enum(kind, TRANSPORT_KINDS, field="kind", required=False) or "http",
        description=description,
        module=module,
        requirement_id=_maybe_uuid(requirement_id, field="requirement_id"),
        auth=_jsonify(dict(auth or {})),
        common_headers=_jsonify(dict(common_headers or {})),
        common_params=_jsonify(dict(common_params or {})),
        path_rewrite=_jsonify(dict(path_rewrite or {})),
        status=_validate_enum(status, TRANSPORT_STATUSES, field="status", required=False) or "draft",
    )


async def get_transport(transport_id: Any) -> TestTransport:
    """按 UUID 主键或 ``code`` 取传输层。"""
    lookup: dict[str, Any]
    try:
        lookup = {"id": _as_uuid(transport_id, field="transport_id")}
    except AssetValidationError:
        lookup = {"code": str(transport_id)}
    try:
        return await TestTransport.get(**lookup)
    except DoesNotExist:
        raise AssetNotFoundError(f"传输层不存在：{transport_id!r}") from None


async def list_transports(
    project_id: Any, *, kind: Optional[str] = None, status: Optional[str] = None
) -> list[TestTransport]:
    """按项目列传输层（可按 kind/status 收窄），code 升序。"""
    qs = TestTransport.filter(project_id=_as_uuid(project_id, field="project_id"))
    if kind:
        qs = qs.filter(kind=kind)
    if status:
        qs = qs.filter(status=status)
    return await qs.order_by("code")


TRANSPORT_EDITABLE_FIELDS: tuple[str, ...] = (
    "code",
    "kind",
    "description",
    "module",
    "requirement_id",
    "auth",
    "common_headers",
    "common_params",
    "path_rewrite",
    "status",
)


async def update_transport(
    transport_id: Any,
    *,
    change_reason: Optional[str] = None,
    propagation: Optional[Mapping[str, Any]] = None,
    rollback_ref: Optional[Any] = None,
    **values: Any,
) -> TestTransport:
    """改传输层（变更门强制）。"""
    transport = await get_transport(transport_id)
    clean = _normalize_transport_values(values)
    return await _apply_update(
        transport,
        entity_type="transport",
        allowed=TRANSPORT_EDITABLE_FIELDS,
        values=clean,
        change_reason=change_reason,
        propagation=propagation,
        rollback_ref=rollback_ref,
    )


def _normalize_transport_values(values: Mapping[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in values.items():
        if key == "kind":
            value = _validate_enum(value, TRANSPORT_KINDS, field=key, required=True)
        elif key == "status":
            value = _validate_enum(value, TRANSPORT_STATUSES, field=key, required=True)
        elif key in {"auth", "common_headers", "common_params", "path_rewrite"}:
            value = _jsonify(dict(value or {}))
        elif key == "requirement_id":
            value = _maybe_uuid(value, field=key)
        out[key] = value
    return out


async def delete_transport(transport_id: Any) -> int:
    """删除传输层，返回删除行数（0 = 不存在）。"""
    transport = await get_transport(transport_id)
    return await TestTransport.filter(id=transport.id).delete()


# ── 方法脚本模块 / 方法注册表（§5.1）───────────────────────────
async def create_method_module(
    *,
    code: str,
    kind: str = "base",
    name: Optional[str] = None,
    project_id: Optional[Any] = None,
    description: Optional[str] = None,
    source: str = "",
    async_native: bool = False,
    status: str = "draft",
) -> TestMethodModule:
    """建方法脚本模块。

    ``kind=base`` 必须是全局（``project_id=None``）；``kind=project`` 必须绑项目——
    基础库是平台提供的、项目库是项目特有的（§5.1 分类）。
    """
    if not code:
        raise AssetValidationError("方法模块 code 必填（形如 base.crypto / proj.payment）")
    module_kind = _validate_enum(kind, METHOD_MODULE_KINDS, field="kind", required=True)
    pid = _maybe_uuid(project_id, field="project_id")
    if module_kind == "base" and pid is not None:
        raise AssetValidationError("kind=base 属平台基础库，project_id 必须为空（全局）")
    if module_kind == "project" and pid is None:
        raise AssetValidationError("kind=project 必须绑定 project_id")
    return await TestMethodModule.create(
        project_id=pid,
        code=str(code),
        kind=module_kind,
        name=name or str(code),
        description=description,
        source=source or "",
        async_native=bool(async_native),
        status=_validate_enum(
            status, METHOD_MODULE_STATUSES, field="status", required=False
        )
        or "draft",
    )


async def get_method_module(module_id: Any) -> TestMethodModule:
    """按 UUID 主键或 ``code`` 取方法模块。"""
    lookup: dict[str, Any]
    try:
        lookup = {"id": _as_uuid(module_id, field="module_id")}
    except AssetValidationError:
        lookup = {"code": str(module_id)}
    try:
        return await TestMethodModule.get(**lookup)
    except DoesNotExist:
        raise AssetNotFoundError(f"方法模块不存在：{module_id!r}") from None


async def list_method_modules(
    project_id: Optional[Any] = None, *, kind: Optional[str] = None
) -> list[TestMethodModule]:
    """列方法模块。``project_id=None`` 只列全局（base）模块；给定时列该项目 + 全局。"""
    qs = TestMethodModule.all()
    if project_id is not None:
        pid = _as_uuid(project_id, field="project_id")
        qs = qs.filter(models_q_project(pid))
    elif kind == "base":
        qs = qs.filter(project_id=None)
    if kind:
        qs = qs.filter(kind=kind)
    return await qs.order_by("kind", "code")


def models_q_project(pid: Any) -> Any:
    """``project_id = pid OR project_id IS NULL``（全局 + 本项目）。"""
    from tortoise.expressions import Q

    return Q(project_id=pid) | Q(project_id=None)


async def create_method(
    *,
    module_id: Any,
    name: str,
    signature: Optional[Mapping[str, Any]] = None,
    full_ref: Optional[str] = None,
    is_async: bool = False,
    description: Optional[str] = None,
) -> TestMethod:
    """在模块内注册方法。``full_ref`` 缺省取 ``<module.code>.<name>``（§5.1）。"""
    if not name:
        raise AssetValidationError("方法 name 必填")
    module = await get_method_module(module_id)
    return await TestMethod.create(
        module=module,
        name=str(name),
        full_ref=full_ref or f"{module.code}.{name}",
        signature=_jsonify(dict(signature or {})),
        is_async=bool(is_async),
        description=description,
    )


async def list_methods(module_id: Optional[Any] = None) -> list[TestMethod]:
    """列方法（可按模块收窄），``full_ref`` 升序。"""
    qs = TestMethod.all()
    if module_id is not None:
        module = await get_method_module(module_id)
        qs = qs.filter(module=module)
    return await qs.order_by("full_ref")


# ── 数据集（§6 / design §15.4）─────────────────────────────────
async def create_dataset(
    *,
    project_id: Any,
    code: str,
    schema: Optional[Mapping[str, Any]] = None,
    rows: Optional[Any] = None,
) -> TestDataset:
    """建数据集（参数化数据：schema 定义字段类型，rows 是多组数据）。"""
    if not code:
        raise AssetValidationError("数据集 code 必填")
    return await TestDataset.create(
        project_id=_as_uuid(project_id, field="project_id"),
        code=str(code),
        schema=_jsonify(dict(schema or {})),
        rows=_jsonify(list(rows or [])),
    )


async def get_dataset(dataset_id: Any) -> TestDataset:
    """按 UUID 主键或 ``code`` 取数据集。"""
    lookup: dict[str, Any]
    try:
        lookup = {"id": _as_uuid(dataset_id, field="dataset_id")}
    except AssetValidationError:
        lookup = {"code": str(dataset_id)}
    try:
        return await TestDataset.get(**lookup)
    except DoesNotExist:
        raise AssetNotFoundError(f"数据集不存在：{dataset_id!r}") from None


async def list_datasets(project_id: Any) -> list[TestDataset]:
    """按项目列数据集，code 升序。"""
    qs = TestDataset.filter(project_id=_as_uuid(project_id, field="project_id"))
    return await qs.order_by("code")


DATASET_EDITABLE_FIELDS: tuple[str, ...] = ("code", "schema", "rows")


async def update_dataset(
    dataset_id: Any,
    *,
    change_reason: Optional[str] = None,
    propagation: Optional[Mapping[str, Any]] = None,
    rollback_ref: Optional[Any] = None,
    **values: Any,
) -> TestDataset:
    """改数据集（变更门强制）。"""
    dataset = await get_dataset(dataset_id)
    clean: dict[str, Any] = {}
    for key, value in values.items():
        if key == "schema":
            value = _jsonify(dict(value or {}))
        elif key == "rows":
            value = _jsonify(list(value or []))
        clean[key] = value
    return await _apply_update(
        dataset,
        entity_type="dataset",
        allowed=DATASET_EDITABLE_FIELDS,
        values=clean,
        change_reason=change_reason,
        propagation=propagation,
        rollback_ref=rollback_ref,
    )


# ── 环境管理（design §15.4 / 05：分层继承 + 密钥脱敏）────────────
#: 密钥脱敏掩码（05 §5：读取接口脱敏）
SECRET_MASK = "***"


def mask_secret_value(value: Any) -> Any:
    """密钥变量读取时脱敏：字符串保留末 4 位，其余一律 ``***``。

    ``is_secret=true`` 的变量在**读取接口**返回脱敏形态（05 §5），
    引擎执行时由服务端注入真值（本函数只用于读面/日志面）。
    """
    if isinstance(value, str) and value:
        return f"{SECRET_MASK}{value[-4:]}"
    return SECRET_MASK


class EnvironmentCycleError(AssetValidationError):
    """环境继承成环：父链出现自身（05 §3「防循环继承」）。

    写入时校验（创建/修改 ``parent_id``），父链不得出现自身。
    """


class EnvironmentNotFoundError(AssetNotFoundError):
    """环境不存在。"""


ENVIRONMENT_EDITABLE_FIELDS: tuple[str, ...] = (
    "code",
    "name",
    "description",
    "parent_id",
    "is_default",
    "status",
)


async def create_environment(
    *,
    project_id: Any,
    code: str,
    name: str,
    parent_id: Optional[Any] = None,
    description: Optional[str] = None,
    is_default: bool = False,
    status: str = "active",
    created_by: Optional[Any] = None,
) -> TestEnvironment:
    """建环境（05 §2.1）。``parent_id`` 空 = 根基线，非空 = 环境组/具体环境。

    **防循环继承**：写入时从 ``parent_id`` 向上回溯，若父链出现
    新建环境自身即拒绝（本函数新建无 id，故只校验父链本身不重复 +
    父环境必须属于同一项目）。
    """
    pid = _as_uuid(project_id, field="project_id")
    if not code:
        raise AssetValidationError("环境 code 必填（dev / staging / prod_sim）")
    if not name:
        raise AssetValidationError("环境 name 必填")
    env_status = _validate_enum(status, ENVIRONMENT_STATUSES, field="status", required=False) or "active"

    parent: Optional[TestEnvironment] = None
    if parent_id not in (None, ""):
        parent = await get_environment(parent_id)
        if str(parent.project_id) != str(pid):
            raise AssetValidationError("环境父级必须属于同一项目（分层继承按项目隔离）")
        # 父链本身不允许重复（新建环境还没有 id，只要父链无环即可）
        await _assert_parent_chain_acyclic(parent, None)

    env = await TestEnvironment.create(
        project_id=pid,
        code=str(code),
        name=name,
        parent=parent,
        description=description,
        is_default=bool(is_default),
        status=env_status,
        created_by=_maybe_uuid(created_by, field="created_by"),
    )
    if is_default:
        await _clear_other_defaults(pid, exclude_id=env.id)
    return env


async def get_environment(env_id: Any) -> TestEnvironment:
    """按 UUID 主键或 ``code`` 取环境。"""
    lookup: dict[str, Any]
    try:
        lookup = {"id": _as_uuid(env_id, field="env_id")}
    except AssetValidationError:
        lookup = {"code": str(env_id)}
    try:
        return await TestEnvironment.get(**lookup)
    except DoesNotExist:
        raise EnvironmentNotFoundError(f"环境不存在：{env_id!r}") from None


async def list_environments(
    project_id: Any, *, status: Optional[str] = None, include_archived: bool = False
) -> list[TestEnvironment]:
    """按项目列环境（按 code 升序）。

    ``status=None`` 默认只列 ``active``；要含 archived 传 ``include_archived=True``
    或显式 ``status="archived"``。
    """
    pid = _as_uuid(project_id, field="project_id")
    qs = TestEnvironment.filter(project_id=pid)
    if status:
        qs = qs.filter(status=_validate_enum(status, ENVIRONMENT_STATUSES, field="status", required=True))
    elif not include_archived:
        qs = qs.filter(status="active")
    return await qs.order_by("code")


async def _assert_parent_chain_acyclic(env: TestEnvironment, target_id: Any) -> None:
    """从 ``env`` 沿 parent 链向上回溯，防成环（05 §3）。

    ``target_id`` 是待写入环境的 id（修改时是自身 id）——若父链上出现
    ``target_id`` 即 ``target_id`` 会变成自己的祖先 → 环。
    """
    seen: set[str] = set()
    cur: Optional[TestEnvironment] = env
    while cur is not None:
        cur_id = str(cur.id)
        if target_id is not None and cur_id == str(target_id):
            raise EnvironmentCycleError(
                f"环境继承成环被拒：父链出现自身 {target_id!r}（05 §3 防循环）"
            )
        if cur_id in seen:
            raise EnvironmentCycleError(f"环境继承父链本身成环：{cur_id!r}")
        seen.add(cur_id)
        if cur.parent_id is None:
            break
        try:
            cur = await TestEnvironment.get(id=cur.parent_id)
        except DoesNotExist:
            raise EnvironmentNotFoundError(
                f"环境 {cur_id!r} 的父环境不存在：{cur.parent_id!r}"
            ) from None


async def _validate_new_parent(env: TestEnvironment, parent_id: Any) -> Optional[TestEnvironment]:
    """更新 parent_id 时：解析父、校验同项目、校验不形成环。"""
    if parent_id in (None, ""):
        await _assert_parent_chain_acyclic(env, None)  # 只是清父，无环风险（仍校验父链完整）
        return None
    parent = await get_environment(parent_id)
    if str(parent.project_id) != str(env.project_id):
        raise AssetValidationError("环境父级必须属于同一项目（分层继承按项目隔离）")
    await _assert_parent_chain_acyclic(parent, str(env.id))
    return parent


async def update_environment(
    env_id: Any,
    *,
    change_reason: Optional[str] = None,
    propagation: Optional[Mapping[str, Any]] = None,
    rollback_ref: Optional[Any] = None,
    **values: Any,
) -> TestEnvironment:
    """改环境（05 §6 编辑）。**变更门**：``change_reason`` 必填。

    ``parent_id`` 变更会先做**防循环校验**（父链不得出现自身）。
    """
    env = await get_environment(env_id)
    if not change_reason or not str(change_reason).strip():
        raise ChangeReasonRequiredError(
            "environment.update 必须提供 change_reason（design §15.12 变更门）"
        )

    # 白名单 + 归一化 + 防循环
    allowed_set = set(ENVIRONMENT_EDITABLE_FIELDS)
    unknown = [key for key in values if key not in allowed_set]
    if unknown:
        raise AssetValidationError(
            f"环境不允许修改字段：{unknown}（可改：{sorted(allowed_set)}）"
        )

    clean: dict[str, Any] = {}
    for key, value in values.items():
        if key == "status":
            value = _validate_enum(value, ENVIRONMENT_STATUSES, field=key, required=False)
        elif key == "parent_id":
            parent = await _validate_new_parent(env, value)
            # Tortoise FK：setattr 时直接写 parent_id 列即可
            clean["parent_id"] = parent.id if parent else None
            continue
        elif key == "is_default":
            value = bool(value)
        clean[key] = value

    if not clean:
        raise AssetValidationError("environment.update 未提供任何字段")

    # 记旧默认，便于变更后重排
    was_default = bool(env.is_default)
    updated = await _apply_update(
        env,
        entity_type="environment",
        allowed=ENVIRONMENT_EDITABLE_FIELDS,
        values=clean,
        change_reason=str(change_reason).strip(),
        propagation=propagation,
        rollback_ref=rollback_ref,
    )
    if values.get("is_default") and not was_default:
        await _clear_other_defaults(env.project_id, exclude_id=env.id)
    return updated


async def _clear_other_defaults(project_id: Any, exclude_id: Any) -> None:
    """同项目内其它环境的 is_default 清掉（默认环境项目内唯一）。"""
    await (
        TestEnvironment.filter(project_id=_as_uuid(project_id, field="project_id"))
        .exclude(id=exclude_id)
        .update(is_default=False)
    )


async def delete_environment(env_id: Any) -> int:
    """删除环境（级联删变量；若作父级被引用则拒绝，需先改父）。"""
    env = await get_environment(env_id)
    children = await TestEnvironment.filter(parent_id=env.id).count()
    if children:
        raise AssetValidationError(
            f"环境 {env.code!r} 仍是 {children} 个子环境的父级（分层继承），"
            "请先迁移子环境的 parent_id 再删除"
        )
    return await TestEnvironment.filter(id=env.id).delete()


# ── 环境变量（design §15.4 / 05 §2.2）───────────────────────────
ENV_VARIABLE_EDITABLE_FIELDS: tuple[str, ...] = ("key", "value", "type", "is_secret")


def _coerce_env_value(value: Any, var_type: str) -> Any:
    """按类型声明校验/归一化变量值（05 §4「保持原生类型」）。

    ``value`` 是 JSONB 原生值：int 就是 int、bool 就是 bool，绝不当字符串。
    字符串的 JSONB 编码/解码由 :class:`~testing_platform.assets.models.JSONValueField`
    负责（Tortoise 内置 JSONField 不支持顶层字符串）。
    """
    if value is None:
        return None
    if var_type == "string":
        if isinstance(value, bool) or not isinstance(value, (str, int, float)):
            raise AssetValidationError(f"string 类型变量值不合法：{value!r}")
        return str(value)
    if var_type == "int":
        if isinstance(value, bool) or not isinstance(value, int):
            raise AssetValidationError(f"int 类型变量值必须是整数：{value!r}")
        return int(value)
    if var_type == "float":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise AssetValidationError(f"float 类型变量值必须是数字：{value!r}")
        return float(value)
    if var_type == "boolean":
        if not isinstance(value, bool):
            raise AssetValidationError(f"boolean 类型变量值必须是布尔：{value!r}")
        return bool(value)
    if var_type == "list":
        if not isinstance(value, (list, tuple)):
            raise AssetValidationError(f"list 类型变量值必须是列表：{value!r}")
        return list(value)
    if var_type in ("json", "dict"):
        if not isinstance(value, Mapping):
            raise AssetValidationError(f"{var_type} 类型变量值必须是对象：{value!r}")
        return _jsonify(dict(value))
    raise AssetValidationError(f"未知变量类型：{var_type!r}")


async def create_env_variable(
    *,
    env_id: Any,
    key: str,
    value: Any = None,
    type: str = "string",
    is_secret: bool = False,
) -> TestEnvVariable:
    """给环境建变量（05 §2.2）。``type`` 七类型之一；``value`` 保持原生类型。"""
    env = await get_environment(env_id)
    if not key:
        raise AssetValidationError("环境变量 key 必填")
    var_type = _validate_enum(type, ENV_VARIABLE_TYPES, field="type", required=True)
    return await TestEnvVariable.create(
        env=env,
        key=str(key),
        value=_coerce_env_value(value, var_type),
        type=var_type,
        is_secret=bool(is_secret),
    )


async def list_env_variables(env_id: Any, *, mask_secrets: bool = True) -> list[TestEnvVariable]:
    """列某环境的变量。``mask_secrets=True``（默认）时密钥值脱敏（05 §5）。"""
    env = await get_environment(env_id)
    rows = await TestEnvVariable.filter(env_id=env.id).order_by("key")
    if not mask_secrets:
        return rows
    for row in rows:
        if row.is_secret:
            row.value = mask_secret_value(row.value)
    return rows


async def update_env_variable(
    var_id: Any,
    *,
    change_reason: Optional[str] = None,
    **values: Any,
) -> TestEnvVariable:
    """改环境变量（05 §6 编辑变量）。``change_reason`` 可选（不强制变更门）。

    变量层变更只递增 ``version``（design §15.12 的变更门只约束环境本体；
    变量是叶子数据，按 §6「编辑变量」操作，不另写 change_record）。
    """
    try:
        var = await TestEnvVariable.get(id=_as_uuid(var_id, field="var_id"))
    except DoesNotExist:
        raise AssetNotFoundError(f"环境变量不存在：{var_id!r}") from None

    allowed_set = set(ENV_VARIABLE_EDITABLE_FIELDS)
    unknown = [key for key in values if key not in allowed_set]
    if unknown:
        raise AssetValidationError(
            f"环境变量不允许修改字段：{unknown}（可改：{sorted(allowed_set)}）"
        )
    if not values:
        raise AssetValidationError("环境变量 update 未提供任何字段")

    clean: dict[str, Any] = {}
    for key, value in values.items():
        if key == "type":
            value = _validate_enum(value, ENV_VARIABLE_TYPES, field=key, required=True)
        elif key == "value":
            var_type = values.get("type") or var.type
            value = _coerce_env_value(value, var_type)
        clean[key] = value

    for key, new_value in clean.items():
        setattr(var, key, new_value)
    var.version = int(var.version or 1) + 1
    await var.save()
    return var


async def delete_env_variable(var_id: Any) -> int:
    """删除环境变量，返回删除行数（0 = 不存在）。"""
    try:
        var = await TestEnvVariable.get(id=_as_uuid(var_id, field="var_id"))
    except DoesNotExist:
        return 0
    return await TestEnvVariable.filter(id=var.id).delete()


async def _environment_chain(env_id: Any) -> list[TestEnvironment]:
    """环境继承链（根 → 叶，含自身），沿 ``parent_id`` 向上回溯（05 §3）。

    顺带做**防循环**校验（数据损坏兜底）：链上同一 id 出现两次即成环。
    """
    chain: list[TestEnvironment] = []
    seen: set[str] = set()
    cur: Optional[TestEnvironment] = await get_environment(env_id)
    while cur is not None:
        cur_id = str(cur.id)
        if cur_id in seen:
            raise EnvironmentCycleError(
                f"环境继承链成环：{' -> '.join(list(seen) + [cur_id])}（05 §3 防循环）"
            )
        seen.add(cur_id)
        chain.append(cur)
        if cur.parent_id is None:
            break
        try:
            cur = await TestEnvironment.get(id=cur.parent_id)
        except DoesNotExist:
            raise EnvironmentNotFoundError(
                f"环境 {cur_id!r} 的父环境不存在：{cur.parent_id!r}"
            ) from None
    chain.reverse()  # 根在前、叶在后（父先子后）
    return chain


async def resolve_environment_vars(
    env_id: Any,
    *,
    mask_secrets: bool = True,
) -> dict[str, Any]:
    """**递归继承合并**（05 §3 / 06 §2.3）：父先子后，子覆盖父。

    返回 ``{变量key: 值}`` —— 值保持**原生类型**（``{{env.port}}`` 是 int 就
    是 int）。读取密钥变量时默认脱敏（``mask_secrets=True``，05 §5）。
    """
    chain = await _environment_chain(env_id)
    merged: dict[str, Any] = {}
    for env in chain:  # 父 → 子
        for var in await TestEnvVariable.filter(env_id=env.id).order_by("key"):
            value = var.value
            if var.is_secret and mask_secrets:
                value = mask_secret_value(value)
            merged[var.key] = value
    return merged


async def get_env_chain_documents(env_id: Any) -> list[dict[str, Any]]:
    """环境继承链 → 引擎 ``envs`` 参数形态（根 → 叶，06 §2.3）。"""
    chain = await _environment_chain(env_id)
    return [
        {
            "id": str(env.id),
            "parent_id": str(env.parent_id) if env.parent_id else None,
            "vars": {
                v.key: (mask_secret_value(v.value) if v.is_secret else v.value)
                for v in await TestEnvVariable.filter(env_id=env.id)
            },
        }
        for env in chain
    ]


# ── 自定义工具（design §15.5：只拥有签名 + 指向）────────────────
CUSTOM_TOOL_EDITABLE_FIELDS: tuple[str, ...] = (
    "code",
    "scope",
    "purpose",
    "signature",
    "impl_ref",
    "status",
)


def _validate_custom_tool_impl_ref(impl_ref: Any) -> dict[str, Any]:
    """impl_ref 归一化：只能指向 mc_test_scenario 或 mc_test_method.full_ref。

    design §15.5「只拥有签名 + 指向，不拥有实现」——杜绝两处实现。
    形态：``{"kind": "scenario", "id": "..."}`` 或
    ``{"kind": "method", "full_ref": "base.crypto.sign"}``。
    """
    if not impl_ref:
        raise AssetValidationError("custom_tool impl_ref 必填（指向 scenario 或 method.full_ref）")
    ref = dict(impl_ref)
    kind = ref.get("kind")
    if kind not in ("scenario", "method"):
        raise AssetValidationError(
            f"impl_ref.kind 必须是 scenario 或 method，实际 {kind!r}（design §15.5）"
        )
    if kind == "scenario":
        if not ref.get("id"):
            raise AssetValidationError("impl_ref=scenario 必须带 id")
    else:
        if not ref.get("full_ref"):
            raise AssetValidationError("impl_ref=method 必须带 full_ref")
    return ref


async def create_custom_tool(
    *,
    project_id: Any,
    code: str,
    purpose: Optional[str] = None,
    signature: Optional[Mapping[str, Any]] = None,
    impl_ref: Optional[Mapping[str, Any]] = None,
    scope: str = "project",
    status: str = "draft",
) -> TestCustomTool:
    """建自定义工具（design §15.5）。``impl_ref`` 指向场景或方法（二选一）。"""
    if not code:
        raise AssetValidationError("自定义工具 code 必填")
    return await TestCustomTool.create(
        project_id=_as_uuid(project_id, field="project_id"),
        code=str(code),
        scope=_validate_enum(scope, CUSTOM_TOOL_SCOPES, field="scope", required=True),
        purpose=purpose,
        signature=_jsonify(dict(signature or {})),
        impl_ref=_jsonify(_validate_custom_tool_impl_ref(impl_ref)),
        status=_validate_enum(status, CUSTOM_TOOL_STATUSES, field="status", required=False) or "draft",
    )


async def get_custom_tool(tool_id: Any) -> TestCustomTool:
    """按 UUID 主键或 ``code`` 取自定义工具。"""
    lookup: dict[str, Any]
    try:
        lookup = {"id": _as_uuid(tool_id, field="tool_id")}
    except AssetValidationError:
        lookup = {"code": str(tool_id)}
    try:
        return await TestCustomTool.get(**lookup)
    except DoesNotExist:
        raise AssetNotFoundError(f"自定义工具不存在：{tool_id!r}") from None


async def list_custom_tools(
    project_id: Any,
    *,
    scope: Optional[str] = None,
    status: Optional[str] = None,
) -> list[TestCustomTool]:
    """按项目列自定义工具（可按 scope/status 收窄），code 升序。"""
    pid = _as_uuid(project_id, field="project_id")
    qs = TestCustomTool.filter(project_id=pid)
    if scope:
        qs = qs.filter(scope=scope)
    if status:
        qs = qs.filter(status=status)
    return await qs.order_by("code")


async def update_custom_tool(
    tool_id: Any,
    *,
    change_reason: Optional[str] = None,
    propagation: Optional[Mapping[str, Any]] = None,
    rollback_ref: Optional[Any] = None,
    **values: Any,
) -> TestCustomTool:
    """改自定义工具（design §15.5 / §15.12 变更门强制）。

    每次升级落一行 :class:`TestCustomToolVersion` 快照（snapshot = 升级后的完整文档）。
    """
    tool = await get_custom_tool(tool_id)
    if not change_reason or not str(change_reason).strip():
        raise ChangeReasonRequiredError(
            "custom_tool.update 必须提供 change_reason（design §15.12 变更门）"
        )
    allowed_set = set(CUSTOM_TOOL_EDITABLE_FIELDS)
    unknown = [key for key in values if key not in allowed_set]
    if unknown:
        raise AssetValidationError(
            f"自定义工具不允许修改字段：{unknown}（可改：{sorted(allowed_set)}）"
        )

    clean: dict[str, Any] = {}
    for key, value in values.items():
        if key == "scope":
            value = _validate_enum(value, CUSTOM_TOOL_SCOPES, field=key, required=True)
        elif key == "status":
            value = _validate_enum(value, CUSTOM_TOOL_STATUSES, field=key, required=True)
        elif key == "impl_ref":
            value = _jsonify(_validate_custom_tool_impl_ref(value))
        elif key in {"signature", "purpose"}:
            value = _jsonify(dict(value)) if key == "signature" else value
        clean[key] = value

    if not clean:
        raise AssetValidationError("custom_tool.update 未提供任何字段")

    updated = await _apply_update(
        tool,
        entity_type="custom_tool",
        allowed=CUSTOM_TOOL_EDITABLE_FIELDS,
        values=clean,
        change_reason=str(change_reason).strip(),
        propagation=propagation,
        rollback_ref=rollback_ref,
    )
    await TestCustomToolVersion.create(
        tool=updated,
        version=updated.version,
        snapshot=_jsonify(_custom_tool_document(updated)),
        change_reason=str(change_reason).strip(),
    )
    return updated


def _custom_tool_document(tool: TestCustomTool) -> dict[str, Any]:
    """自定义工具行 → JSON 文档（供版本快照/协议层返回）。"""
    return {
        "id": str(tool.id),
        "code": tool.code,
        "project_id": str(tool.project_id),
        "scope": tool.scope,
        "purpose": tool.purpose,
        "signature": dict(tool.signature or {}),
        "impl_ref": dict(tool.impl_ref or {}),
        "status": tool.status,
        "version": tool.version,
    }


async def list_custom_tool_versions(tool_id: Any) -> list[TestCustomToolVersion]:
    """某工具的全部版本快照（旧 → 新）。"""
    tool = await get_custom_tool(tool_id)
    return await TestCustomToolVersion.filter(tool_id=tool.id).order_by("version")


__all__ = [
    "AssetNotFoundError",
    "AssetValidationError",
    "CASE_CODE_PREFIX",
    "CASE_EDITABLE_FIELDS",
    "CUSTOM_TOOL_EDITABLE_FIELDS",
    "CUSTOM_TOOL_SCOPES",
    "CUSTOM_TOOL_STATUSES",
    "ChangeReasonRequiredError",
    "DATASET_EDITABLE_FIELDS",
    "ENV_VARIABLE_EDITABLE_FIELDS",
    "ENV_VARIABLE_TYPES",
    "ENVIRONMENT_EDITABLE_FIELDS",
    "ENVIRONMENT_STATUSES",
    "EnvironmentCycleError",
    "EnvironmentNotFoundError",
    "REQUIREMENT_CODE_PREFIX",
    "REQUIREMENT_EDITABLE_FIELDS",
    "SCENARIO_CODE_PREFIX",
    "SCENARIO_EDITABLE_FIELDS",
    "SECRET_MASK",
    "TRANSPORT_EDITABLE_FIELDS",
    "create_case",
    "create_custom_tool",
    "create_dataset",
    "create_env_variable",
    "create_environment",
    "create_method",
    "create_method_module",
    "create_requirement",
    "create_scenario",
    "create_steps",
    "create_tag",
    "create_transport",
    "delete_env_variable",
    "delete_environment",
    "delete_requirement",
    "delete_transport",
    "get_case",
    "get_custom_tool",
    "get_dataset",
    "get_env_chain_documents",
    "get_environment",
    "get_method_module",
    "get_requirement",
    "get_scenario",
    "get_scenario_full",
    "get_transport",
    "link_case_scenario",
    "list_case_scenarios",
    "list_case_scenarios_full",
    "list_case_tags",
    "list_cases",
    "list_changes",
    "list_custom_tool_versions",
    "list_custom_tools",
    "list_datasets",
    "list_env_variables",
    "list_environments",
    "list_method_modules",
    "list_methods",
    "list_requirements",
    "list_scenarios",
    "list_steps",
    "list_tags",
    "list_transports",
    "mask_secret_value",
    "record_change",
    "resolve_environment_vars",
    "update_requirement",
    "tag_case",
    "unlink_case_scenario",
    "untag_case",
    "update_case",
    "update_custom_tool",
    "update_dataset",
    "update_env_variable",
    "update_environment",
    "update_scenario",
    "update_transport",
]
