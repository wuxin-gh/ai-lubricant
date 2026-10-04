"""缺陷服务（defects）—— 复用 ``project_service`` 的 issue 流，不重写 issue CRUD。

design §15.8（缺陷域）+ §21.3（**bug = ProjectIssue(issue_type=bug)，唯一实体，
不另建 bug 表**）。测试发现 bug 的路径（§21.3）::

    失败分流判 product_bug
      → 建 ProjectIssue(issue_type=bug) + mc_test_bug_ext（指纹/复现/来源执行）
      → diagnose 流程填根因（mc_test_bug_root_cause，过根因门）
      → 走既有 reason_pending_confirmation 人工确认门
      → fix 流程（复用现有）

职责边界（**不碰人工确认门**）：

* 本包只管 **建 issue（issue_type=bug）+ 挂测试侧扩展表 + 写根因 + 沉淀模式**；
* 状态机推进（``reason_pending_confirmation → reason_confirmed`` 人工确认门、
  指派、评论、修复流）全部由 ``user_platform.project_service`` 负责——
  本包**绝不**调 ``confirm_issue`` / ``update_issue`` 改状态。

issue 的创建走 ``project_service.create_issue(...)``（复用其权限校验 /
``_initial_status`` / 状态机），本包不重写。读侧（:func:`list_bugs` /
:func:`get_bug`）直接读 ``mc_project_issues``（``models_project`` 接口）+
ext 组合，服务层内部读不走访问控制（由调用方路由层负责）。
"""
from __future__ import annotations

import uuid as _uuid
from typing import Any, Mapping, Optional

from .models import (
    ROOT_CAUSE_CLASSIFICATIONS,
    DefectValidationError,
    RootCauseEvidenceRequiredError,
    TestBugExt,
    TestBugPattern,
    TestBugRootCause,
)
from user_platform.models_project import ProjectIssue
from user_platform.project_service import project_service

__all__ = [
    "attach_root_cause",
    "create_bug_from_failure",
    "find_bug_by_fingerprint",
    "get_bug",
    "list_bugs",
    "list_patterns",
    "upsert_pattern",
]


# ── 小工具 ──────────────────────────────────────────────────────
def _as_uuid(value: Any, *, field: str) -> _uuid.UUID:
    """把 str/UUID 归一为 UUID；非法即报错（不静默变 None）。"""
    if isinstance(value, _uuid.UUID):
        return value
    try:
        return _uuid.UUID(str(value))
    except (ValueError, TypeError, AttributeError) as exc:
        raise DefectValidationError(f"{field} 不是合法 UUID：{value!r}") from exc


async def _resolve_coding_project_id(test_project_id: Any) -> _uuid.UUID:
    """测试项目 → 关联 coding 项目 id（桥）。未关联 → 拒，并给可读指引。

    bug 复用 ``ProjectIssue(issue_type=bug)``（design 决策 #3），issue 必须挂在
    coding 项目下；测试项目经 ``coding_project_id`` 桥接（design 二：coding 作子集）。
    没配桥 → 明确报错，而不是拿测试项目 id 去撞 issue 表。

    兜底：查不到测试项目（旧调用直接传 coding 项目 id）、或测试项目表在本部署
    尚未建（Tortoise 配置错/缺表）→ 原样把入参当 coding 项目 id 用（向后兼容）。
    """
    from ..projects.service import ProjectNotFoundError, resolve_coding_project_id

    try:
        coding_id = await resolve_coding_project_id(test_project_id)
    except ProjectNotFoundError:
        return _as_uuid(test_project_id, field="project_id")
    except Exception:  # noqa: BLE001 — 表缺失/连接未配等：退回直用入参（旧行为）
        return _as_uuid(test_project_id, field="project_id")
    if coding_id is None:
        raise DefectValidationError(
            "该测试项目未关联 coding 项目，无法建/列 bug（bug 复用 ProjectIssue）。"
            "请在项目管理页给测试项目设置「关联 coding 项目」。"
        )
    return coding_id


def _jsonify(value: Any) -> Any:
    """JSONB 可写形态：UUID 等转字符串，容器递归（assets 同款）。"""
    if isinstance(value, _uuid.UUID):
        return str(value)
    if isinstance(value, Mapping):
        return {str(k): _jsonify(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_jsonify(v) for v in value]
    if isinstance(value, (int, float, bool, str)) or value is None:
        return value
    return str(value)


def _id_refs(value: Any) -> list[str]:
    """case_refs / scenario_refs 归一为 str(id) 列表（标量包一层）。"""
    if value is None:
        return []
    if isinstance(value, (str, _uuid.UUID)):
        return [str(value)]
    if isinstance(value, (list, tuple, set)):
        return [str(v) for v in value if v]
    raise DefectValidationError(f"引用列表不合法：{value!r}（应为 id 列表）")


# ── 建 bug（复用 project_service.create_issue，不重写）────────────
async def create_bug_from_failure(
    run_scenario_id: Any,
    title: str,
    symptom: str,
    fingerprint: Optional[str],
    repro: Optional[Mapping[str, Any]] = None,
    case_refs: Any = None,
    scenario_refs: Any = None,
    user_id: Any = None,
    project_id: Any = None,
    *,
    from_run_id: Any = None,
    assignee_id: Any = None,
    priority: int = 2,
    tags: Any = None,
    summary: Optional[str] = None,
) -> str:
    """失败分流判 ``product_bug`` → 建 ``ProjectIssue(issue_type=bug)`` + ext。

    **去重**（design §04 §4）：``mc_test_bug_ext`` 已有同 ``fingerprint`` 的行
    → 归并到既有 bug，直接返回既有 ``issue_id``，不重复建 issue。

    首次出现则调 :meth:`user_platform.project_service.ProjectService.create_issue`
    （issue_type=bug，复用其权限/初始状态/状态机），再写 :class:`TestBugExt`
    挂上指纹/复现维度/来源执行/关联用例与场景。

    Args:
        run_scenario_id: 来源执行行（``mc_test_run_scenario.id``）→ ext.from_run_scenario_id。
        title: bug 标题。
        symptom: 症状描述 → issue.``bug_reason``（ProjectIssue 已有字段，不另造）。
        fingerprint: 失败指纹（:func:`triage.compute_fingerprint`）。``None`` 不去重。
        repro: 复现维度（steps/env/data/rate）。
        case_refs: 关联用例 id（列表/标量）。
        scenario_refs: 关联场景 id（列表/标量）。
        user_id: 平台用户（issue 归属）。
        project_id: 所属项目。
        from_run_id: 来源运行（``mc_test_run.id``），可选。
        assignee_id: 指派给谁，可选——真实 ``create_issue`` 要求 assignee 必填，
            测试侧建 bug 一般留空由人工在确认门分配。
        priority: 1/2/3（默认 2）。
        tags: 追加标签（自动带 ``test_discovered`` 来源标记）。
        summary: 摘要，可选。

    Returns:
        issue_id（str）——既有（去重命中）或新建。

    Raises:
        DefectValidationError: 入参不合法 / issue 创建被拒（权限或 project 不存在）。
    """
    uid = _as_uuid(user_id, field="user_id")
    pid = await _resolve_coding_project_id(project_id)
    clean_title = (title or "").strip()
    if not clean_title:
        raise DefectValidationError("bug title 必填")

    # ── 1) 去重：同 fingerprint 已有 bug → 归并，不重复建 ──
    existing = await find_bug_by_fingerprint(fingerprint) if fingerprint else None
    if existing is not None:
        return existing

    # ── 2) 建 issue：复用 project_service.create_issue（权限/状态机都在那边）──
    tag_list = [str(t).strip() for t in tags if str(t).strip()] if isinstance(tags, list) else []
    if "test_discovered" not in tag_list:
        tag_list.insert(0, "test_discovered")  # 测试是 bug 的一种来源（§21.3）
    req: dict[str, Any] = {
        "type": "bug",  # create_issue 读 req["type"]（_normalize_issue_type）
        "title": clean_title,
        "bug_reason": (symptom or "").strip() or None,
        "priority": priority if priority in (1, 2, 3) else 2,
        "tags": tag_list,
    }
    if assignee_id is not None:
        req["assignee_id"] = str(assignee_id)
    if summary:
        req["summary"] = summary
    issue = await project_service.create_issue(str(uid), str(pid), req)
    if issue is None:
        # create_issue 对 project 不存在 / 无 owner|read_write 权限返回 None。
        raise DefectValidationError(
            f"issue 创建被拒（project {pid} 不存在或无写权限）"
        )
    issue_id = str(issue["id"])

    # ── 3) 挂测试侧扩展表（1:1）──
    await TestBugExt.create(
        id=_uuid.uuid4(),
        issue_id=_uuid.UUID(issue_id),
        fingerprint=fingerprint,
        repro=_jsonify(dict(repro)) if repro else {},
        from_run_scenario_id=_as_uuid(run_scenario_id, field="run_scenario_id"),
        from_run_id=_maybe_uuid(from_run_id),
        case_refs=_id_refs(case_refs),
        scenario_refs=_id_refs(scenario_refs),
    )
    return issue_id


def _maybe_uuid(value: Any) -> Optional[_uuid.UUID]:
    if value is None or value == "":
        return None
    return _as_uuid(value, field="id")


# ── 指纹查询（去重用）────────────────────────────────────────────
async def find_bug_by_fingerprint(fingerprint: Optional[str]) -> Optional[str]:
    """按失败指纹找既有 bug。命中返回 ``issue_id``（str），否则 ``None``。

    design §04 §4 去重语义：``hash(错误签名+步骤类型+响应 diff 特征)`` 相同
    → 归并到同一 bug。
    """
    if not fingerprint:
        return None
    ext = await TestBugExt.get_or_none(fingerprint=fingerprint)
    return str(ext.issue_id) if ext is not None else None


# ── 根因（1:N，过根因门）────────────────────────────────────────
async def attach_root_cause(issue_id: Any, root_cause: Mapping[str, Any]) -> TestBugRootCause:
    """给 bug 追加一条根因分析（1:N，可迭代——每次诊断追加一行）。

    **根因门**（design §18「根因→根因门」）：``evidence_chain`` 为空则拒绝，
    抛 :class:`RootCauseEvidenceRequiredError`（结构化错误，带 ``code``/``field``/
    ``details``）——每条根因结论必须带证据引用。

    本函数只**追加**根因行，不改 issue 状态——推进到
    ``reason_pending_confirmation`` 及之后的人工确认门是 ``project_service``
    的职责（agent 不得自行跨过，design 十六）。

    Args:
        issue_id: bug（``mc_project_issues.id``）。
        root_cause: 根因字段（location/classification/attributed_commit/hypothesis/
            confidence/fix_suggestion/healing_suggestion/blast_radius/evidence_chain）。

    Returns:
        新建的 :class:`TestBugRootCause` 行。

    Raises:
        DefectValidationError: issue_id 非法 / classification 越界 / confidence 越界。
        RootCauseEvidenceRequiredError: ``evidence_chain`` 为空（根因门）。
    """
    iid = _as_uuid(issue_id, field="issue_id")
    data = dict(root_cause or {})

    # ── 根因门：evidence_chain 必填非空 ──
    evidence = data.get("evidence_chain")
    if isinstance(evidence, (str, _uuid.UUID)):
        evidence = [evidence]
    cleaned_evidence = [_jsonify(e) for e in evidence] if isinstance(evidence, (list, tuple, set)) else []
    cleaned_evidence = [e for e in cleaned_evidence if e not in (None, "", {}, [])]
    if not cleaned_evidence:
        raise RootCauseEvidenceRequiredError()

    classification = data.get("classification")
    if classification is not None and classification not in ROOT_CAUSE_CLASSIFICATIONS:
        raise DefectValidationError(
            f"classification={classification!r} 不在允许集合 {list(ROOT_CAUSE_CLASSIFICATIONS)} 内"
        )
    confidence = data.get("confidence")
    if confidence is not None:
        try:
            confidence = float(confidence)
        except (TypeError, ValueError) as exc:
            raise DefectValidationError(f"confidence 不是数值：{confidence!r}") from exc
        if not 0.0 <= confidence <= 1.0:
            raise DefectValidationError(f"confidence 越界（0.0-1.0）：{confidence!r}")

    return await TestBugRootCause.create(
        id=_uuid.uuid4(),
        issue_id=iid,
        location=data.get("location"),
        classification=classification,
        attributed_commit=data.get("attributed_commit"),
        hypothesis=data.get("hypothesis"),
        confidence=confidence,
        fix_suggestion=data.get("fix_suggestion"),
        healing_suggestion=data.get("healing_suggestion"),
        blast_radius=_jsonify(data.get("blast_radius") or []),
        evidence_chain=cleaned_evidence,
    )


# ── 读侧（issue + ext 组合）─────────────────────────────────────
def _ext_dict(ext: TestBugExt) -> dict[str, Any]:
    return {
        "id": str(ext.id),
        "issue_id": str(ext.issue_id),
        "fingerprint": ext.fingerprint,
        "repro": ext.repro or {},
        "from_run_scenario_id": str(ext.from_run_scenario_id) if ext.from_run_scenario_id else None,
        "from_run_id": str(ext.from_run_id) if ext.from_run_id else None,
        "case_refs": ext.case_refs or [],
        "scenario_refs": ext.scenario_refs or [],
        "created_at": ext.created_at.isoformat() if ext.created_at else None,
    }


def _root_cause_dict(rc: TestBugRootCause) -> dict[str, Any]:
    return {
        "id": str(rc.id),
        "issue_id": str(rc.issue_id),
        "location": rc.location,
        "classification": rc.classification,
        "attributed_commit": rc.attributed_commit,
        "hypothesis": rc.hypothesis,
        "confidence": rc.confidence,
        "fix_suggestion": rc.fix_suggestion,
        "healing_suggestion": rc.healing_suggestion,
        "blast_radius": rc.blast_radius or [],
        "evidence_chain": rc.evidence_chain or [],
        "created_at": rc.created_at.isoformat() if rc.created_at else None,
    }


def _issue_brief(issue: ProjectIssue) -> dict[str, Any]:
    """issue 侧字段（复用 ``mc_project_issues``，字段名对齐 ``_issue_dict``）。"""
    return {
        "id": str(issue.id),
        "project_id": str(issue.project_id),
        "type": issue.issue_type,
        "status": issue.status,
        "title": issue.title,
        "bug_reason": issue.bug_reason,
        "resolution_note": issue.resolution_note,
        "summary": issue.summary,
        "assignee_id": str(issue.assignee_id) if issue.assignee_id else None,
        "priority": issue.priority,
        "tags": issue.tags or [],
        "created_at": issue.created_at.isoformat() if issue.created_at else None,
        "updated_at": issue.updated_at.isoformat() if issue.updated_at else None,
        "closed_at": issue.closed_at.isoformat() if issue.closed_at else None,
    }


async def list_bugs(project_id: Any) -> list[dict[str, Any]]:
    """列项目下所有测试发现的 bug（issue + ext 组合）。

    读 ``mc_project_issues``（issue_type=bug）JOIN ``mc_test_bug_ext``；
    服务层内部读，访问控制由调用方路由层负责。

    ``project_id`` 接受**测试项目 id**（经 ``coding_project_id`` 桥解析）或
    直接 coding 项目 id（向后兼容）。
    """
    pid = await _resolve_coding_project_id(project_id)
    issues = await ProjectIssue.filter(project_id=pid, issue_type="bug").order_by("-created_at")
    if not issues:
        return []
    exts = {
        str(ext.issue_id): ext
        for ext in await TestBugExt.filter(issue_id__in=[i.id for i in issues])
    }
    return [
        {**_issue_brief(issue), "ext": _ext_dict(exts[str(issue.id)]) if str(issue.id) in exts else None}
        for issue in issues
    ]


async def get_bug(issue_id: Any) -> Optional[dict[str, Any]]:
    """读单个 bug：issue + ext + 全部根因行组合。不存在返回 ``None``。"""
    iid = _as_uuid(issue_id, field="issue_id")
    issue = await ProjectIssue.get_or_none(id=iid)
    if issue is None:
        return None
    ext = await TestBugExt.get_or_none(issue_id=iid)
    causes = await TestBugRootCause.filter(issue_id=iid).order_by("created_at")
    return {
        **_issue_brief(issue),
        "ext": _ext_dict(ext) if ext is not None else None,
        "root_causes": [_root_cause_dict(rc) for rc in causes],
    }


# ── 缺陷模式沉淀（design §18「沉淀回流」）───────────────────────
async def upsert_pattern(
    symptom_pattern: str,
    root_cause_kind: str,
    *,
    prevention: Optional[str] = None,
    regression_template: Optional[Mapping[str, Any]] = None,
) -> TestBugPattern:
    """沉淀/命中缺陷模式：首次建（``hit_count=1``），再次命中 ``hit_count +1``。

    ``symptom_pattern`` 唯一（症状签名）；再次命中时 ``root_cause_kind`` 以
    最新诊断为準，``prevention`` / ``regression_template`` 提供则覆盖。

    Raises:
        DefectValidationError: 症状为空 / ``root_cause_kind`` 不在
            :data:`~testing_platform.defects.models.ROOT_CAUSE_CLASSIFICATIONS`。
    """
    clean_pattern = (symptom_pattern or "").strip()
    if not clean_pattern:
        raise DefectValidationError("symptom_pattern 必填（症状签名）")
    if root_cause_kind not in ROOT_CAUSE_CLASSIFICATIONS:
        raise DefectValidationError(
            f"root_cause_kind={root_cause_kind!r} 不在允许集合 {list(ROOT_CAUSE_CLASSIFICATIONS)} 内"
        )

    pattern = await TestBugPattern.get_or_none(symptom_pattern=clean_pattern)
    if pattern is None:
        return await TestBugPattern.create(
            id=_uuid.uuid4(),
            symptom_pattern=clean_pattern,
            root_cause_kind=root_cause_kind,
            prevention=prevention,
            regression_template=_jsonify(dict(regression_template)) if regression_template else {},
            hit_count=1,
        )
    pattern.root_cause_kind = root_cause_kind
    if prevention is not None:
        pattern.prevention = prevention
    if regression_template is not None:
        pattern.regression_template = _jsonify(dict(regression_template))
    pattern.hit_count = (pattern.hit_count or 0) + 1
    await pattern.save(update_fields=["root_cause_kind", "prevention",
                                      "regression_template", "hit_count", "updated_at"])
    return pattern


async def list_patterns(*, root_cause_kind: Optional[str] = None) -> list[TestBugPattern]:
    """列缺陷模式（可选按根因分类过滤），按命中次数降序。"""
    query = TestBugPattern.all()
    if root_cause_kind is not None:
        if root_cause_kind not in ROOT_CAUSE_CLASSIFICATIONS:
            raise DefectValidationError(
                f"root_cause_kind={root_cause_kind!r} 不在允许集合 {list(ROOT_CAUSE_CLASSIFICATIONS)} 内"
            )
        query = query.filter(root_cause_kind=root_cause_kind)
    return await query.order_by("-hit_count")
