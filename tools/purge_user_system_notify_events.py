"""清理用户侧系统类事件配置行（一次性迁移，可重复执行）。

背景（通知配置面按分组拆分，2026-11）：
个人通知（设置页「用户」分组 →「通知中心」）只配置个人事件（task.* / node.online /
ios.*）；系统类事件（account.* / channel.* / model.* / ddns.* / api_key.* / release.* /
marketplace.* / security.* / system.*）统一归运维分组的「系统通知」。

事件目录（NOTIFY_EVENT_TYPES.owner_scope）已经收窄，用户端不再提供这些类型的
"新建"入口；但拆分之前已建在用户名下的历史事件配置行还在 mc_notify_events 里，
用户侧列表照样会显示它们。本脚本把它们物理删掉（连同 mc_notify_event_channels 的
绑定和 mc_notify_event_states 的计数状态），让用户侧只剩个人事件。

只动 owner_type='user' 的行；team / platform 的事件一行不碰。

用法（仓库根目录；DSN 走 .env 的 POSTGRES_* 或 PG_DSN 环境变量）：

    python tools/purge_user_system_notify_events.py            # 只列出将删内容（dry-run）
    python tools/purge_user_system_notify_events.py --apply    # 实际执行
"""
from __future__ import annotations

import argparse
import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# 与 notify_service.NOTIFY_EVENT_TYPES 里 owner_scope='user' 的事件互为补集：
# 用户侧合法事件是 task.* / node.online / ios.*，其余前缀一律是系统类。
USER_EVENT_PREFIXES = ("task.", "node.", "ios.")


def _env_dsn() -> str:
    """从 .env / 环境变量拼 DSN（.env 在仓库根，KEY=VALUE 逐行）。"""
    env_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env")
    if os.path.exists(env_path):
        with open(env_path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, _, v = line.partition("=")
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
    if os.getenv("PG_DSN"):
        return os.environ["PG_DSN"]
    host = os.getenv("POSTGRES_HOST", "127.0.0.1")
    port = os.getenv("POSTGRES_PORT", "15432")
    user = os.getenv("POSTGRES_USER", "docmost")
    pw = os.getenv("POSTGRES_PASSWORD", "123456")
    db = os.getenv("POSTGRES_DATABASE", "model-api")
    return f"postgresql://{user}:{pw}@{host}:{port}/{db}"


def _is_user_event(event_type: str | None) -> bool:
    return any((event_type or "").startswith(p) for p in USER_EVENT_PREFIXES)


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="实际删除（缺省 dry-run 只列出）")
    parser.add_argument("--dsn", default="", help="覆盖 DSN（缺省读 .env）")
    args = parser.parse_args()

    import asyncpg

    dsn = args.dsn or _env_dsn()
    conn = await asyncpg.connect(dsn, timeout=30)
    try:
        rows = await conn.fetch(
            "SELECT id, event_type, name FROM mc_notify_events "
            "WHERE owner_type = 'user' ORDER BY created_at"
        )
        targets = [r for r in rows if not _is_user_event(r["event_type"])]
        print(f"用户名下事件配置共 {len(rows)} 行，其中系统类 {len(targets)} 行：")
        for r in targets:
            print(f"  - {r['event_type']:<32} {r['name']}  ({r['id']})")
        if not targets:
            print("没有需要清理的行。")
            return 0
        if not args.apply:
            print("\ndry-run：未做改动。加 --apply 执行删除。")
            return 0

        ids = [r["id"] for r in targets]
        async with conn.transaction():
            # 先删依赖（绑定/计数状态），再删事件行本身。
            bindings = await conn.execute(
                "DELETE FROM mc_notify_event_channels WHERE event_id = ANY($1::uuid[])", ids
            )
            states = await conn.execute(
                "DELETE FROM mc_notify_event_states WHERE event_id = ANY($1::uuid[])", ids
            )
            deleted = await conn.execute(
                "DELETE FROM mc_notify_events WHERE id = ANY($1::uuid[])", ids
            )
        print(f"\n已删除事件 {deleted} / 绑定 {bindings} / 计数状态 {states}。")
        return 0
    finally:
        await conn.close()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))