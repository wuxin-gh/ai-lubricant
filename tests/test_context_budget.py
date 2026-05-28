import pytest
from fastapi import HTTPException

import main
from providers.custom import CustomProvider


class _FakeModelClientPool:
    @staticmethod
    def get_model_routes(model):
        return [{"provider": "test"}]

    @staticmethod
    def get_model_info(model):
        return {"id": model, "max_tokens": 16, "max_context_tokens": 20}


@pytest.fixture(autouse=True)
def patch_model_dependencies(monkeypatch):
    monkeypatch.setattr(main.config.Config, "is_model_group", lambda model: False)
    monkeypatch.setattr(main.model_metadata, "has_explicit_metadata", lambda model: True)
    monkeypatch.setattr(main, "ModelClientPool", _FakeModelClientPool)


def test_chat_request_rejects_tools_that_exceed_context_before_routing():
    body = {
        "model": "test-model",
        "messages": [{"role": "user", "content": "hi"}],
        "max_tokens": 1,
        "tools": [{
            "type": "function",
            "function": {
                "name": "oversized_tool",
                "description": "x" * 200,
                "parameters": {
                    "type": "object",
                    "properties": {
                        "city": {"type": "string", "description": "y" * 100}
                    },
                },
            },
        }],
    }

    with pytest.raises(HTTPException) as exc:
        main._validate_chat_request(body)

    detail = exc.value.detail
    assert exc.value.status_code == 400
    assert detail == {
        "error": {
            "message": "Your input exceeds the context window of this model. Please adjust your input and try again.",
            "type": "invalid_request_error",
            "code": "context_too_large",
            "param": "tools, messages",
        }
    }


def test_chat_request_counts_independent_system_field():
    body = {
        "model": "test-model",
        "system": "x" * 200,
        "messages": [{"role": "user", "content": "hi"}],
        "max_tokens": 1,
    }

    with pytest.raises(HTTPException) as exc:
        main._validate_chat_request(body)

    assert exc.value.status_code == 400
    assert exc.value.detail["error"]["code"] == "context_too_large"
    assert "system" in exc.value.detail["error"]["param"]


def test_final_openai_payload_context_check_counts_converted_system_message():
    provider = CustomProvider("user", "key", provider_name="test-provider", base_url="https://example.test")
    payload = provider._build_openai_payload(
        "test-model",
        [
            {"role": "system", "content": "x" * 200},
            {"role": "user", "content": "hi"},
        ],
        True,
        max_tokens=1,
        model_info={"max_context_tokens": 20},
    )

    with pytest.raises(HTTPException) as exc:
        main.validate_upstream_context_budget("test-model", payload, {"max_context_tokens": 20})

    assert exc.value.status_code == 400
    assert exc.value.detail["error"]["code"] == "context_too_large"
    assert "messages" in exc.value.detail["error"]["param"]
