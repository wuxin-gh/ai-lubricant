"""LLM 网关请求面进程的初始化序列（只做请求链路必需，不跑任何定时循环）。

独立进程（llm/gateway/app.py）与主服务内嵌部署共用同一份「账号/渠道/配置快照」
加载逻辑；区别只在：

- 独立进程：``start_loops=False``（模型刷新/日志清理/体检/定时检测/小时聚合 5 个
  循环留给 llm.scheduler 进程）且 ``online_auth_init=False``（启动期不对每个账号
  打上游认证——主服务/scheduler 维护账号态，请求面重复 init 会双倍打上游）。
- 内嵌：由 main.py 自己的 lifespan 负责，不经过本模块。

这些循环的函数本体留在 server/rate_limiter.py 与 server/admin.py，本模块只负责
「启动调用」。
"""
from __future__ import annotations

import asyncio

from loguru import logger


async def startup(*, online_auth_init: bool = False) -> None:
    """请求面初始化：DB/Redis 快照 + 订阅 + 渠道账号加载（不含定时循环）。"""
    from db import PostgresClient
    from rd import JdbcClient
    from limits.manager import LimitManager
    from request_log_writer import request_log_writer
    import config
    import model_catalog
    import model_metadata
    import runtime_handlers
    import runtime_sync

    # 1) 只建 DB/Redis/config_store：不调 init_shared_services——它内部会
    #    user_platform.init()（建 mc_* 表、播种 admin、attach 微信 bot WS），
    #    请求面进程一旦 attach bot 会与主服务双消费消息。
    await PostgresClient.init(lightweight=True)
    if hasattr(config.CONFIG_STORE, "init"):
        await config.CONFIG_STORE.init()
    await JdbcClient.ping()

    # 2) 请求日志队列 + finalized 计费回调（与主服务同一份实现）。
    from llm.gateway.recent_log import update_token_stats
    from rate_limiter import RateLimiter

    async def _on_request_log_finalized(payload: dict) -> None:
        """撤销/异常请求的 API Key token 计费：与 main._on_request_log_finalized 同契约。"""
        if payload.get("success"):
            return
        api_key = payload.get("api_key")
        if not api_key:
            return
        completion = int(payload.get("completion_tokens") or 0)
        if completion <= 0:
            return
        prompt = int(payload.get("prompt_tokens") or 0)
        cached = int(payload.get("cached_tokens") or 0)
        cache_creation = int(payload.get("cache_creation_tokens") or 0)
        total = int(payload.get("total_tokens") or 0) or (prompt + completion)
        try:
            await RateLimiter.record_usage(api_key, {
                "total_tokens": total, "prompt_tokens": prompt, "completion_tokens": completion,
            })
        except Exception:  # noqa: BLE001 — 计费失败不阻断日志
            logger.exception("[llm-gateway] finalized usage record failed")
        update_token_stats(api_key, prompt, completion, cached, cache_creation, total)

    request_log_writer.set_on_finalized(_on_request_log_finalized)
    request_log_writer.start()

    # 2b) 请求 payload 双写（body/headers → ClickHouse）。请求面是独立进程，内存队列
    #     与主服务的 writer 不共享，这里不启动则每个事件在 payload_writer.enqueue
    #     被直接丢弃，管理端请求详情永远查不到大字段（开关在 .env.product 已开启）。
    try:
        from request_payload_writer import payload_writer
        from clickhouse_config import get_settings

        if get_settings().enabled:
            payload_writer.start()
    except Exception:  # noqa: BLE001 — 双写失败不得阻断请求面
        logger.exception("[llm-gateway] request payload writer 启动失败；请求体双写关闭")

    # 3) 本实例心跳（多副本 → 每实例声明存活；孤儿预占由 reaper 回收）。
    await LimitManager.start_heartbeat()

    # 4) 先订阅再灌快照：订阅 → 全量加载 → 增量维护。
    runtime_handlers.register_for_role(runtime_handlers.ROLE_GATEWAY)
    await runtime_sync.start()

    await model_metadata.init_cache()
    await model_catalog.reload_from_db(reason="gateway-startup")

    try:
        import channel as channel_module
        channel_module.set_model_rule_template_cache(await PostgresClient.get_model_rule_templates())
    except Exception:
        logger.exception("[llm-gateway] 模型规则模版预载失败；首次对账后生效")

    await config.Config.reload_from_db()
    await config.Config.refresh_api_keys_cache()

    # 5) 词表预载（token 估算热路径；只读 PG，幂等）。
    try:
        import usage_utils
        await usage_utils.load_hf_tokenizers_from_pg()
    except Exception:
        logger.warning("[llm-gateway] 预载 HF 词表失败，估算降级")

    # 6) 渠道注册 + 账号加载 + 模型池初始化（关键：不启动 5 个定时循环；
    #    online_auth_init=False 避免与主服务/scheduler 双打上游认证）。
    from llm.gateway.providers_boot import bootstrap_providers
    await bootstrap_providers(run_loops=False, online_auth_init=online_auth_init)

    logger.info("[llm-gateway] 请求面初始化完成（无定时循环，online_auth_init={}）", online_auth_init)


async def start_orphan_reaper() -> asyncio.Task:
    """每 60s 回收心跳失效进程的孤儿预占（幂等，多副本各跑一份）。"""
    from limits.manager import LimitManager
    stop = asyncio.Event()

    async def _loop() -> None:
        while not stop.is_set():
            try:
                await asyncio.wait_for(stop.wait(), timeout=60)
                return
            except asyncio.TimeoutError:
                pass
            try:
                await LimitManager.reap_orphan_reservations()
            except Exception:  # noqa: BLE001
                logger.exception("[llm-gateway] orphan reservation reap failed")

    task = asyncio.create_task(_loop(), name="gateway-orphan-reaper")
    task._stop_event = stop  # type: ignore[attr-defined]
    return task


async def shutdown(tasks: list[asyncio.Task] | None = None) -> None:
    """优雅关闭：先停循环，再停 writer / 池 / 订阅，最后关连接。"""
    from limits.manager import LimitManager
    from rate_limiter import ModelClientPool
    from request_log_writer import request_log_writer
    from request_payload_writer import payload_writer
    import runtime_sync

    for task in tasks or []:
        stop = getattr(task, "_stop_event", None)
        if stop is not None:
            stop.set()
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):  # noqa: BLE001
            pass

    # payload_writer 必须排在 request_log_writer 之后停：请求日志队列停服时会先把
    # 尚未 fan-out 的事件交出去，先停它会把这些尾部事件一起丢掉。
    for name, coro in (
        ("request_log_writer", request_log_writer.stop()),
        ("request_payload_writer", payload_writer.stop()),
        ("model_client_pool", ModelClientPool.stop()),
        ("runtime_sync", runtime_sync.stop()),
    ):
        try:
            await asyncio.wait_for(coro, timeout=10)
        except Exception as exc:  # noqa: BLE001
            logger.warning("[llm-gateway] shutdown {}: {}", name, exc)

    try:
        from db import PostgresClient
        from rd import JdbcClient
        await PostgresClient.close()
        await JdbcClient.close()
    except Exception:  # noqa: BLE001
        pass

    logger.info("[llm-gateway] 已停止")
