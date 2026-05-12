"""执行 PostgreSQL 初始化 SQL。"""
import asyncio
from pathlib import Path

import asyncpg
from loguru import logger

from db import get_db_config


async def main():
    sql_file = Path(__file__).resolve().parent / "sql" / "init.sql"
    sql = sql_file.read_text(encoding="utf-8")
    conn = await asyncpg.connect(**get_db_config())
    try:
        await conn.execute(sql)
        logger.info(f"数据库初始化完成: {sql_file}")
    finally:
        await conn.close()


if __name__ == "__main__":
    asyncio.run(main())
