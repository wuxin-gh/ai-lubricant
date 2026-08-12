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

        # 账号的 proxy_id 要靠 main 配置里的代理池才能解析成 proxy_config_id（出站路由
        # 真相字段）。read_provider_async 只刷渠道快照，不碰 _main_cache——本机若还没
        # 收到 EVENT_PROXY，新建的代理条目查不到就会把账号误解析成直连。故先刷 main。
        try:
            await config.CONFIG_STORE.read_main_async()
        except Exception as exc:  # noqa: BLE001
            # 尽力而为：读失败仍用现有 main 缓存继续。阻断整条账号更新（含凭据变更）
            # 比短暂的代理解析漂移代价更大，且 EVENT_PROXY / 60s 对账会纠正。
            logger.warning(f"[runtime_handlers] account 事件 {name} 刷新 main 配置失败: {exc}")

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
    """API Key blocked 状态变更：按 subject 回查 Redis 权威 until，落到本实例内存。

    广播只作为触发信号；blocked_until 的权威值在 Redis 计数窗口的 TTL 里。
    不直接采用 payload.extra.until，避免广播体失真时内存与权威存储脱离。
    """
    subject = name
    extra = payload.get("extra") or {}
    field = extra.get("blocked_field")
    if not subject or not field:
        return
    try:
        from limits.backend import RedisLimitBackend
        from rate_limiter import RateLimiter

        until = await RedisLimitBackend.get_api_key_block_until(subject, field)
        if until is None:
            # Redis 里已无该 block（过期或被清）：与权威对齐，清掉本实例内存 block。
            RateLimiter.clear_block_event(subject, field)
            return
        RateLimiter.apply_block_event(subject, field, until)
    except Exception as exc:
        logger.warning(f"[runtime_handlers] apikey 事件 {subject} 处理失败: {exc}")


async def _on_cooldown_event(name: str | None, payload: dict) -> None:
    """账号/模型级冻结解冻事件：按 name 回查 Redis 权威冷却，落到本实例内存镜像。

    name 形如 ``provider:username``（账号级）或 ``model-tpm:model_id``（模型 TPM）。
    广播只作为触发信号；冷却到期时间权威在 Redis（TTL），不采用 payload.extra.until。
    """
    extra = payload.get("extra") or {}
    if extra.get("scope") == "model_tpm":
        model_id = str(extra.get("model_id") or "")
        if not model_id:
            return
        try:
            from limits.backend import RedisLimitBackend
            from rate_limiter import ModelClientPool

            until = await RedisLimitBackend.get_model_tpm_cooldown_until(model_id)
            if until is None:
                ModelClientPool.clear_model_tpm_cooldown_event(model_id)
                return
            ModelClientPool.apply_model_tpm_cooldown_event(model_id, until)
        except Exception as exc:
            logger.warning(f"[runtime_handlers] model_tpm cooldown 事件处理失败: {exc}")
        return

    provider = extra.get("provider")
    username = extra.get("username")
    if not provider or not username:
        if name and ":" in str(name):
            provider, username = str(name).split(":", 1)
    if not provider or not username:
        return
    model_id = extra.get("model_id")
    cleared = bool(extra.get("cleared"))
    try:
        from limits.backend import RedisLimitBackend
        from rate_limiter import ModelClientPool

        if model_id:
            # 模型级：显式解冻事件（cleared）才清镜像；否则以 Redis 为权威——读到就设镜像，
            # 读不到（SET 尚未落地/竞态、Redis 抖动）不清，避免误清导致月底冻结被选号重新选中。
            if cleared:
                ModelClientPool.clear_cooldown_event(provider, username, model_id)
                return
            info = await RedisLimitBackend.get_account_model_cooldown_info(provider, username, model_id)
            if info is None:
                return
            ModelClientPool.apply_cooldown_event(
                provider, username, model_id, float(info.get("until") or 0), str(info.get("reason") or "")
            )
            return
        info = await RedisLimitBackend.get_account_cooldown_info(provider, username)
        if info is None:
            ModelClientPool.clear_cooldown_event(provider, username, None)
            return
        ModelClientPool.apply_cooldown_event(
            provider, username, None, float(info.get("until") or 0), str(info.get("reason") or "")
        )
    except Exception as exc:
        logger.warning(f"[runtime_handlers] cooldown 事件 {name} 处理失败: {exc}")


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
        # 同步共享 ProxyManager：provider 出站按 proxy_config_id 路由，其配置源就是
        # 代理池。update_proxy_config 内容变自动递增 version、触发旧实例重建，故改
        # 代理 url/密码/模式在这里即时生效（事件 + 60s 对账都过此路径，幂等）。
        # 已删除的代理条目也会在此被剪掉并关闭残留实例。
        try:
            from proxy_utils import sync_proxy_manager_configs
            main_cfg = config.Config._load()
            await sync_proxy_manager_configs(main_cfg.get("proxies", []) or [])
        except Exception as exc:
            logger.warning(f"[runtime_handlers] ProxyManager 代理配置同步失败: {exc}")
    except Exception as exc:
        logger.warning(f"[runtime_handlers] 代理池运行态刷新失败: {exc}")


async def _on_proxy_event(name: str | None, payload: dict) -> None:
    """代理池变更：重读主配置 + 原地刷新运行中账号代理。"""
    await _refresh_proxy_runtime()


async def _on_main_config_event(name: str | None, payload: dict) -> None:
    """主配置变更：从权威存储重读并替换本实例内存缓存。

    output_interception_rules 等请求热路径配置均由 Config._load() 读取 _main_cache；
    编译后的拦截正则使用规则内容作为缓存键，因此主配置刷新后下一请求会自然重编译。
    """
    try:
        import config

        await config.CONFIG_STORE.read_main_async()
    except Exception as exc:
        logger.warning(f"[runtime_handlers] 主配置事件处理失败: {exc}")


async def _on_header_templates_event(name: str | None, payload: dict) -> None:
    """全局 Header 模板变更：从 DB 重读列表并替换本机同步缓存。"""
    try:
        from db import PostgresClient
        from rate_limiter import ModelClientPool

        templates = await PostgresClient.get_header_templates()
        ModelClientPool.set_header_template_cache(templates)
    except Exception as exc:
        logger.warning(f"[runtime_handlers] Header 模板事件处理失败: {exc}")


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
        # 先刷新 main 配置并只规范化一次代理池，再复用于全部账号；否则每个账号各自
        # _read_proxies 会产生 O(账号数 × 代理数) 的重复解析，且可能读到陈旧 main 缓存。
        try:
            await config.CONFIG_STORE.read_main_async()
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[runtime_handlers] 账号对账刷新 main 配置失败: {exc}")
        proxies = admin._read_proxies()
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
                    admin._reload_account_into_pool(
                        provider_name, account, rpm, extra, proxies=proxies
                    )
                except Exception as exc:
                    logger.warning(f"[runtime_handlers] 账号对账 provider={provider_name} account={account.get('username')} 失败: {exc}")
    except Exception as exc:
        logger.warning(f"[runtime_handlers] 账号运行态对账失败: {exc}")
    # 代理池对账：兜底代理池 pubsub 丢消息/Redis 不可用/订阅重连期间的遗漏。
    await _refresh_proxy_runtime()


async def _reconcile_main_config() -> None:
    """60s 对账：强制重读主配置，兜底 PubSub 丢消息或 Redis 不可用。"""
    await _on_main_config_event("__default__", {})


async def _reconcile_header_templates() -> None:
    """60s 对账：重读 Header 模板列表，兜底 PubSub 丢消息。"""
    await _on_header_templates_event("__default__", {})


async def _on_channel_catalog_event(_name: str | None, _payload: dict) -> None:
    from monkeycode_compat.marketplace.channel_catalog import reload_from_db
    await reload_from_db()


async def _reconcile_channel_catalog() -> None:
    await _on_channel_catalog_event("__all__", {})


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
        (runtime_sync.EVENT_MAIN_CONFIG, _on_main_config_event),
        (runtime_sync.EVENT_HEADER_TEMPLATES, _on_header_templates_event),
        (runtime_sync.EVENT_CHANNEL_CATALOG, _on_channel_catalog_event),
    )
    for event_type, handler in registrations:
        handlers = runtime_sync._handlers.get(event_type, [])
        if handler not in handlers:
            runtime_sync.register_handler(event_type, handler)
    for reconciler in (_reconcile_catalog, _reconcile_providers, _reconcile_main_config, _reconcile_header_templates, _reconcile_channel_catalog):
        if reconciler not in runtime_sync._reconcilers:
            runtime_sync.register_reconciler(reconciler)
    logger.info("[runtime_handlers] 已注册全部同步 handler 与对账回调")
