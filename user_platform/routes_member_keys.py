"""项目成员密钥路由（``/api/v1/users/projects/{pid}/members/{uid}/keys``）。

模型（用户口径，2026-11）：
- **项目管人，人管自己的密钥**。项目管理员（owner / read_write）在项目成员页
  给成员签发密钥，额度（``usage_limit``）、到期（``expires_at``）、模型白名单
  （``model_whitelist``）**在铸造瞬间写死**——运行时鉴权链不需要任何动态解析，
  也就不会出现「改权限要不要批量刷 key」的问题。
- 密钥本身是 ``api_keys`` 表里 ``user_id=成员`` + ``project_id=项目`` 的普通根
  Key：智能体创建、任务派发、编辑器会话全部沿用既有链路，零改动。
- 一人一项目只保留一把活跃根 Key：重复签发先停用旧 Key（响应带
  ``replaced_key_ids``），避免「不知道哪把在生效」。
- 明文 Key 只在签发响应返回一次；审计只记 id / name，不落密钥。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from .deps import audit_user_action, get_current_user
from .models import User
from .models_project import ProjectCollaborator
from .project_service import _maybe_uuid, project_service
from db import PostgresClient

router = APIRouter(
    prefix="/api/v1/users/projects",
    tags=["user-platform-project-member-keys"],
)

#: 允许签发密钥的项目角色（后端口径：owner / read_write）。
_ISSUE_ROLES = {"owner", "read_write"}


class IssueKeyReq(BaseModel):
    """签发一枚成员密钥。所有约束字段都可选——不填即不限制。"""

    name: str | None = None
    usage_limit: dict[str, Any] | None = None  # {max_requests?, max_total_tokens?}
    expires_at: float | None = None  # epoch 秒
    model_whitelist: list[str] | None = None
    provider_whitelist: list[str] | None = None
    # 是否停用该成员在本项目下的其它活跃根 Key（「替换」语义）。默认 false =
    # 可以给一个人同时挂多把不同额度/白名单的 Key，按用途分。
    replace_active: bool = False


class UpdateKeyReq(BaseModel):
    """改额度 / 到期 / 白名单 / 启停。密钥本身（明文）不可再读，只可重发。

    部分更新：只改显式传入的字段（含显式传 ``null`` 以清空额度/到期/白名单）。
    """

    name: str | None = None
    usage_limit: dict[str, Any] | None = None
    expires_at: float | None = None
    model_whitelist: list[str] | None = None
    provider_whitelist: list[str] | None = None
    disabled: bool | None = None


def _mask_key(value: str | None) -> str:
    text = str(value or "")
    if len(text) <= 12:
        return text[:4] + "***"
    return f"{text[:8]}…{text[-4:]}"


def _key_dict(row: dict, *, with_usage: dict | None = None) -> dict:
    """对外形态：明文打码，额度/到期/用量齐备。"""
    out = {
        "id": int(row["id"]),
        "name": row.get("name") or "",
        "key_masked": _mask_key(row.get("key")),
        "disabled": bool(row.get("disabled")),
        "usage_limit": row.get("usage_limit") or {},
        "expires_at": row.get("expires_at"),
        "created_at": row.get("created_at"),
        "model_whitelist": list(row.get("model_whitelist") or []),
        "provider_whitelist": list(row.get("provider_whitelist") or []),
        "project_id": row.get("project_id"),
        "user_id": row.get("user_id"),
    }
    if with_usage is not None:
        out["usage"] = with_usage
    return out


async def _require_member_manager(project_id: str, user: User) -> None:
    """校验调用者可以管理该项目成员的密钥。

    复用 ``project_service._access_role`` 的既有口径（owner / read_write /
    read_only / None + 平台管理员特权），不发明第二套判定。
    """
    from .models_project import Project

    project = await Project.get_or_none(id=_uuid_or_404(project_id))
    if project is None:
        raise HTTPException(status_code=404, detail="项目不存在或无权限")
    access = await project_service._access_role(project, str(user.id), user.role)
    if access not in _ISSUE_ROLES:
        raise HTTPException(status_code=403, detail="仅项目管理员可以管理成员密钥")


async def _require_target_member(project_id: str, target_user_id: str) -> None:
    """目标必须是该项目成员——不能给项目外的人发密钥。"""
    row = await ProjectCollaborator.get_or_none(
        project_id=_uuid_or_404(project_id), user_id=_uuid_or_404(target_user_id)
    )
    if row is None:
        raise HTTPException(status_code=404, detail="目标用户不是该项目成员")


def _uuid_or_404(value: str):
    import uuid

    try:
        return uuid.UUID(str(value))
    except (TypeError, ValueError, AttributeError):
        raise HTTPException(status_code=404, detail="项目或用户不存在") from None


@router.get("/{project_id}/keys")
async def list_project_keys(
    project_id: str, user: User = Depends(get_current_user)
) -> dict:
    """列该项目下**全部成员**的密钥（平铺，跨人）。

    给「密钥」Tab 的列表视图用：每行一把 key，带持有人（name/email）。签发
    走 ``POST /{project_id}/members/{user_id}/keys``（创建弹框里选人）。
    """
    await _require_member_manager(project_id, user)
    rows = await PostgresClient.list_project_member_keys(str(project_id))
    # 持有人姓名/邮箱：一次查全，避免 N+1。
    owner_ids = {str(r.get("user_id")) for r in rows if r.get("user_id")}
    users: dict[str, User] = {}
    if owner_ids:
        user_rows = await User.filter(id__in=list(owner_ids), is_deleted=False)
        users = {str(u.id): u for u in user_rows}
    # 用量：批量聚合（root 即自身，parent_id IS NULL），避免逐把打库的 N+1。
    key_ids = [int(r["id"]) for r in rows]
    usage_map = await PostgresClient.api_key_usage_totals_batch(key_ids, root_ids=key_ids)
    items = []
    for row in rows:
        owner = users.get(str(row.get("user_id") or ""))
        item = _key_dict(row, with_usage=usage_map.get(int(row["id"]), {}))
        item["owner_name"] = (owner.name if owner else None) or ""
        item["owner_email"] = (owner.email if owner else None) or ""
        items.append(item)
    return {"keys": items}


@router.get("/{project_id}/members/{user_id}/keys")
async def list_member_keys(
    project_id: str, user_id: str, user: User = Depends(get_current_user)
) -> dict:
    """列某成员在该项目下的密钥（打码 + 已用量）。"""
    await _require_member_manager(project_id, user)
    await _require_target_member(project_id, user_id)
    rows = await PostgresClient.list_member_api_keys(str(user_id), str(project_id))
    items = []
    for row in rows:
        usage = await PostgresClient.api_key_usage_totals(int(row["id"]), include_children=True)
        items.append(_key_dict(row, with_usage=usage))
    return {"keys": items}


@router.post("/{project_id}/members/{user_id}/keys")
async def issue_member_key(
    project_id: str,
    user_id: str,
    body: IssueKeyReq,
    request: Request,
    user: User = Depends(get_current_user),
) -> dict:
    """给成员签发一枚密钥。明文只在本响应返回一次。

    默认允许多人多把：同一成员可在同一项目下挂多把不同额度/白名单的 Key
    （按用途分）。``replace_active=true`` 时先停用旧的再铸（「替换」语义）。
    """
    await _require_member_manager(project_id, user)
    await _require_target_member(project_id, user_id)
    if body.usage_limit is not None and not isinstance(body.usage_limit, dict):
        raise HTTPException(status_code=400, detail="usage_limit 必须是对象")

    replaced = (
        await PostgresClient.disable_active_member_api_keys(str(user_id), str(project_id))
        if body.replace_active
        else []
    )
    row = await PostgresClient.issue_runtime_api_key(
        {
            "name": (body.name or "").strip() or "project-key",
            "user_id": str(user_id),
            "project_id": str(project_id),
            "usage_limit": body.usage_limit or {},
            "expires_at": body.expires_at,
            "model_whitelist": body.model_whitelist or [],
            "provider_whitelist": body.provider_whitelist or [],
        }
    )
    # 新 Key 进内存快照，否则要等下一次写路径刷新才生效。
    import config

    await config.Config.refresh_api_keys_cache()
    await audit_user_action(
        request, user, "project.member_key.issue",
        request_body={
            "project_id": project_id,
            "user_id": user_id,
            "usage_limit": body.usage_limit or {},
            "expires_at": body.expires_at,
            "model_whitelist": body.model_whitelist or [],
            "replaced_key_ids": replaced,
        },
        response={"id": row["id"], "name": row.get("name") or ""},
    )
    out = _key_dict(row)
    out["key"] = row.get("key")  # 明文，仅此一次
    out["replaced_key_ids"] = replaced
    return out


class BatchIssueKeyReq(BaseModel):
    """批量给多个成员各签发一把密钥（同一套约束）。"""

    user_ids: list[str]
    name: str | None = None
    usage_limit: dict[str, Any] | None = None
    expires_at: float | None = None
    model_whitelist: list[str] | None = None
    provider_whitelist: list[str] | None = None
    replace_active: bool = False


@router.post("/{project_id}/keys/batch")
async def issue_member_keys_batch(
    project_id: str,
    body: BatchIssueKeyReq,
    request: Request,
    user: User = Depends(get_current_user),
) -> dict:
    """多选成员一次性签发，每人一把（同一套额度/到期/白名单）。

    逐人校验「是项目成员」并签发；某个 user_id 非法/非成员时跳过并记入
    ``failed``，不整体回滚。明文 key 按人返回（``created[].key``），仅此一次。
    """
    await _require_member_manager(project_id, user)
    if not body.user_ids:
        raise HTTPException(status_code=400, detail="user_ids 为空")
    if body.usage_limit is not None and not isinstance(body.usage_limit, dict):
        raise HTTPException(status_code=400, detail="usage_limit 必须是对象")

    created: list[dict] = []
    failed: list[dict] = []
    seen: set[str] = set()
    for raw in body.user_ids:
        uid = str(raw).strip()
        if not uid or uid in seen:
            continue
        seen.add(uid)
        try:
            await _require_target_member(project_id, uid)
        except HTTPException as exc:
            failed.append({"user_id": uid, "reason": str(exc.detail)})
            continue
        replaced = (
            await PostgresClient.disable_active_member_api_keys(uid, str(project_id))
            if body.replace_active
            else []
        )
        row = await PostgresClient.issue_runtime_api_key(
            {
                "name": (body.name or "").strip() or "project-key",
                "user_id": uid,
                "project_id": str(project_id),
                "usage_limit": body.usage_limit or {},
                "expires_at": body.expires_at,
                "model_whitelist": body.model_whitelist or [],
                "provider_whitelist": body.provider_whitelist or [],
            }
        )
        owner = await User.get_or_none(id=_uuid_or_404(uid)) if _maybe_uuid(uid) else None
        item = _key_dict(row)
        item["key"] = row.get("key")  # 明文，仅此一次
        item["replaced_key_ids"] = replaced
        item["owner_name"] = (owner.name if owner else None) or ""
        item["owner_email"] = (owner.email if owner else None) or ""
        created.append(item)

    if created:
        import config

        await config.Config.refresh_api_keys_cache()
    await audit_user_action(
        request, user, "project.member_key.issue_batch",
        request_body={
            "project_id": project_id,
            "user_ids": body.user_ids,
            "failed": failed,
            "replace_active": body.replace_active,
        },
        response={"created": len(created)},
    )
    return {"created": created, "failed": failed}


@router.patch("/{project_id}/members/{user_id}/keys/{key_id}")
async def update_member_key(
    project_id: str,
    user_id: str,
    key_id: int,
    body: UpdateKeyReq,
    request: Request,
    user: User = Depends(get_current_user),
) -> dict:
    """改额度 / 到期 / 白名单 / 启停（管理员侧）。"""
    await _require_member_manager(project_id, user)
    await _require_target_member(project_id, user_id)
    existing = await PostgresClient.get_api_key_by_id(int(key_id))
    if (
        existing is None
        or str(existing.get("user_id") or "") != str(user_id)
        or str(existing.get("project_id") or "") != str(project_id)
        or existing.get("parent_id")
    ):
        raise HTTPException(status_code=404, detail="密钥不存在")
    payload = body.model_dump(exclude_unset=True)
    try:
        row = await PostgresClient.update_member_api_key(int(key_id), payload)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if row is None:
        raise HTTPException(status_code=404, detail="密钥不存在")
    import config

    await config.Config.refresh_api_keys_cache()
    await audit_user_action(
        request, user, "project.member_key.update",
        request_body={"project_id": project_id, "user_id": user_id, "key_id": key_id, **payload},
        response={"id": key_id},
    )
    return _key_dict(row)


@router.delete("/{project_id}/members/{user_id}/keys/{key_id}")
async def delete_member_key(
    project_id: str,
    user_id: str,
    key_id: int,
    request: Request,
    user: User = Depends(get_current_user),
) -> dict:
    """删除一枚成员密钥。"""
    await _require_member_manager(project_id, user)
    await _require_target_member(project_id, user_id)
    existing = await PostgresClient.get_api_key_by_id(int(key_id))
    if (
        existing is None
        or str(existing.get("user_id") or "") != str(user_id)
        or str(existing.get("project_id") or "") != str(project_id)
        or existing.get("parent_id")
    ):
        raise HTTPException(status_code=404, detail="密钥不存在")
    deleted = await PostgresClient.delete_api_key(int(key_id))
    if not deleted:
        raise HTTPException(status_code=404, detail="密钥不存在")
    import config

    await config.Config.refresh_api_keys_cache()
    await audit_user_action(
        request, user, "project.member_key.delete",
        request_body={"project_id": project_id, "user_id": user_id, "key_id": key_id},
        response={"deleted": True},
    )
    return {"deleted": True}
