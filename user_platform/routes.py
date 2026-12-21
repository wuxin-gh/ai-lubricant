"""C-side user platform routes (``/api/v1/users``).

These endpoints mirror the upstream user auth contract so the ported
frontend behaves identically. They are mounted only when the compatibility
layer is enabled, live under their own prefix, and never touch ``/admin/*``
or the ``/v1/*`` model pipeline.

Scope of this first slice: the core auth loop (password login / status /
logout / member list). OAuth / OIDC / email recovery depend on external
identity sources + SMTP and are layered on later without blocking this core.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import RedirectResponse
from pydantic import BaseModel

import uuid

from .auth_service import AuthedUser, auth_service
from .captcha_service import captcha_service
from .config import settings as compat_settings
from .deps import audit_user_action, get_current_user
from .masking import mask_key as _mask_key
from .models import Team, User
from .models_team_admin import TeamOIDCConfig
from .oidc_service import OIDCError, oidc_service
from .session import USER_SESSION_COOKIE, session_store

router = APIRouter(prefix="/api/v1/users", tags=["user-platform"])


async def _require_captcha(token: str | None) -> None:
    """Gate a pre-auth action on a valid cap.js verification token.

    No-op when ``captcha_required`` is off (escape hatch for Redis outages).
    Otherwise the token must be a live, single-use verification token issued by
    ``/api/v1/public/captcha/redeem``; it is consumed on success. Any missing or
    stale token raises 400 so the client re-solves.
    """
    if not compat_settings.captcha_required:
        return
    if not token or not await captcha_service.validate_token(token):
        raise HTTPException(status_code=400, detail="人机验证失败，请重试")


class PasswordLoginReq(BaseModel):
    email: str
    password: str
    # cap.js PoW verification token (redeemed via /api/v1/public/captcha/*).
    captcha_token: str | None = None


class RegisterReq(BaseModel):
    email: str
    password: str
    name: str | None = None
    captcha_token: str | None = None


class UserResp(BaseModel):
    id: str
    name: str
    email: str | None = None
    avatar_url: str | None = None
    role: str
    status: str


def _user_resp(user: User) -> UserResp:
    return UserResp(
        id=str(user.id),
        name=user.name,
        email=user.email,
        avatar_url=user.avatar_url,
        role=user.role,
        status=user.status,
    )


@router.post("/password-login", response_model=UserResp)
async def password_login(body: PasswordLoginReq, response: Response) -> UserResp:
    """邮箱密码登录。

    先过人机验证闸（``captcha_required`` 关闭时跳过）；成功后签发会话并下发
    HttpOnly cookie。账号停用 403，邮箱或密码错误 401。
    """
    await _require_captcha(body.captcha_token)
    try:
        authed, cookie = await auth_service.password_login(body.email, body.password)
    except ValueError as exc:
        reason = str(exc)
        if reason == "user_pending":
            raise HTTPException(status_code=403, detail="账号待管理员审核启用") from exc
        if reason == "user_disabled":
            raise HTTPException(status_code=403, detail="账号已停用") from exc
        raise HTTPException(status_code=401, detail="邮箱或密码错误") from exc
    response.set_cookie(
        key=USER_SESSION_COOKIE,
        value=cookie,
        max_age=session_store.expire_seconds,
        httponly=True,
        samesite=compat_settings.session_cookie_samesite,
        secure=compat_settings.session_cookie_secure,
        path="/",
    )
    return UserResp(
        id=authed.id,
        name=authed.name,
        email=authed.email,
        role=authed.role,
        status=authed.status,
    )


@router.post("/register", response_model=UserResp)
async def register(body: RegisterReq) -> UserResp:
    """Create a C-side platform user in a **disabled pending** state.

    注册即禁用：新用户 ``status=inactive``，不能登录，也不进入任何团队 /
    用户列表，直到管理员在「成员管理」页审核启用（status → active）后才可用。
    因此这里不再自动签发会话 —— 用户此时尚无登录权限。
    """
    await _require_captcha(body.captcha_token)
    try:
        authed = await auth_service.create_user(
            email=body.email, password=body.password, name=body.name,
            status="inactive",
        )
    except ValueError as exc:
        reason = str(exc)
        detail = {
            "invalid_email": "邮箱格式不正确",
            "weak_password": "密码至少 6 位",
            "email_taken": "邮箱已被注册",
        }.get(reason, "注册失败")
        status_code = 409 if reason == "email_taken" else 400
        raise HTTPException(status_code=status_code, detail=detail) from exc
    return UserResp(
        id=authed.id,
        name=authed.name,
        email=authed.email,
        role=authed.role,
        status=authed.status,
    )


@router.get("/status")
async def status(request: Request) -> dict:
    """Soft auth: returns login state without forcing a 401.

    The generated upstream client expects the Go ``web.Resp`` envelope
    ``{code, message, data}`` with ``code === 0`` on success, and reads
    ``data.user`` (DomainTeamUserInfo shape). We match that so the portal's
    runtime provider resolves the session correctly.
    """
    cookie = request.cookies.get(USER_SESSION_COOKIE)
    user_data: dict | None = None
    if cookie:
        authed: AuthedUser | None = await auth_service.resolve_session(cookie)
        if authed is not None:
            user_data = {
                "id": authed.id,
                "name": authed.name,
                "email": authed.email,
                "role": authed.role,
                "status": authed.status,
                "avatar_url": None,
                "has_password": True,
                "is_blocked": False,
                "team": None,
                "identities": [],
            }
    return {
        "code": 0,
        "message": "",
        "data": {"user": user_data, "teams": None} if user_data else None,
    }


@router.get("/oidc/default-team")
async def oidc_default_team() -> dict:
    """Default team login-methods probe (offline edition login page).

    Returns every enabled login method of the first team that has one. The
    login page renders one button per method. ``methods`` is empty when no team
    has SSO enabled — the page falls back to password login.
    """
    first = await TeamOIDCConfig.filter(enabled=True).first()
    if first is None:
        return _web_resp({"enabled": False, "team_id": "", "team_name": "", "methods": []})
    team = await Team.get_or_none(id=first.team_id, is_deleted=False)
    methods = await _public_methods(first.team_id)
    return _web_resp(
        {
            "enabled": True,
            "team_id": str(first.team_id),
            "team_name": team.name if team else "",
            "methods": methods,
        }
    )


@router.get("/oidc/teams/{team_id}")
async def oidc_team_config(team_id: str) -> dict:
    """Public login methods for one team (team-scoped login page)."""
    methods = await _public_methods(team_id)
    return _web_resp({"enabled": bool(methods), "methods": methods})


async def _public_methods(team_id: str) -> list[dict]:
    """One entry per enabled SSO method, for the login page button list."""
    rows = await TeamOIDCConfig.filter(team_id=team_id, enabled=True).order_by("created_at")
    return [
        {
            "method_id": str(cfg.id),
            "type": cfg.type or "oidc",
            "display_name": cfg.display_name or cfg.name or "",
            "login_url": f"/api/v1/users/oidc/login?method_id={cfg.id}",
        }
        for cfg in rows
    ]


def _oidc_redirect_uri(request: Request) -> str:
    return f"{str(request.base_url).rstrip('/')}/api/v1/users/oidc/callback"


@router.get("/oidc/login")
async def oidc_login(request: Request, method_id: str) -> RedirectResponse:
    """Begin a login-method flow: issue state, then redirect to the IdP."""
    cfg = await TeamOIDCConfig.get_or_none(id=method_id, enabled=True)
    if cfg is None:
        raise HTTPException(status_code=400, detail="该登录方式不存在或已关闭")
    try:
        state, nonce = await oidc_service.issue_state(str(cfg.id))
        redirect_uri = _oidc_redirect_uri(request)
        authorize_url = await oidc_service.build_authorize_url(cfg, redirect_uri, state, nonce)
    except OIDCError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return RedirectResponse(url=authorize_url, status_code=302)


@router.get("/oidc/callback")
async def oidc_callback(request: Request, code: str, state: str) -> RedirectResponse:
    """Handle the IdP redirect, exchange code, verify claims, start a session."""
    pending = await oidc_service.consume_state(state)
    if pending is None:
        raise HTTPException(status_code=400, detail="登录状态无效或已过期，请重新登录")
    method_id = pending["method_id"]
    nonce = pending["nonce"]
    cfg = await TeamOIDCConfig.get_or_none(id=method_id, enabled=True)
    if cfg is None:
        return _oidc_error_redirect(str(cfg.team_id) if cfg else "", "该登录方式已关闭")
    redirect_uri = _oidc_redirect_uri(request)
    try:
        token_resp = await oidc_service.exchange_token(cfg, code, redirect_uri)
        claims = await oidc_service.verify_claims(cfg, token_resp, nonce)
        user = await oidc_service.resolve_or_create_user(cfg, claims, str(cfg.team_id))
        cookie = await auth_service.issue_session(user)
    except OIDCError as exc:
        return _oidc_error_redirect(str(cfg.team_id), str(exc))
    redirect = RedirectResponse(url="/console/", status_code=302)
    redirect.set_cookie(
        key=USER_SESSION_COOKIE,
        value=cookie,
        max_age=session_store.expire_seconds,
        httponly=True,
        samesite=compat_settings.session_cookie_samesite,
        secure=compat_settings.session_cookie_secure,
        path="/",
    )
    try:
        await audit_user_action(request, user, "oidc.login", response={"ok": True})
    except Exception:  # noqa: BLE001 - audit never blocks login
        pass
    return redirect


def _oidc_error_redirect(team_id: str, message: str) -> RedirectResponse:
    from urllib.parse import urlencode

    target = f"/team-login/{team_id}" if team_id else "/"
    query = urlencode({"error": message})
    return RedirectResponse(url=f"{target}?{query}", status_code=302)


def _web_resp(data: dict) -> dict:
    return {"code": 0, "message": "", "data": data}


@router.post("/logout")
async def logout(request: Request, response: Response, user: User = Depends(get_current_user)) -> dict:
    """退出登录：销毁当前会话 cookie 并记审计。"""
    cookie = request.cookies.get(USER_SESSION_COOKIE) or ""
    await auth_service.logout(str(user.id), cookie)
    response.delete_cookie(key=USER_SESSION_COOKIE, path="/")
    await audit_user_action(request, user, "user.logout", response={"ok": True})
    return {"ok": True}


@router.get("/members", response_model=list[UserResp])
async def member_list(user: User = Depends(get_current_user)) -> list[UserResp]:
    """同团队成员列表（不含 email，避免跨租户 PII 泄露）。

    历史返回全平台用户含 email；改为按当前用户团队收窄、并隐藏 email 字段。
    """
    from .deps import resolve_team_id
    from .models import TeamMember
    try:
        team_id = await resolve_team_id(str(user.id))
        member_uids = await TeamMember.filter(team_id=uuid.UUID(team_id)).values_list("user_id", flat=True)
    except Exception:
        member_uids = []
    if not member_uids:
        return []
    rows = await User.filter(id__in=list(member_uids), is_deleted=False).order_by("created_at").limit(500)
    # email 不回传（UserResp.email 默认 None 时省略）
    return [UserResp(
        id=str(r.id), name=r.name, email=None, avatar_url=r.avatar_url, role=r.role, status=r.status,
    ) for r in rows]


# ---------------------------------------------------------------------------
# Runtime keys (our replacement for upstream's llmproxy ModelApiKey).
#
# A runtime key is an ordinary row in the main ``api_keys`` table, additionally
# tagged with ``user_id`` (+ optional ``vm_id``). The model pipeline treats it
# as a normal key — routing/limits/retry/billing are unchanged; the tag only
# flows through ``get_api_key_config`` for ownership/attribution.
#
# This lets a VM call our ``/v1/chat/completions`` directly instead of running
# a separate llmproxy: our platform is a superset of that reverse proxy.
# ---------------------------------------------------------------------------


class IssueRuntimeKeyReq(BaseModel):
    vm_id: str | None = None
    name: str | None = None


class RuntimeKeyResp(BaseModel):
    id: int
    key: str
    name: str
    vm_id: str | None = None
    user_id: str | None = None
    disabled: bool = False


class RuntimeKeyListItem(BaseModel):
    id: int
    key_masked: str
    name: str
    vm_id: str | None = None
    disabled: bool = False
    created_at: float | None = None


@router.post("/model-gateway/runtime-keys", response_model=RuntimeKeyResp)
async def create_runtime_key(
    body: IssueRuntimeKeyReq, request: Request, user: User = Depends(get_current_user)
) -> RuntimeKeyResp:
    """为当前用户签发运行时 API Key（可选绑 vm_id）。

    响应里的 ``key`` 是明文，仅此一次；审计只记 id/name 不落密钥。
    该 Key 是主 ``api_keys`` 表加了 ``user_id`` 标签的普通行，路由/限额/计费不变。
    """
    from db import PostgresClient

    row = await PostgresClient.issue_runtime_api_key(
        {
            "user_id": str(user.id),
            "vm_id": body.vm_id or None,
            "name": body.name or "runtime-key",
        }
    )
    # response omits the plaintext key (audit rows must not store issued secrets).
    await audit_user_action(
        request, user, "runtime_key.create",
        request_body=body.model_dump(exclude_none=True),
        response={"id": row["id"], "name": row.get("name") or ""},
    )
    return RuntimeKeyResp(
        id=row["id"],
        key=row["key"],
        name=row.get("name") or "",
        vm_id=row.get("vm_id"),
        user_id=row.get("user_id"),
        disabled=bool(row.get("disabled")),
    )


@router.get("/model-gateway/runtime-keys", response_model=list[RuntimeKeyListItem])
async def list_runtime_keys(
    project_id: str | None = None,
    user: User = Depends(get_current_user),
) -> list[RuntimeKeyListItem]:
    """列当前用户的运行时 Key（密钥打码返回）。

    ``project_id`` 给定时按项目过滤：只返回归属该项目的 Key 与无项目归属的个人
    Key（项目密钥不得跨项目出现在别的项目选择器里）。
    """
    from db import PostgresClient

    rows = await PostgresClient.list_api_keys_by_user(str(user.id), project_id=project_id)
    return [
        RuntimeKeyListItem(
            id=row["id"],
            key_masked=_mask_key(row.get("key") or ""),
            name=row.get("name") or "",
            vm_id=row.get("vm_id"),
            disabled=bool(row.get("disabled")),
            created_at=row.get("created_at"),
        )
        for row in rows
    ]


@router.delete("/model-gateway/runtime-keys/{key_id}")
async def delete_runtime_key(
    key_id: int, request: Request, user: User = Depends(get_current_user)
) -> dict:
    """删除自己的运行时 Key（他人 Key 视作不存在，404）并记审计。"""
    from db import PostgresClient

    deleted = await PostgresClient.delete_runtime_api_key_for_user(key_id, str(user.id))
    if not deleted:
        raise HTTPException(status_code=404, detail="runtime key not found")
    await audit_user_action(
        request, user, "runtime_key.delete",
        request_body={"key_id": key_id}, response={"deleted": True},
    )
    return {"deleted": True}


# ---------------------------------------------------------------------------
# My keys — 用户保管自己的密钥（管理员在项目成员页签发，这里只读 + 启停）。
#
# 用户不能改额度/白名单（那是项目管理员铸造时定的约束）；唯一能动的开关是
# 启停，用于「暂时不用了但不想让管理员重发」。
# ---------------------------------------------------------------------------


class MyKeyItem(BaseModel):
    id: int
    name: str
    key_masked: str
    disabled: bool = False
    project_id: str | None = None
    project_name: str | None = None
    usage_limit: dict = {}
    usage: dict = {}
    expires_at: float | None = None
    created_at: float | None = None


@router.get("/me/keys", response_model=list[MyKeyItem])
async def list_my_keys(user: User = Depends(get_current_user)) -> list[MyKeyItem]:
    """我的密钥（含项目名、额度与已用量）。明文只打码展示。"""
    from db import PostgresClient

    rows = await PostgresClient.list_api_keys_by_user(str(user.id))
    roots = [r for r in rows if not r.get("parent_id")]
    # 项目名一次查完，避免 N+1。
    project_ids = {str(r.get("project_id")) for r in roots if r.get("project_id")}
    names: dict[str, str] = {}
    if project_ids:
        from .models_project import Project

        project_rows = await Project.filter(id__in=list(project_ids))
        names = {str(p.id): p.name for p in project_rows}
    out: list[MyKeyItem] = []
    for row in roots:
        usage = await PostgresClient.api_key_usage_totals(int(row["id"]), include_children=True)
        pid = str(row.get("project_id")) if row.get("project_id") else None
        out.append(
            MyKeyItem(
                id=int(row["id"]),
                name=row.get("name") or "",
                key_masked=_mask_key(row.get("key") or ""),
                disabled=bool(row.get("disabled")),
                project_id=pid,
                project_name=names.get(pid) if pid else None,
                usage_limit=row.get("usage_limit") or {},
                usage=usage,
                expires_at=row.get("expires_at"),
                created_at=row.get("created_at"),
            )
        )
    return out


class MyKeyToggleReq(BaseModel):
    disabled: bool


@router.get("/me/keys/{key_id}/usage-detail")
async def my_key_usage_detail(
    key_id: int,
    start: float | None = None,
    end: float | None = None,
    grain: str = "hour",
    model: str = "",
    user: User = Depends(get_current_user),
) -> dict:
    """一把密钥的使用详情弹框数据（模型使用视图收窄到这把 Key 的流量）。

    - 权限：只有归属本人的**根 Key** 可查，他人 Key / 派生子 Key 一律 404——
      普通用户在「我的密钥」页只能看到自己名下签发的密钥；
    - 口径：根 Key + 其派生子 Key（task/editor 会话级副本）整族统计，与列表页
      ``api_key_usage_totals(include_children=True)`` 的已用量一致；
    - 剔除渠道维度：只回模型级 summary / series / ``model_*`` 榜单，供应商与
      渠道账号维度的榜单整体丢弃（用户无权看到渠道拓扑）。
    """
    from db import PostgresClient

    row = await PostgresClient.get_api_key_by_id_for_user(int(key_id), str(user.id))
    if row is None or row.get("parent_id"):
        raise HTTPException(status_code=404, detail="密钥不存在")
    if grain not in ("hour", "day", "week"):
        grain = "hour"
    family = await PostgresClient.list_child_api_key_ids(int(key_id))
    result = await PostgresClient.dashboard_stats({
        "api_key_ids": family or [int(key_id)],
        "grain": grain,
        "section": "all",
        "start_time": start,
        "end_time": end,
        "model": model,
    })
    rankings = result.get("rankings") if isinstance(result, dict) else None
    if isinstance(rankings, dict):
        result["rankings"] = {
            key: value for key, value in rankings.items()
            if str(key).startswith("model_")
        }
    return result


@router.patch("/me/keys/{key_id}")
async def toggle_my_key(
    key_id: int,
    body: MyKeyToggleReq,
    request: Request,
    user: User = Depends(get_current_user),
) -> dict:
    """启停自己的一把密钥（他人 Key 视作不存在，404）。"""
    from db import PostgresClient

    row = await PostgresClient.get_api_key_by_id_for_user(int(key_id), str(user.id))
    if row is None or row.get("parent_id"):
        raise HTTPException(status_code=404, detail="密钥不存在")
    updated = await PostgresClient.update_api_key(int(key_id), {"disabled": bool(body.disabled)})
    if updated is None:
        raise HTTPException(status_code=404, detail="密钥不存在")
    import config

    await config.Config.refresh_api_keys_cache()
    await audit_user_action(
        request, user, "my_key.toggle",
        request_body={"key_id": key_id, "disabled": bool(body.disabled)},
        response={"id": key_id},
    )
    return {"id": key_id, "disabled": bool(body.disabled)}


@router.get("/model-gateway/model-options", response_model=list[dict])
async def list_model_options(_: User = Depends(get_current_user)) -> list[dict]:
    """网关全量可用模型（供密钥白名单多选；登录即可读，不做 Key 级过滤）。

    ``ModelClientPool.get_models_response(api_key=None)`` = 不套 Key 白/黑名单的
    平台全量可见模型（含自定义 model_group）。每项带 ``owned_by``（供应商）供
    前端按供应商分组/过滤，``type``/``models`` 供区分单模型与模型组。
    """
    from rate_limiter import ModelClientPool
    import model_catalog

    resp = await ModelClientPool.get_models_response(api_key=None)
    all_models = resp.get("data", []) if isinstance(resp, dict) else []
    out = []
    for m in all_models:
        if not m.get("id") or model_catalog.is_internal_model_id(m.get("id")):
            continue
        out.append({
            "id": m["id"],
            "owned_by": m.get("owned_by") or "",
            "type": m.get("type") or "model",
            "models": list(m.get("models") or []),
        })
    return out


@router.get("/model-gateway/provider-tags", response_model=list[str])
async def list_provider_tags(_: User = Depends(get_current_user)) -> list[str]:
    """平台渠道标签去重列表（密钥「供应商标签白名单」的候选；登录即可读）。

    ``api_keys.provider_whitelist`` 运行时按渠道 ``tags`` 交集匹配（
    ``Config.api_key_allows_provider``），与模型条目的 ``owned_by`` 无关——
    后者是写死的展示占位（真实模型恒 "ai-lubricant"、模型组恒
    "model-group"），不能当供应商标签候选。前端白名单多选必须取本端点。
    """
    import config

    providers = await config.Config.get_providers()
    tags: set[str] = set()
    for cfg in providers.values():
        if not isinstance(cfg, dict):
            continue
        for tag in cfg.get("tags") or []:
            if isinstance(tag, str) and tag.strip():
                tags.add(tag.strip())
    return sorted(tags)


# ---------------------------------------------------------------------------
# System keys — **已退役**（2026-11 权限收敛批次）。
#
# 历史上管理员把平台 ``api_keys`` 行绑到团队分组，组员共享使用。分组概念删除后
# 这条通道随之取消：密钥改为「项目管理员发给具体的人」，即 ``api_keys.user_id``
# 直接归属，不再有「系统 Key / 分组授权」这一层。
#
# 端点保留是为了不打断仍在拉取的旧前端（web/mobile）：恒返回空数组，UI 自然
# 回落到「用我自己的密钥」。新增代码不要再依赖它。
# ---------------------------------------------------------------------------


class SystemKeyItem(BaseModel):
    id: int
    key_masked: str
    name: str
    disabled: bool = False


async def resolve_system_api_key_for_user(user_id: str) -> list[dict]:
    """已退役（2026-11）：分组系统 Key 通道取消，恒返回空列表。

    保留函数名是为了让 agent / editor 侧的既有调用链（``_resolve_group_system_key``、
    ``resolve_allowed_parent_key_ids``）不改形状就自然失效——它们拿到空列表后
    回落到「用户自己的 Key」，与新的「项目管理员发给个人」模型一致。
    """
    return []


class ParentKeyItem(SystemKeyItem):
    source: str
    editor_provider_whitelist: list[str] = []
    editor_provider_blacklist: list[str] = []


@router.get("/model-gateway/system-keys", response_model=list[SystemKeyItem])
async def list_system_keys(_: User = Depends(get_current_user)) -> list[SystemKeyItem]:
    """已退役：分组系统 Key 通道取消，恒返回空。"""
    return []


@router.get("/model-gateway/parent-keys", response_model=list[ParentKeyItem])
async def list_parent_keys(
    project_id: str | None = None,
    user: User = Depends(get_current_user),
) -> list[ParentKeyItem]:
    """Keys the caller may use as the parent of an editor-scoped key copy.

    只列调用者名下的 Key（含项目管理员签发的项目密钥）。分组系统 Key 通道已
    退役，故不再有 ``source="platform"`` 的来源。``project_id`` 给定时按项目
    过滤：只返回该项目 Key + 无项目归属的个人 Key。
    """
    from db import PostgresClient

    seen: set[int] = set()
    out: list[ParentKeyItem] = []
    runtime_rows = await PostgresClient.list_api_keys_by_user(
        str(user.id), project_id=project_id
    )
    for row in runtime_rows:
        kid = int(row.get("id") or 0)
        if not kid or kid in seen:
            continue
        seen.add(kid)
        out.append(ParentKeyItem(
            id=kid,
            key_masked=_mask_key(row.get("key") or ""),
            name=row.get("name") or "",
            source="self",
            disabled=bool(row.get("disabled")),
            editor_provider_whitelist=list(row.get("editor_provider_whitelist") or []),
            editor_provider_blacklist=list(row.get("editor_provider_blacklist") or []),
        ))
    return out
