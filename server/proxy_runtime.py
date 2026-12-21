"""所有出站进程共用的代理同步：先订阅、后加载，事件更新 + 60s 对账。

ProxyManager 是进程内单例，所以每个进程都要自己灌一次；本模块只负责「什么时候灌」，
不重复实现「怎么灌」与「账号绑定怎么刷新」——那两件事的权威实现在
proxy_utils.sync_proxy_manager_configs 与 admin._hot_update_proxy_pool。
"""
from __future__ import annotations

from loguru import logger


async def refresh() -> bool:
    """回源主配置并收敛本进程代理路由；失败保留旧快照，下一轮重试。"""
    try:
        from proxy_utils import sync_proxy_manager_from_main_config

        await sync_proxy_manager_from_main_config()
    except Exception:
        logger.warning("[proxy-runtime] 代理池同步失败，保留旧快照并等待重试")
        return False

    # 账号绑定的刷新复用 admin 的权威实现（含旧式字面量代理兼容、变更日志）。
    # 只在本进程确实持有账号池（已 import rate_limiter）时才导入 admin：MCP/市场等
    # 进程没有账号池，不该为一个空遍历拉起整套管理端（实测 ~2.4s）。
    import sys

    if "rate_limiter" in sys.modules:
        try:
            import admin

            admin._hot_update_proxy_pool()
        except Exception:
            logger.warning("[proxy-runtime] 账号代理绑定同步失败，将在下轮重试")
    return True


async def on_event(_name: str | None, _payload: dict) -> None:
    await refresh()


def register() -> None:
    """幂等登记，不拥有 runtime_sync 的生命周期。"""
    import runtime_sync

    if on_event not in runtime_sync._handlers.get(runtime_sync.EVENT_PROXY, []):
        runtime_sync.register_handler(runtime_sync.EVENT_PROXY, on_event)
    if refresh not in runtime_sync._reconcilers:
        runtime_sync.register_reconciler(refresh)


async def start() -> bool:
    """首次灌入 + 登记事件/对账 + 拉起订阅。"""
    import runtime_sync

    register()
    await runtime_sync.start()
    return await refresh()
