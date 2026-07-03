import asyncio, time

async def main():
    import config
    if hasattr(config.CONFIG_STORE, "init"):
        await config.CONFIG_STORE.init()
    import admin as A

    # 从配置取所有 enabled provider 的账号
    provider_configs = await config.Config.get_providers()
    enabled = [(n, cfg) for n, cfg in provider_configs.items() if cfg.get("enabled", True)]
    total_accounts = sum(len(cfg.get("accounts", []) or []) for n, cfg in enabled)
    print(f"enabled_providers={len(enabled)} enabled_accounts={total_accounts}", flush=True)

    # 取一个真实存在的 (provider, username) 组合测单次 SCAN
    sample = None
    for n, cfg in enabled:
        for acc in (cfg.get("accounts", []) or []):
            sample = (n, acc.get("username"))
            break
        if sample:
            break
    print(f"sample={sample}", flush=True)

    # 测单次 _get_account_model_cooldowns 耗时（重复10次取平均）
    if sample:
        times = []
        for _ in range(10):
            t0 = time.time()
            await A._get_account_model_cooldowns(sample[0], sample[1])
            times.append((time.time() - t0) * 1000)
        avg = sum(times) / len(times)
        print(f"single SCAN times(ms): {[round(t) for t in times]} avg={avg:.0f}ms", flush=True)
        print(f"ESTIMATED total = {avg:.0f}ms x {total_accounts} accounts = {avg*total_accounts/1000:.1f}s", flush=True)

    # 测 RedisLimitBackend.get_account_cooldown_info 单次（accounts接口会调）
    from limits.backend import RedisLimitBackend
    if sample:
        times = []
        for _ in range(10):
            t0 = time.time()
            await RedisLimitBackend.get_account_cooldown_info(sample[0], sample[1])
            times.append((time.time() - t0) * 1000)
        avg = sum(times) / len(times)
        print(f"get_account_cooldown_info times(ms): {[round(t) for t in times]} avg={avg:.0f}ms", flush=True)

asyncio.run(main())
