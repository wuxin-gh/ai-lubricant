import asyncio, sys, io, os, json
sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8', errors='replace')

env = {}
env_path = r'D:\code\model-api\env.ini'
if os.path.exists(env_path):
    with open(env_path, encoding='utf-8') as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith('#') or '=' not in line:
                continue
            k, _, v = line.partition('=')
            env[k.strip()] = v.strip()

for k in ['POSTGRES_HOST','POSTGRES_PORT','POSTGRES_USER','POSTGRES_PASSWORD','POSTGRES_DATABASE']:
    if k not in env and k in os.environ:
        env[k] = os.environ[k]

print('PG:', env.get('POSTGRES_HOST'), env.get('POSTGRES_PORT'), env.get('POSTGRES_DATABASE'))

async def main():
    import asyncpg
    conn = await asyncpg.connect(
        host=env.get('POSTGRES_HOST'),
        port=int(env.get('POSTGRES_PORT') or 5432),
        user=env.get('POSTGRES_USER'),
        password=env.get('POSTGRES_PASSWORD'),
        database=env.get('POSTGRES_DATABASE'),
    )
    row = await conn.fetchrow("SELECT data FROM app_config WHERE key='main'")
    if not row:
        print('no main config in app_config')
        await conn.close()
        return
    data = row['data']
    if isinstance(data, str):
        data = json.loads(data)
    print('log_retention:', json.dumps(data.get('log_retention'), ensure_ascii=False))
    print('data_retention:', json.dumps(data.get('data_retention'), ensure_ascii=False))
    await conn.close()

asyncio.run(main())
