"""PostgreSQL 后端：配置、请求日志和看板数据。"""
import json
import secrets
import os
import time
from datetime import datetime, timezone, timedelta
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
        await cls.migrate_provider_configs_from_app_config(delete_legacy=True)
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
                CREATE TABLE IF NOT EXISTS provider_configs (
                    name TEXT PRIMARY KEY,
                    enabled BOOLEAN NOT NULL DEFAULT true,
                    rate_limit JSONB NOT NULL DEFAULT '{}'::jsonb,
                    model_aliases JSONB NOT NULL DEFAULT '{}'::jsonb,
                    model_whitelist JSONB NOT NULL DEFAULT '[]'::jsonb,
                    config JSONB NOT NULL DEFAULT '{}'::jsonb,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
                )
            """)
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS provider_accounts (
                    id BIGSERIAL PRIMARY KEY,
                    provider_name TEXT NOT NULL REFERENCES provider_configs(name) ON DELETE CASCADE,
                    username TEXT NOT NULL,
                    switch BOOLEAN NOT NULL DEFAULT true,
                    priority INTEGER NOT NULL DEFAULT 0,
                    weight INTEGER NOT NULL DEFAULT 1,
                    account JSONB NOT NULL DEFAULT '{}'::jsonb,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                    UNIQUE(provider_name, username)
                )
            """)
            await conn.execute("CREATE INDEX IF NOT EXISTS idx_provider_accounts_provider ON provider_accounts(provider_name)")
            await conn.execute("CREATE INDEX IF NOT EXISTS idx_provider_accounts_username ON provider_accounts(username)")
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
                    router_request_body JSONB,
                    router_response_body JSONB,
                    response_body JSONB,
                    request_headers JSONB,
                    response_headers JSONB,
                    error TEXT
                )
            """)
            await conn.execute("CREATE INDEX IF NOT EXISTS idx_request_logs_created_at ON request_logs(created_at DESC)")
            await conn.execute("ALTER TABLE request_logs ADD COLUMN IF NOT EXISTS cached_tokens INTEGER NOT NULL DEFAULT 0")
            await conn.execute("ALTER TABLE request_logs ADD COLUMN IF NOT EXISTS parent_request_id TEXT")
            await conn.execute("ALTER TABLE request_logs ADD COLUMN IF NOT EXISTS request_headers JSONB")
            await conn.execute("ALTER TABLE request_logs ADD COLUMN IF NOT EXISTS response_headers JSONB")
            await conn.execute("ALTER TABLE request_logs ADD COLUMN IF NOT EXISTS router_request_body JSONB")
            await conn.execute("ALTER TABLE request_logs ADD COLUMN IF NOT EXISTS router_response_body JSONB")
            await conn.execute("CREATE INDEX IF NOT EXISTS idx_request_logs_provider ON request_logs(provider_name)")
            await conn.execute("CREATE INDEX IF NOT EXISTS idx_request_logs_account ON request_logs(account_username)")
            await conn.execute("CREATE INDEX IF NOT EXISTS idx_request_logs_api_key ON request_logs(api_key)")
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
    async def delete_config(cls, key: str):
        async with cls.pool.acquire() as conn:
            await conn.execute("DELETE FROM app_config WHERE key=$1", key)

    @classmethod
    def _provider_base(cls, data: dict) -> dict:
        return {k: v for k, v in data.items() if k != "accounts"}

    @classmethod
    def _merge_provider(cls, base: dict, accounts: list[dict]) -> dict:
        data = dict(base)
        data["accounts"] = accounts
        return data

    @classmethod
    async def migrate_provider_configs_from_app_config(cls, delete_legacy: bool = False) -> int:
        async with cls.pool.acquire() as conn:
            legacy_rows = await conn.fetch("SELECT key, data FROM app_config WHERE key LIKE 'provider:%' ORDER BY key")
            migrated = 0
            for row in legacy_rows:
                name = row["key"].split(":", 1)[1]
                data = row["data"]
                if isinstance(data, str):
                    data = json.loads(data)
                else:
                    data = dict(data)
                await cls._set_provider_config_conn(conn, name, data, delete_legacy=delete_legacy)
                migrated += 1
        if migrated:
            logger.info(f"已迁移 {migrated} 个旧 provider 配置到新表")
        return migrated

    @classmethod
    async def get_provider_config(cls, name: str) -> dict | None:
        async with cls.pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                SELECT enabled, rate_limit, model_aliases, model_whitelist, config
                FROM provider_configs WHERE name=$1
                """,
                name,
            )
            if row is None:
                legacy = await conn.fetchval("SELECT data FROM app_config WHERE key=$1", f"provider:{name}")
                if legacy is None:
                    return None
                data = json.loads(legacy) if isinstance(legacy, str) else dict(legacy)
                await cls._set_provider_config_conn(conn, name, data, delete_legacy=True)
                return data
            accounts = await cls._fetch_provider_accounts(conn, name)
        base = json.loads(row["config"]) if isinstance(row["config"], str) else dict(row["config"])
        base.update({
            "enabled": row["enabled"],
            "rate_limit": json.loads(row["rate_limit"]) if isinstance(row["rate_limit"], str) else dict(row["rate_limit"]),
            "model_aliases": json.loads(row["model_aliases"]) if isinstance(row["model_aliases"], str) else dict(row["model_aliases"]),
            "model_whitelist": json.loads(row["model_whitelist"]) if isinstance(row["model_whitelist"], str) else list(row["model_whitelist"]),
        })
        return cls._merge_provider(base, accounts)

    @classmethod
    async def set_provider_config(cls, name: str, data: dict):
        async with cls.pool.acquire() as conn:
            await cls._set_provider_config_conn(conn, name, data, delete_legacy=True)

    @classmethod
    async def _set_provider_config_conn(cls, conn, name: str, data: dict, delete_legacy: bool = False):
        base = cls._provider_base(data)
        config = {k: v for k, v in base.items() if k not in ("enabled", "rate_limit", "model_aliases", "model_whitelist")}
        async with conn.transaction():
            await conn.execute(
                """
                INSERT INTO provider_configs(name, enabled, rate_limit, model_aliases, model_whitelist, config, updated_at)
                VALUES($1, $2, $3::jsonb, $4::jsonb, $5::jsonb, $6::jsonb, now())
                ON CONFLICT(name) DO UPDATE SET
                    enabled=EXCLUDED.enabled,
                    rate_limit=EXCLUDED.rate_limit,
                    model_aliases=EXCLUDED.model_aliases,
                    model_whitelist=EXCLUDED.model_whitelist,
                    config=EXCLUDED.config,
                    updated_at=now()
                """,
                name,
                bool(base.get("enabled", True)),
                cls._dumps(base.get("rate_limit", {})),
                cls._dumps(base.get("model_aliases", {})),
                cls._dumps(base.get("model_whitelist", [])),
                cls._dumps(config),
            )
            await conn.execute("DELETE FROM provider_accounts WHERE provider_name=$1", name)
            for acc in data.get("accounts", []) or []:
                username = str(acc.get("username") or "").strip()
                if not username:
                    continue
                account_extra = {k: v for k, v in acc.items() if k not in ("username", "switch", "priority", "weight")}
                await conn.execute(
                    """
                    INSERT INTO provider_accounts(provider_name, username, switch, priority, weight, account, updated_at)
                    VALUES($1, $2, $3, $4, $5, $6::jsonb, now())
                    ON CONFLICT(provider_name, username) DO UPDATE SET
                        switch=EXCLUDED.switch,
                        priority=EXCLUDED.priority,
                        weight=EXCLUDED.weight,
                        account=EXCLUDED.account,
                        updated_at=now()
                    """,
                    name,
                    username,
                    bool(acc.get("switch", True)),
                    int(acc.get("priority") or 0),
                    int(acc.get("weight") or 1),
                    cls._dumps(account_extra),
                )
            if delete_legacy:
                await conn.execute("DELETE FROM app_config WHERE key=$1", f"provider:{name}")

    @classmethod
    async def delete_provider_config(cls, name: str):
        async with cls.pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute("DELETE FROM provider_configs WHERE name=$1", name)
                await conn.execute("DELETE FROM app_config WHERE key=$1", f"provider:{name}")

    @classmethod
    async def _fetch_provider_accounts(cls, conn, name: str) -> list[dict]:
        rows = await conn.fetch(
            """
            SELECT username, switch, priority, weight, account
            FROM provider_accounts
            WHERE provider_name=$1
            ORDER BY id
            """,
            name,
        )
        accounts = []
        for row in rows:
            account = json.loads(row["account"]) if isinstance(row["account"], str) else dict(row["account"])
            account.update({
                "username": row["username"],
                "switch": row["switch"],
                "priority": row["priority"],
                "weight": row["weight"],
            })
            accounts.append(account)
        return accounts

    @classmethod
    async def list_provider_configs(cls) -> dict[str, dict]:
        async with cls.pool.acquire() as conn:
            legacy_rows = await conn.fetch("SELECT key, data FROM app_config WHERE key LIKE 'provider:%' ORDER BY key")
            for row in legacy_rows:
                name = row["key"].split(":", 1)[1]
                exists = await conn.fetchval("SELECT 1 FROM provider_configs WHERE name=$1", name)
                if exists:
                    continue
                data = row["data"]
                await cls._set_provider_config_conn(conn, name, json.loads(data) if isinstance(data, str) else dict(data), delete_legacy=True)

            rows = await conn.fetch(
                """
                SELECT name, enabled, rate_limit, model_aliases, model_whitelist, config
                FROM provider_configs
                ORDER BY name
                """
            )
            providers = {}
            for row in rows:
                base = json.loads(row["config"]) if isinstance(row["config"], str) else dict(row["config"])
                base.update({
                    "enabled": row["enabled"],
                    "rate_limit": json.loads(row["rate_limit"]) if isinstance(row["rate_limit"], str) else dict(row["rate_limit"]),
                    "model_aliases": json.loads(row["model_aliases"]) if isinstance(row["model_aliases"], str) else dict(row["model_aliases"]),
                    "model_whitelist": json.loads(row["model_whitelist"]) if isinstance(row["model_whitelist"], str) else list(row["model_whitelist"]),
                })
                providers[row["name"]] = cls._merge_provider(base, await cls._fetch_provider_accounts(conn, row["name"]))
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
                    prompt_tokens, completion_tokens, total_tokens, cached_tokens, retry_path,
                    request_body, router_request_body, router_response_body, response_body,
                    request_headers, response_headers, error
                ) VALUES(
                    $1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16,$17,$18,$19::jsonb,$20::jsonb,$21::jsonb,$22::jsonb,$23::jsonb,$24::jsonb,$25::jsonb,$26
                )
                """,
                data.get("request_id"), data.get("parent_request_id"), created_at, data.get("api_key"), data.get("api_key_name"),
                data.get("provider_name"), data.get("account_username"), data.get("model"), data.get("endpoint"),
                bool(data.get("success")), data.get("status"), bool(data.get("stream")), int(data.get("duration_ms") or 0),
                data.get("first_token_ms"), int(data.get("prompt_tokens") or 0), int(data.get("completion_tokens") or 0),
                int(data.get("total_tokens") or 0), int(data.get("cached_tokens") or 0), cls._dumps(data.get("retry_path") or []),
                cls._dumps(data.get("request_body")) if data.get("request_body") is not None else None,
                cls._dumps(data.get("router_request_body")) if data.get("router_request_body") is not None else None,
                cls._dumps(data.get("router_response_body")) if data.get("router_response_body") is not None else None,
                cls._dumps(data.get("response_body")) if data.get("response_body") is not None else None,
                cls._dumps(data.get("request_headers")) if data.get("request_headers") is not None else None,
                cls._dumps(data.get("response_headers")) if data.get("response_headers") is not None else None,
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
                SELECT id, request_id, extract(epoch from created_at)::float AS time, api_key_name, provider_name,
                       account_username, model, endpoint, success, status, stream, duration_ms, first_token_ms,
                       prompt_tokens, completion_tokens, total_tokens, cached_tokens, retry_path, error
                FROM request_logs
                {where_sql}
                ORDER BY created_at DESC
                LIMIT ${len(args)-1} OFFSET ${len(args)}
                """,
                *args,
            )
        result_rows = []
        for row in rows:
            item = dict(row)
            item["retry_path"] = cls._loads_json(item.get("retry_path"), [])
            result_rows.append(item)
        return {"total": total, "rows": result_rows}

    @staticmethod
    def _loads_json(value, default=None):
        if value is None:
            return default
        if isinstance(value, str):
            try:
                return json.loads(value)
            except json.JSONDecodeError:
                return default
        return value

    @classmethod
    async def get_request_log_detail(cls, log_id: int) -> dict | None:
        async with cls.pool.acquire() as conn:
            row = await conn.fetchrow("SELECT *, extract(epoch from created_at) AS time FROM request_logs WHERE id=$1", log_id)
        if not row:
            return None
        data = dict(row)
        data["retry_path"] = cls._loads_json(data.get("retry_path"), [])
        data["request_body"] = cls._loads_json(data.get("request_body"), {})
        data["router_request_body"] = cls._loads_json(data.get("router_request_body"), {})
        data["router_response_body"] = cls._loads_json(data.get("router_response_body"), {})
        data["response_body"] = cls._loads_json(data.get("response_body"), {})
        data["request_headers"] = cls._loads_json(data.get("request_headers"), {})
        data["response_headers"] = cls._loads_json(data.get("response_headers"), {})
        return data

    @classmethod
    async def dashboard_stats(cls, filters: dict) -> dict:
        grain = filters.get("grain") if filters.get("grain") in {"hour", "day", "week"} else "hour"
        where = []
        args = []

        def add(cond, val):
            if val is None or val == "":
                return
            args.append(val)
            where.append(cond.format(len(args)))

        start_time = filters.get("start_time") or filters.get("start")
        end_time = filters.get("end_time") or filters.get("end")
        add("created_at >= to_timestamp(${})", start_time)
        add("created_at <= to_timestamp(${})", end_time)
        add("provider_name=${}", filters.get("provider_name") or filters.get("provider"))
        add("account_username=${}", filters.get("account_username") or filters.get("account"))
        add("api_key_name=${}", filters.get("api_key_name") or filters.get("api_key"))
        add("model=${}", filters.get("model"))

        where_sql = " WHERE " + " AND ".join(where) if where else ""
        exception_where_sql = (where_sql + " AND " if where_sql else " WHERE ") + "(success=false OR error IS NOT NULL OR status NOT IN ('ok','success','200'))"
        bucket_expr = f"extract(epoch from date_trunc('{grain}', created_at))"

        def rows_to_series(rows, value_type=int):
            return [
                {
                    "bucket": float(r["bucket"] or 0),
                    "name": r["name"] or "unknown",
                    "value": value_type(r["value"] or 0),
                    **({"problem": r["problem"]} if "problem" in r and r["problem"] is not None else {}),
                }
                for r in rows
            ]

        async with cls.pool.acquire() as conn:
            summary = await conn.fetchrow(f"""
                SELECT count(*) AS requests,
                       coalesce(sum(total_tokens),0) AS total_tokens,
                       coalesce(sum(cached_tokens),0) AS cached_tokens,
                       coalesce(avg(duration_ms),0) AS avg_duration_ms,
                       coalesce(sum(prompt_tokens),0) AS prompt_tokens,
                       coalesce(sum(completion_tokens),0) AS completion_tokens,
                       coalesce(sum(CASE WHEN success=false OR error IS NOT NULL OR status NOT IN ('ok','success','200') THEN 1 ELSE 0 END),0) AS error_count,
                       coalesce(sum(greatest(jsonb_array_length(coalesce(retry_path, '[]'::jsonb)) - 1, 0)),0) AS retry_count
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
            provider_tokens = await conn.fetch(f"""
                SELECT {bucket_expr} AS bucket, coalesce(provider_name,'unknown') AS name, coalesce(sum(total_tokens),0) AS value
                FROM request_logs {where_sql}
                GROUP BY bucket, name ORDER BY bucket, name
            """, *args)
            provider_calls = await conn.fetch(f"""
                SELECT {bucket_expr} AS bucket, coalesce(provider_name,'unknown') AS name, count(*) AS value
                FROM request_logs {where_sql}
                GROUP BY bucket, name ORDER BY bucket, name
            """, *args)
            model_calls = await conn.fetch(f"""
                SELECT {bucket_expr} AS bucket, coalesce(model,'unknown') AS name, count(*) AS value
                FROM request_logs {where_sql}
                GROUP BY bucket, name ORDER BY bucket, name
            """, *args)
            model_tokens = await conn.fetch(f"""
                SELECT {bucket_expr} AS bucket, coalesce(model,'unknown') AS name, coalesce(sum(total_tokens),0) AS value
                FROM request_logs {where_sql}
                GROUP BY bucket, name ORDER BY bucket, name
            """, *args)
            exceptions = await conn.fetch(f"""
                SELECT {bucket_expr} AS bucket,
                       coalesce(provider_name,'unknown') AS name,
                       coalesce(nullif(error,''), nullif(status,''), 'unknown') AS problem,
                       count(*) AS value
                FROM request_logs {exception_where_sql}
                GROUP BY bucket, name, problem ORDER BY bucket, name, problem
            """, *args)
            provider_response = await conn.fetch(f"""
                SELECT {bucket_expr} AS bucket, coalesce(provider_name,'unknown') AS name, coalesce(avg(duration_ms),0) AS value
                FROM request_logs {where_sql}
                GROUP BY bucket, name ORDER BY bucket, name
            """, *args)
            model_response = await conn.fetch(f"""
                SELECT {bucket_expr} AS bucket, coalesce(model,'unknown') AS name, coalesce(avg(duration_ms),0) AS value
                FROM request_logs {where_sql}
                GROUP BY bucket, name ORDER BY bucket, name
            """, *args)

        end_for_span = end_time or time.time()
        start_for_span = start_time or (end_for_span - 3600)
        span_minutes = max(1, (end_for_span - start_for_span) / 60)
        requests = int(summary["requests"] or 0)
        total_tokens = int(summary["total_tokens"] or 0)
        series = {
            "provider_token_distribution": rows_to_series(provider_tokens),
            "provider_call_distribution": rows_to_series(provider_calls),
            "model_call_distribution": rows_to_series(model_calls),
            "model_token_distribution": rows_to_series(model_tokens),
            "exception_distribution": rows_to_series(exceptions),
            "provider_response_average": rows_to_series(provider_response, float),
            "model_response_average": rows_to_series(model_response, float),
        }
        return {
            "grain": grain,
            "summary": {
                "requests": requests,
                "total_tokens": total_tokens,
                "prompt_tokens": int(summary["prompt_tokens"] or 0),
                "completion_tokens": int(summary["completion_tokens"] or 0),
                "cached_tokens": int(summary["cached_tokens"] or 0),
                "avg_duration_ms": float(summary["avg_duration_ms"] or 0),
                "error_count": int(summary["error_count"] or 0),
                "retry_count": int(summary["retry_count"] or 0),
                "avg_prm": requests / span_minutes,
                "avg_tpm": total_tokens / span_minutes,
            },
            "by_provider": [dict(r) for r in by_provider],
            "by_model": [dict(r) for r in by_model],
            "series": series,
        }

    @classmethod
    async def billing_usage(cls, api_key: str) -> dict:
        async with cls.pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                SELECT count(*) AS requests,
                       coalesce(sum(total_tokens),0) AS total_tokens,
                       coalesce(sum(prompt_tokens),0) AS prompt_tokens,
                       coalesce(sum(completion_tokens),0) AS completion_tokens
                FROM request_logs
                WHERE api_key=$1 AND success=true
                """,
                api_key,
            )
        return {
            "total_tokens": int(row["total_tokens"] or 0),
            "prompt_tokens": int(row["prompt_tokens"] or 0),
            "completion_tokens": int(row["completion_tokens"] or 0),
            "requests": int(row["requests"] or 0),
        }

    @classmethod
    async def recent_logs(cls, limit: int = 50) -> list[dict]:
        async with cls.pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT extract(epoch from created_at) AS time, api_key, api_key_name, model, endpoint,
                       status, prompt_tokens, completion_tokens, total_tokens, duration_ms, error
                FROM request_logs
                ORDER BY created_at DESC
                LIMIT $1
                """,
                limit,
            )
        return [dict(r) for r in rows]

    @classmethod
    async def token_stats(cls) -> dict[str, dict]:
        async with cls.pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT coalesce(api_key_name, api_key, 'anonymous') AS key,
                       count(*) AS requests,
                       coalesce(sum(total_tokens),0) AS total_tokens,
                       coalesce(sum(prompt_tokens),0) AS prompt_tokens,
                       coalesce(sum(completion_tokens),0) AS completion_tokens
                FROM request_logs
                WHERE success=true
                GROUP BY coalesce(api_key_name, api_key, 'anonymous')
                ORDER BY requests DESC
                """
            )
        return {
            r["key"]: {
                "total_tokens": int(r["total_tokens"] or 0),
                "prompt_tokens": int(r["prompt_tokens"] or 0),
                "completion_tokens": int(r["completion_tokens"] or 0),
                "requests": int(r["requests"] or 0),
            }
            for r in rows
        }

    @classmethod
    async def account_daily_usage(cls, username: str, date: datetime | None = None) -> list[dict]:
        day = date or datetime.now(timezone.utc)
        start = day.replace(hour=0, minute=0, second=0, microsecond=0)
        end = start + timedelta(days=1)
        async with cls.pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT model, count(*) AS count
                FROM request_logs
                WHERE account_username=$1 AND success=true AND created_at >= $2 AND created_at < $3
                GROUP BY model
                ORDER BY model
                """,
                username,
                start,
                end,
            )
        return [{"model": r["model"], "count": int(r["count"] or 0)} for r in rows]

    # ==================== API Keys ====================
    @classmethod
    async def list_api_keys(cls) -> list[dict]:
        async with cls.pool.acquire() as conn:
            rows = await conn.fetch("SELECT id, key, name, rate_limit, disabled, extract(epoch from created_at) AS created_at FROM api_keys ORDER BY id")
        return [{**dict(r), "rate_limit": json.loads(r["rate_limit"]) if isinstance(r["rate_limit"], str) else dict(r["rate_limit"] or {})} for r in rows]

    @classmethod
    async def get_api_key_by_key(cls, key: str) -> dict | None:
        async with cls.pool.acquire() as conn:
            row = await conn.fetchrow("SELECT id, key, name, rate_limit, disabled FROM api_keys WHERE key=$1", key)
        return {**dict(row), "rate_limit": json.loads(row["rate_limit"]) if isinstance(row["rate_limit"], str) else dict(row["rate_limit"] or {})} if row else None

    @classmethod
    async def add_api_key(cls, data: dict) -> dict:
        async with cls.pool.acquire() as conn:
            row = await conn.fetchrow(
                "INSERT INTO api_keys(key, name, rate_limit) VALUES($1, $2, $3::jsonb) RETURNING id, key, name, rate_limit, disabled",
                f"sk-{secrets.token_urlsafe(32)}", data.get("name", ""), cls._dumps(data.get("rate_limit", {})),
            )
        return {**dict(row), "rate_limit": json.loads(row["rate_limit"]) if isinstance(row["rate_limit"], str) else dict(row["rate_limit"] or {})}

    @classmethod
    async def update_api_key(cls, key_id: int, data: dict) -> dict | None:
        async with cls.pool.acquire() as conn:
            row = await conn.fetchrow(
                "UPDATE api_keys SET name=$1, rate_limit=$2::jsonb WHERE id=$3 RETURNING id, key, name, rate_limit, disabled",
                data.get("name", ""), cls._dumps(data.get("rate_limit", {})), key_id,
            )
        return {**dict(row), "rate_limit": json.loads(row["rate_limit"]) if isinstance(row["rate_limit"], str) else dict(row["rate_limit"] or {})} if row else None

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
        return {**dict(row), "rate_limit": json.loads(row["rate_limit"]) if isinstance(row["rate_limit"], str) else dict(row["rate_limit"] or {})} if row else None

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
