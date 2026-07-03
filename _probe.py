import asyncio, sys, time

async def main():
    print("start", flush=True)
    import config
    print("import config ok, redis host=", config.redis.get("host"), flush=True)
    if hasattr(config.CONFIG_STORE, "init"):
        await config.CONFIG_STORE.init()
        print("config store init ok", flush=True)
    pcs = await config.Config.get_providers()
    print("get_providers ok, count=", len(pcs), flush=True)
    total = 0
    for n, cfg in pcs.items():
        a = len(cfg.get("accounts", []) or [])
        total += a
        print(f"  {n}: {a} accounts enabled={cfg.get('enabled', True)}", flush=True)
    print("TOTAL_PROVIDERS=", len(pcs), " TOTAL_ACCOUNTS=", total, flush=True)

asyncio.run(main())
