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

def test_query_request_logs_defaults_to_channel_attempt_rows():
    source = open("db.py", encoding="utf-8").read()
    body = source[source.index("async def query_request_logs"):source.index("    @classmethod", source.index("async def query_request_logs") + 1)]

    assert 'parent_request_id IS NOT NULL' in body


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


def test_get_request_log_detail_normalizes_scalar_retry_path(monkeypatch):
    class FakeAcquire:
        async def __aenter__(self):
            class FakeConn:
                async def fetchrow(self, *args):
                    return {
                        "id": 1,
                        "request_id": "parent",
                        "created_at": 0,
                        "time": 0,
                        "retry_path": 1,
                    }

                async def fetch(self, *args):
                    raise AssertionError("scalar retry_path should not be enriched")

            return FakeConn()

        async def __aexit__(self, exc_type, exc, tb):
            return False

    class FakePool:
        def acquire(self):
            return FakeAcquire()

    monkeypatch.setattr(PostgresClient, "pool", FakePool())

    import asyncio
    detail = asyncio.run(PostgresClient.get_request_log_detail(1))

    assert detail["retry_path"] == []


def test_get_request_log_detail_enriches_numeric_request_ids(monkeypatch):
    class FakeAcquire:
        async def __aenter__(self):
            class FakeConn:
                async def fetchrow(self, *args):
                    return {
                        "id": 1,
                        "request_id": "parent",
                        "created_at": 0,
                        "time": 0,
                        "retry_path": [{"request_id": 123}],
                    }

                async def fetch(self, query, request_ids):
                    assert request_ids == ["123"]
                    return [{"id": 9, "request_id": "123"}]

            return FakeConn()

        async def __aexit__(self, exc_type, exc, tb):
            return False

    class FakePool:
        def acquire(self):
            return FakeAcquire()

    monkeypatch.setattr(PostgresClient, "pool", FakePool())

    import asyncio
    detail = asyncio.run(PostgresClient.get_request_log_detail(1))

    assert detail["retry_path"] == [{"request_id": 123, "log_id": 9}]


def test_channel_attempt_request_id_uses_parent_and_retry_index():
    assert main._channel_attempt_request_id("req_parent", 0) == "req_parent_attempt_0"
    assert main._channel_attempt_request_id("req_parent", 2) == "req_parent_attempt_2"


def test_build_channel_attempt_log_uses_pending_status_for_new_attempt():
    route_info = {"provider": "p1", "account": "a1", "retry": 0}

    log = main._build_channel_attempt_log(
        parent_request_id="req_parent",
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

    assert log["status"] == "requesting"
    assert log["success"] is False
    assert log["duration_ms"] == 0
    assert log["response_body"] is None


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
        "request_id": "req_parent_attempt_0",
        "log_id": 42,
    }

    asyncio.run(main._finalize_channel_attempt_log(
        parent_request_id="req_parent",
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
    assert updates[0][1]["response_body"] == {"id": "resp"}


def test_build_channel_attempt_log_uses_attempt_request_id_and_parent_request_id():
    route_info = {
        "provider": "openai-compatible",
        "account": "account-a",
        "requested_model": "public-model",
        "routed_model": "routed-model",
        "retry": 1,
        "router_request_body": {"model": "upstream-model", "messages": []},
        "router_response_body": {"id": "resp_1"},
        "response_headers": {":status": "429"},
        "upstream_status": "429",
        "error": "rate limited",
    }

    log = main._build_channel_attempt_log(
        parent_request_id="req_parent",
        route_info=route_info,
        model="public-model",
        messages=[{"role": "user", "content": "hi"}],
        stream=False,
        api_key="sk-test",
        api_key_name="test-key",
        request_headers={"x-test": "1"},
        start_time=100.0,
        duration_ms=234,
        success=False,
        status="error",
        response_body={"error": "rate limited"},
        error="rate limited",
        usage={"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "cached_tokens": 0, "cache_creation_tokens": 0},
    )

    assert log["request_id"] == "req_parent_attempt_1"
    assert log["parent_request_id"] == "req_parent"
    assert log["provider_name"] == "openai-compatible"
    assert log["account_username"] == "account-a"
    assert log["endpoint"] == "channel://openai-compatible/account-a"
    assert log["retry_path"] == [{**route_info, "request_id": "req_parent_attempt_1"}]
    assert log["router_request_body"] == {"model": "upstream-model", "messages": []}
    assert log["router_response_body"] == {"id": "resp_1"}
    assert log["response_headers"] == {":status": "429"}
    assert log["upstream_status"] == "429"
    assert log["error"] == "rate limited"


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
        parent_request_id="req_parent",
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
    assert scheduled[0]["request_id"] == "req_parent_attempt_0"
    assert scheduled[0]["success"] is True
    assert route_info["request_id"] == "req_parent_attempt_0"


def test_finalize_channel_attempt_log_skips_without_provider(monkeypatch):
    import asyncio

    scheduled = []
    monkeypatch.setattr(main, "_schedule_log_request", scheduled.append)

    asyncio.run(main._finalize_channel_attempt_log(
        parent_request_id="req_parent",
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
