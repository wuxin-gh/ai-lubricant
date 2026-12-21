"""能力面 · HTTP 路由骨架（design §17「接口契约」）。

**只建 APIRouter，不挂载**——本文件不 import main.py，也不注册进现有启动链路；
后续集成方在组装 FastAPI 应用时 ``app.include_router(surface.router)`` 即可。

路由:

* ``POST /api/v1/testing/methods/{method_name}`` —— 统一方法调用入口
* ``GET  /api/v1/testing/tools`` —— 列 MCP 工具定义（= 方法注册表投影）

**鉴权留占位**：``require_surface_principal`` 依赖目前放行所有请求并返回一个
占位主体；接入正式鉴权时替换该依赖（与平台既有鉴权中间件对齐），业务路由不动。

错误映射:

* 方法未注册 → ``404 method_not_found``
* 入参非法 / 业务校验失败 → ``422 invalid_params | invalid_request``
* 其余域错误 → 502/500，错误信封统一 ``{error: {code, message, details}}``

本模块不依赖 mcp 三方库，仅复用 :mod:`testing_platform.surface.mcp` 的工具定义投影。
"""
from __future__ import annotations

from pathlib import Path

from typing import Annotated

from fastapi import APIRouter, Body, Depends, HTTPException, Request

from .methods import (
    MethodError,
    MethodNotFoundError,
    MethodParamError,
    RequestIdentity,
    default_method_registry,
    reset_request_identity,
    set_request_identity,
    to_jsonable,
)
from .mcp import list_tools

#: 能力面路由；集成方决定挂在哪个 prefix 之下（本骨架自带 /api/v1/testing）。
router = APIRouter(prefix="/api/v1/testing", tags=["testing-surface"])


# ── 鉴权（真实实现，2026-11-20 安全修复）──────────────────────────
class SurfacePrincipal:
    """已认证调用主体。

    ``user_id``：C 端用户 id；None 且 ``is_admin``=True 表示平台/管理员身份
    （应急 Bearer / 平台级 principal / api_key 无 owner）。
    ``via_token``：身份来自平台 Bearer token（含网关 api_key），而非 session cookie。
    """

    def __init__(
        self,
        user_id: str | None = None,
        roles: tuple[str, ...] = ("test",),
        *,
        is_admin: bool = False,
        via_token: bool = False,
    ) -> None:
        self.user_id = user_id
        self.roles = roles
        self.is_admin = is_admin
        self.via_token = via_token

    def to_request_identity(self) -> RequestIdentity:
        return RequestIdentity(
            user_id=self.user_id, is_admin=self.is_admin, via_token=self.via_token
        )


async def _resolve_bearer_api_key(token: str) -> SurfacePrincipal | None:
    """Bearer token 若为网关 api_key（pytest runner / 外部调用方用）→ 归属 user。

    ``TESTING_API_KEY`` 就是网关 api_keys 表里的明文 key；pytest 子进程经
    ``Authorization: Bearer <key>`` 调方法面。解析不出返回 None（交给下一步判定）。
    """
    try:
        from db import PostgresClient

        if not PostgresClient.pool:
            return None
        row = await PostgresClient.get_api_key_by_key(token)
    except Exception:  # noqa: BLE001 — 解析失败按无凭据处理（不升级 500）
        return None
    if not row:
        return None
    owner = row.get("user_id")
    owner_id = str(owner) if owner else None
    return SurfacePrincipal(user_id=owner_id, is_admin=owner_id is None, via_token=True)


async def require_surface_principal(request: Request) -> SurfacePrincipal:
    """鉴权依赖：C 端 session cookie / 应急管理员 Bearer / 平台 token，皆无 → 401。

    依次尝试：
    1. C 端 session cookie 或应急管理员 Bearer（``admin._resolve_user_or_admin``，
       与 ``_require_admin`` 同口径，cookie 由 main.py 中间件塞进 contextvar）；
    2. 平台 Bearer token：管理员 session（``admin._get_admin_session``）→ 平台身份；
    3. 网关 api_key Bearer（pytest runner）→ 其归属 user_id。

    全部失败 → 401。不再恒放行——该 router 已正式挂载（main.py:7874），匿名直连
    整个方法注册表可读写删测试资产，是最高危缺口。
    """
    # 1) C 端 session cookie（含应急 admin Bearer 的 cookie 主路径）
    try:
        from admin import _resolve_user_or_admin

        ident = await _resolve_user_or_admin()
    except Exception:  # noqa: BLE001
        ident = None
    if ident is not None:
        uid, is_admin = ident
        return SurfacePrincipal(user_id=uid or None, is_admin=bool(is_admin))

    authz = request.headers.get("authorization") or ""
    token = authz[7:].strip() if authz.startswith("Bearer ") else ""
    if token:
        # 2) 应急管理员 Bearer session → 平台身份
        try:
            import time as _time

            from admin import _get_admin_session

            session = await _get_admin_session(token)
            if session is not None and _time.time() <= float(session.get("expires_at") or 0):
                return SurfacePrincipal(user_id=None, is_admin=True, via_token=True)
        except Exception:  # noqa: BLE001
            pass
        # 3) 网关 api_key Bearer（pytest runner）
        principal = await _resolve_bearer_api_key(token)
        if principal is not None:
            return principal

    raise HTTPException(status_code=401, detail="未登录（能力面需要会话或有效凭据）")


PrincipalDep = Annotated[SurfacePrincipal, Depends(require_surface_principal)]


# ── 路由 ────────────────────────────────────────────────────────
@router.post("/methods/{method_name}")
async def call_method_http(
    method_name: str,
    principal: PrincipalDep,
    payload: dict = Body(default={}),
) -> dict:
    """统一方法调用入口：``{"params": {...}}`` → 方法返回值 JSON。"""
    body = payload or {}
    params = body.get("params", body) if isinstance(body, dict) else {}
    registry = default_method_registry()

    if not registry.has(method_name):
        raise HTTPException(status_code=404, detail={"code": "method_not_found", "message": f"方法未注册：{method_name!r}"})

    method = registry.get(method_name)
    # write/execute 需要可识别身份（不放过「认证主体无用户域」的匿名写）
    if method.kind in ("write", "execute") and not (principal.user_id or principal.is_admin):
        raise HTTPException(status_code=403, detail={"code": "forbidden", "message": "写/执行类方法需要已登录身份"})

    token = set_request_identity(principal.to_request_identity())
    try:
        raw = await registry.invoke(method_name, dict(params or {}))
    except MethodParamError as exc:
        raise HTTPException(status_code=422, detail=exc.to_dict()) from None
    except MethodNotFoundError as exc:
        raise HTTPException(status_code=404, detail=exc.to_dict()) from None
    except MethodError as exc:
        # forbidden（fail-closed 身份解析失败）→ 403；其余业务门禁 → 422
        status = 403 if getattr(exc, "code", None) == "forbidden" else 422
        raise HTTPException(status_code=status, detail=exc.to_dict()) from None
    finally:
        reset_request_identity(token)

    return {"ok": True, "method": method_name, "result": to_jsonable(raw)}


@router.get("/tools")
async def list_tools_http(_principal: PrincipalDep) -> dict:
    """列出 MCP 工具定义（name/description/inputSchema），供外部 agent 发现能力。"""
    return {"tools": list_tools()}


# ── 证据文件（pytest 步骤截图/树/录屏）───────────────────────────
@router.get("/evidence/{run_id}/{file_path:path}")
async def get_evidence(run_id: str, file_path: str, _principal: PrincipalDep):
    """按 run 取证据文件（``mc_test_step_result.evidence.path`` 里存的就是这个路径）。

    目录布局 ``{TESTING_EVIDENCE_DIR}/{run_id}/{script_code}/{step_key}/NN.jpg``。
    路径穿越防护：解析结果必须落在证据根目录之下。
    """
    from fastapi.responses import FileResponse

    root = Path(_evidence_root()).resolve()
    target = (root / run_id / file_path).resolve()
    if root not in target.parents or not target.is_file():
        raise HTTPException(status_code=404, detail="证据文件不存在")
    return FileResponse(target)


def _evidence_root() -> str:
    import os as _os

    return _os.environ.get(
        "TESTING_EVIDENCE_DIR", str(Path.cwd() / "data" / "testing-evidence")
    )


# ── 子路由（MCP server + 对话后端 + 源同步触发）──────────────────
# 三个子路由带**相对前缀**（``/mcp`` / ``/chat`` / ``/source``），include 进本
# router 后落在 ``/api/v1/testing/{mcp,chat,source}`` ——main.py 无需改动
# （它已 include 本 router）。import 容错：任一子模块缺依赖（如 dsh SDK 未装）
# 不影响其它路由与主服务。
try:
    from .mcp_server import router as _mcp_server_router

    router.include_router(_mcp_server_router)
except Exception:  # noqa: BLE001 — 子路由挂载失败只记日志，不阻断能力面
    import logging as _logging

    _logging.getLogger(__name__).exception("[testing-surface] MCP server router skipped")

try:
    from .chat import router as _chat_router

    router.include_router(_chat_router)
except Exception:  # noqa: BLE001
    import logging as _logging

    _logging.getLogger(__name__).exception("[testing-surface] chat router skipped")

try:
    from .source_sync import router as _source_sync_router

    router.include_router(_source_sync_router)
except Exception:  # noqa: BLE001
    import logging as _logging

    _logging.getLogger(__name__).exception("[testing-surface] source-sync router skipped")

# 需求文档导入（multipart）：.docx → 富文本正文，.xmind → 思维导图树。
# 能力面首次收文件——单独子路由（相对前缀 /requirement），模式同上。
try:
    from .requirement_import import router as _requirement_import_router

    router.include_router(_requirement_import_router)
except Exception:  # noqa: BLE001
    import logging as _logging

    _logging.getLogger(__name__).exception("[testing-surface] requirement-import router skipped")

# 知识库维度（kb）：文档上传摄入（multipart）。复用 testing_platform.surface 的
# 鉴权依赖（_resolve_caller）+ 错误信封解析；与 requirement_import 同路径风格。
try:
    from kb.upload import router as _kb_upload_router

    router.include_router(_kb_upload_router)
except Exception:  # noqa: BLE001 —— 依赖缺失/导入失败不阻断主服务
    import logging as _logging

    _logging.getLogger(__name__).exception("[testing-surface] kb-upload router skipped")


__all__ = [
    "SurfacePrincipal",
    "call_method_http",
    "list_tools_http",
    "require_surface_principal",
    "router",
]
