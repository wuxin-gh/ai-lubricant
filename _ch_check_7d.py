"""只读检查 ClickHouse 7 天清理状态。"""
import asyncio
import configparser
from pathlib import Path

ROOT = Path(__file__).resolve().parent


async def main():
    from integrations.clickhouse import ClickHousePayloadClient

    parser = configparser.ConfigParser()
    parser.read(ROOT / "env.ini", encoding="utf-8")
    cfg = dict(parser["clickhouse"])
    client = ClickHousePayloadClient(
        addr=cfg.get("addr", ""),
        database=cfg.get("database", ""),
        username=cfg.get("username", ""),
        password=cfg.get("password", ""),
    )
    await client.connect()
    try:
        async def query(title, sql):
            print(f"\n=== {title} ===")
            rows = await client.query(sql)
            for row in rows:
                print(dict(row))

        await query(
            "整体与 7 天前待删量",
            """
            SELECT count() AS total,
                   countIf(created_at < now() - INTERVAL 7 DAY) AS older_7d,
                   countIf(created_at >= now() - INTERVAL 7 DAY) AS within_7d,
                   min(created_at) AS oldest, max(created_at) AS newest,
                   formatReadableSize(sum(length(payload_json))) AS payload_uncompressed
            FROM request_log_payloads
            """,
        )
        await query(
            "按天分布",
            """
            SELECT toDate(created_at) AS day, count() AS rows,
                   formatReadableSize(sum(length(payload_json))) AS payload_uncompressed
            FROM request_log_payloads GROUP BY day ORDER BY day
            """,
        )
        await query(
            "所有未完成 mutation",
            """
            SELECT mutation_id, command, create_time, parts_to_do,
                   latest_fail_time, latest_fail_reason
            FROM system.mutations
            WHERE database = currentDatabase()
              AND table = 'request_log_payloads' AND NOT is_done
            ORDER BY create_time
            """,
        )
        await query(
            "已完成或被取消的最近 mutation",
            """
            SELECT mutation_id, command, create_time, is_done,
                   parts_to_do, latest_fail_reason
            FROM system.mutations
            WHERE database = currentDatabase()
              AND table = 'request_log_payloads'
            ORDER BY create_time DESC LIMIT 10
            """,
        )
        await query(
            "active/inactive parts",
            """
            SELECT active, count() AS parts, sum(rows) AS rows,
                   formatReadableSize(sum(bytes_on_disk)) AS disk
            FROM system.parts
            WHERE database = currentDatabase() AND table = 'request_log_payloads'
            GROUP BY active ORDER BY active DESC
            """,
        )
        await query(
            "磁盘",
            """
            SELECT name, path, formatReadableSize(total_space) AS total,
                   formatReadableSize(free_space) AS free
            FROM system.disks
            """,
        )
        await query(
            "表 TTL",
            """
            SELECT create_table_query FROM system.tables
            WHERE database = currentDatabase() AND name = 'request_log_payloads'
            """,
        )
    finally:
        await client.close()


if __name__ == "__main__":
    asyncio.run(main())
