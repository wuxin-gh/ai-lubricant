import asyncio
from db import PostgresClient
from config import CONFIG_STORE, Config
from rate_limiter import ModelClientPool

async def main():
    await PostgresClient.init()
    if hasattr(CONFIG_STORE, "init"):
        await CONFIG_STORE.init()
    cfg = await PostgresClient.get_provider_config("modelscope")
    print("DB merged auto_update_models:", cfg.get("auto_update_models"))
    print("DB merged keys:", {k: cfg.get(k) for k in ["type", "custom_channel", "enabled", "models_path", "auto_update_models"]})
    providers = await Config.get_providers()
    print("Config.get_providers auto_update_models:", (providers.get("modelscope") or {}).get("auto_update_models"))
    # This process has no running service pool unless initialized here; print direct pool just for clarity.
    pool = ModelClientPool.get_provider_pool("modelscope")
    print("local process pool exists before startup sim:", bool(pool))
    rows = await PostgresClient.list_provider_models("modelscope")
    print("provider_models count:", len(rows))
    print("first 10 upstream ids:", [r.get("upstream_model_id") for r in rows[:10]])

asyncio.run(main())
