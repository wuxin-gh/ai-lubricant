import json, asyncio, asyncpg
d = json.load(open('config.json', encoding='utf-8'))
pg = d['postgres']
async def main():
    conn = await asyncpg.connect(host=pg['host'], port=pg['port'], user=pg['user'], password=pg['password'], database=pg['database'])
    # 列出所有表
    rows = await conn.fetch("SELECT tablename FROM pg_tables WHERE schemaname='public' ORDER BY tablename")
    print("TABLES:")
    for r in rows:
        print("  ", r['tablename'])
    print()
    # 在所有表里搜 664ff406（只搜 text/jsonb 列）
    print("search 664ff406 across text/jsonb columns:")
    for r in rows:
        t = r['tablename']
        try:
            cols = await conn.fetch("SELECT column_name, data_type FROM information_schema.columns WHERE table_name=$1 AND data_type IN ('text','jsonb','json','character varying')", t)
            for c in cols:
                cn = c['column_name']
                try:
                    hit = await conn.fetchval(f'SELECT count(*) FROM "{t}" WHERE "{cn}"::text LIKE $1', '%664ff406%')
                    if hit:
                        print(f"  HIT table={t} col={cn} count={hit}")
                except Exception as e:
                    pass
        except Exception:
            pass
    await conn.close()
asyncio.run(main())
