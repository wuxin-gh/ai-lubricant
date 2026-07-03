import asyncio, time

async def main():
    import config
    if hasattr(config.CONFIG_STORE, "init"):
        await config.CONFIG_STORE.init()
    import admin as A
    from rate_limiter import ModelClientPool

    # 复刻 list_providers，但加分段计时
    provider_configs = await config.Config.get_providers()
    names = A._provider_names(provider_configs)
    print(f"providers={len(names)}", flush=True)

    # 统计每个 provider 的 pool.clients 数量
    total_clients = 0
    for name in names:
        pool = ModelClientPool.get_provider_pool(name)
        c = len(pool.clients) if pool else 0
        total_clients += c
    print(f"TOTAL_POOL_CLIENTS={total_clients} (这些会触发_get_account_model_cooldowns)", flush=True)

    # 计时完整 list_providers
    t0 = time.time()
    result = [await A._provider_summary_response(name, provider_configs.get(name, {})) for name in names]
    dt = time.time() - t0
    print(f"list_providers FULL: {dt*1000:.0f}ms", flush=True)

    # 单独计时一次 _get_account_model_cooldowns
    t0 = time.time()
    for name in names:
        pool = ModelClientPool.get_provider_pool(name)
        if not pool:
            continue
        for c in pool.clients:
            await A._get_account_model_cooldowns(name, c.username)
    dt = time.time() - t0
    print(f"all _get_account_model_cooldowns: {dt*1000:.0f}ms", flush=True)

asyncio.run(main())
