"""跨实例同步 handler 注册：把 pubsub 事件落到本实例内存。

设计（见方案 Part E/F）：
- 每类事件的 handler 从 DB/Redis 重读**单条**，更新本实例内存（消息不带全量数据）。
- 60s 对账循环强制刷渠道配置内存快照，兜底 pubsub 丢消息。
- 由 main.py lifespan 在"先订阅、再全量加载"之前调用 register_all()。
"""

from __future__ import annotations

from loguru import logger

import runtime_sync


async def _on_channel_event(name: str | None, payload: dict) -> None:
    """渠道基础配置变更：重读该渠道行 → 刷新内存快照 + 更新 pool.channel。"""
    if not name:
        return
    try:
        import config
        from rate_limiter import ModelClientPool

        try:
            cfg = await config.CONFIG_STORE.read_provider_async(name)  # 刷新 _providers_cache[name]
        except FileNotFoundError:
            # 渠道被删：read_provider_async 对不存在的渠道抛 FileNotFoundError，借此清内存快照 + 移除运行池
            store = config.CONFIG_STORE
            if getattr(store, "_providers_cache", None) is not None:
                store._providers_cache.pop(name, None)
            ModelClientPool._provider_pools.pop(name, None)
            return
        pool = ModelClientPool.get_provider_pool(name)
        if pool is not None and pool.channel is not None:
            provider_extra = {k: v for k, v in cfg.items() if k not in ("accounts", "rate_limit")}
            provider_extra.update({"provider_name": name, "rate_limit": cfg.get("rate_limit", {})})
            pool.channel.update(provider_extra)
    except Exception as exc:
        logger.warning(f"[runtime_handlers] channel 事件 {name} 处理失败: {exc}")


async def _on_account_event(name: str | None, payload: dict) -> None:
    """单账号变更：重读该渠道配置 → 热加载/移除该账号入池。

    name 形如 "provider:username"；extra 也带 provider/username。
    """
    extra = payload.get("extra") or {}
    provider = extra.get("provider")
    username = extra.get("username")
    if not provider and name and ":" in str(name):
        provider, username = str(name).split(":", 1)
    if not provider or not username:
        return
    try:
        import config
        import admin
        from rate_limiter import ModelClientPool

        try:
            cfg = await config.CONFIG_STORE.read_provider_async(provider)
        except FileNotFoundError:
            return
        account = next(
            (a for a in cfg.get("accounts", []) if a.get("username") == username), None
        )
        if account is None:
            # 该账号已被删：从运行池移除。
            admin._remove_account_from_pool(provider, username)
            return
        if ModelClientPool.get_provider_pool(provider):
            admin._reload_account_into_pool(
                provider, account, admin._provider_rpm(cfg), admin._provider_extra(provider, cfg)
            )
    except Exception as exc:
        logger.warning(f"[runtime_handlers] account 事件 {name} 处理失败: {exc}")


async def _on_model_event(name: str | None, payload: dict) -> None:
    """渠道模型行变更：重灌该渠道 Channel.models + 置脏 _models。"""
    if not name:
        return
    try:
        from db import PostgresClient
        from rate_limiter import ModelClientPool

        rows = await PostgresClient.list_provider_models(name)
        ModelClientPool.reload_channel_models(name, rows)
    except Exception as exc:
        logger.warning(f"[runtime_handlers] model 事件 {name} 处理失败: {exc}")


async def _reload_catalog_and_mark_models_dirty(reason: str) -> bool:
    """从 DB 重载目录；仅快照变化时置脏 /v1/models。"""
    import model_catalog
    from rate_limiter import ModelClientPool

    changed = await model_catalog.reload_from_db(reason=reason)
    if changed:
        ModelClientPool._mark_models_dirty()
    return changed


async def _on_metadata_event(name: str | None, payload: dict) -> None:
    """模型元数据变更：重载本实例目录，变化时置脏 /v1/models。"""
    try:
        await _reload_catalog_and_mark_models_dirty(f"sync:metadata:{name or '__all__'}")
    except Exception as exc:
        logger.warning(f"[runtime_handlers] metadata 事件 {name} 处理失败: {exc}")


async def _on_group_event(name: str | None, payload: dict) -> None:
    """模型组变更：重载本实例目录，变化时置脏 /v1/models。"""
    try:
        await _reload_catalog_and_mark_models_dirty(f"sync:group:{name or '__all__'}")
    except Exception as exc:
        logger.warning(f"[runtime_handlers] group 事件 {name} 处理失败: {exc}")


async def _on_apikey_event(name: str | None, payload: dict) -> None:
    """API Key blocked 状态变更：把 blocked_until 落到本实例内存。

    extra: {subject, field, until}。缺 field 表示配置变更（无内存 block 维护，忽略）。
    """
    extra = payload.get("extra") or {}
    subject = name  # _set_blocked publish 时 subject 作为 name 发出
    field = extra.get("blocked_field")
    until = extra.get("until")
    if not subject or not field:
        return
    try:
        from rate_limiter import RateLimiter
        RateLimiter.apply_block_event(subject, field, float(until or 0))
    except Exception as exc:
        logger.warning(f"[runtime_handlers] apikey 事件 {subject} 处理失败: {exc}")


async def _on_cooldown_event(name: str | None, payload: dict) -> None:
    """账号/模型级冻结解冻事件：落到本实例内存镜像。

    extra: 账号冷却 {provider, username, model_id?, until, reason, cleared?}；
    模型 TPM 冷却 {scope: "model_tpm", model_id, until}。
    """
    extra = payload.get("extra") or {}
    if extra.get("scope") == "model_tpm":
        try:
            from rate_limiter import ModelClientPool
            ModelClientPool.apply_model_tpm_cooldown_event(
                str(extra.get("model_id") or ""),
                float(extra.get("until") or 0),
            )
        except Exception as exc:
            logger.warning(f"[runtime_handlers] model_tpm cooldown 事件处理失败: {exc}")
        return
    provider = extra.get("provider")
    username = extra.get("username")
    if not provider or not username:
        return
    try:
        from rate_limiter import ModelClientPool
        if extra.get("cleared"):
            ModelClientPool.clear_cooldown_event(provider, username)
            return
        ModelClientPool.apply_cooldown_event(
            provider,
            username,
            extra.get("model_id"),
            float(extra.get("until") or 0),
            extra.get("reason", ""),
        )
    except Exception as exc:
        logger.warning(f"[runtime_handlers] cooldown 事件处理失败: {exc}")


async def _refresh_proxy_runtime() -> None:
    """重读主配置代理列表 → 原地刷新运行中账号代理（不重建账号池）。

    代理池存于 main 配置；接收方必须先刷新本实例 _main_cache，否则
    _read_proxies 读到的是旧缓存。事件/对账均走此路径，幂等无害。
    """
    try:
        import config
        import admin
        await config.CONFIG_STORE.read_main_async()
        admin._hot_update_proxy_pool()
    except Exception as exc:
        logger.warning(f"[runtime_handlers] 代理池运行态刷新失败: {exc}")


async def _on_proxy_event(name: str | None, payload: dict) -> None:
    """代理池变更：重读主配置 + 原地刷新运行中账号代理。"""
    await _refresh_proxy_runtime()


async def _reconcile_catalog() -> None:
    """60s 对账：重载模型组/元数据目录，兜底 pubsub 丢消息。"""
    try:
        await _reload_catalog_and_mark_models_dirty("reconcile:catalog")
    except Exception as exc:
        logger.warning(f"[runtime_handlers] 模型目录对账失败: {exc}")


async def _reconcile_providers() -> None:
    """60s 对账：强制从 DB 重灌渠道配置内存快照 + 账号运行态，兜底 pubsub 丢消息。

    reload_from_db 只刷 _providers_cache（快照层），运行池里的 AccountClient 对象
    （concurrent/balance/disabled/is_frozen/credentials 等）不会被它纠正。跨实例丢
    EVENT_ACCOUNT 时，本机快照已含新值但运行对象仍持旧值——选路读的是运行对象。
    所以刷完快照再遍历渠道账号调 _reload_account_into_pool，就地对齐运行对象字段
    （保留 _in_flight/冷却/统计/auth 缓存）。就地更新已确保每 60s 跑一次无副作用。
    """
    try:
        import config
        await config.Config.reload_from_db()
    except Exception as exc:
        logger.warning(f"[runtime_handlers] 渠道配置对账失败: {exc}")
    # 账号运行态对账：兜底 EVENT_ACCOUNT pubsub 丢消息导致的运行对象漂移。
    try:
        import admin
        from rate_limiter import ModelClientPool
        providers = await config.Config.get_providers()
        for provider_name, cfg in (providers or {}).items():
            if not isinstance(cfg, dict):
                continue
            pool = ModelClientPool.get_provider_pool(provider_name)
            if pool is None:
                continue  # 渠道未入池（禁用/未初始化），跳过；入池由 channel 事件负责
            rpm = admin._provider_rpm(cfg)
            extra = admin._provider_extra(provider_name, cfg)
            for account in cfg.get("accounts", []):
                try:
                    admin._reload_account_into_pool(provider_name, account, rpm, extra)
                except Exception as exc:
                    logger.warning(f"[runtime_handlers] 账号对账 provider={provider_name} account={account.get('username')} 失败: {exc}")
    except Exception as exc:
        logger.warning(f"[runtime_handlers] 账号运行态对账失败: {exc}")
    # 代理池对账：兜底代理池 pubsub 丢消息/Redis 不可用/订阅重连期间的遗漏。
    await _refresh_proxy_runtime()


def register_all() -> None:
    """注册全部事件 handler + 对账回调。lifespan 在订阅前调用。"""
    registrations = (
        (runtime_sync.EVENT_CHANNEL, _on_channel_event),
        (runtime_sync.EVENT_ACCOUNT, _on_account_event),
        (runtime_sync.EVENT_MODEL, _on_model_event),
        (runtime_sync.EVENT_METADATA, _on_metadata_event),
        (runtime_sync.EVENT_GROUP, _on_group_event),
        (runtime_sync.EVENT_APIKEY, _on_apikey_event),
        (runtime_sync.EVENT_COOLDOWN, _on_cooldown_event),
        (runtime_sync.EVENT_PROXY, _on_proxy_event),
    )
    for event_type, handler in registrations:
        handlers = runtime_sync._handlers.get(event_type, [])
        if handler not in handlers:
            runtime_sync.register_handler(event_type, handler)
    for reconciler in (_reconcile_catalog, _reconcile_providers):
        if reconciler not in runtime_sync._reconcilers:
            runtime_sync.register_reconciler(reconciler)
    logger.info("[runtime_handlers] 已注册全部同步 handler 与对账回调")
