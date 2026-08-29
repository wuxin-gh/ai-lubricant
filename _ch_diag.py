"""ClickHouse payload 磁盘诊断（一次性脚本，跑完可删）。

只读，不删任何东西。读 bootstrap_config 拿到真实连接串，然后查：
  1. request_log_payloads 的行数 / active part 磁盘占用 / 时间跨度
  2. active=0 的旧 part 积压（mutation 留下的，等后台回收）
  3. 分区级明细（哪个月占了多少）
  4. detached part（只能手动 rm，客户端删不掉）
  5. 库里其它表的占用（40G 可能压根不在 payload 表上）
  6. 在跑的 mutation
"""
import asyncio
import configparser
import sys
from pathlib import Path

ENV_INI = Path(__file__).resolve().parent / "env.ini"


def _read_ini_clickhouse() -> dict[str, str]:
    """直接读 env.ini 的 [clickhouse] 段。

    bootstrap_config 只认环境变量，裸跑 python 时没人把 env.ini 灌进 os.environ，
    读出来会是默认值（127.0.0.1 之类），所以这里绕过它直接读文件。
    """
    parser = configparser.ConfigParser()
    parser.read(ENV_INI, encoding="utf-8")
    if not parser.has_section("clickhouse"):
        return {}
    return dict(parser.items("clickhouse"))


async def main() -> int:
    from integrations.clickhouse import ClickHousePayloadClient

    cfg = _read_ini_clickhouse()
    if not cfg:
        print(f"[X] {ENV_INI} 里没有 [clickhouse] 段")
        return 1
    print("=== ClickHouse 连接配置（env.ini [clickhouse]）===")
    print(f"addr     = {cfg.get('addr')!r}")
    print(f"database = {cfg.get('database')!r}")
    print(f"username = {cfg.get('username')!r}")
    print(f"enabled  = {cfg.get('request_payload_enabled')!r}")
    print(f"ttl_days = {cfg.get('request_payload_ttl_days')!r}")
    print()

    client = ClickHousePayloadClient(
        addr=cfg.get("addr") or "",
        database=cfg.get("database") or "",
        username=cfg.get("username") or "",
        password=cfg.get("password") or "",
    )
    try:
        await client.connect()
    except Exception as exc:
        print(f"[X] 连接失败: {exc!r}")
        return 1

    def gb(n) -> str:
        n = int(n or 0)
        return f"{n / 1024 ** 3:.2f} GB" if n >= 1024 ** 3 else f"{n / 1024 ** 2:.1f} MB"

    async def show(title: str, sql: str, fmt=None):
        print(f"--- {title} ---")
        try:
            rows = await client.query(sql)
        except Exception as exc:
            print(f"  [X] 查询失败: {exc!r}\n")
            return
        if not rows:
            print("  (无数据)\n")
            return
        for r in rows:
            print("  " + (fmt(r) if fmt else str(dict(r))))
        print()

    try:
        await show(
            "1. payload 表整体（active parts）",
            """
            SELECT sum(rows) AS rows, sum(bytes_on_disk) AS bytes,
                   min(min_time) AS oldest, max(max_time) AS newest, count() AS parts
            FROM system.parts
            WHERE active AND table = 'request_log_payloads' AND database = currentDatabase()
            """,
            lambda r: f"rows={r['rows']} parts={r['parts']} disk={gb(r['bytes'])} 时间跨度 {r['oldest']} ~ {r['newest']}",
        )
        await show(
            "2. 旧 part 积压（active=0，等后台 cleanup_parts_interval 回收）",
            """
            SELECT count() AS n, sum(bytes_on_disk) AS bytes
            FROM system.parts
            WHERE active = 0 AND table = 'request_log_payloads' AND database = currentDatabase()
            """,
            lambda r: f"{r['n']} 个 part，占 {gb(r['bytes'])}",
        )
        await show(
            "3. payload 表分区明细",
            """
            SELECT partition, count() AS parts, sum(rows) AS rows,
                   sum(bytes_on_disk) AS bytes, min(min_time) AS oldest, max(max_time) AS newest
            FROM system.parts
            WHERE active AND table = 'request_log_payloads' AND database = currentDatabase()
            GROUP BY partition ORDER BY partition
            """,
            lambda r: f"{r['partition']}: rows={r['rows']} parts={r['parts']} disk={gb(r['bytes'])} ({r['oldest']} ~ {r['newest']})",
        )
        await show(
            "4. detached part（客户端删不掉，只能到服务器上 rm 或 DROP DETACHED）",
            """
            SELECT table, reason, count() AS n
            FROM system.detached_parts
            WHERE database = currentDatabase()
            GROUP BY table, reason ORDER BY n DESC
            """,
            lambda r: f"{r['table']} reason={r['reason']} n={r['n']}",
        )
        await show(
            "5. 本库所有表占用 TOP 20（看 40G 到底在谁头上）",
            """
            SELECT table, sum(rows) AS rows, sum(bytes_on_disk) AS bytes, count() AS parts
            FROM system.parts
            WHERE active AND database = currentDatabase()
            GROUP BY table ORDER BY bytes DESC LIMIT 20
            """,
            lambda r: f"{r['table']:<32} rows={r['rows']:<12} disk={gb(r['bytes']):>10} parts={r['parts']}",
        )
        await show(
            "5b. 全实例各库占用（含 system 表；system.*_log 经常是磁盘黑洞）",
            """
            SELECT database, sum(bytes_on_disk) AS bytes
            FROM system.parts WHERE active
            GROUP BY database ORDER BY bytes DESC
            """,
            lambda r: f"{r['database']:<24} {gb(r['bytes'])}",
        )
        await show(
            "5c. 全实例表占用 TOP 20（跨库）",
            """
            SELECT database, table, sum(rows) AS rows, sum(bytes_on_disk) AS bytes
            FROM system.parts WHERE active
            GROUP BY database, table ORDER BY bytes DESC LIMIT 20
            """,
            lambda r: f"{r['database']}.{r['table']:<32} rows={r['rows']:<12} disk={gb(r['bytes'])}",
        )
        await show(
            "6. 未完成的 mutation",
            """
            SELECT table, mutation_id, command, is_done, parts_to_do, latest_fail_reason
            FROM system.mutations
            WHERE database = currentDatabase() AND NOT is_done
            """,
            lambda r: f"{r['table']} {r['mutation_id']} parts_to_do={r['parts_to_do']} fail={r['latest_fail_reason']!r} cmd={str(r['command'])[:120]}",
        )
        await show(
            "7. payload 表实际行数（FINAL 前后不区分，MergeTree）",
            "SELECT count() AS c, min(created_at) AS oldest, max(created_at) AS newest FROM request_log_payloads",
            lambda r: f"count={r['c']} oldest={r['oldest']} newest={r['newest']}",
        )
        await show(
            "8. 磁盘总量",
            "SELECT name, path, formatReadableSize(total_space) AS total, formatReadableSize(free_space) AS free FROM system.disks",
            lambda r: f"{r['name']} {r['path']} total={r['total']} free={r['free']}",
        )
        await show(
            "9. payload 表当前 TTL 定义",
            "SELECT name, engine, create_table_query FROM system.tables WHERE database = currentDatabase() AND name = 'request_log_payloads'",
            lambda r: f"engine={r['engine']}\n    DDL: {r['create_table_query']}",
        )
    finally:
        await client.close()
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
