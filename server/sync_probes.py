"""同步探针：用极轻的查询判断「这份数据变没变」，替代无条件全量重载。

为什么单独一个模块：探针的 SQL 与表结构强绑定，集中在一处才好审、好改、好测。
每条探针只做两件事之一：
- 表级：``SELECT count(*), max(updated_at)`` —— 两个值一起比，**count 负责感知删除**
  （触发器只覆盖 UPDATE/INSERT，删掉的行不会打新时间戳）；
- 键级（app_config 里的各快照）：``SELECT updated_at WHERE key=$1``。

多表实体（渠道配置 = provider_configs + provider_accounts）用组合探针把各表 stamp
并成版本元组——版本可比性靠「同为元组、长度一致」保证。

失败语义（重要）：探针抛异常时**由调用方退化为全量重载**，绝不当成「没变化」。
宁可多跑一次全量，也不能因为探针写错让某个进程永远看不到配置变更。
"""
from __future__ import annotations

import asyncio

# 只允许白名单内的表被拼进 SQL（表名来自本仓库常量，非用户输入；白名单是第二道闸）。
_STAMP_TABLES = frozenset({
    "provider_configs",
    "model_groups",
    "provider_models",
    "api_keys",
    "provider_limit_policies",
    "tokenizer_vocabs",
})


async def table_stamp(table: str):
    """返回 ``(行数, 最新 updated_at)``；两值任一变化即视为「有变更」。

    count 是必需的：触发器不覆盖 DELETE，只比 max(updated_at) 会让「删了一行」永远
    发现不了（那正是对账最该兜住的情形之一）。
    """
    if table not in _STAMP_TABLES:
        raise ValueError(f"非法的同步表名: {table!r}")
    from db import PostgresClient

    if not PostgresClient.pool:
        raise RuntimeError("PostgreSQL 未初始化")
    async with PostgresClient.pool.acquire() as conn:
        row = await conn.fetchrow(
            f"SELECT count(*) AS n, max(updated_at) AS stamp FROM {table}"
        )
    if row is None:
        return (0, None)
    return (int(row['n']), row['stamp'])


async def config_key_stamp(key: str):
    """app_config 单键版本：返回该键的 updated_at（不存在则 None）。"""
    from db import PostgresClient

    if not PostgresClient.pool:
        raise RuntimeError("PostgreSQL 未初始化")
    async with PostgresClient.pool.acquire() as conn:
        value = await conn.fetchval(
            "SELECT updated_at FROM app_config WHERE key=$1", key
        )
    return value


def probe_for_table(table: str):
    """把表名包成无参探针（供 SyncEntity.probe 直接引用）。"""
    async def _probe():
        return await table_stamp(table)

    _probe.__name__ = f"probe:{table}"
    return _probe


def probe_for_provider_config():
    """渠道配置实体的探针：provider_configs + provider_accounts 两表合并。

    账号窄写（upsert/delete_provider_account）不碰 provider_configs.updated_at，
    单表探针感知不到「只改账号」的变更——丢 EVENT_ACCOUNT 的实例只能等 900s
    强制全量兜底。探针把账号表的 (count, max(updated_at)) 并进版本元组，
    任一表变化即判「有变更」。
    """
    async def _probe():
        return await asyncio.gather(
            table_stamp("provider_configs"),
            table_stamp("provider_accounts"),
        )

    _probe.__name__ = "probe:provider_config(+accounts)"
    return _probe


def probe_for_config_key(key: str):
    """把 app_config 键名包成无参探针。"""
    async def _probe():
        return await config_key_stamp(key)

    _probe.__name__ = f"probe:app_config:{key}"
    return _probe


__all__ = [
    "table_stamp",
    "config_key_stamp",
    "probe_for_table",
    "probe_for_provider_config",
    "probe_for_config_key",
]
