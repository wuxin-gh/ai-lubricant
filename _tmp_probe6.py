import json, asyncio, asyncpg

d = json.load(open('config.json', encoding='utf-8'))
pg = d['postgres']


async def main():
    conn = await asyncpg.connect(host=pg['host'], port=pg['port'], user=pg['user'], password=pg['password'], database=pg['database'])
    cols = await conn.fetch("SELECT column_name FROM information_schema.columns WHERE table_name='operation_logs' ORDER BY ordinal_position")
    print("operation_logs cols:", [c['column_name'] for c in cols])
    await conn.close()


asyncio.run(main())
