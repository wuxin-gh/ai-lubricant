"""C-side git domain routes (``/api/v1/users/git-identities`` + ``/git-bots``).

Mirrors the upstream git handler contract for identities and bots. Access
control + secret masking live in ``git_service``. Storage only — never touches
the model request pipeline.

Webhook ingestion (github/gitlab/gitea/gitee/codeup) depends on per-platform
signature verification + the agent-compose runtime and is layered on later
without blocking this CRUD core.
"""
from __future__ import annotations

from urllib.parse import unquote

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel

from .deps import audit_user_action, get_current_user
from .git_service import git_service
from .git_clients import GitClientError
from .models import User

identity_router = APIRouter(
    prefix="/api/v1/users/git-identities", tags=["user-platform-git-identities"]
)
bot_router = APIRouter(prefix="/api/v1/users/git-bots", tags=["user-platform-git-bots"])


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


class CreateRepositoryReq(BaseModel):
    name: str
    description: str = ""
    private: bool = True
    # Optional org/namespace to create under; empty → authenticated user.
    owner: str = ""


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
    """获取当前用户的 Git 身份列表（令牌已脱敏）。"""
    return await git_service.list_identities(str(user.id), role=user.role)


@identity_router.get("/repos")
async def list_all_identity_repos(
    user: User = Depends(get_current_user),
    flush: bool = Query(False, description="强制刷新（绕过 7 天仓库缓存）"),
    keyword: str = Query("", description="按仓库 full_name 过滤"),
) -> dict:
    """聚合当前用户所有 Git 身份名下的仓库（「直接选仓库」场景）。

    使用面（创建智能体绑仓库等）选的是**仓库**，不先挑身份——每项带所属身份，
    选中仓库即同时选中凭据。**必须注册在 ``/{identity_id}`` 之前**：同为 GET，
    注册在后会把 "repos" 当成身份 id 吞掉。
    """
    return await git_service.list_all_repositories(
        str(user.id), role=user.role, keyword=keyword, flush=flush
    )


@identity_router.get("/{identity_id}")
async def get_identity(
    identity_id: str,
    user: User = Depends(get_current_user),
    flush: bool = Query(False, description="是否刷新缓存"),
    page: int = Query(0, ge=0, description="页码（>0 时启用分页，目前 GitHub/GitLab 支持）"),
    size: int = Query(0, ge=0, le=100, description="每页数量（默认 20，上限 100）"),
    keyword: str = Query("", description="按仓库名关键字过滤"),
) -> dict:
    """获取单个 Git 身份的详情（含可访问仓库列表）。

    ``flush`` 强制刷新缓存；``page``/``size``/``keyword`` 控制仓库分页与过滤
    （目前 GitHub/GitLab 支持）。身份不存在或无权访问返回 404。
    """
    identity = await git_service.get_identity(
        str(user.id),
        identity_id,
        role=user.role,
        flush=flush,
        page=page,
        size=size,
        keyword=keyword,
    )
    if identity is None:
        raise HTTPException(status_code=404, detail="Git 身份不存在或无权访问")
    return identity


@identity_router.get("/{identity_id}/{escaped_repo_full_name:path}/branches")
async def list_repo_branches(
    identity_id: str,
    escaped_repo_full_name: str,
    user: User = Depends(get_current_user),
) -> list[dict]:
    """List branches for a repository accessible via the given identity.

    The frontend URL-encodes the repo full name once (``owner%2Frepo``) and the
    request layer encodes it again, so Starlette hands us a still-encoded value —
    unquote once to recover ``owner/repo``. The ``:path`` converter keeps any
    decoded slashes from truncating the segment.
    """
    repo_full_name = unquote(escaped_repo_full_name)
    branches = await git_service.list_branches(
        str(user.id), identity_id, repo_full_name, role=user.role
    )
    if branches is None:
        raise HTTPException(status_code=404, detail="Git 身份不存在或无权访问")
    return branches


@identity_router.post("/{identity_id}/repositories")
async def create_repository(
    identity_id: str,
    body: CreateRepositoryReq,
    request: Request,
    user: User = Depends(get_current_user),
) -> dict:
    """Create a real remote repository, then return its canonical clone URL.

    This endpoint owns the credentials: the frontend sends only identity id and
    repository metadata. Upstream tokens never leave the server. The platform is
    inferred from the stored identity so callers cannot route a token to a
    different Git host.
    """
    name = body.name.strip()
    if not name:
        raise HTTPException(status_code=422, detail="仓库名称不能为空")
    try:
        result = await git_service.create_repository(
            str(user.id),
            identity_id,
            name=name,
            description=body.description,
            private=body.private,
            owner=body.owner,
            role=user.role,
        )
    except ValueError as exc:
        reason = str(exc)
        if reason == "identity_not_found":
            raise HTTPException(status_code=404, detail="Git 身份不存在或无权访问") from exc
        if reason == "identity_missing_token":
            raise HTTPException(status_code=400, detail="Git 身份缺少 Access Token") from exc
        raise HTTPException(status_code=400, detail="创建远程仓库失败") from exc
    except GitClientError as exc:
        # GitClientError never contains the token; preserve the upstream status /
        # conflict detail so the user can fix a duplicate name or permission issue.
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    await audit_user_action(
        request,
        user,
        "git_repository.create",
        request_body={"identity_id": identity_id, **body.model_dump()},
        response=result,
    )
    return result


@identity_router.post("")
async def add_identity(
    body: AddIdentityReq, request: Request, user: User = Depends(get_current_user)
) -> dict:
    """新增 Git 身份（平台 + 访问令牌等凭据）。

    令牌为机密只落库；缺少平台类型返回 400；写审计日志（密钥字段自动脱敏）。
    """
    try:
        result = await git_service.add_identity(str(user.id), body.model_dump(exclude_none=True))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="缺少 Git 平台类型") from exc
    await audit_user_action(
        request, user, "git_identity.create",
        request_body=body.model_dump(exclude_none=True), response=result,
    )
    return result


class VerifyIdentityReq(BaseModel):
    """验证请求：新增/编辑表单里可以先验再存——token 直接带上，不落库。

    ``identity_id`` 给空表示验一份还没保存的身份（用请求体里的明文 token）；
    给了就按已存身份验（无权访问 404）。两者都缺 token 返回 400。
    """

    platform: str = ""
    base_url: str | None = None
    access_token: str | None = None
    oauth_refresh_token: str | None = None
    identity_id: str = ""


@identity_router.post("/verify")
async def verify_identity(body: VerifyIdentityReq, user: User = Depends(get_current_user)) -> dict:
    """验证 Git 凭据是否有效：拿 token 向平台要一次账号信息（不落库、不改状态）。

    平台不管 git 权限——能不能 clone/push 由远端仓库 ACL 决定；这里只回答
    「token 本身还有效吗」。新增/编辑表单保存前验一次，别等 clone 失败才发现。
    """
    import asyncio

    from . import git_clients

    identity_id = (body.identity_id or "").strip()
    if identity_id:
        try:
            return await git_service.verify_identity(str(user.id), identity_id, role=user.role)
        except ValueError as exc:
            if str(exc) == "identity_not_found":
                raise HTTPException(status_code=404, detail="Git 身份不存在或无权访问") from exc
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    # 未保存的身份：直接用请求体里的明文凭据验一次（服务端内存中转，不落日志）。
    platform = (body.platform or "").strip().lower()
    if not platform:
        raise HTTPException(status_code=400, detail="缺少 Git 平台类型")
    token = (body.access_token or "").strip()
    if not token:
        raise HTTPException(status_code=400, detail="缺少 Access Token")
    if not git_clients.supports_platform(platform):
        return {"ok": False, "username": "", "platform": platform, "message": f"暂不支持的平台：{platform}"}
    try:
        profile = await asyncio.wait_for(
            git_clients.fetch_profile(
                platform,
                git_clients.RepositoryOptions(
                    token=token,
                    base_url=body.base_url or "",
                    is_oauth=bool(body.oauth_refresh_token),
                ),
            ),
            timeout=10,
        )
    except asyncio.TimeoutError:
        return {"ok": False, "username": "", "platform": platform, "message": "Git 平台响应超时，稍后重试"}
    except git_clients.GitClientError as exc:
        return {"ok": False, "username": "", "platform": platform, "message": f"验证失败：{str(exc)[:200]}"}
    if profile.is_empty:
        return {
            "ok": False, "username": "", "platform": platform,
            "message": "Token 能连上平台但拿不到账号信息，通常是 Token 的权限范围（scope）不够",
        }
    return {"ok": True, "username": profile.username, "platform": platform, "message": "凭据有效"}


@identity_router.put("/{identity_id}")
async def update_identity(
    identity_id: str, body: UpdateIdentityReq, request: Request, user: User = Depends(get_current_user)
) -> dict:
    """更新 Git 身份（基础 URL/用户名/令牌等，部分字段）。

    身份不存在或无权访问返回 404；写审计日志（密钥字段自动脱敏）。
    """
    ok = await git_service.update_identity(
        str(user.id), identity_id, body.model_dump(exclude_none=True), role=user.role
    )
    if not ok:
        raise HTTPException(status_code=404, detail="Git 身份不存在或无权访问")
    await audit_user_action(
        request, user, "git_identity.update",
        request_body={"identity_id": identity_id, **body.model_dump(exclude_none=True)},
        response={"ok": True},
    )
    return {"ok": True}


@identity_router.delete("/{identity_id}")
async def delete_identity(
    identity_id: str, request: Request, user: User = Depends(get_current_user)
) -> dict:
    """删除一个 Git 身份（连同其缓存）。

    身份不存在或无权访问返回 404；写审计日志。
    """
    ok = await git_service.delete_identity(str(user.id), identity_id, role=user.role)
    if not ok:
        raise HTTPException(status_code=404, detail="Git 身份不存在或无权访问")
    await audit_user_action(
        request, user, "git_identity.delete",
        request_body={"identity_id": identity_id}, response={"deleted": True},
    )
    return {"deleted": True}


# ---- Git bots -------------------------------------------------------------
@bot_router.get("")
async def list_bots(user: User = Depends(get_current_user)) -> list[dict]:
    """获取当前用户的 Git Bot 列表（令牌已脱敏）。"""
    return await git_service.list_bots(str(user.id), role=user.role)


@bot_router.post("")
async def create_bot(
    body: CreateBotReq, request: Request, user: User = Depends(get_current_user)
) -> dict:
    """创建 Git Bot（平台 + 宿主机 ID，可带 webhook 令牌）。

    缺少平台类型或宿主机 ID 返回 400；令牌为机密只落库。
    """
    try:
        result = await git_service.create_bot(str(user.id), body.model_dump(exclude_none=True))
    except ValueError as exc:
        reason = str(exc)
        if reason == "host_id_required":
            raise HTTPException(status_code=400, detail="缺少宿主机 ID") from exc
        raise HTTPException(status_code=400, detail="缺少 Git 平台类型") from exc
    await audit_user_action(
        request, user, "git_bot.create",
        request_body=body.model_dump(exclude_none=True), response=result,
    )
    return result


@bot_router.put("/{bot_id}")
async def update_bot(
    bot_id: str, body: UpdateBotReq, request: Request, user: User = Depends(get_current_user)
) -> dict:
    """更新 Git Bot（名称/宿主机/令牌，部分字段）。

    Bot 不存在或无权访问返回 404；写审计日志（密钥字段自动脱敏）。
    """
    ok = await git_service.update_bot(
        str(user.id), bot_id, body.model_dump(exclude_none=True), role=user.role
    )
    if not ok:
        raise HTTPException(status_code=404, detail="Git Bot 不存在或无权访问")
    await audit_user_action(
        request, user, "git_bot.update",
        request_body={"bot_id": bot_id, **body.model_dump(exclude_none=True)},
        response={"ok": True},
    )
    return {"ok": True}


@bot_router.delete("/{bot_id}")
async def delete_bot(
    bot_id: str, request: Request, user: User = Depends(get_current_user)
) -> dict:
    """删除一个 Git Bot。

    Bot 不存在或无权访问返回 404；写审计日志。
    """
    ok = await git_service.delete_bot(str(user.id), bot_id, role=user.role)
    if not ok:
        raise HTTPException(status_code=404, detail="Git Bot 不存在或无权访问")
    await audit_user_action(
        request, user, "git_bot.delete",
        request_body={"bot_id": bot_id}, response={"deleted": True},
    )
    return {"deleted": True}
