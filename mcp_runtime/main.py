"""MCP Runtime 进程入口。

独立 FastAPI 进程（默认 8003），复用 DB / redis / config_store / admin session 鉴权。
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
    # lightweight=True：MCP Runtime 只需连接池/config/redis 存取插件元数据，
    # 不跑主服务的回填/规范化/迁移——那些会拖慢启动、增加被 supervisor 误判重启的概率。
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
