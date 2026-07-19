"""共享服务初始化（主系统与 agent 服务进程都调用）。

把 main.py lifespan 里的 DB / redis / config_store 初始化提取为可复用函数，
避免 agent 服务进程重复实现导致漂移。

注意：agent 服务进程**不**注册 providers、不初始化 model_metadata——
它通过 agent_llm_configs 配置直连上游，不依赖主系统渠道体系。
"""
from __future__ import annotations

from loguru import logger


async def init_shared_services(lightweight: bool = False) -> None:
    """初始化 Postgres 连接池 + redis + config_store。

    供主系统 lifespan 与 agent_server lifespan 共用。

    lightweight=True（MCP Runtime）：DB 只建表、跳过回填/规范化/主服务迁移
    （见 PostgresClient.init）。连接池、config_store、redis 仍照常初始化，因为
    MCP Runtime 需要插件存储、配置与鉴权依赖。主系统与 agent_server 用默认完整模式。
    """
    from db import PostgresClient
    import config
    from rd import JdbcClient

    postgres_ready = False
    try:
        await PostgresClient.init(lightweight=lightweight)
        postgres_ready = True
        logger.debug("[shared_init] postgres db init success")
        if hasattr(config.CONFIG_STORE, "init"):
            await config.CONFIG_STORE.init()
        await JdbcClient.ping()
        logger.debug("[shared_init] redis db init success")
    except Exception:
        if postgres_ready:
            await PostgresClient.close()
        raise
