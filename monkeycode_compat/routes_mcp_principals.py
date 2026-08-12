"""用户自有 MCP principal 与资源授权路由。"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from .deps import get_current_user
from .models import User

router = APIRouter(prefix="/api/v1/users/mcp-principals", tags=["monkeycode-mcp-principals"])


class CreatePrincipalReq(BaseModel):
    name: str
    description: str = ""
    enabled: bool = True


class UpdatePrincipalReq(BaseModel):
    name: str | None = None
    description: str | None = None
    enabled: bool | None = None


class SetTokenStatusReq(BaseModel):
    status: str


class GrantChildReq(BaseModel):
    child_kind: str
    child_id: int
    child_name: str | None = None


class PrincipalGrantReq(BaseModel):
    resource_kind: str
    resource_id: int
    child_mode: str = "all"
    enabled: bool = True
    children: list[GrantChildReq] = Field(default_factory=list)


class ReplaceGrantsReq(BaseModel):
    grants: list[PrincipalGrantReq] = Field(default_factory=list)


def _bad_request(exc: Exception) -> HTTPException:
    return HTTPException(status_code=400, detail=str(exc) or "请求参数无效")


@router.get("/authorization/options")
async def authorization_options(user: User = Depends(get_current_user)) -> dict:
    """返回当前用户可授权的个人 MCP、CDP 浏览器和邮箱账户。"""
    import builtin_tool_store
    import mcp_plugin_store

    owner = str(user.id)
    services = await mcp_plugin_store.list_services_by_user(owner)
    instances = await builtin_tool_store.list_instances(owner_user_id=owner)
    resources: list[dict] = [
        {
            "resource_kind": "service", "resource_id": item["id"],
            "resource_type": "service", "name": item.get("display_name") or item.get("name"),
            "children": [],
        }
        for item in services if item.get("enabled", True)
    ]
    for instance in instances:
        child_kind = "cdp_client" if instance["tool_kind"] == "cdp" else "mail_account"
        children = await builtin_tool_store.list_details(int(instance["id"]), child_kind)
        resources.append({
            "resource_kind": "builtin_instance", "resource_id": instance["id"],
            "resource_type": instance["tool_kind"], "name": instance["name"],
            "children": [
                {
                    "child_kind": child_kind, "child_id": child["id"],
                    "name": child.get("name") or child.get("display_name") or str(child["id"]),
                }
                for child in children if child.get("enabled", True)
            ],
        })
    return {"resources": resources}


@router.get("/instance-authorizations")
async def instance_authorizations(user: User = Depends(get_current_user)) -> dict:
    import mcp_plugin_store as store

    return {"instances": await store.list_owned_instance_principal_grants(str(user.id))}


@router.get("")
async def list_principals(user: User = Depends(get_current_user)) -> dict:
    import mcp_plugin_store as store

    return {"principals": await store.list_owned_mcp_principals(str(user.id))}


@router.post("")
async def create_principal(body: CreatePrincipalReq, user: User = Depends(get_current_user)) -> dict:
    import mcp_plugin_store as store

    if not body.name.strip():
        raise HTTPException(status_code=400, detail="名称不能为空")
    try:
        return await store.create_owned_mcp_principal(
            str(user.id), body.name, description=body.description, enabled=body.enabled,
        )
    except Exception as exc:
        if exc.__class__.__name__ == "UniqueViolationError":
            raise HTTPException(status_code=409, detail="MCP 用户名称已存在") from exc
        raise


@router.patch("/{principal_id}")
async def update_principal(
    principal_id: int, body: UpdatePrincipalReq, user: User = Depends(get_current_user),
) -> dict:
    import mcp_plugin_store as store

    if body.name is not None and not body.name.strip():
        raise HTTPException(status_code=400, detail="名称不能为空")
    row = await store.update_owned_mcp_principal(
        principal_id, str(user.id), **body.model_dump(exclude_none=True),
    )
    if row is None:
        raise HTTPException(status_code=404, detail="MCP 用户不存在")
    return row


@router.delete("/{principal_id}")
async def delete_principal(principal_id: int, user: User = Depends(get_current_user)) -> dict:
    import mcp_plugin_store as store

    if not await store.delete_owned_mcp_principal(principal_id, str(user.id)):
        raise HTTPException(status_code=404, detail="MCP 用户不存在")
    return {"deleted": True}


@router.post("/{principal_id}/rotate-token")
async def rotate_token(principal_id: int, user: User = Depends(get_current_user)) -> dict:
    import mcp_plugin_store as store

    row = await store.rotate_owned_mcp_principal_token(principal_id, str(user.id))
    if row is None:
        raise HTTPException(status_code=404, detail="MCP 用户不存在")
    return row


@router.put("/{principal_id}/token-status")
async def set_token_status(
    principal_id: int, body: SetTokenStatusReq, user: User = Depends(get_current_user),
) -> dict:
    import mcp_plugin_store as store

    try:
        row = await store.set_owned_mcp_principal_token_status(
            principal_id, str(user.id), body.status,
        )
    except ValueError as exc:
        raise _bad_request(exc) from exc
    if row is None:
        raise HTTPException(status_code=404, detail="MCP 用户不存在")
    return row


@router.get("/{principal_id}/grants")
async def list_grants(principal_id: int, user: User = Depends(get_current_user)) -> dict:
    import mcp_plugin_store as store

    if await store.get_owned_mcp_principal(principal_id, str(user.id)) is None:
        raise HTTPException(status_code=404, detail="MCP 用户不存在")
    return {"grants": await store.list_mcp_principal_grants(principal_id)}


@router.put("/{principal_id}/grants")
async def replace_grants(
    principal_id: int, body: ReplaceGrantsReq, user: User = Depends(get_current_user),
) -> dict:
    import mcp_plugin_store as store

    payload: list[dict[str, Any]] = [item.model_dump() for item in body.grants]
    try:
        grants = await store.replace_owned_mcp_principal_grants(
            principal_id, str(user.id), payload,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail="MCP 用户不存在") from exc
    except ValueError as exc:
        raise _bad_request(exc) from exc
    # grant 判权按请求实时读表，本身立即生效；仍重下发内置服务快照，确保活跃
    # driver 的客户端/邮箱资源与刚校验过的子项保持一致。
    from mcp_runtime.configuration import resync_builtin_service

    await resync_builtin_service("cdp-bridge")
    await resync_builtin_service("mail")
    return {"grants": grants}
