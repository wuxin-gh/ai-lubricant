"""LLM 控制面（辅助网关）：把「供应商/模型域」管理接口从数据面 main 拆出来。

⚠️ 现状（2026-11-30 起）：该拆分已在生产停用——供应商/模型域管理接口改回 main
承载。原因：隔离到 llm-scheduler 进程后，管理 HTTP 与该进程的定时循环**共用同一个
asyncio 事件循环**，任一循环里的同步阻塞会冻住整个进程，把 /admin/providers/* 卡住
几十秒。本模块的拆分工具（drop/keep/is_provider_domain_path）保留供测试与将来复用，
但 main 启动不再摘除路由，scheduler 进程也不再 build_control_app 挂 HTTP。

设计（见 docs/providers/code-channel.md 末尾的多进程语义）：
- 写入口只落在 LLM 控制面（llm-scheduler 进程内挂的 HTTP，端口 LLM_CONTROL_PORT）。
- 请求面（llm-gateway）与数据面（main）不再承载供应商写接口，各自只保留只读镜像，
  通过 runtime_sync 事件 + 60s 对账与控制面对齐。
- 鉴权交给 main：nginx 用 ``auth_request /admin-authz`` 先到 main 校验，通过后把
  ``X-Authz-User-Id`` / ``X-Authz-Is-Admin`` 头转发给控制面；控制面本身不验 cookie。
  控制面端口只对 compose 网络开放，不映射宿主。

这里不做物理搬移 admin.py 的业务函数——admin.py 的路由由本模块按路径前缀切一刀：
供应商/模型域路由进控制面，其余（登录/通知/安全/会议/agent 等）留在 main。
"""

from __future__ import annotations

import os

from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import JSONResponse
from loguru import logger

# 控制面承载的路由路径前缀（admin.router 的路由 path 已含 /admin 前缀）。
# 判断规则：path 等于前缀、或以「前缀 + /」开头。
_PROVIDER_DOMAIN_PREFIXES = (
    "/admin/providers",
    "/admin/config/providers",
    "/admin/custom-providers",
    "/admin/builtin-providers",
    "/admin/fetch-models",
    "/admin/channel-catalog",
    "/admin/channel-importers",
    "/admin/model-routing",
    "/admin/routing-scoring-matrix",
    "/admin/model-groups",
    "/admin/model-metadata",
    "/admin/header-templates",
    "/admin/model-rule-templates",
    "/admin/accounts",
)


def is_provider_domain_path(path: str) -> bool:
    """一条 admin 路由是否属于「供应商/模型域」（应搬到控制面）。"""
    p = path or ""
    for prefix in _PROVIDER_DOMAIN_PREFIXES:
        if p == prefix or p.startswith(prefix + "/"):
            return True
    return False


def _is_provider_route(route) -> bool:
    from fastapi.routing import APIRoute

    return isinstance(route, APIRoute) and is_provider_domain_path(route.path)


def drop_provider_routes(app: FastAPI) -> int:
    """从已 include admin.router 的 main app 上摘掉供应商域路由。返回摘掉条数。"""
    before = len(app.router.routes)
    app.router.routes[:] = [r for r in app.router.routes if not _is_provider_route(r)]
    return before - len(app.router.routes)


def keep_provider_routes_only(app: FastAPI) -> int:
    """控制面 app：只保留供应商域路由（其余 admin 路由不挂）。返回保留条数。"""
    app.router.routes[:] = [r for r in app.router.routes if _is_provider_route(r)]
    return len(app.router.routes)


_token_warned = False


def _control_token_matches(request: Request) -> bool:
    """控制面是内网信任边界：设了 LLM_CONTROL_TOKEN 时只认 nginx 注入的头。"""
    global _token_warned
    expected = (os.environ.get("LLM_CONTROL_TOKEN") or "").strip()
    if not expected:
        if not _token_warned:
            _token_warned = True
            logger.warning(
                "[control-plane] LLM_CONTROL_TOKEN 未配置：控制面端口只靠内网隔离，"
                "建议在 .env 里设一个随机 token。"
            )
        return True
    return (request.headers.get("X-Control-Token") or "").strip() == expected


def build_control_app(admin_router: APIRouter, extra_routers: tuple = ()) -> FastAPI:
    """构造 LLM 控制面 FastAPI app。

    - 中间件把 nginx 转发来的 ``X-Authz-User-Id`` / ``X-Authz-Is-Admin`` 写入
      admin 的可信身份 contextvar，让 admin.py 的 ``_require_admin`` /
      ``_require_admin_or_user`` 直接采信（鉴权已在 main 的 /admin-authz 完成）。
    - 校验 X-Control-Token（防绕过 nginx 直连内网端口伪造身份头）。
    - ``extra_routers``：供应商域内但不在 admin.py 的路由（外部导入等）。
    """
    import admin as _admin

    app = FastAPI(title="LLM Control Plane", docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware("http")
    async def _trust_nginx_identity(request: Request, call_next):
        if not _control_token_matches(request):
            return JSONResponse(status_code=401, content={"detail": "control-plane token 不匹配"})
        user_id = (request.headers.get("X-Authz-User-Id") or "").strip()
        is_admin = (request.headers.get("X-Authz-Is-Admin") or "").lower() in ("1", "true", "yes")
        _admin.set_trusted_auth_identity(user_id, is_admin)
        return await call_next(request)

    app.include_router(admin_router)
    for extra in extra_routers:
        app.include_router(extra)
    kept = keep_provider_routes_only(app)
    logger.info("[control-plane] 挂载供应商域路由 {} 条", kept)

    @app.get("/health", include_in_schema=False)
    async def _health() -> dict:
        return {"ok": True, "service": "llm-control-plane"}

    return app