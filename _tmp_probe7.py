import json, asyncio, asyncpg

d = json.load(open('config.json', encoding='utf-8'))
pg = d['postgres']


def scrub(x):
    if not isinstance(x, dict):
        return x
    out = {}
    for k, v in x.items():
        if k in ('refresh_token', 'access_token', 'password', 'api_key', 'token') and v:
            out[k] = f"<len={len(str(v))}>"
        else:
            out[k] = v
    return out


async def main():
    conn = await asyncpg.connect(host=pg['host'], port=pg['port'], user=pg['user'], password=pg['password'], database=pg['database'])
    rows = await conn.fetch(
        "SELECT id, action, target_type, target_name, created_at, old_data, new_data "
        "FROM operation_logs WHERE target_name LIKE '%664ff406%' ORDER BY created_at"
    )
    print("operation_logs rows:", len(rows))
    for r in rows:
        print("=" * 70)
        print(f"id={r['id']} action={r['action']} target_type={r['target_type']} target_name={r['target_name']}")
        print(f"created_at={r['created_at']}")
        od = r['old_data']
        nd = r['new_data']
        od = json.loads(od) if isinstance(od, str) else od
        nd = json.loads(nd) if isinstance(nd, str) else nd
        if isinstance(od, dict) and 'account' in od:
            od = od['account']
        if isinstance(nd, dict) and 'account' in nd:
            nd = nd['account']
        print("  OLD:", json.dumps(scrub(od), ensure_ascii=False)[:500])
        print("  NEW:", json.dumps(scrub(nd), ensure_ascii=False)[:500])
    await conn.close()


asyncio.run(main())
