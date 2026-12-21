"""SPA 全捕获回退必须最后注册——否则会吞掉控制面 GET 路由。

回归背景（2026-11-16）：任务详情「执行记录 → 会话回放 → 目录」调用
``GET /api/v1/users/tasks/{id}/files``，数据面经隧道转发到控制面
``GET /api/nodes/sessions/{node_session_id}/files/``。该隧道路由由
``node_server.wiring.startup`` 在 lifespan 里才 include，而 SPA 回退
``@app.get("/{full_path:path}")`` 此前在 import 期就注册——Starlette 按注册
顺序首个匹配，GET 请求先命中回退（``/api`` 前缀分支 raise 404 "Not Found"），
隧道 GET 永远到不了，前端「目录」报 404。POST 因回退只注册 GET 而不受影响。

这里不依赖 DB/lifespan：验证 ``register_spa_fallback`` 追加在控制面路由之后时，
同路径 GET 的首个匹配是控制面路由，而不是回退。
"""
from __future__ import annotations

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from starlette.routing import Match


def _scope(path: str, method: str = "GET") -> dict:
    return {
        "type": "http",
        "method": method,
        "path": path,
        "headers": [],
        "query_string": b"",
        "root_path": "",
    }


def _first_match(app: FastAPI, path: str, method: str = "GET") -> str:
    """返回对 (path, method) 做首个 FULL 匹配的路由 handler 名。"""
    for route in app.router.routes:
        match, _child = route.matches(_scope(path, method))
        if match == Match.FULL:
            endpoint = getattr(route, "endpoint", None)
            return getattr(endpoint, "__name__", type(route).__name__)
    return ""


def test_spa_fallback_registered_after_control_plane_routes():
    import main as main_mod

    app = FastAPI()

    # 模拟控制面在 lifespan 里 include 的隧道 GET 路由。
    @app.get("/api/nodes/sessions/{session_id}/{service}/{sub_path:path}")
    async def tunnel_files(session_id: str, service: str, sub_path: str):
        return JSONResponse({"ok": True})

    # 修复后的注册方式：回退最后追加。
    main_mod.register_spa_fallback(app)

    path = "/api/nodes/sessions/dbfc355e-e778-44bd-93a6-c6f51dcee426/files/"
    assert _first_match(app, path) == "tunnel_files", (
        "SPA 回退抢先匹配了隧道 GET——GET /api/nodes/sessions/.../files/ 会被吞成 404"
    )
    # 未命中的浏览器路由仍回退到 SPA。
    assert _first_match(app, "/console/work-tasks/1") == "admin_spa_fallback"


def test_spa_fallback_not_registered_at_import_time():
    """回退路由不得在 import 期注册（必须等 lifespan 挂完控制面再注册）。"""
    import main as main_mod

    fallback_paths = [
        getattr(route, "path", None) for route in main_mod.app.router.routes
    ]
    assert "/{full_path:path}" not in fallback_paths, (
        "SPA 回退在 import 期注册，会先于 lifespan 挂载的控制面 GET 路由匹配"
    )
