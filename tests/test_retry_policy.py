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
