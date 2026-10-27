"""Version service (D8 版本容器).

提供：
- 版本 CRUD（create/list/get/update）
- **聚合接口** ``collect(version_id)``：调 A6 的
  ``testing_platform.version_bridge.collect_version_assets``（测试资产只读投影）
  + 查 WorkTask(version_id) + 查 mc_tasks(version_id) + kb docs（经桥接表）。
- 新建任务/会话时挂 version_id（service 侧默认版本解析见 ``default_version_for``）。

依赖纪律：「关联视图，数据归属不动」——版本实体与测试资产/任务/会话/文档各归其域，
本模块只按 ``version_id`` 等值过滤做只读投影，不改数据归属、不 import 归域本体。
"""
from __future__ import annotations

import uuid
from typing import Any

from .models_version import Version, VersionDocLink, DOC_LINK_KINDS, VERSION_STATUSES

__all__ = [
    "VersionError",
    "VersionNotFound",
    "InvalidVersionStatus",
    "create",
    "list_versions",
    "get",
    "update",
    "collect",
    "default_version_for",
    "link_doc",
]

#: 该 prefix 由服务层发号使用（项目内唯一）。
_CODE_PREFIX = "V"


class VersionError(Exception):
    """版本域业务错误基类。"""


class VersionNotFound(VersionError):
    """版本不存在。"""


class InvalidVersionStatus(VersionError):
    """status 不在取值域内。"""


# --------------------------------------------------------------------------
# CRUD
# --------------------------------------------------------------------------


async def _next_code(project_id: uuid.UUID) -> str:
    """项目内发号 ``V-0001``…（count+1；唯一索引兜底重试见 create）。"""
    n = await Version.filter(project_id=project_id).count()
    return f"{_CODE_PREFIX}-{n + 1:04d}"


async def create(
    *,
    user_id: str,
    project_id: str,
    name: str,
    code: str | None = None,
    status: str = "active",
    description: str | None = None,
    test_version_id: str | None = None,
    created_by: str | None = None,
) -> dict[str, Any]:
    """创建一个版本。``code`` 缺省则项目内自动发号；默认 status='active'。"""
    if not name or not name.strip():
        raise VersionError("name 不能为空")
    if status not in VERSION_STATUSES:
        raise InvalidVersionStatus(f"status 必须是 {VERSION_STATUSES}")

    uid = uuid.UUID(user_id)
    creator = uuid.UUID(created_by) if created_by else uid
    pid = uuid.UUID(project_id)

    new_code = code.strip() if code else await _next_code(pid)
    if await Version.filter(project_id=pid, code=new_code).first():
        raise VersionError(f"该项目下 code={new_code} 已存在")

    version = await Version.create(
        id=uuid.uuid4(),
        code=new_code,
        project_id=pid,
        name=name,
        status=status,
        description=description,
        test_version_id=uuid.UUID(test_version_id) if test_version_id else None,
        created_by=creator,
    )
    return _to_dict(version)


async def list_versions(
    *, project_id: str | None = None, status: str | None = None, limit: int = 200
) -> list[dict[str, Any]]:
    """列表：project_id/status 过滤；按创建倒序。"""
    qs = Version.all()
    if project_id:
        qs = qs.filter(project_id=uuid.UUID(project_id))
    if status:
        qs = qs.filter(status=status)
    versions = await qs.order_by("-created_at").limit(limit)
    return [_to_dict(v) for v in versions]


async def get(version_id: str) -> dict[str, Any] | None:
    """详情：版本行摘要（不含聚合资产，资产走 ``collect``）。"""
    version = await Version.get_or_none(id=_as_uuid(version_id, "version_id"))
    return _to_dict(version) if version else None


async def update(
    version_id: str,
    *,
    user_id: str,
    name: str | None = None,
    status: str | None = None,
    description: str | None = None,
) -> dict[str, Any]:
    """更新版本（owner 制：只有 created_by == user_id 可改）。"""
    uid = uuid.UUID(user_id)
    vid = _as_uuid(version_id, "version_id")
    version = await Version.get_or_none(id=vid)
    if not version:
        raise VersionNotFound(f"version 不存在：{version_id!r}")
    if version.created_by != uid:
        raise VersionError("无权修改该版本（非 owner）")

    fields: dict[str, Any] = {}
    if name is not None:
        fields["name"] = name
    if status is not None:
        if status not in VERSION_STATUSES:
            raise InvalidVersionStatus(f"status 必须是 {VERSION_STATUSES}")
        fields["status"] = status
    if description is not None:
        fields["description"] = description

    if fields:
        await Version.filter(id=vid).update(**fields)
        version = await Version.get(id=vid)
    return _to_dict(version)


async def default_version_for(project_id: str) -> dict[str, Any] | None:
    """该项目的默认挂载版本：最新的非收口态版本（active > planning）。

    新建任务/会话未显式给 version_id 时用它；无可用版本返回 None
    （调用方可拒绝新建——「无版本不可建」）。
    """
    pid = uuid.UUID(project_id)
    row = (
        await Version.filter(project_id=pid, status="active")
        .order_by("-created_at")
        .first()
    )
    if not row:
        row = (
            await Version.filter(project_id=pid, status="planning")
            .order_by("-created_at")
            .first()
        )
    return _to_dict(row) if row else None


async def link_doc(
    *, version_id: str, doc_id: str, kind: str = "requirement", created_by: str
) -> dict[str, Any]:
    """版本 ↔ kb 文档关联边（需求 tab 用）。幂等：重复关联返回既有行。"""
    if kind not in DOC_LINK_KINDS:
        raise VersionError(f"kind 必须是 {DOC_LINK_KINDS}")
    vid = _as_uuid(version_id, "version_id")
    did = _as_uuid(doc_id, "doc_id")
    if await Version.get_or_none(id=vid) is None:
        raise VersionNotFound(f"version 不存在：{version_id!r}")
    existing = await VersionDocLink.filter(version_id=vid, doc_id=did).first()
    if existing:
        return {"id": str(existing.id), "version_id": str(existing.version_id), "doc_id": str(existing.doc_id), "kind": existing.kind}
    link = await VersionDocLink.create(
        id=uuid.uuid4(),
        version_id=vid,
        doc_id=did,
        kind=kind,
        created_by=uuid.UUID(created_by),
    )
    return {"id": str(link.id), "version_id": str(link.version_id), "doc_id": str(link.doc_id), "kind": link.kind}


# --------------------------------------------------------------------------
# 聚合（只读投影）
# --------------------------------------------------------------------------


async def collect(version_id: str, *, limit: int = 200) -> dict[str, Any]:
    """聚合一个版本切片下的全部资产（**只读投影**，数据归属不动）。

    :param version_id: ``mc_version.id``
    :returns: ``{version, counts, requirements, cases, scenarios, testpoints,
        bugs, tasks, sessions, docs}``

    - 测试资产（requirements/cases/scenarios/testpoints/bugs）：委托 A6 的
      ``testing_platform.version_bridge.collect_version_assets``，经 ``test_version_id``
      桥接；无桥接则空。
    - tasks：``mc_work_task`` where version_id（开发/需求任务）。
    - sessions：``mc_tasks`` where version_id（agent/编程会话）。
    - docs：``mc_version_doc`` 关联边（需求 tab；文档本体仍走 kb 接口）。
    """
    from .models_work_task import WorkTask
    from .models_task import Task as SessionModel

    vid = _as_uuid(version_id, "version_id")
    version = await Version.get_or_none(id=vid)
    if not version:
        raise VersionNotFound(f"version 不存在：{version_id!r}")

    # 1. 测试资产：委托 A6 bridge（无桥接则空）
    test_buckets: dict[str, list] = {
        "requirements": [], "cases": [], "scenarios": [], "testpoints": [], "bugs": [],
    }
    test_counts: dict[str, int] = {k: 0 for k in test_buckets}
    test_version_summary: dict | None = None
    if version.test_version_id:
        try:
            from testing_platform.version_bridge import collect_version_assets

            res = await collect_version_assets(str(version.test_version_id), limit=limit)
            for key in test_buckets:
                test_buckets[key] = res.get(key, [])
            test_counts.update(res.get("counts", {}))
            test_version_summary = res.get("version")
        except Exception:
            # 桥接失败不影响整体（版本容器仍返回任务/会话/文档）
            pass

    # 2. WorkTask
    tasks = await WorkTask.filter(version_id=vid).order_by("-created_at").limit(limit)
    task_count = await WorkTask.filter(version_id=vid).count()
    task_rows = [
        {
            "id": str(t.id), "code": t.code, "title": t.title,
            "status": t.status, "assignee_type": t.assignee_type,
            "created_at": str(t.created_at) if t.created_at else None,
        }
        for t in tasks
    ]

    # 3. mc_tasks 会话
    sessions = await SessionModel.filter(version_id=vid).order_by("-last_active_at").limit(limit)
    session_count = await SessionModel.filter(version_id=vid).count()
    session_rows = [
        {
            "id": str(s.id), "title": s.title, "provider": s.provider,
            "status": s.status,
            "created_at": str(s.created_at) if s.created_at else None,
        }
        for s in sessions
    ]

    # 4. kb docs 关联（需求 tab；只列边，本体走 kb 接口）
    doc_links = await VersionDocLink.filter(version_id=vid).limit(limit)
    doc_rows = [
        {"id": str(d.id), "doc_id": str(d.doc_id), "kind": d.kind}
        for d in doc_links
    ]

    return {
        "version": {
            "id": str(version.id),
            "project_id": str(version.project_id),
            "code": version.code,
            "name": version.name,
            "status": version.status,
            "description": version.description,
            "test_version_id": str(version.test_version_id) if version.test_version_id else None,
            "test_version": test_version_summary,
        },
        "counts": {
            **test_counts,
            "tasks": task_count,
            "sessions": session_count,
            "docs": len(doc_rows),
        },
        "requirements": test_buckets["requirements"],
        "cases": test_buckets["cases"],
        "scenarios": test_buckets["scenarios"],
        "testpoints": test_buckets["testpoints"],
        "bugs": test_buckets["bugs"],
        "tasks": task_rows,
        "sessions": session_rows,
        "docs": doc_rows,
    }


# --------------------------------------------------------------------------
# 内部
# --------------------------------------------------------------------------


def _as_uuid(value: Any, field: str) -> uuid.UUID:
    try:
        return uuid.UUID(str(value))
    except (ValueError, AttributeError, TypeError) as e:
        raise VersionError(f"{field} 不是合法 UUID：{value!r}") from e


def _to_dict(version: Version) -> dict[str, Any]:
    """版本行 → 前端契约 dict（时间 ISO 字符串）。"""
    return {
        "id": str(version.id),
        "code": version.code,
        "project_id": str(version.project_id),
        "name": version.name,
        "status": version.status,
        "description": version.description,
        "test_version_id": str(version.test_version_id) if version.test_version_id else None,
        "created_by": str(version.created_by),
        "created_at": version.created_at.isoformat() if version.created_at else None,
        "updated_at": version.updated_at.isoformat() if version.updated_at else None,
    }