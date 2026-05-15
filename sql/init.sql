-- 创建数据库（首次执行时需要取消注释）

CREATE TABLE IF NOT EXISTS app_config (
    key TEXT PRIMARY KEY,
    data JSONB NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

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
    retry_path JSONB NOT NULL DEFAULT '[]'::jsonb,
    request_body JSONB,
    response_body JSONB,
    error TEXT
);

CREATE INDEX IF NOT EXISTS idx_request_logs_created_at
    ON request_logs(created_at DESC);

CREATE INDEX IF NOT EXISTS idx_request_logs_provider
    ON request_logs(provider_name);

CREATE INDEX IF NOT EXISTS idx_request_logs_model
    ON request_logs(model);

CREATE INDEX IF NOT EXISTS idx_request_logs_success
    ON request_logs(success);

CREATE TABLE IF NOT EXISTS api_keys (
    id SERIAL PRIMARY KEY,
    key TEXT UNIQUE NOT NULL,
    name TEXT NOT NULL DEFAULT '',
    rate_limit JSONB NOT NULL DEFAULT '{}'::jsonb,
    disabled BOOLEAN NOT NULL DEFAULT false,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_api_keys_key ON api_keys(key);

CREATE TABLE IF NOT EXISTS operation_logs (
    id BIGSERIAL PRIMARY KEY,
    operator TEXT,
    action TEXT NOT NULL,
    target_type TEXT,
    target_name TEXT,
    old_data JSONB,
    new_data JSONB,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_operation_logs_created_at ON operation_logs(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_operation_logs_action ON operation_logs(action);
CREATE INDEX IF NOT EXISTS idx_operation_logs_target ON operation_logs(target_type, target_name);
