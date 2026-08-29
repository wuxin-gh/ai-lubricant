import asyncio
import re

from db import PostgresClient
from request_log_writer import AttemptWriteState, RequestLogWriter


def test_request_log_insert_sql_matches_parameter_count():
    sql = PostgresClient._REQUEST_LOG_INSERT_SQL
    columns_text = re.search(r"request_logs\s*\((.*?)\)\s*VALUES", sql, re.DOTALL).group(1)
    columns = [column.strip() for column in columns_text.split(",")]
    placeholders = [int(value) for value in re.findall(r"\$(\d+)", sql)]
    params = PostgresClient._request_log_insert_params(
        {"request_id": "req-1", "attempt_key": "attempt-1"}
    )

    assert len(columns) == len(params)
    assert placeholders == list(range(1, len(params) + 1))


def test_request_log_writer_calls_finalized_hook_after_db_update(monkeypatch):
    writer = RequestLogWriter(flush_size=10)
    seen = []

    async def _insert(cls, rows):
        return [row["attempt_key"] for row in rows]

    async def _finalize(cls, rows):
        return [row["attempt_key"] for row in rows]

    async def _on_finalized(payload):
        seen.append(dict(payload))

    monkeypatch.setattr(PostgresClient, "insert_request_log_batch", classmethod(_insert))
    monkeypatch.setattr(PostgresClient, "finalize_request_log_batch", classmethod(_finalize))
    writer.set_on_finalized(_on_finalized)
    writer._states["attempt-1"] = AttemptWriteState(
        request_id="req-1",
        attempt_key="attempt-1",
        attempt_no=1,
        started_payload={"attempt_key": "attempt-1"},
        final_payload={
            "attempt_key": "attempt-1", "success": False,
            "status": "cancelled", "completion_tokens": 7,
        },
    )

    asyncio.run(writer._flush())

    assert seen == [{
        "attempt_key": "attempt-1", "success": False,
        "status": "cancelled", "completion_tokens": 7,
    }]
    assert "attempt-1" not in writer._states
    assert writer.status()["finals_updated"] == 1


def test_request_log_writer_hook_failure_does_not_requeue_finalized_row(monkeypatch):
    writer = RequestLogWriter(flush_size=10)

    async def _insert(cls, rows):
        return [row["attempt_key"] for row in rows]

    async def _finalize(cls, rows):
        return [row["attempt_key"] for row in rows]

    async def _on_finalized(_payload):
        raise RuntimeError("billing unavailable")

    monkeypatch.setattr(PostgresClient, "insert_request_log_batch", classmethod(_insert))
    monkeypatch.setattr(PostgresClient, "finalize_request_log_batch", classmethod(_finalize))
    writer.set_on_finalized(_on_finalized)
    writer._states["attempt-1"] = AttemptWriteState(
        request_id="req-1",
        attempt_key="attempt-1",
        attempt_no=1,
        started_payload={"attempt_key": "attempt-1"},
        final_payload={"attempt_key": "attempt-1", "status": "cancelled"},
    )

    asyncio.run(writer._flush())

    assert "attempt-1" not in writer._states
    assert writer.status()["finals_updated"] == 1


def test_payload_writer_masks_protocol_auth_headers_but_keeps_body_token_counts():
    """header 字段按子串判定覆盖各协议认证头；body 字段仍精确匹配，不误伤用量。"""
    from request_payload_writer import RequestPayloadWriter

    sanitized = RequestPayloadWriter()._sanitize_payload(
        {
            "router_request_headers": {
                "x-goog-api-key": "AIzaSyD-1234567890abcdefghijklmn",
                "x-api-key": "sk-ant-api03-QWERTYuiop1234567890asdfgh",
                "Authorization": "Bearer sk-proj-QWERTYuiop1234567890asdfgh",
                "cookie": "session=abcdefghijklmnop",
                "x-stainless-os": "Windows",
            },
            "router_request_body": {"model": "gpt-5", "max_tokens": 64000, "prompt_tokens": 1234},
        }
    )

    headers = sanitized["router_request_headers"]
    # gemini 的认证头名字不在任何穷举列表里，靠子串判定才能命中。
    assert headers["x-goog-api-key"] == "AIza...klmn"
    assert headers["x-api-key"] == "sk-a...dfgh"
    assert headers["Authorization"] == "Bearer sk-p...dfgh"
    assert headers["cookie"] == "***"
    assert headers["x-stainless-os"] == "Windows"

    # body 里含 "token" 的字段是用量数字，不能被当成凭据遮掉。
    assert sanitized["router_request_body"]["max_tokens"] == 64000
    assert sanitized["router_request_body"]["prompt_tokens"] == 1234
