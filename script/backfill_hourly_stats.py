"""
script/backfill_hourly_stats.py

Backfill historical hourly aggregates from request_logs into hourly_log_stats.

Idempotent: ON CONFLICT DO NOTHING in aggregate_hourly_logs means
running multiple times for the same hour is safe (no duplicate rows).

Usage:
    # Backfill all historical hours (up to last completed hour)
    python script/backfill_hourly_stats.py

    # Backfill a specific range (hours truncated to UTC start-of-hour)
    python script/backfill_hourly_stats.py --start 2026-06-14T00:00:00Z --end 2026-06-15T10:00:00Z

    # Backfill from earliest log to a specific hour
    python script/backfill_hourly_stats.py --end 2026-06-15T08:00:00Z
"""
import asyncio
import sys
import os
from datetime import datetime, timezone, timedelta

# Add project root to sys.path so we can import db.py
_script_dir = os.path.dirname(os.path.abspath(__file__))
_project_root = os.path.dirname(_script_dir)
if _project_root not in sys.path:
    sys.path.insert(0, _project_root)

from db import PostgresClient


def _parse_args():
    """Parse --start and --end optional arguments."""
    start = None
    end = None
    args = sys.argv[1:]
    i = 0
    while i < len(args):
        if args[i] in ("--start", "-s") and i + 1 < len(args):
            start = args[i + 1]
            i += 2
        elif args[i] in ("--end", "-e") and i + 1 < len(args):
            end = args[i + 1]
            i += 2
        elif args[i] in ("--help", "-h"):
            print(__doc__)
            sys.exit(0)
        else:
            print(f"Unknown argument: {args[i]}")
            print("Usage: python script/backfill_hourly_stats.py [--start ISO_HOUR] [--end ISO_HOUR]")
            sys.exit(1)
    return start, end


def _parse_hour(value: str) -> datetime:
    """Parse an ISO-format hour string into a timezone-aware datetime."""
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _fmt_hour(dt: datetime) -> str:
    """Format datetime as ISO hour string."""
    return dt.strftime("%Y-%m-%dT%H:00:00Z")


async def _main():
    start_arg, end_arg = _parse_args()

    print("Initializing DB connection...")
    await PostgresClient.init()

    # --- Determine start ---
    if start_arg:
        start_dt = _parse_hour(start_arg)
    else:
        async with PostgresClient.pool.acquire() as conn:
            min_hour = await conn.fetchval(
                """
                SELECT date_trunc('hour', MIN(created_at))
                FROM request_logs
                WHERE parent_log_id IS NULL
                """
            )
        if min_hour is None:
            print("No completed requests found in request_logs. Nothing to backfill.")
            await PostgresClient.close()
            return
        start_dt = min_hour.replace(tzinfo=timezone.utc) if min_hour.tzinfo is None else min_hour

    # --- Determine end ---
    if end_arg:
        end_dt = _parse_hour(end_arg)
    else:
        # Skip current incomplete hour
        now = datetime.now(timezone.utc)
        end_dt = now.replace(minute=0, second=0, microsecond=0)

    # --- Validate range ---
    start_dt = start_dt.replace(minute=0, second=0, microsecond=0)
    if end_dt <= start_dt:
        print(f"Nothing to backfill: start={_fmt_hour(start_dt)} >= end={_fmt_hour(end_dt)}")
        await PostgresClient.close()
        return

    # --- Build hour list ---
    hours = []
    current = start_dt
    while current < end_dt:
        hours.append(current)
        current += timedelta(hours=1)

    total = len(hours)
    print(f"Backfill range: {_fmt_hour(start_dt)} -> {_fmt_hour(end_dt)} ({total} hours)")
    print()

    # --- Iterate hour by hour ---
    succeeded = 0
    skipped = 0
    for idx, hour_start in enumerate(hours, 1):
        hour_end = hour_start + timedelta(hours=1)
        from_hour = _fmt_hour(hour_start)
        to_hour = _fmt_hour(hour_end)
        try:
            await PostgresClient.aggregate_hourly_logs(from_hour, to_hour)
            succeeded += 1
            print(f"  [{idx}/{total}] {from_hour} OK")
        except Exception as e:
            skipped += 1
            print(f"  [{idx}/{total}] {from_hour} ERROR: {e}")

    # --- Summary ---
    print()
    print(f"Done. {succeeded}/{total} hours backfilled successfully.")
    if skipped:
        print(f"  {skipped} hours failed (see ERROR above).")

    await PostgresClient.close()


if __name__ == "__main__":
    asyncio.run(_main())
