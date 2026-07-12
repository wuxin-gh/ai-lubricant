"""Agent 服务独立进程入口。

与主系统同代码库、独立 FastAPI 进程（默认端口 8002），复用 DB / redis / config_store。
- 鉴权复用 admin session token（_require_admin，共享 redis 即互认）。
- agent 对话通过 agent_llm_configs 配置直连上游 LLM，不走主系统 providers/渠道体系。
- 不 import main（不注册 providers、不走主系统 chat 调度）。

启动：
    python agent_server.py
    AGENT_SERVER_PORT=8002 python agent_server.py
"""
from __future__ import annotations

import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from loguru import logger

from shared_init import init_shared_services
from agent.api import router as agent_router
from agent.llm_config_api import router as agent_llm_config_router
# import admin 触发 _require_admin / _get_redis 等共享鉴权逻辑（admin 不依赖 main）
import admin  # noqa: F401


# 无需鉴权的公开路径
_PUBLIC_PATHS = {"/agent/health", "/docs", "/openapi.json", "/redoc"}


@asynccontextmanager
async def lifespan(_app: FastAPI):
    await init_shared_services()
    logger.info("[agent_server] shared services initialized (db / redis / config_store)")
    yield


agent_app = FastAPI(title="Model-API Agent Service", lifespan=lifespan)

# 允许前端跨源直连（携带 admin token）。生产可用 AGENT_CORS_ORIGINS 收紧。
_cors_origins = os.environ.get("AGENT_CORS_ORIGINS", "*").split(",")
agent_app.add_middleware(
    CORSMiddleware,
    allow_origins=[o.strip() for o in _cors_origins if o.strip()] or ["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@agent_app.middleware("http")
async def require_admin_middleware(request: Request, call_next):
    """所有 /agent/* 请求复用 admin session token 鉴权（health 等公开路径除外）。

    /agent/client/* 走独立的「内部服务密钥 + cdp 用户 token」鉴权（供 mcp_runtime
    代理网页侧对话面板调用），不在这里卡 admin session。
    """
    path = request.url.path
    if request.method == "OPTIONS" or path in _PUBLIC_PATHS or path.startswith("/agent/client/"):
        return await call_next(request)
    if path.startswith("/agent/"):
        from admin import _require_admin
        try:
            await _require_admin(request.headers.get("authorization"))
        except HTTPException as exc:
            return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)
    return await call_next(request)


agent_app.include_router(agent_router)
agent_app.include_router(agent_llm_config_router)

from agent.client_api import router as agent_client_router  # noqa: E402
agent_app.include_router(agent_client_router)


@agent_app.get("/agent/health")
async def health() -> dict:
    return {"ok": True, "service": "agent"}


if __name__ == "__main__":
    import uvicorn

    port = int(os.environ.get("AGENT_SERVER_PORT", "8002"))
    host = os.environ.get("AGENT_SERVER_HOST", "0.0.0.0")
    uvicorn.run(agent_app, host=host, port=port)
