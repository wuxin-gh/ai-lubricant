from fastapi import HTTPException

import main
from db import PostgresClient
from message_utils import openai_messages_to_responses_payload
from usage_utils import normalize_usage


def test_normalize_usage_keeps_cache_tokens_as_input_details():
    usage = normalize_usage({
        "input_tokens": 100,
        "output_tokens": 30,
        "input_tokens_details": {
            "cached_tokens": 40,
            "cache_creation_input_tokens": 10,
        },
    })

    assert usage == {
        "prompt_tokens": 100,
        "completion_tokens": 30,
        "total_tokens": 130,
        "cached_tokens": 40,
        "cache_creation_tokens": 10,
    }


def test_normalize_usage_prefers_upstream_total_over_prompt_plus_completion():
    usage = normalize_usage({
        "prompt_tokens": 100,
        "completion_tokens": 30,
        "total_tokens": 150,  # upstream total is the authoritative accounting field
    })
    assert usage["total_tokens"] == 150, "total should use upstream total when provided"


def test_normalize_usage_uses_upstream_total_as_fallback_when_prompt_completion_missing():
    usage = normalize_usage({
        "total_tokens": 200,
    })
    assert usage["total_tokens"] == 200, "should use upstream total when prompt/completion unavailable"


def test_normalize_usage_total_zero_when_all_missing():
    usage = normalize_usage({})
    assert usage["total_tokens"] == 0


def test_usage_normalization_keeps_cache_tokens_as_input_details():
    assert main._usage({
        "usage": {
            "input_tokens": 100,
            "output_tokens": 30,
            "input_tokens_details": {
                "cached_tokens": 40,
                "cache_creation_input_tokens": 10,
            },
        }
    }) == {
        "prompt_tokens": 100,
        "completion_tokens": 30,
        "total_tokens": 130,
        "cached_tokens": 40,
        "cache_creation_tokens": 10,
    }
    assert normalize_usage({"input_tokens": 10, "output_tokens": 5, "cache_read_input_tokens": 4}) == {
        "prompt_tokens": 10,
        "completion_tokens": 5,
        "total_tokens": 15,
        "cached_tokens": 4,
        "cache_creation_tokens": 0,
    }

def test_query_request_logs_lists_all_rows_not_filtered_by_parent_log_id():
    source = open("db.py", encoding="utf-8").read()
    body = source[source.index("async def query_request_logs"):source.index("    @classmethod", source.index("async def query_request_logs") + 1)]

    assert "parent_log_id IS NULL" not in body
    assert "parent_request_id" not in body
    assert "retry_path" not in body
    assert "jsonb_array_length" not in body


def test_request_logs_schema_uses_parent_log_id_not_parent_request_id():
    source = open("db.py", encoding="utf-8").read()
    create_start = source.index("CREATE TABLE IF NOT EXISTS request_logs")
    create_end = source.index(")\n            \"\"\"", create_start)
    create_body = source[create_start:create_end]

    assert "parent_log_id BIGINT REFERENCES request_logs(id)" in create_body
    assert "parent_request_id" not in create_body
    assert "retry_path" not in create_body

    assert "ALTER TABLE request_logs ADD COLUMN IF NOT EXISTS parent_log_id BIGINT REFERENCES request_logs(id)" in source
    assert "ALTER TABLE request_logs DROP COLUMN IF EXISTS parent_request_id" in source
    assert "ALTER TABLE request_logs DROP COLUMN IF EXISTS retry_path" in source


def test_insert_request_log_writes_parent_log_id_column():
    source = open("db.py", encoding="utf-8").read()
    body = source[source.index("async def insert_request_log"):source.index("    @classmethod", source.index("async def insert_request_log") + 1)]

    assert "parent_log_id" in body
    assert "parent_request_id" not in body
    assert "retry_path" not in body


def test_get_request_log_detail_loads_attempts_via_parent_log_id():
    source = open("db.py", encoding="utf-8").read()
    body = source[source.index("async def get_request_log_detail"):source.index("    @classmethod\n    async def dashboard_stats", source.index("async def get_request_log_detail"))]

    assert "parent_log_id = $1" in body
    assert "parent_request_id" not in body
    assert "WHERE request_id = ANY" not in body
    assert "retry_path" not in body
    assert "attempts" in body


def test_dashboard_stats_and_billing_use_parent_log_id_filter():
    db_source = open("db.py", encoding="utf-8").read()
    for method in ("dashboard_stats", "billing_usage", "recent_logs", "total_successful_request_count", "token_stats", "account_daily_usage"):
        start = db_source.index(f"async def {method}")
        end = db_source.index("    @classmethod", start + 1)
        body = db_source[start:end]
        assert "parent_log_id" in body, f"{method} should reference parent_log_id"
        assert "parent_request_id" not in body
        assert "retry_path" not in body


def test_main_does_not_insert_separate_main_row_and_attempts_use_parent_log_id():
    main_source = open("main.py", encoding="utf-8").read()

    assert "_channel_attempt_request_id" not in main_source
    assert "parent_log_id" in main_source
    assert "parent_request_id" not in main_source
    assert "retry_path" not in main_source
    assert "_insert_main_request_log" not in main_source
    assert "main_log_id" not in main_source
    assert "first_attempt_log_id" in main_source
    assert "attempt_parent_log_id" in main_source


def test_admin_test_request_writes_parent_log_id_null():
    admin_source = open("admin.py", encoding="utf-8").read()
    test_body = admin_source[admin_source.index("async def test_provider_accounts"):admin_source.index("@router.", admin_source.index("async def test_provider_accounts"))]

    assert "parent_request_id" not in test_body
    assert "retry_path" not in test_body


def test_build_channel_attempt_log_uses_parent_log_id():
    route_info = {"provider": "p1", "account": "a1", "retry": 0}

    log = main._build_channel_attempt_log(
        parent_log_id=42,
        request_id="req_parent",
        route_info=route_info,
        model="m1",
        messages=[],
        stream=False,
        api_key=None,
        api_key_name="",
        request_headers={},
        start_time=100.0,
        duration_ms=0,
        success=False,
        status="requesting",
        response_body=None,
        error="",
    )

    assert log["parent_log_id"] == 42
    assert log["request_id"] == "req_parent"
    assert log["status"] == "requesting"
    assert log["success"] is False
    assert log["duration_ms"] == 0
    assert "retry_path" not in log
    assert "parent_request_id" not in log


def test_finalize_channel_attempt_log_updates_existing_attempt_log(monkeypatch):
    import asyncio

    updates = []
    inserts = []

    async def fake_update(log_id, data):
        updates.append((log_id, data))

    monkeypatch.setattr(main.PostgresClient, "update_request_log", fake_update)
    monkeypatch.setattr(main, "_schedule_log_request", inserts.append)

    route_info = {
        "provider": "p1",
        "account": "a1",
        "requested_model": "m1",
        "routed_model": "m1",
        "retry": 0,
        "log_id": 42,
    }

    asyncio.run(main._finalize_channel_attempt_log(
        parent_log_id=7,
        request_id="req_parent",
        route_info=route_info,
        model="m1",
        messages=[{"role": "user", "content": "hi"}],
        stream=False,
        api_key=None,
        api_key_name="",
        request_headers={},
        attempt_start=100.0,
        success=True,
        status="ok",
        response_body={"id": "resp"},
        error="",
        usage={"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3, "cached_tokens": 0, "cache_creation_tokens": 0},
    ))

    assert inserts == []
    assert len(updates) == 1
    assert updates[0][0] == 42
    assert updates[0][1]["status"] == "ok"
    assert updates[0][1]["success"] is True
    assert updates[0][1]["parent_log_id"] == 7


def test_finalize_channel_attempt_log_schedules_one_attempt_log(monkeypatch):
    import asyncio

    scheduled = []
    monkeypatch.setattr(main, "_schedule_log_request", scheduled.append)

    route_info = {
        "provider": "p1",
        "account": "a1",
        "requested_model": "m1",
        "routed_model": "m1",
        "retry": 0,
        "status": "success",
    }

    asyncio.run(main._finalize_channel_attempt_log(
        parent_log_id=11,
        request_id="req_parent",
        route_info=route_info,
        model="m1",
        messages=[{"role": "user", "content": "hi"}],
        stream=False,
        api_key=None,
        api_key_name="",
        request_headers={},
        attempt_start=100.0,
        success=True,
        status="ok",
        response_body={"id": "resp"},
        error="",
        usage={"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3, "cached_tokens": 0, "cache_creation_tokens": 0},
    ))

    assert len(scheduled) == 1
    assert scheduled[0]["request_id"] == "req_parent"
    assert scheduled[0]["parent_log_id"] == 11
    assert scheduled[0]["success"] is True


def test_finalize_channel_attempt_log_skips_without_provider(monkeypatch):
    import asyncio

    scheduled = []
    monkeypatch.setattr(main, "_schedule_log_request", scheduled.append)

    asyncio.run(main._finalize_channel_attempt_log(
        parent_log_id=None,
        request_id="req_parent",
        route_info={"retry": 0, "status": "error"},
        model="m1",
        messages=[],
        stream=False,
        api_key=None,
        api_key_name="",
        request_headers={},
        attempt_start=100.0,
        success=False,
        status="error",
        response_body={"error": "no provider"},
        error="no provider",
    ))

    assert scheduled == []


def test_invalid_request_error_is_not_retryable_or_cooldownable():
    error = HTTPException(
        status_code=400,
        detail='{"error":{"message":"Unsupported parameter: metadata","type":"invalid_request_error","param":"metadata"}}',
    )

    assert main._is_non_retryable_upstream_error(error)


def test_request_error_wrapping_invalid_request_is_not_retryable_or_cooldownable():
    error = HTTPException(
        status_code=400,
        detail={
            "error": {
                "message": "all 10 attempts failed: HTTP 400: {\"error\":{\"message\":\"Unsupported parameter: metadata\",\"type\":\"invalid_request_error\",\"param\":\"\",\"code\":null}}",
                "type": "request_error",
            }
        },
    )

    assert main._is_non_retryable_upstream_error(error)


def test_server_error_wrapping_invalid_request_is_retryable():
    error = HTTPException(
        status_code=400,
        detail={
            "error": {
                "message": "auth_unavailable: no auth available (providers=1111111,codex, model=11111/gpt-5.5(medium))",
                "type": "server_error",
                "code": "internal_server_error",
            }
        },
    )

    assert not main._is_non_retryable_upstream_error(error)


def test_plain_unsupported_model_request_is_retryable():
    error = HTTPException(
        status_code=400,
        detail="The '11111/gpt-5.5' model is not supported when using Codex with a ChatGPT account.",
    )

    assert not main._is_non_retryable_upstream_error(error)


def test_context_too_large_is_not_retryable():
    error = HTTPException(
        status_code=400,
        detail={
            "error": {
                "message": "Your input exceeds the context window of this model. Please adjust your input and try again.",
                "type": "invalid_request_error",
                "code": "context_too_large",
            }
        },
    )

    assert main._is_non_retryable_upstream_error(error)


def test_openai_to_responses_conversion_drops_metadata():
    payload = openai_messages_to_responses_payload(
        "test-model",
        [{"role": "user", "content": "hi"}],
        False,
        {"metadata": {"trace_id": "abc"}, "max_tokens": 8},
    )

    assert "metadata" not in payload


def test_provider_retry_count_uses_global_retry_even_when_provider_has_retry_count(monkeypatch):
    monkeypatch.setattr(
        main.config.Config,
        "get_providers",
        classmethod(lambda cls: {"p1": {"retry_count": 9}}),
    )
    monkeypatch.setattr(
        main.config.Config,
        "_load",
        classmethod(lambda cls: {"retry": {"max_retries": 2}}),
    )

    assert main.config.Config.get_provider_retry_count("p1") == 2


def test_provider_retry_count_defaults_to_three_when_global_retry_missing(monkeypatch):
    monkeypatch.setattr(
        main.config.Config,
        "get_providers",
        classmethod(lambda cls: {"p1": {"retry_count": 9}}),
    )
    monkeypatch.setattr(main.config.Config, "_load", classmethod(lambda cls: {}))

    assert main.config.Config.get_provider_retry_count("p1") == 3


def test_get_request_log_detail_returns_attempts_list(monkeypatch):
    import asyncio

    class FakeAcquire:
        async def __aenter__(self):
            class FakeConn:
                async def fetchrow(self, *args):
                    return {
                        "id": 1,
                        "request_id": "parent",
                        "created_at": 0,
                        "time": 0,
                        "parent_log_id": None,
                        "model": "m1",
                    }

                async def fetch(self, query, log_id):
                    assert log_id == 1
                    assert "parent_log_id = $1" in query
                    return [
                        {"id": 9, "request_id": "child", "model": "m1", "time": 1.0},
                    ]

            return FakeConn()

        async def __aexit__(self, exc_type, exc, tb):
            return False

    class FakePool:
        def acquire(self):
            return FakeAcquire()

    monkeypatch.setattr(PostgresClient, "pool", FakePool())

    detail = asyncio.run(PostgresClient.get_request_log_detail(1))

    assert len(detail["attempts"]) == 1
    attempt = detail["attempts"][0]
    assert attempt["id"] == 9
    assert attempt["request_id"] == "child"
    assert attempt["model"] == "m1"
    assert attempt["time"] == 1.0
    assert detail["requested_model"] == "m1"
    assert detail["actual_model"] == "m1"
