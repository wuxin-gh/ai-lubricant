"""只读诊断 inactive part 为何未回收。"""
import asyncio
import configparser
from pathlib import Path

ROOT = Path(__file__).resolve().parent


async def main():
    from integrations.clickhouse import ClickHousePayloadClient
    cp = configparser.ConfigParser()
    cp.read(ROOT / "env.ini", encoding="utf-8")
    cfg = dict(cp["clickhouse"])
    c = ClickHousePayloadClient(addr=cfg["addr"], database=cfg["database"], username=cfg.get("username", ""), password=cfg.get("password", ""))
    await c.connect()
    async def q(title, sql):
        print(f"\n=== {title} ===")
        try:
            for row in await c.query(sql): print(dict(row))
        except Exception as exc: print(f"ERROR: {exc!r}")
    try:
        await q("inactive part 年龄/删除时间", """
            SELECT count() AS parts, formatReadableSize(sum(bytes_on_disk)) AS disk,
                   min(modification_time) AS oldest_modified,
                   max(modification_time) AS newest_modified,
                   min(remove_time) AS earliest_remove,
                   max(remove_time) AS latest_remove,
                   min(refcount) AS min_refcount, max(refcount) AS max_refcount
            FROM system.parts
            WHERE database=currentDatabase() AND table='request_log_payloads' AND active=0
        """)
        await q("inactive part 按 remove_time", """
            SELECT name, rows, formatReadableSize(bytes_on_disk) AS disk,
                   modification_time, remove_time, refcount
            FROM system.parts
            WHERE database=currentDatabase() AND table='request_log_payloads' AND active=0
            ORDER BY bytes_on_disk DESC LIMIT 20
        """)
        await q("MergeTree 回收参数", """
            SELECT name, value, changed, description
            FROM system.merge_tree_settings
            WHERE name IN ('old_parts_lifetime','cleanup_delay_period','cleanup_delay_period_random_add','cleanup_thread_preferred_points_per_iteration','max_bytes_to_merge_at_max_space_in_pool')
            ORDER BY name
        """)
        await q("当前 merges", """
            SELECT database, table, elapsed, progress, num_parts, formatReadableSize(total_size_bytes_compressed) AS size,
                   result_part_name, source_part_names
            FROM system.merges WHERE database=currentDatabase()
        """)
        await q("当前 mutation", """
            SELECT mutation_id, command, is_done, parts_to_do, latest_fail_reason
            FROM system.mutations WHERE database=currentDatabase() AND table='request_log_payloads' AND NOT is_done
        """)
        await q("detached", """
            SELECT table, reason, count() AS parts, formatReadableSize(sum(bytes_on_disk)) AS disk
            FROM system.detached_parts WHERE database=currentDatabase()
            GROUP BY table, reason
        """)
        await q("磁盘", "SELECT name,path,formatReadableSize(total_space) total,formatReadableSize(free_space) free,formatReadableSize(unreserved_space) unreserved FROM system.disks")
    finally:
        await c.close()

if __name__ == '__main__': asyncio.run(main())
