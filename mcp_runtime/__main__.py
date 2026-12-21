"""MCP Runtime 独立进程入口（``python -m mcp_runtime``）。

默认部署下 MCP Runtime 已合并进主进程（main.py）：sse_gateway / admin_api 的
router 直接挂在主 app 上，插件由主 lifespan 的 ``restore_active_plugins()`` 注册
进 registry 单例。本入口恢复「可选独立进程」形态，供想把 MCP 单独拆成一个进程
部署的场景使用（正常单进程部署不要起它）。

对外（MCP 客户端）：/mcp/{service}/sse、/mcp/{service}/messages、/mcp/{service}/ws/*
对内（管理员）  ：/mcp/admin/*（版本管理 + 安全审查 + 热加载）

与主进程形态的关键差异（见 HANDOFF.md）：
- 独立进程里 CDP 网页对话回主服务走**回环 HTTP**（``CDP_CHAT_INPROC=0``，否则
  ``sse_gateway._get_asgi_app()`` 会 ``import main`` 拖起全量主服务依赖）。
- 对话事件总线 ``agent_service_v2.conversation_hub`` 是进程内存态的，独立进程里
  的网页对话面板收不到主进程广播的实时事件帧（chat_event）——纯 MCP 工具/SSE
  场景不受影响，网页对话面板请保留在主进程。
"""
from __future__ import annotations

import os
import sys
from contextlib import asynccontextmanager
from pathlib import Path

# 业务模块收在 server/ 目录下（根目录只保留入口），与 main.py / tunnel_server 同
# 一套约定：必须在最早处把 server/ 注入 sys.path，使 `from shared_init import …`、
# `from db import …`、`import mcp_plugin_store` 等平铺 import 无需改动。
# 再显式注入仓库根目录，保证 `mcp_builtin` / `agent_service_v2` 等根级包可 import
# （`python -m mcp_runtime` 时 cwd 通常在仓库根，但显式注入对任意 cwd 更稳）。
_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT / "server"))
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

# 独立部署默认关掉进程内 ASGI 直连：同进程里没有主 FastAPI app，直连会触发
# ``sse_gateway._get_asgi_app()`` 里的 ``import main``（全量主服务依赖 + 一整套
# 路由注册）。置 0 后网页对话代理走回环 HTTP（127.0.0.1:8001，见 HANDOFF）。
# 放在 load_project_env 之后 + setdefault：进程 env / .env 里显式写的值都优先
# （显式给 1 = 主动拥抱成本），只有都没配时才落到 0。
from dotenv_loader import load_project_env  # noqa: E402

load_project_env()

os.environ.setdefault("CDP_CHAT_INPROC", "0")

from loguru import logger  # noqa: E402
from fastapi import FastAPI  # noqa: E402
from fastapi.middleware.cors import CORSMiddleware  # noqa: E402

from shared_init import init_shared_services  # noqa: E402


@asynccontextmanager
async def lifespan(_app: FastAPI):
    # lightweight=True：独立部署时 MCP Runtime 只需连接池/config_store/redis 存取
    # 插件元数据与鉴权，不跑主服务的回填/规范化/迁移（那些会拖慢启动）。
    # init_shared_services 内部还会统一置备 AGENT_INTERNAL_TOKEN（写回共享 config
    # store，让主服务与本进程收敛到同一 token），并触发 user_platform.init()
    # 完成 Tortoise（compat 模型 + node ledger）注册——sse_gateway 的身份 token
    # 鉴权里 Task.filter / get_agent_mcp_principal_id 都依赖它。
    await init_shared_services(lightweight=True)
    # 代理池接线：本进程是独立 MCP Runtime，不经 bootstrap_providers / main 的
    # EVENT_PROXY 接线，必须自己把代理池灌进共享 ProxyManager，否则邮箱等内置
    # 工具的 proxy_id 绑定被静默降级直连（改代理地址「设置不生效」）。
    from .proxy_runtime import start as start_proxy_runtime

    await start_proxy_runtime()
    from .startup import restore_active_plugins

    await restore_active_plugins()
    logger.info("[mcp-runtime] standalone: shared services + plugins restored")
    try:
        yield
    finally:
        # 关订阅 + 对账任务（与 main/gateway 的 shutdown 口径一致）。
        try:
            import runtime_sync

            await runtime_sync.stop()
        except Exception:  # noqa: BLE001
            pass
        logger.info("[mcp-runtime] standalone runtime shutting down")


def create_app() -> FastAPI:
    _app = FastAPI(title="Model-API MCP Runtime", version="0.1.0", lifespan=lifespan)

    _cors_origins = os.environ.get("MCP_RUNTIME_CORS_ORIGINS", "*").split(",")
    _origins = [o.strip() for o in _cors_origins if o.strip()] or ["*"]
    _app.add_middleware(
        CORSMiddleware,
        allow_origins=_origins,
        # Starlette 不允许 credentials + "*"：通配时关掉凭证，避免浏览器 CORS 校验失败。
        allow_credentials="*" not in _origins,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    from .sse_gateway import router as sse_router
    from .sse_gateway import device_ws as _device_ws_handler
    from .admin_api import router as admin_router

    _app.include_router(sse_router)
    _app.include_router(admin_router)

    # 旧版 app 拨 ``ws://host/ws/device``（无 /mcp 前缀），与 main.py 的根级别名同构，
    # 兜底到同一 handler。
    from fastapi import WebSocket as _FastApiWebSocket

    @_app.websocket("/ws/device")
    async def _device_ws_root_alias(websocket: _FastApiWebSocket):
        await _device_ws_handler(websocket, "device-control")

    # main.py 里的 MCP 健康检查挂在 /mcp/health；独立进程额外给个 /health 供通用探针。
    @_app.get("/health", include_in_schema=False)
    async def _health() -> dict:
        return {"ok": True, "service": "mcp-runtime"}

    @_app.get("/mcp/health", include_in_schema=False)
    async def _mcp_health() -> dict:
        return {"ok": True, "service": "mcp-runtime"}

    return _app


app = create_app()


def main() -> int:
    import uvicorn

    host = os.environ.get("MCP_RUNTIME_HOST", "0.0.0.0")
    port = int(os.environ.get("MCP_RUNTIME_PORT", "8005"))
    logger.info("[mcp-runtime] starting standalone uvicorn on {}:{}", host, port)
    uvicorn.run(app, host=host, port=port, reload=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())