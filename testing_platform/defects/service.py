"""缺陷服务（defects）—— **测试域自持 bug，与 coding 平台彻底解耦**。

⚠️ **解耦改版（用户定版）**：bug 不再是 coding 的 ProjectIssue。本包读写自己的
``mc_test_bug`` 表（``project_id`` 直接是**测试项目 id**），**不需要任何 coding 项目桥**
（删除了旧的 ``_resolve_coding_project_id``）。测试缺陷与 coding 项目没有任何关系。

失败分流判 product_bug → 建 :class:`TestBug` + 挂来源执行/关联；diagnose 流程写根因
（根因门）；状态机由本包自理（open→triaged→fixed→verified→closed/rejected）。
"""

from __future__ import annotations

import uuid as _uuid
from typing import Any, Mapping, Optional

from .models import (
    BUG_SEVERITIES,
    ROOT_CAUSE_CLASSIFICATIONS,
    DefectNotFoundError,
    DefectValidationError,
    RootCauseEvidenceRequiredError,
    TestBug,
    TestBugPattern,
    TestBugRootCause,
)

__all__ = [
    "attach_root_cause",
    "create_bug_from_failure",
    "find_bug_by_fingerprint",
    "get_bug",
    "list_bugs",
    "list_patterns",
    "upsert_pattern",
]

BUG_CODE_PREFIX = "BUG-"


# ── 小工具 ──────────────────────────────────────────────────────
def _as_uuid(value: Any, *, field: str) -> _uuid.UUID:
    if isinstance(value, _uuid.UUID):
        return value
    try:
        return _uuid.UUID(str(value))
    except (ValueError, TypeError, AttributeError) as exc:
        raise DefectValidationError(f"{field} 不是合法 UUID：{value!r}") from exc


def _maybe_uuid(value: Any) -> Optional[_uuid.UUID]:
    if value is None or value == "":
        return None
    return _as_uuid(value, field="id")


def _jsonify(value: Any) -> Any:
    """JSONB 可写形态：UUID 等转字符串，容器递归。"""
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
    """case_refs / scenario_refs 归一为 str(id) 列表。"""
    if value is None:
        return []
    if isinstance(value, (str, _uuid.UUID)):
        return [str(value)]
    if isinstance(value, (list, tuple, set)):
        return [str(v) for v in value if v]
    raise DefectValidationError(f"引用列表不合法：{value!r}（应为 id 列表）")


async def _next_code(project_id: Any) -> str:
    """``BUG-`` + 4 位递增，按 project 内 max+1。"""
    pid = _as_uuid(project_id, field="project_id")
    codes = await TestBug.filter(project_id=pid).values_list("code", flat=True)
    numbers: list[int] = []
    for code in codes:
        if isinstance(code, str) and code.startswith(BUG_CODE_PREFIX):
            tail = code[len(BUG_CODE_PREFIX):]
            if tail.isdigit():
                numbers.append(int(tail))
    return f"{BUG_CODE_PREFIX}{(max(numbers) + 1) if numbers else 1:04d}"


# ── 建 bug（测试域自持，不经过 coding project_service）────────────
async def create_bug_from_failure(
    run_scenario_id: Any = None,
    title: str = "",
    symptom: Optional[str] = None,
    fingerprint: Optional[str] = None,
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
    scenario_id: Any = None,
    severity: str = "major",
    module: Optional[str] = None,
    version_id: Any = None,
    requirement_id: Any = None,
) -> str:
    """失败分流判 ``product_bug`` → 建 ``mc_test_bug``。

    **去重**：``fingerprint`` 已有同签名 bug → 归并返回既有 ``bug_id``，不重复建。

    ``project_id`` 是**测试项目 id**（不再是 coding 项目）。
    ``run_scenario_id`` 可空——**手动录入缺陷**（无来源运行）时留空。
    """
    clean_title = (title or "").strip()
    if not clean_title:
        raise DefectValidationError("bug title 必填")
    if project_id is None:
        raise DefectValidationError("project_id 必填（测试项目 id）")

    # 去重：同指纹已有 bug → 归并。
    existing = await find_bug_by_fingerprint(fingerprint) if fingerprint else None
    if existing is not None:
        return existing

    tag_list = [str(t).strip() for t in tags if str(t).strip()] if isinstance(tags, list) else []
    if "test_discovered" not in tag_list:
        tag_list.insert(0, "test_discovered")

    if severity not in BUG_SEVERITIES:
        severity = "major"
    if priority not in (1, 2, 3):
        priority = 2

    bug = await TestBug.create(
        id=_uuid.uuid4(),
        code=await _next_code(project_id),
        project_id=_as_uuid(project_id, field="project_id"),
        title=clean_title,
        symptom=(symptom or "").strip() or None,
        severity=severity,
        priority=priority,
        summary=summary,
        fingerprint=fingerprint,
        repro=_jsonify(dict(repro)) if repro else {},
        case_refs=_id_refs(case_refs),
        scenario_refs=_id_refs(scenario_refs),
        scenario_id=_maybe_uuid(scenario_id),
        from_run_scenario_id=_maybe_uuid(run_scenario_id),
        from_run_id=_maybe_uuid(from_run_id),
        assignee_id=_maybe_uuid(assignee_id),
        created_by=_maybe_uuid(user_id),
        module=module,
        version_id=_maybe_uuid(version_id),
        requirement_id=_maybe_uuid(requirement_id),
        tags=_jsonify(tag_list),
    )
    return str(bug.id)


# ── 指纹查询（去重用）────────────────────────────────────────────
async def find_bug_by_fingerprint(fingerprint: Optional[str]) -> Optional[str]:
    """按失败指纹找既有 bug，命中返回 ``bug_id``（str），否则 ``None``。"""
    if not fingerprint:
        return None
    bug = await TestBug.get_or_none(fingerprint=fingerprint)
    return str(bug.id) if bug is not None else None


# ── 根因（1:N，过根因门）────────────────────────────────────────
async def attach_root_cause(bug_id: Any, root_cause: Mapping[str, Any]) -> TestBugRootCause:
    """给 bug 追加一条根因分析（1:N）。**根因门**：``evidence_chain`` 空则拒。"""
    bid = _as_uuid(bug_id, field="bug_id")
    data = dict(root_cause or {})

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
        bug_id=bid,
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


# ── 读侧（bug + 根因组合）───────────────────────────────────────
def _root_cause_dict(rc: TestBugRootCause) -> dict[str, Any]:
    return {
        "id": str(rc.id),
        "bug_id": str(rc.bug_id),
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


def _bug_document(bug: TestBug, root_causes: Optional[list[TestBugRootCause]] = None) -> dict[str, Any]:
    return {
        "id": str(bug.id),
        "code": bug.code,
        "project_id": str(bug.project_id) if bug.project_id else None,
        "title": bug.title,
        "symptom": bug.symptom,
        "status": bug.status,
        "severity": bug.severity,
        "priority": bug.priority,
        "summary": bug.summary,
        "resolution_note": bug.resolution_note,
        "fingerprint": bug.fingerprint,
        "repro": bug.repro or {},
        "case_refs": bug.case_refs or [],
        "scenario_refs": bug.scenario_refs or [],
        "scenario_id": str(bug.scenario_id) if bug.scenario_id else None,
        "from_run_scenario_id": str(bug.from_run_scenario_id) if bug.from_run_scenario_id else None,
        "from_run_id": str(bug.from_run_id) if bug.from_run_id else None,
        "assignee_id": str(bug.assignee_id) if bug.assignee_id else None,
        "created_by": str(bug.created_by) if bug.created_by else None,
        "module": bug.module,
        "version_id": str(bug.version_id) if bug.version_id else None,
        "requirement_id": str(bug.requirement_id) if bug.requirement_id else None,
        "tags": bug.tags or [],
        "root_causes": [_root_cause_dict(rc) for rc in (root_causes or [])],
        "created_at": bug.created_at.isoformat() if bug.created_at else None,
        "updated_at": bug.updated_at.isoformat() if bug.updated_at else None,
        "closed_at": bug.closed_at.isoformat() if bug.closed_at else None,
    }


async def list_bugs(project_id: Any) -> list[dict[str, Any]]:
    """列测试项目下所有缺陷（``project_id`` 是测试项目 id）。"""
    pid = _as_uuid(project_id, field="project_id")
    bugs = await TestBug.filter(project_id=pid).order_by("-created_at")
    if not bugs:
        return []
    ids = [b.id for b in bugs]
    causes = await TestBugRootCause.filter(bug_id__in=ids)
    causes_by_bug: dict[str, list[TestBugRootCause]] = {}
    for rc in causes:
        causes_by_bug.setdefault(str(rc.bug_id), []).append(rc)
    return [_bug_document(b, causes_by_bug.get(str(b.id), [])) for b in bugs]


async def get_bug(bug_id: Any) -> dict[str, Any]:
    """读单个 bug + 全部根因行。不存在抛 :class:`DefectNotFoundError`。"""
    bid = _as_uuid(bug_id, field="bug_id")
    bug = await TestBug.get_or_none(id=bid)
    if bug is None:
        raise DefectNotFoundError(f"bug 不存在：{bug_id!r}")
    causes = await TestBugRootCause.filter(bug_id=bid).order_by("created_at")
    return _bug_document(bug, causes)


# ── 缺陷模式沉淀（design §18「沉淀回流」）───────────────────────
async def upsert_pattern(
    symptom_pattern: str,
    root_cause_kind: str,
    *,
    prevention: Optional[str] = None,
    regression_template: Optional[Mapping[str, Any]] = None,
) -> TestBugPattern:
    """沉淀/命中缺陷模式：首次建，再次命中 ``hit_count +1``。"""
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
    """列缺陷模式，按命中次数降序。"""
    query = TestBugPattern.all()
    if root_cause_kind is not None:
        if root_cause_kind not in ROOT_CAUSE_CLASSIFICATIONS:
            raise DefectValidationError(
                f"root_cause_kind={root_cause_kind!r} 不在允许集合 {list(ROOT_CAUSE_CLASSIFICATIONS)} 内"
            )
        query = query.filter(root_cause_kind=root_cause_kind)
    return await query.order_by("-hit_count")