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


def test_tokenizer_builtin_chars_fallback():
    assert main._estimate_request_part_tokens("unknown-model", "x" * 20) == 10


def test_tokenizer_tiktoken_falls_back_to_chars_when_package_missing(monkeypatch):
    monkeypatch.setattr(main.config.Config, "get_tokenizer_rules", lambda: [{
        "name": "openai",
        "enabled": True,
        "pattern": "^gpt-",
        "type": "tiktoken",
        "encoding": "cl100k_base",
    }])
    real_import = __import__

    def fake_import(name, *args, **kwargs):
        if name == "tiktoken":
            raise ImportError("missing tiktoken")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr("builtins.__import__", fake_import)
    assert main._estimate_request_part_tokens("gpt-test", "x" * 20) == 10


def test_tokenizer_custom_rule_priority(monkeypatch):
    monkeypatch.setattr(main.config.Config, "get_tokenizer_rules", lambda: [{
        "name": "business gpt alias",
        "enabled": True,
        "pattern": "^gpt-5\\.5$",
        "type": "chars",
        "chars_per_token": 10,
    }])
    assert main._estimate_request_part_tokens("gpt-5.5", "x" * 100) == 10
