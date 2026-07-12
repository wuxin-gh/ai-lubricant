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

        cfg = await config.CONFIG_STORE.read_provider_async(name)  # 刷新 _providers_cache[name]
        if cfg is None:
            # 渠道被删：清内存快照 + 移除运行池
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

        cfg = await config.CONFIG_STORE.read_provider_async(provider)
        if cfg is None:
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


async def _on_metadata_event(name: str | None, payload: dict) -> None:
    """模型元数据变更：置脏 /v1/models 缓存（下次读取惰性重建）。"""
    try:
        from rate_limiter import ModelClientPool
        ModelClientPool._mark_models_dirty()
    except Exception as exc:
        logger.warning(f"[runtime_handlers] metadata 事件处理失败: {exc}")


async def _on_group_event(name: str | None, payload: dict) -> None:
    """模型组变更：置脏 /v1/models 缓存。"""
    try:
        from rate_limiter import ModelClientPool
        ModelClientPool._mark_models_dirty()
    except Exception as exc:
        logger.warning(f"[runtime_handlers] group 事件处理失败: {exc}")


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

    extra: {provider, username, model_id?, until, reason, cleared?}。
    """
    extra = payload.get("extra") or {}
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


async def _reconcile_providers() -> None:
    """60s 对账：强制从 DB 重灌渠道配置内存快照，兜底 pubsub 丢消息。"""
    try:
        import config
        await config.Config.reload_from_db()
    except Exception as exc:
        logger.warning(f"[runtime_handlers] 渠道配置对账失败: {exc}")


def register_all() -> None:
    """注册全部事件 handler + 对账回调。lifespan 在订阅前调用。"""
    runtime_sync.register_handler(runtime_sync.EVENT_CHANNEL, _on_channel_event)
    runtime_sync.register_handler(runtime_sync.EVENT_ACCOUNT, _on_account_event)
    runtime_sync.register_handler(runtime_sync.EVENT_MODEL, _on_model_event)
    runtime_sync.register_handler(runtime_sync.EVENT_METADATA, _on_metadata_event)
    runtime_sync.register_handler(runtime_sync.EVENT_GROUP, _on_group_event)
    runtime_sync.register_handler(runtime_sync.EVENT_APIKEY, _on_apikey_event)
    runtime_sync.register_handler(runtime_sync.EVENT_COOLDOWN, _on_cooldown_event)
    runtime_sync.register_reconciler(_reconcile_providers)
    logger.info("[runtime_handlers] 已注册全部同步 handler 与对账回调")
