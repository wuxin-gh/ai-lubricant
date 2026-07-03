"""MCP Runtime — 独立常驻进程，统一以 SSE 对外暴露 MCP 能力。

与主系统同代码库、独立 FastAPI 进程（默认端口 8003），复用 DB / redis /
config_store / admin session 鉴权。三类上游能力：

- custom:  来自 mcp_plugin_versions 的 Python 源码，进程内 exec 加载。
- sse:     远端 SSE MCP，转发。
- stdio:   拉起子进程，桥接成 SSE 对外。

所有能力热注册：管理端写库 + 调 activate 即生效，Runtime 不重启。
安全闸门：custom 类版本必须 security_status='passed'（AI 代码审查通过）才能激活。

启动：
    python -m mcp_runtime.main
    MCP_RUNTIME_PORT=8003 python -m mcp_runtime.main
"""
