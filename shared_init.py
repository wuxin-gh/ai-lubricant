"""共享服务初始化（主系统与 agent 服务进程都调用）。

把 main.py lifespan 里的 DB / redis / config_store 初始化提取为可复用函数，
避免 agent 服务进程重复实现导致漂移。

注意：agent 服务进程**不**注册 providers、不初始化 model_metadata——
它通过 agent_llm_configs 配置直连上游，不依赖主系统渠道体系。
"""
from __future__ import annotations

from loguru import logger


async def init_shared_services() -> None:
    """初始化 Postgres 连接池 + redis + config_store。

    供主系统 lifespan 与 agent_server lifespan 共用。
    """
    from db import PostgresClient
    import config
    from rd import JdbcClient

    await PostgresClient.init()
    logger.debug("[shared_init] postgres db init success")
    if hasattr(config.CONFIG_STORE, "init"):
        await config.CONFIG_STORE.init()
    await JdbcClient.ping()
    logger.debug("[shared_init] redis db init success")
