"""MCP Runtime 可选独立进程入口（默认已合并进主程序，一般不用起）。

MCP Runtime 现在随主程序（main.py）一起跑：sse_gateway / admin_api 的 router 直接挂在
主 app 上，插件在主 lifespan 的 restore_active_plugins() 里注册进 registry 单例。原先
独立子进程 + supervisor + 127.0.0.1:8003 回环那套已退役。

本模块保留一个自成一体的 FastAPI app，仅供「想把 MCP 单独拆成一个进程部署」的场景用
（`python -m mcp_runtime.main`）；正常单进程部署无需启动它。
对外：/mcp/{service}/sse、/mcp/{service}/messages —— 任何 MCP 客户端以 SSE 接入。
对内（管理员）：/mcp/admin/* —— 版本管理 + 安全审查 + 热加载。
"""
from __future__ import annotations

import os
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from loguru import logger

from shared_init import init_shared_services
from .sse_gateway import router as sse_router
from .admin_api import router as admin_router


_PUBLIC_PATHS = {"/mcp/health", "/docs", "/openapi.json", "/redoc"}


@asynccontextmanager
async def lifespan(_app: FastAPI):
    # lightweight=True：独立部署时 MCP Runtime 只需连接池/config/redis 存取插件元数据，
    # 不跑主服务的回填/规范化/迁移——那些会拖慢启动。（合并进主程序时走主 lifespan，不经此。）
    await init_shared_services(lightweight=True)
    from .startup import restore_active_plugins
    await restore_active_plugins()
    logger.info("[mcp-runtime] shared services initialized (db / redis / config_store)")
    yield


app = FastAPI(title="Model-API MCP Runtime", version="0.1.0", lifespan=lifespan)

_cors_origins = os.environ.get("MCP_RUNTIME_CORS_ORIGINS", "*").split(",")
app.add_middleware(
    CORSMiddleware,
    allow_origins=[o.strip() for o in _cors_origins if o.strip()] or ["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def require_admin_middleware(request, call_next):
    path = request.url.path
    if request.method == "OPTIONS" or path in _PUBLIC_PATHS or path.startswith("/mcp/") and not path.startswith("/mcp/admin"):
        # SSE 网关 / health / docs 走公开（SSE 接入后续可加 token，见下）
        return await call_next(request)
    if path.startswith("/mcp/admin"):
        from fastapi.responses import JSONResponse
        from admin import _require_admin
        try:
            await _require_admin(request.headers.get("authorization"))
        except Exception as exc:
            status = getattr(exc, "status_code", 401)
            detail = getattr(exc, "detail", "需要登录")
            return JSONResponse({"detail": detail}, status_code=status)
    return await call_next(request)


app.include_router(sse_router)
app.include_router(admin_router)


@app.get("/mcp/health")
async def health() -> dict:
    return {"ok": True, "service": "mcp-runtime"}


if __name__ == "__main__":
    import uvicorn

    port = int(os.environ.get("MCP_RUNTIME_PORT", "8003"))
    host = os.environ.get("MCP_RUNTIME_HOST", "0.0.0.0")
    uvicorn.run("mcp_runtime.main:app", host=host, port=port, reload=False)
