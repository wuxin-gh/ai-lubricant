import asyncio

import pytest
from fastapi import HTTPException

import main
from providers.custom import CustomProvider


class _FakeModelClientPool:
    @staticmethod
    def get_model_routes(model):
        return [{"provider": "test"}]

    @staticmethod
    async def get_model_info(model):
        return {"id": model, "max_tokens": 16, "max_context_tokens": 20}


async def _false_model_group(model):
    return False


async def _true_explicit_metadata(model):
    return True


@pytest.fixture(autouse=True)
def patch_model_dependencies(monkeypatch):
    monkeypatch.setattr(main.config.Config, "is_model_group", _false_model_group)
    monkeypatch.setattr(main.model_metadata, "has_explicit_metadata", _true_explicit_metadata)
    monkeypatch.setattr(main, "ModelClientPool", _FakeModelClientPool)


def test_prepare_client_request_body_rejects_internal_scheme_model_before_config_lookup(monkeypatch):
    async def unexpected_lookup(api_key):
        raise AssertionError("internal model must be rejected before API key config lookup")

    monkeypatch.setattr(main.PostgresClient, "get_api_key_by_key", unexpected_lookup)
    internal_id = f"opus{main.model_catalog.SCHEME_GROUP_SEP}1"

    for protocol, endpoint in (
        ("openai", "/v1/chat/completions"),
        ("responses", "/v1/responses"),
        ("anthropic", "/v1/messages"),
        ("openai", "/v1/images/generations"),
        ("openai", "/v1/audio/speech"),
    ):
        with pytest.raises(HTTPException) as exc:
            asyncio.run(main._prepare_client_request_body(
                {"model": internal_id},
                "sk-test",
                {},
                endpoint,
                protocol,
            ))

        assert exc.value.status_code == 400
        assert exc.value.detail == {
            "error": {
                "message": "The requested model is not available.",
                "type": "invalid_request_error",
                "code": "model_not_found",
                "param": "model",
            }
        }
        assert internal_id not in str(exc.value.detail)


def test_prepare_client_request_body_applies_matching_api_key_thinking(monkeypatch):
    async def fake_get_api_key_by_key(api_key):
        assert api_key == "sk-test"
        return {
            "thinking_config": {
                "enabled": True,
                "budget_tokens": 2048,
                "client_types": ["claude-code"],
            }
        }

    monkeypatch.setattr(main.PostgresClient, "get_api_key_by_key", fake_get_api_key_by_key)
    body = {"model": "test-model", "messages": [{"role": "user", "content": "hi"}]}

    prepared, client_type = asyncio.run(main._prepare_client_request_body(
        body,
        "sk-test",
        {"user-agent": "claude-code"},
        "/v1/messages",
        "anthropic",
    ))

    assert client_type == "claude-code"
    assert prepared["thinking"] == {"type": "enabled", "budget_tokens": 2048}
    assert "thinking" not in body


def test_prepare_client_request_body_skips_disabled_api_key_thinking(monkeypatch):
    async def fake_get_api_key_by_key(api_key):
        return {"thinking_config": {"enabled": False, "budget_tokens": 2048}}

    monkeypatch.setattr(main.PostgresClient, "get_api_key_by_key", fake_get_api_key_by_key)
    body = {"model": "test-model", "messages": [{"role": "user", "content": "hi"}]}

    prepared, _ = asyncio.run(main._prepare_client_request_body(
        body,
        "sk-test",
        {"user-agent": "claude-code"},
        "/v1/messages",
        "anthropic",
    ))

    assert prepared is body
    assert "thinking" not in prepared


def test_prepare_client_request_body_skips_unmatched_api_key_thinking(monkeypatch):
    async def fake_get_api_key_by_key(api_key):
        return {
            "thinking_config": {
                "enabled": True,
                "budget_tokens": 2048,
                "client_types": ["cursor"],
            }
        }

    monkeypatch.setattr(main.PostgresClient, "get_api_key_by_key", fake_get_api_key_by_key)
    body = {"model": "test-model", "messages": [{"role": "user", "content": "hi"}]}

    prepared, client_type = asyncio.run(main._prepare_client_request_body(
        body,
        "sk-test",
        {"user-agent": "claude-code"},
        "/v1/messages",
        "anthropic",
    ))

def test_api_key_thinking_selected_scope_requires_matching_client(monkeypatch):
    async def fake_get_api_key_by_key(api_key):
        return {
            "thinking_config": {
                "enabled": True,
                "budget_tokens": 2048,
                "client_scope": "selected",
                "client_types": [],
            }
        }

    monkeypatch.setattr(main.PostgresClient, "get_api_key_by_key", fake_get_api_key_by_key)
    body = {"model": "test-model", "messages": [{"role": "user", "content": "hi"}]}

    prepared, client_type = asyncio.run(main._prepare_client_request_body(
        body,
        "sk-test",
        {"user-agent": "claude-code"},
        "/v1/messages",
        "anthropic",
    ))

    assert client_type == "claude-code"
    assert prepared is body
    assert "thinking" not in prepared


def test_api_key_thinking_all_scope_ignores_client_type(monkeypatch):
    async def fake_get_api_key_by_key(api_key):
        return {
            "thinking_config": {
                "enabled": True,
                "budget_tokens": 2048,
                "client_scope": "all",
                "client_types": ["cursor"],
            }
        }

    monkeypatch.setattr(main.PostgresClient, "get_api_key_by_key", fake_get_api_key_by_key)
    body = {"model": "test-model", "messages": [{"role": "user", "content": "hi"}]}

    prepared, client_type = asyncio.run(main._prepare_client_request_body(
        body,
        "sk-test",
        {"user-agent": "claude-code"},
        "/v1/messages",
        "anthropic",
    ))

    assert client_type == "claude-code"
    assert prepared["thinking"] == {"type": "enabled", "budget_tokens": 2048}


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
        asyncio.run(main._validate_chat_request(body))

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
        asyncio.run(main._validate_chat_request(body))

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


def test_upstream_responses_payload_counts_input_not_messages():
    body = {
        "model": "test-model",
        "input": "x" * 200,
        "max_tokens": 1,
    }

    with pytest.raises(HTTPException) as exc:
        main.validate_upstream_context_budget("test-model", body, {"max_context_tokens": 20})

    assert exc.value.status_code == 400
    assert exc.value.detail["error"]["code"] == "context_too_large"
    assert "input" in exc.value.detail["error"]["param"]
