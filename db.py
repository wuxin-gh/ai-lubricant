"""PostgreSQL 后端：配置、请求日志和看板数据。"""
import json
import os
import time
from datetime import datetime, timezone
from typing import Any

import asyncpg
from loguru import logger


DEFAULT_DB_CONFIG = {
    "host": "127.0.0.1",
    "port": 15432,
    "user": "docmost",
    "password": "123456",
    "database": "model-api",
}


def get_db_config() -> dict:
    try:
        import config
        file_cfg = config.Config._load().get("postgres", {})
    except Exception:
        file_cfg = {}

    return {
        "host": os.getenv("POSTGRES_HOST", file_cfg.get("host", DEFAULT_DB_CONFIG["host"])),
        "port": int(os.getenv("POSTGRES_PORT", file_cfg.get("port", DEFAULT_DB_CONFIG["port"]))),
        "user": os.getenv("POSTGRES_USER", file_cfg.get("user", DEFAULT_DB_CONFIG["user"])),
        "password": os.getenv("POSTGRES_PASSWORD", file_cfg.get("password", DEFAULT_DB_CONFIG["password"])),
        "database": os.getenv("POSTGRES_DATABASE", os.getenv("POSTGRES_DB", file_cfg.get("database", "postgres"))),
    }


class PostgresClient:
    pool: asyncpg.Pool | None = None

    @classmethod
    async def init(cls):
        if cls.pool:
            return
        cls.pool = await asyncpg.create_pool(**get_db_config(), min_size=1, max_size=10)
        await cls.create_tables()
        logger.info("postgres 连接成功")

    @classmethod
    async def close(cls):
        if cls.pool:
            await cls.pool.close()
            cls.pool = None

    @classmethod
    async def create_tables(cls):
        async with cls.pool.acquire() as conn:
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS app_config (
                    key TEXT PRIMARY KEY,
                    data JSONB NOT NULL,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
                )
            """)
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS request_logs (
                    id BIGSERIAL PRIMARY KEY,
                    request_id TEXT NOT NULL,
                    parent_request_id TEXT,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                    api_key TEXT,
                    api_key_name TEXT,
                    provider_name TEXT,
                    account_username TEXT,
                    model TEXT,
                    endpoint TEXT,
                    success BOOLEAN NOT NULL DEFAULT false,
                    status TEXT,
                    stream BOOLEAN NOT NULL DEFAULT false,
                    duration_ms INTEGER NOT NULL DEFAULT 0,
                    first_token_ms INTEGER,
                    prompt_tokens INTEGER NOT NULL DEFAULT 0,
                    completion_tokens INTEGER NOT NULL DEFAULT 0,
                    total_tokens INTEGER NOT NULL DEFAULT 0,
                    cached_tokens INTEGER NOT NULL DEFAULT 0,
                    retry_path JSONB NOT NULL DEFAULT '[]'::jsonb,
                    request_body JSONB,
                    response_body JSONB,
                    error TEXT
                )
            """)
            await conn.execute("CREATE INDEX IF NOT EXISTS idx_request_logs_created_at ON request_logs(created_at DESC)")
            await conn.execute("ALTER TABLE request_logs ADD COLUMN IF NOT EXISTS cached_tokens INTEGER NOT NULL DEFAULT 0")
            await conn.execute("ALTER TABLE request_logs ADD COLUMN IF NOT EXISTS parent_request_id TEXT")
            await conn.execute("CREATE INDEX IF NOT EXISTS idx_request_logs_provider ON request_logs(provider_name)")
            await conn.execute("CREATE INDEX IF NOT EXISTS idx_request_logs_model ON request_logs(model)")
            await conn.execute("CREATE INDEX IF NOT EXISTS idx_request_logs_success ON request_logs(success)")
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS api_keys (
                    id SERIAL PRIMARY KEY,
                    key TEXT UNIQUE NOT NULL,
                    name TEXT NOT NULL DEFAULT '',
                    rate_limit JSONB NOT NULL DEFAULT '{}'::jsonb,
                    disabled BOOLEAN NOT NULL DEFAULT false,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
                )
            """)
            await conn.execute("CREATE INDEX IF NOT EXISTS idx_api_keys_key ON api_keys(key)")
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS operation_logs (
                    id BIGSERIAL PRIMARY KEY,
                    operator TEXT,
                    action TEXT NOT NULL,
                    target_type TEXT,
                    target_name TEXT,
                    old_data JSONB,
                    new_data JSONB,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
                )
            """)
            await conn.execute("CREATE INDEX IF NOT EXISTS idx_operation_logs_created_at ON operation_logs(created_at DESC)")
            await conn.execute("CREATE INDEX IF NOT EXISTS idx_operation_logs_action ON operation_logs(action)")
            await conn.execute("CREATE INDEX IF NOT EXISTS idx_operation_logs_target ON operation_logs(target_type, target_name)")

    @classmethod
    def _dumps(cls, data: Any) -> str:
        return json.dumps(data, ensure_ascii=False)

    @classmethod
    async def get_config(cls, key: str) -> dict | None:
        async with cls.pool.acquire() as conn:
            value = await conn.fetchval("SELECT data FROM app_config WHERE key=$1", key)
        if value is None:
            return None
        if isinstance(value, str):
            return json.loads(value)
        return dict(value)

    @classmethod
    async def set_config(cls, key: str, data: dict):
        async with cls.pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO app_config(key, data, updated_at)
                VALUES($1, $2::jsonb, now())
                ON CONFLICT(key) DO UPDATE SET data=EXCLUDED.data, updated_at=now()
                """,
                key,
                cls._dumps(data),
            )

    @classmethod
    async def list_provider_configs(cls) -> dict[str, dict]:
        async with cls.pool.acquire() as conn:
            rows = await conn.fetch("SELECT key, data FROM app_config WHERE key LIKE 'provider:%' ORDER BY key")
        providers = {}
        for row in rows:
            data = row["data"]
            providers[row["key"].split(":", 1)[1]] = json.loads(data) if isinstance(data, str) else dict(data)
        return providers

    @classmethod
    async def insert_request_log(cls, data: dict):
        if not cls.pool:
            return
        created_at = data.get("created_at")
        if isinstance(created_at, (int, float)):
            created_at = datetime.fromtimestamp(created_at, timezone.utc)
        elif created_at is None:
            created_at = datetime.now(timezone.utc)
        async with cls.pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO request_logs(
                    request_id, parent_request_id, created_at, api_key, api_key_name, provider_name, account_username,
                    model, endpoint, success, status, stream, duration_ms, first_token_ms,
                    prompt_tokens, completion_tokens, total_tokens, cached_tokens, retry_path, request_body, response_body, error
                ) VALUES(
                    $1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16,$17,$18,$19::jsonb,$20::jsonb,$21::jsonb,$22
                )
                """,
                data.get("request_id"), data.get("parent_request_id"), created_at, data.get("api_key"), data.get("api_key_name"),
                data.get("provider_name"), data.get("account_username"), data.get("model"), data.get("endpoint"),
                bool(data.get("success")), data.get("status"), bool(data.get("stream")), int(data.get("duration_ms") or 0),
                data.get("first_token_ms"), int(data.get("prompt_tokens") or 0), int(data.get("completion_tokens") or 0),
                int(data.get("total_tokens") or 0), int(data.get("cached_tokens") or 0), cls._dumps(data.get("retry_path") or []),
                cls._dumps(data.get("request_body")) if data.get("request_body") is not None else None,
                cls._dumps(data.get("response_body")) if data.get("response_body") is not None else None,
                data.get("error"),
            )

    @classmethod
    async def query_request_logs(cls, filters: dict, limit: int = 100, offset: int = 0) -> dict:
        where = []
        args = []
        def add(cond, val):
            args.append(val)
            where.append(cond.format(len(args)))

        if filters.get("provider_name"):
            add("provider_name=${}", filters["provider_name"])
        if filters.get("account_username"):
            add("account_username=${}", filters["account_username"])
        if filters.get("api_key_name"):
            add("api_key_name=${}", filters["api_key_name"])
        if filters.get("model"):
            add("model=${}", filters["model"])
        if filters.get("success") is not None:
            add("success=${}", filters["success"])
        if filters.get("stream") is not None:
            add("stream=${}", filters["stream"])
        if filters.get("start_time"):
            add("created_at >= to_timestamp(${})", filters["start_time"])
        if filters.get("end_time"):
            add("created_at <= to_timestamp(${})", filters["end_time"])

        where_sql = " WHERE " + " AND ".join(where) if where else ""
        count_args = args.copy()
        args.extend([limit, offset])
        async with cls.pool.acquire() as conn:
            total = await conn.fetchval(f"SELECT count(*) FROM request_logs {where_sql}", *count_args)
            rows = await conn.fetch(
                f"""
                SELECT id, request_id, extract(epoch from created_at) AS time, api_key_name, provider_name,
                       account_username, model, endpoint, success, status, stream, duration_ms, first_token_ms,
                       prompt_tokens, completion_tokens, total_tokens, cached_tokens, retry_path, error
                FROM request_logs
                {where_sql}
                ORDER BY created_at DESC
                LIMIT ${len(args)-1} OFFSET ${len(args)}
                """,
                *args,
            )
        return {"total": total, "rows": [dict(r) for r in rows]}

    @classmethod
    async def get_request_log_detail(cls, log_id: int) -> dict | None:
        async with cls.pool.acquire() as conn:
            row = await conn.fetchrow("SELECT *, extract(epoch from created_at) AS time FROM request_logs WHERE id=$1", log_id)
        return dict(row) if row else None

    @classmethod
    async def dashboard_stats(cls, filters: dict) -> dict:
        where = []
        args = []
        def add(cond, val):
            args.append(val)
            where.append(cond.format(len(args)))
        if filters.get("start_time"):
            add("created_at >= to_timestamp(${})", filters["start_time"])
        if filters.get("end_time"):
            add("created_at <= to_timestamp(${})", filters["end_time"])
        if filters.get("provider_name"):
            add("provider_name=${}", filters["provider_name"])
        if filters.get("account_username"):
            add("account_username=${}", filters["account_username"])
        if filters.get("api_key_name"):
            add("api_key_name=${}", filters["api_key_name"])
        if filters.get("model"):
            add("model=${}", filters["model"])
        where_sql = " WHERE " + " AND ".join(where) if where else ""
        async with cls.pool.acquire() as conn:
            summary = await conn.fetchrow(f"""
                SELECT count(*) AS requests,
                       coalesce(sum(total_tokens),0) AS total_tokens,
                       coalesce(sum(cached_tokens),0) AS cached_tokens,
                       coalesce(avg(duration_ms),0) AS avg_duration_ms,
                       coalesce(sum(prompt_tokens),0) AS prompt_tokens,
                       coalesce(sum(completion_tokens),0) AS completion_tokens
                FROM request_logs {where_sql}
            """, *args)
            by_provider = await conn.fetch(f"""
                SELECT coalesce(provider_name,'unknown') AS name, count(*) AS requests, coalesce(sum(total_tokens),0) AS tokens
                FROM request_logs {where_sql} GROUP BY coalesce(provider_name,'unknown') ORDER BY requests DESC LIMIT 20
            """, *args)
            by_model = await conn.fetch(f"""
                SELECT coalesce(model,'unknown') AS name, count(*) AS requests, coalesce(sum(total_tokens),0) AS tokens
                FROM request_logs {where_sql} GROUP BY coalesce(model,'unknown') ORDER BY requests DESC LIMIT 20
            """, *args)
        span_minutes = max(1, ((filters.get("end_time") or time.time()) - (filters.get("start_time") or (time.time() - 3600))) / 60)
        requests = int(summary["requests"] or 0)
        total_tokens = int(summary["total_tokens"] or 0)
        return {
            "summary": {
                "requests": requests,
                "total_tokens": total_tokens,
                "prompt_tokens": int(summary["prompt_tokens"] or 0),
                "completion_tokens": int(summary["completion_tokens"] or 0),
                "cached_tokens": int(summary["cached_tokens"] or 0),
                "avg_duration_ms": float(summary["avg_duration_ms"] or 0),
                "avg_prm": requests / span_minutes,
                "avg_tpm": total_tokens / span_minutes,
            },
            "by_provider": [dict(r) for r in by_provider],
            "by_model": [dict(r) for r in by_model],
        }

    # ==================== API Keys ====================
    @classmethod
    async def list_api_keys(cls) -> list[dict]:
        async with cls.pool.acquire() as conn:
            rows = await conn.fetch("SELECT id, key, name, rate_limit, disabled, extract(epoch from created_at) AS created_at FROM api_keys ORDER BY id")
        return [dict(r) for r in rows]

    @classmethod
    async def get_api_key_by_key(cls, key: str) -> dict | None:
        async with cls.pool.acquire() as conn:
            row = await conn.fetchrow("SELECT id, key, name, rate_limit, disabled FROM api_keys WHERE key=$1", key)
        return dict(row) if row else None

    @classmethod
    async def add_api_key(cls, data: dict) -> dict:
        async with cls.pool.acquire() as conn:
            row = await conn.fetchrow(
                "INSERT INTO api_keys(key, name, rate_limit) VALUES($1, $2, $3::jsonb) RETURNING id, key, name, rate_limit, disabled",
                data["key"], data.get("name", ""), cls._dumps(data.get("rate_limit", {})),
            )
        return dict(row)

    @classmethod
    async def update_api_key(cls, key_id: int, data: dict) -> dict | None:
        async with cls.pool.acquire() as conn:
            row = await conn.fetchrow(
                "UPDATE api_keys SET name=$1, rate_limit=$2::jsonb WHERE id=$3 RETURNING id, key, name, rate_limit, disabled",
                data.get("name", ""), cls._dumps(data.get("rate_limit", {})), key_id,
            )
        return dict(row) if row else None

    @classmethod
    async def delete_api_key(cls, key_id: int) -> bool:
        async with cls.pool.acquire() as conn:
            result = await conn.execute("DELETE FROM api_keys WHERE id=$1", key_id)
        return int(result.split()[-1]) > 0

    @classmethod
    async def toggle_api_key_disabled(cls, key_id: int, disabled: bool) -> dict | None:
        async with cls.pool.acquire() as conn:
            row = await conn.fetchrow(
                "UPDATE api_keys SET disabled=$1 WHERE id=$2 RETURNING id, key, name, rate_limit, disabled",
                disabled, key_id,
            )
        return dict(row) if row else None

    # ==================== Operation Logs ====================
    @classmethod
    async def insert_operation_log(cls, operator: str, action: str, target_type: str = None, target_name: str = None, old_data: dict = None, new_data: dict = None):
        if not cls.pool:
            return
        async with cls.pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO operation_logs(operator, action, target_type, target_name, old_data, new_data) VALUES($1, $2, $3, $4, $5::jsonb, $6::jsonb)",
                operator, action, target_type, target_name,
                cls._dumps(old_data or {}), cls._dumps(new_data or {}),
            )

    # ==================== Data Cleanup ====================
    @classmethod
    async def clean_response_bodies(cls, keep_hours: int = 24):
        """将超过 keep_hours 小时的 response_body 置为 NULL（保留元数据）"""
        if not cls.pool:
            return
        async with cls.pool.acquire() as conn:
            result = await conn.execute(
                "UPDATE request_logs SET response_body = NULL WHERE created_at < now() - make_interval(hours => $1) AND response_body IS NOT NULL",
                keep_hours,
            )
            logger.info(f"清理 response_body: {result}")

    @classmethod
    async def delete_old_logs(cls, keep_days: int = 7):
        """删除超过 keep_days 天且没有 error 的整行记录"""
        if not cls.pool:
            return
        async with cls.pool.acquire() as conn:
            result = await conn.execute(
                "DELETE FROM request_logs WHERE created_at < now() - make_interval(days => $1) AND error IS NULL",
                keep_days,
            )
            logger.info(f"删除旧日志: {result}")

    @classmethod
    async def cleanup_request_logs(cls, keep_hours: int = 24, keep_days: int = 7):
        """组合清理：置空旧 response_body + 删除旧无错记录"""
        await cls.clean_response_bodies(keep_hours)
        await cls.delete_old_logs(keep_days)
