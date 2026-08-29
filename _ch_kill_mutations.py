"""一次性脚本：KILL 掉 request_log_payloads 上已永久失败的 mutation（跑完可删）。

只取消后台删除作业，不删任何业务数据行。杀掉的是 latest_fail_reason 非空
（即已经失败过）且 is_done=0 的 mutation —— 它们卡在 NOT_ENOUGH_SPACE 上
无限重试，每个还预留着 ~9GB 落盘空间不放，把磁盘锁死。
"""
import asyncio
import configparser
import sys
from pathlib import Path

ENV_INI = Path(__file__).resolve().parent / "env.ini"
TABLE = "request_log_payloads"


async def main() -> int:
    from integrations.clickhouse import ClickHousePayloadClient

    parser = configparser.ConfigParser()
    parser.read(ENV_INI, encoding="utf-8")
    if not parser.has_section("clickhouse"):
        print(f"[X] {ENV_INI} 里没有 [clickhouse] 段")
        return 1
    cfg = dict(parser["clickhouse"])

    client = ClickHousePayloadClient(
        addr=cfg.get("addr") or "",
        database=cfg.get("database") or "",
        username=cfg.get("username") or "",
        password=cfg.get("password") or "",
    )
    print(f"=== 连接 {cfg.get('addr')} / {cfg.get('database')} ===")
    try:
        await client.connect()
    except Exception as exc:
        print(f"[X] 连接失败: {exc!r}")
        return 1

    try:
        before = await client.query(
            f"""
            SELECT mutation_id, command, parts_to_do, latest_fail_reason
            FROM system.mutations
            WHERE database = currentDatabase() AND table = '{TABLE}' AND NOT is_done
            ORDER BY mutation_id
            """
        )
        print(f"\n--- 待处理 mutation：{len(before)} 条 ---")
        for r in before:
            fail = str(r.get("latest_fail_reason") or "")
            print(f"  {r['mutation_id']}  parts_to_do={r['parts_to_do']}  "
                  f"cmd={str(r['command'])[:70]}  fail={fail[:60] or '(未失败过)'}")
        if not before:
            print("  (没有未完成的 mutation，无需处理)")
            return 0

        # 只杀已经失败过的：没失败过的可能正在正常推进，不该动。
        targets = [r for r in before if str(r.get("latest_fail_reason") or "").strip()]
        skipped = len(before) - len(targets)
        if skipped:
            print(f"\n  跳过 {skipped} 条未失败的 mutation（可能正在正常执行）")
        if not targets:
            print("  没有已失败的 mutation，不执行 KILL")
            return 0

        print(f"\n--- KILL {len(targets)} 条 ---")
        killed = 0
        for r in targets:
            mid = str(r["mutation_id"])
            # mutation_id 来自系统表，形如 'mutation_123382.txt'；只允许安全字符，
            # 避免把意外内容拼进 SQL。
            if not all(ch.isalnum() or ch in "_.-" for ch in mid):
                print(f"  [跳过] mutation_id 含意外字符: {mid!r}")
                continue
            try:
                await client.command(
                    f"KILL MUTATION WHERE database = currentDatabase() "
                    f"AND table = '{TABLE}' AND mutation_id = '{mid}'"
                )
                print(f"  [OK] {mid}")
                killed += 1
            except Exception as exc:
                print(f"  [X] {mid}: {exc!r}")

        after = await client.query(
            f"""
            SELECT count() AS n FROM system.mutations
            WHERE database = currentDatabase() AND table = '{TABLE}' AND NOT is_done
            """
        )
        remaining = int(after[0]["n"]) if after else -1
        print(f"\n--- 结果：KILL {killed} 条，剩余未完成 {remaining} 条 ---")

        usage = await client.query(
            f"""
            SELECT sum(rows) AS rows, sum(bytes_on_disk) AS bytes, count() AS parts
            FROM system.parts
            WHERE active AND table = '{TABLE}' AND database = currentDatabase()
            """
        )
        inactive = await client.query(
            f"""
            SELECT count() AS n, sum(bytes_on_disk) AS bytes
            FROM system.parts
            WHERE active = 0 AND table = '{TABLE}' AND database = currentDatabase()
            """
        )
        disks = await client.query(
            "SELECT name, formatReadableSize(total_space) AS total, "
            "formatReadableSize(free_space) AS free FROM system.disks"
        )

        def size(n) -> str:
            n = int(n or 0)
            return f"{n / 1024 ** 3:.2f} GB" if n >= 1024 ** 3 else f"{n / 1024 ** 2:.1f} MB"

        if usage:
            u = usage[0]
            print(f"  active: rows={u['rows']} parts={u['parts']} disk={size(u['bytes'])}")
        if inactive:
            i = inactive[0]
            print(f"  inactive(等后台回收): {i['n']} 个 part，{size(i['bytes'])}")
        for d in disks:
            print(f"  磁盘 {d['name']}: total={d['total']} free={d['free']}")
    finally:
        await client.close()
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
