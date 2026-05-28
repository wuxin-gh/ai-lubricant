from fastapi import HTTPException

import main
from message_utils import openai_messages_to_responses_payload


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
