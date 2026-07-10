import asyncio, sys
sys.path.insert(0, '.')
from db import PostgresClient

async def main():
    await PostgresClient.init()
    pool = PostgresClient.pool
    async with pool.acquire() as conn:
        rl = await conn.fetchrow("""
            SELECT
                count(*) AS requests,
                coalesce(sum(total_tokens),0) AS total,
                coalesce(sum(prompt_tokens),0) AS prompt,
                coalesce(sum(completion_tokens),0) AS completion,
                coalesce(sum(cached_tokens),0) AS cached,
                coalesce(sum(cache_creation_tokens),0) AS cache_create
            FROM request_logs
            WHERE parent_log_id IS NULL
              AND created_at >= (now() AT TIME ZONE 'Asia/Shanghai')::date AT TIME ZONE 'Asia/Shanghai' AT TIME ZONE 'UTC'
        """)
        hd = await conn.fetchrow("""
            SELECT
                coalesce(sum(requests),0) AS requests,
                coalesce(sum(total_tokens),0) AS total,
                coalesce(sum(prompt_tokens),0) AS prompt,
                coalesce(sum(completion_tokens),0) AS completion,
                coalesce(sum(cached_tokens),0) AS cached,
                coalesce(sum(cache_creation_tokens),0) AS cache_create
            FROM hourly_dashboard_stats
            WHERE hour >= (now() AT TIME ZONE 'Asia/Shanghai')::date AT TIME ZONE 'Asia/Shanghai' AT TIME ZONE 'UTC'
              AND hour < date_trunc('hour', now())
        """)
        rows = await conn.fetch("""
            SELECT hour, sum(requests) AS requests, sum(total_tokens) AS total
            FROM hourly_dashboard_stats
            WHERE hour >= (now() AT TIME ZONE 'Asia/Shanghai')::date AT TIME ZONE 'Asia/Shanghai' AT TIME ZONE 'UTC'
              AND hour < date_trunc('hour', now())
            GROUP BY hour ORDER BY hour
        """)
    print('=== request_logs today (北京当天, parent_log_id IS NULL) ===')
    print(f"  requests   = {rl['requests']}")
    print(f"  total      = {rl['total']}")
    print(f"  prompt     = {rl['prompt']}")
    print(f"  completion = {rl['completion']}")
    print(f"  cached     = {rl['cached']}")
    print(f"  cache_w    = {rl['cache_create']}")
    print('=== hourly_dashboard_stats today (整点小时) ===')
    print(f"  requests   = {hd['requests']}")
    print(f"  total      = {hd['total']}")
    print(f"  prompt     = {hd['prompt']}")
    print(f"  completion = {hd['completion']}")
    print(f"  cached     = {hd['cached']}")
    print(f"  cache_w    = {hd['cache_create']}")
    print('=== hourly_dashboard_stats today 每小时 ===')
    for r in rows:
        print(f"  {r['hour']}  requests={r['requests']}  total={r['total']}")

asyncio.run(main())
