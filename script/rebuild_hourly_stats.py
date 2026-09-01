"""一次性重建小时统计表（hourly_log_stats / hourly_dashboard_stats）。

背景：聚合口径新增 actual_model 维度（真实路由到的模型广场模型 ID）后，旧主键行
残留，导致 hourly_dashboard_stats 与 request_logs 对不上。此脚本清空两张小时表，
再按当前 aggregate_hourly_logs 的口径从 request_logs 全量重算。

注意：主服务启动已不再自动 TRUNCATE 重建（聚合表是长期数据，重建只能覆盖
request_logs 保留期内的历史，超出部分会被连带抹掉）。聚合口径再次变更、或聚合表
与日志对不上时，手动跑本脚本；日常历史补缺用 script/backfill_hourly_stats.py。

用法（在项目根目录执行）：
    python script/rebuild_hourly_stats.py
"""
import asyncio
import sys
from datetime import timedelta
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from db import PostgresClient  # noqa: E402


async def main():
    await PostgresClient.init()
    pool = PostgresClient.pool
    if not pool:
        raise RuntimeError("数据库连接池未初始化")

    async with pool.acquire() as conn:
        min_hour = await conn.fetchval(
            "SELECT date_trunc('hour', min(created_at)) FROM request_logs WHERE total_tokens > 0"
        )
        max_hour = await conn.fetchval(
            "SELECT date_trunc('hour', max(created_at)) + interval '1 hour' FROM request_logs WHERE total_tokens > 0"
        )

    if not min_hour or not max_hour:
        print("request_logs 无顶层请求，无需重建")
        return

    print(f"[rebuild] 清空 hourly_log_stats / hourly_dashboard_stats")
    async with pool.acquire() as conn:
        await conn.execute("TRUNCATE hourly_log_stats")
        await conn.execute("TRUNCATE hourly_dashboard_stats")

    print(f"[rebuild] 重算区间: {min_hour} -> {max_hour}")
    current = min_hour
    batch_delta = timedelta(hours=24)
    total_hours = 0
    while current < max_hour:
        batch_end = min(current + batch_delta, max_hour)
        await PostgresClient.aggregate_hourly_logs(current, batch_end)
        total_hours += int((batch_end - current).total_seconds() // 3600)
        print(f"[rebuild] 已重算 {current} -> {batch_end} (累计 {total_hours} 小时)")
        current = batch_end

    print(f"[rebuild] 完成，共重算 {total_hours} 小时")


if __name__ == "__main__":
    asyncio.run(main())
