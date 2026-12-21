"""兼容旧 MCP 导入路径；实际同步逻辑统一由公共 proxy_runtime 管理。"""
from proxy_runtime import (
    refresh as _refresh_proxy_manager,
    on_event as _on_proxy_event,
    start,
)
