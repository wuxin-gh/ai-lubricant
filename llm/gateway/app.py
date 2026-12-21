"""LLM 网关独立进程入口。

启动：``uvicorn llm.gateway.app:app --host 0.0.0.0 --port 8002 --workers N``

设计要点
--------
- 路由不复制：``endpoints.register_on(app)`` 把 /v1 全部端点 + API 文档闸门中间件
  + OpenAI 错误信封处理器挂到本 app；内嵌部署时 main.py 调同一个 register_on。
- 初始化不跑定时循环：``runtime.startup()`` 只加载请求链路必需（DB/Redis 快照、
  runtime_sync 订阅、渠道账号池），5 个模型管理循环留给 llm.scheduler 进程。
- 同一 DB / Redis：鉴权、限流、计费、请求日志天然跨进程一致。
- 多 worker：每个 worker 各跑一遍 lifespan（uvicorn 既定行为），都是「请求面」
  角色（_request_plane=True，不打上游维护状态）+ 各自心跳，多实例安全。
"""
from __future__ import annotations

import asyncio
import sys
from contextlib import asynccontextmanager
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))
_SERVER = _ROOT / "server"
if str(_SERVER) not in sys.path:
    sys.path.insert(0, str(_SERVER))

from dotenv_loader import load_project_env  # noqa: E402

load_project_env()

from fastapi import FastAPI  # noqa: E402
from loguru import logger  # noqa: E402

from llm.gateway import runtime as gw_runtime  # noqa: E402
from llm.gateway import endpoints as gw_endpoints  # noqa: E402


@asynccontextmanager
async def lifespan(_app: FastAPI):
    """网关请求面生命周期：只做请求链路初始化，不跑定时循环。"""
    logger.info("[llm-gateway] 请求面进程启动（无定时循环）")
    await gw_runtime.startup(online_auth_init=False)
    reaper = await gw_runtime.start_orphan_reaper()
    logger.info("[llm-gateway] 就绪")
    try:
        yield
    finally:
        await gw_runtime.shutdown([reaper])


app = FastAPI(title="LLM Gateway", lifespan=lifespan)
gw_endpoints.register_on(app)

# 探活端点（容器 healthcheck 用，与主服务同口径）。
@app.get("/mcp/health", include_in_schema=False)
async def _health() -> dict:
    return {"ok": True, "service": "llm-gateway"}


if __name__ == "__main__":
    import uvicorn

    port = int((__import__("os").environ.get("LLM_GATEWAY_PORT") or "8002"))
    uvicorn.run(app, host="0.0.0.0", port=port)
