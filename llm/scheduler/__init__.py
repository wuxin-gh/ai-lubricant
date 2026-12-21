"""LLM 定时任务域（独立进程入口：``python -m llm.scheduler``）。

- ``llm.gateway``：/v1 请求面（可独立进程启动：uvicorn llm.gateway.app:app）
- ``llm.scheduler``：只跑定时循环、不服务 HTTP 的进程（本包）

``loops`` 提供 `startup()` / `start_loops()` / `shutdown()` 三段式；
``__main__`` 是常驻入口（信号优雅关闭）。与主服务的嵌入关系见 ``HANDOFF.md``：
主进程是否内嵌这些循环由 ``LLM_SCHEDULER_ENABLED`` 决定——默认**内嵌**（单体），
设 true 时定时面由本进程独立承载，main 不再跑。
"""
