"""Version 路由（D8 版本容器）。

前缀 ``/api/v1/users/versions``。CRUD + 资产聚合端点。
返回形状对齐 routes_work_task / routes_collab（裸 dict）；业务错误经 ``_bad`` 映射 400/404。
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from .deps import get_current_user
from .models import User
from .models_version import VERSION_STATUSES, DOC_LINK_KINDS
from . import service_version

router = APIRouter(prefix="/api/v1/users/versions", tags=["user-platform-version"])


class VersionCreateReq(BaseModel):
    project_id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    code: str | None = None
    status: str = "active"
    description: str | None = None
    test_version_id: str | None = None


class VersionUpdateReq(BaseModel):
    name: str | None = None
    status: str | None = None
    description: str | None = None


class DocLinkReq(BaseModel):
    doc_id: str = Field(min_length=1)
    kind: str = "requirement"


def _bad(e: Exception) -> HTTPException:
    if isinstance(e, service_version.VersionNotFound):
        return HTTPException(status_code=404, detail=str(e))
    return HTTPException(status_code=400, detail=str(e))


@router.get("/meta")
async def get_meta(_: User = Depends(get_current_user)) -> dict:
    """前端渲染用取值域。"""
    return {"statuses": list(VERSION_STATUSES), "doc_link_kinds": list(DOC_LINK_KINDS)}


@router.post("")
async def create_version(req: VersionCreateReq, user: User = Depends(get_current_user)) -> dict:
    """创建版本（code 缺省自动发号；默认 active）。"""
    try:
        return await service_version.create(
            user_id=str(user.id),
            project_id=req.project_id,
            name=req.name,
            code=req.code,
            status=req.status,
            description=req.description,
            test_version_id=req.test_version_id,
        )
    except service_version.VersionError as e:
        raise _bad(e)


@router.get("")
async def list_versions(
    _: User = Depends(get_current_user),
    project_id: str | None = Query(None),
    status: str | None = Query(None),
    limit: int = Query(200, ge=1, le=1000),
) -> dict:
    """列表（project_id/status 过滤）。"""
    items = await service_version.list_versions(project_id=project_id, status=status, limit=limit)
    return {"versions": items, "total": len(items)}


@router.get("/default")
async def get_default_for_project(
    project_id: str = Query(...), _: User = Depends(get_current_user)
) -> dict:
    """该项目的默认挂载版本（新建任务/会话用；无可用版本返回 null）。"""
    try:
        v = await service_version.default_version_for(project_id)
    except service_version.VersionError as e:
        raise _bad(e)
    return {"version": v}


@router.get("/{version_id}")
async def get_version(version_id: str, _: User = Depends(get_current_user)) -> dict:
    try:
        v = await service_version.get(version_id)
    except service_version.VersionError as e:
        raise _bad(e)
    if not v:
        raise HTTPException(status_code=404, detail=f"version 不存在：{version_id!r}")
    return v


@router.put("/{version_id}")
async def update_version(
    version_id: str, req: VersionUpdateReq, user: User = Depends(get_current_user)
) -> dict:
    try:
        return await service_version.update(
            version_id, user_id=str(user.id), name=req.name, status=req.status, description=req.description
        )
    except service_version.VersionError as e:
        raise _bad(e)


@router.get("/{version_id}/assets")
async def get_assets(
    version_id: str,
    _: User = Depends(get_current_user),
    limit: int = Query(200, ge=1, le=1000),
) -> dict:
    """版本详情聚合：测试资产（A6 bridge）/ tasks / sessions / docs（只读投影）。"""
    try:
        return await service_version.collect(version_id, limit=limit)
    except service_version.VersionError as e:
        raise _bad(e)


@router.post("/{version_id}/docs")
async def link_doc(
    version_id: str, req: DocLinkReq, user: User = Depends(get_current_user)
) -> dict:
    """关联 kb 文档到版本（需求 tab）。幂等。"""
    try:
        return await service_version.link_doc(
            version_id=version_id, doc_id=req.doc_id, kind=req.kind, created_by=str(user.id)
        )
    except service_version.VersionError as e:
        raise _bad(e)