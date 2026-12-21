"""LLM 域包。

- ``llm.gateway``：/v1 请求面（可独立进程启动：uvicorn llm.gateway.app:app）
- ``llm.gateway.recent_log``：请求面进程内的近期日志/token 统计状态
"""