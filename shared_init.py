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

    # 内部服务密钥：mcp_runtime 代理网页对话面板调 agent_server 的 /agent/client/* 时用。
    # 三个进程（主服务 / agent_server / mcp_runtime）共享同一 DB config store，
    # 这里统一自动置备，避免要求手动设置环境变量导致 token 未配置而对话报错。
    try:
        await _ensure_agent_internal_token(config)
    except Exception:
        logger.exception("[shared_init] ensure AGENT_INTERNAL_TOKEN failed; webpage chat proxy may be unavailable")

    # Optional MonkeyCode compatibility layer (disabled by default). Failure
    # here must never block the main service; it is best-effort only.
    try:
        import monkeycode_compat

        await monkeycode_compat.init()
    except Exception:
        logger.exception("[shared_init] monkeycode-compat init failed; main service continues")


async def _ensure_agent_internal_token(config) -> None:
    """确保 AGENT_INTERNAL_TOKEN 在本进程 env 中就绪，并与共享配置一致。

    优先级：已有环境变量 > 共享配置已存值 > 新生成。生成/采用后写回共享配置，
    使主服务、agent_server、mcp_runtime 三个进程收敛到同一个 token。
    """
    import os
    import secrets

    env_token = (os.environ.get("AGENT_INTERNAL_TOKEN") or "").strip()
    main_config = await config.CONFIG_STORE.read_main_async()
    stored = str((main_config.get("agent_internal") or {}).get("token") or "").strip()

    token = env_token or stored or ("agi_" + secrets.token_urlsafe(32))
    if token != stored:
        updated = dict(main_config)
        updated["agent_internal"] = {**(main_config.get("agent_internal") or {}), "token": token}
        await config.CONFIG_STORE.write_main_async(updated)
    os.environ["AGENT_INTERNAL_TOKEN"] = token
