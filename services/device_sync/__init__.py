"""设备/节点对账域（独立进程入口：``python -m services.device_sync``）。

``loops`` 提供 ``startup_init()`` / ``start_loops()`` / ``shutdown()`` 三段式；
``__main__`` 是常驻入口（信号优雅关闭）。主进程是否内嵌这些循环由 ``DEVICE_SYNC_ENABLED`` 决定——默认**内嵌**（单体），
设 true 时设备域由本进程独立承载，main 不再跑。

只搬设备/环境/节点域循环；通知域（notify_core）与 LLM/渠道/市场域留在主进程。
"""
