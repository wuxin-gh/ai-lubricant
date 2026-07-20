"""C-side git domain routes (``/api/v1/users/git-identities`` + ``/git-bots``).

Mirrors the MonkeyCode git handler contract for identities and bots. Access
control + secret masking live in ``git_service``. Storage only — never touches
the model request pipeline.

Webhook ingestion (github/gitlab/gitea/gitee/codeup) depends on per-platform
signature verification + the agent-compose runtime and is layered on later
without blocking this CRUD core.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from .deps import get_current_user
from .git_service import git_service
from .models import User

identity_router = APIRouter(
    prefix="/api/v1/users/git-identities", tags=["monkeycode-git-identities"]
)
bot_router = APIRouter(prefix="/api/v1/users/git-bots", tags=["monkeycode-git-bots"])


class AddIdentityReq(BaseModel):
    platform: str
    base_url: str | None = None
    access_token: str | None = None
    username: str | None = None
    email: str | None = None
    installation_id: int | None = None
    organization_id: str | None = None
    remark: str | None = None
    oauth_refresh_token: str | None = None


class UpdateIdentityReq(BaseModel):
    base_url: str | None = None
    username: str | None = None
    email: str | None = None
    organization_id: str | None = None
    remark: str | None = None
    access_token: str | None = None
    oauth_refresh_token: str | None = None


class CreateBotReq(BaseModel):
    platform: str
    host_id: str
    name: str | None = None
    token: str | None = None
    secret_token: str | None = None


class UpdateBotReq(BaseModel):
    name: str | None = None
    host_id: str | None = None
    token: str | None = None
    secret_token: str | None = None


# ---- Git identities -------------------------------------------------------
@identity_router.get("")
async def list_identities(user: User = Depends(get_current_user)) -> list[dict]:
    return await git_service.list_identities(str(user.id), role=user.role)


@identity_router.get("/{identity_id}")
async def get_identity(identity_id: str, user: User = Depends(get_current_user)) -> dict:
    identity = await git_service.get_identity(str(user.id), identity_id, role=user.role)
    if identity is None:
        raise HTTPException(status_code=404, detail="Git 身份不存在或无权访问")
    return identity


@identity_router.post("")
async def add_identity(body: AddIdentityReq, user: User = Depends(get_current_user)) -> dict:
    try:
        return await git_service.add_identity(str(user.id), body.model_dump(exclude_none=True))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="缺少 Git 平台类型") from exc


@identity_router.put("/{identity_id}")
async def update_identity(
    identity_id: str, body: UpdateIdentityReq, user: User = Depends(get_current_user)
) -> dict:
    ok = await git_service.update_identity(
        str(user.id), identity_id, body.model_dump(exclude_none=True), role=user.role
    )
    if not ok:
        raise HTTPException(status_code=404, detail="Git 身份不存在或无权访问")
    return {"ok": True}


@identity_router.delete("/{identity_id}")
async def delete_identity(identity_id: str, user: User = Depends(get_current_user)) -> dict:
    ok = await git_service.delete_identity(str(user.id), identity_id, role=user.role)
    if not ok:
        raise HTTPException(status_code=404, detail="Git 身份不存在或无权访问")
    return {"deleted": True}


# ---- Git bots -------------------------------------------------------------
@bot_router.get("")
async def list_bots(user: User = Depends(get_current_user)) -> list[dict]:
    return await git_service.list_bots(str(user.id), role=user.role)


@bot_router.post("")
async def create_bot(body: CreateBotReq, user: User = Depends(get_current_user)) -> dict:
    try:
        return await git_service.create_bot(str(user.id), body.model_dump(exclude_none=True))
    except ValueError as exc:
        reason = str(exc)
        if reason == "host_id_required":
            raise HTTPException(status_code=400, detail="缺少宿主机 ID") from exc
        raise HTTPException(status_code=400, detail="缺少 Git 平台类型") from exc


@bot_router.put("/{bot_id}")
async def update_bot(
    bot_id: str, body: UpdateBotReq, user: User = Depends(get_current_user)
) -> dict:
    ok = await git_service.update_bot(
        str(user.id), bot_id, body.model_dump(exclude_none=True), role=user.role
    )
    if not ok:
        raise HTTPException(status_code=404, detail="Git Bot 不存在或无权访问")
    return {"ok": True}


@bot_router.delete("/{bot_id}")
async def delete_bot(bot_id: str, user: User = Depends(get_current_user)) -> dict:
    ok = await git_service.delete_bot(str(user.id), bot_id, role=user.role)
    if not ok:
        raise HTTPException(status_code=404, detail="Git Bot 不存在或无权访问")
    return {"deleted": True}
