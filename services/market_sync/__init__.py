"""市场同步域（独立进程入口：``python -m services.market_sync``）。

只跑市场域后台循环、不服务 HTTP 的进程。``loops`` 提供
``startup_init()`` / ``start_loops()`` / ``shutdown()``；``__main__`` 是
常驻入口（信号优雅关闭）。主进程是否内嵌这些循环由 ``MARKET_SYNC_ENABLED`` 决定——默认**内嵌**（单体），
设 true 时市场域由本进程独立承载，main 不再跑。
"""