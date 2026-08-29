"""只读分析 ClickHouse payload 行体积分布（找出 47GB 是谁撑起来的）。"""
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
            "1. 行体积分位数（payload_json 未压缩字节）",
            """
            SELECT
                count() AS rows,
                formatReadableSize(sum(length(payload_json))) AS total,
                formatReadableSize(avg(length(payload_json))) AS avg,
                formatReadableSize(quantile(0.50)(length(payload_json))) AS p50,
                formatReadableSize(quantile(0.90)(length(payload_json))) AS p90,
                formatReadableSize(quantile(0.99)(length(payload_json))) AS p99,
                formatReadableSize(max(length(payload_json))) AS max
            FROM request_log_payloads
            """,
        )
        await query(
            "2. 按体积分桶：各桶行数与总占用（看是长尾大对象还是普遍偏大）",
            """
            SELECT
                multiIf(
                    length(payload_json) < 65536, '1_<64KB',
                    length(payload_json) < 262144, '2_64KB-256KB',
                    length(payload_json) < 1048576, '3_256KB-1MB',
                    length(payload_json) < 10485760, '4_1MB-10MB',
                    length(payload_json) < 104857600, '5_10MB-100MB',
                    '6_>100MB'
                ) AS bucket,
                count() AS rows,
                formatReadableSize(sum(length(payload_json))) AS total_size
            FROM request_log_payloads
            GROUP BY bucket ORDER BY bucket
            """,
        )
        await query(
            "3. 超过 256KB（配置上限）的行占比",
            """
            SELECT
                countIf(length(payload_json) > 262144) AS over_limit_rows,
                count() AS total_rows,
                round(100.0 * countIf(length(payload_json) > 262144) / count(), 2) AS over_limit_pct,
                formatReadableSize(sumIf(length(payload_json), length(payload_json) > 262144)) AS over_limit_bytes,
                formatReadableSize(sum(length(payload_json))) AS all_bytes,
                round(100.0 * sumIf(length(payload_json), length(payload_json) > 262144) / sum(length(payload_json)), 2) AS over_limit_bytes_pct
            FROM request_log_payloads
            """,
        )
        await query(
            "4. 截断到 256KB 后能省多少（模拟）",
            """
            SELECT
                formatReadableSize(sum(length(payload_json))) AS now_size,
                formatReadableSize(sum(least(length(payload_json), 262144))) AS after_truncate,
                round(100.0 * (1 - sum(least(length(payload_json), 262144)) / sum(length(payload_json))), 1) AS saved_pct
            FROM request_log_payloads
            """,
        )
        await query(
            "5. TOP 15 最大的行（看是什么模型/什么请求）",
            """
            SELECT
                formatReadableSize(length(payload_json)) AS size,
                event_kind,
                created_at,
                substring(metadata_json, 1, 300) AS metadata
            FROM request_log_payloads
            ORDER BY length(payload_json) DESC LIMIT 15
            """,
        )
        await query(
            "6. 按 event_kind 分组（started vs finalized 谁大）",
            """
            SELECT event_kind, count() AS rows,
                   formatReadableSize(sum(length(payload_json))) AS total,
                   formatReadableSize(avg(length(payload_json))) AS avg
            FROM request_log_payloads
            GROUP BY event_kind ORDER BY sum(length(payload_json)) DESC
            """,
        )
        await query(
            "7. payload_json 里的顶层 key 有哪些（抽样一条最大的看结构）",
            """
            SELECT substring(payload_json, 1, 1200) AS head
            FROM request_log_payloads
            ORDER BY length(payload_json) DESC LIMIT 1
            """,
        )
        await query(
            "8. 当前磁盘与 parts",
            """
            SELECT active, count() AS parts, sum(rows) AS rows,
                   formatReadableSize(sum(bytes_on_disk)) AS disk
            FROM system.parts
            WHERE database = currentDatabase() AND table = 'request_log_payloads'
            GROUP BY active ORDER BY active DESC
            """,
        )
        await query(
            "9. 磁盘剩余",
            """
            SELECT name, formatReadableSize(total_space) AS total,
                   formatReadableSize(free_space) AS free
            FROM system.disks
            """,
        )
    finally:
        await client.close()


if __name__ == "__main__":
    asyncio.run(main())
