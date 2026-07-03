import asyncio, asyncpg, json
async def main():
    conn = await asyncpg.connect("postgresql://docmost:123456@10.31.2.56:15433/model-api")
    row = await conn.fetchrow("SELECT config FROM provider_configs WHERE name=$1", "modelscope")
    if not row:
        print("NO row for modelscope")
    else:
        cfg = row['config']
        if isinstance(cfg, str):
            cfg = json.loads(cfg)
        for k in ["base_url","chat_path","models_path","image_path","video_path","protocol","remark","client_preset","timeout","upstream_stream","auto_update_models","type","custom_channel","account_priority","account_weight","health_check","rate_limit","supports_image_generation","supports_video_generation"]:
            print(f"  {k}: {cfg.get(k)!r}")
    await conn.close()
asyncio.run(main())
