import sys
import types

import pytest

limits_module = types.ModuleType("limits")


class ProviderLimitState:
    def __init__(self, *args, **kwargs):
        pass


class UpstreamQuotaSnapshot:
    def __init__(self, *args, **kwargs):
        pass


class LimitManager:
    @staticmethod
    async def model_tpm_available(*args, **kwargs):
        return True

    @staticmethod
    async def record_model_tokens(*args, **kwargs):
        return None


limits_module.ProviderLimitState = ProviderLimitState
limits_module.UpstreamQuotaSnapshot = UpstreamQuotaSnapshot
limits_module.LimitManager = LimitManager
backend_module = types.ModuleType("limits.backend")
backend_module.RedisLimitBackend = object
sys.modules.setdefault("limits.backend", backend_module)
sys.modules.setdefault("limits", limits_module)

import main


def test_context_budget_uses_custom_chars_rule(monkeypatch):
    monkeypatch.setattr(
        main.config.Config,
        "get_tokenizer_rules",
        lambda: [{
            "name": "test chars 10",
            "enabled": True,
            "pattern": "^test-model$",
            "type": "chars",
            "chars_per_token": 10,
        }],
    )
    monkeypatch.setattr(
        main.ModelClientPool,
        "get_model_info",
        lambda model: {"max_tokens": 10, "max_context_tokens": 20},
    )
    body = {
        "model": "test-model",
        "messages": [{"role": "user", "content": "x" * 100}],
        "max_tokens": 10,
    }

    main._validate_chat_request(body)


def test_context_budget_rejects_when_estimated_tokens_exceed_context(monkeypatch):
    monkeypatch.setattr(
        main.config.Config,
        "get_tokenizer_rules",
        lambda: [{
            "name": "test chars 10",
            "enabled": True,
            "pattern": "^test-model$",
            "type": "chars",
            "chars_per_token": 10,
        }],
    )
    monkeypatch.setattr(
        main.ModelClientPool,
        "get_model_info",
        lambda model: {"max_tokens": 10, "max_context_tokens": 19},
    )
    body = {
        "model": "test-model",
        "messages": [{"role": "user", "content": "x" * 100}],
        "max_tokens": 10,
    }

    with pytest.raises(main.HTTPException) as exc:
        main._validate_chat_request(body)

    assert exc.value.status_code == 400
    assert "context" in exc.value.detail


def test_context_budget_uses_builtin_chars_fallback(monkeypatch):
    monkeypatch.setattr(main.config.Config, "get_tokenizer_rules", lambda: [])
    assert main._estimate_request_part_tokens("unknown-model", "x" * 20) == 10


def test_tiktoken_rule_falls_back_to_chars_when_package_missing(monkeypatch):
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


def test_context_budget_uses_member_context_for_model_group(monkeypatch):
    monkeypatch.setattr(main.config.Config, "get_tokenizer_rules", lambda: [])
    monkeypatch.setattr(main.config.Config, "is_model_group", lambda model: model == "group-model")
    monkeypatch.setattr(main.config.Config, "model_group_allows_api_key", lambda model, api_key, api_key_name: True)
    monkeypatch.setattr(main.config.Config, "get_model_group_models", lambda model: ["member-model"])

    def get_model_info(model):
        if model == "group-model":
            return {"id": "group-model", "type": "model_group", "models": ["member-model"]}
        if model == "member-model":
            return {"id": "member-model", "max_context_tokens": 19, "max_tokens": 10}
        return None

    monkeypatch.setattr(main.ModelClientPool, "get_model_info", get_model_info)
    body = {
        "model": "group-model",
        "messages": [{"role": "user", "content": "x" * 20}],
        "max_tokens": 10,
    }

    with pytest.raises(main.HTTPException) as exc:
        main._validate_chat_request(body)

    assert exc.value.status_code == 400
    assert "context" in exc.value.detail


def test_context_budget_rejects_non_numeric_max_tokens(monkeypatch):
    monkeypatch.setattr(main.config.Config, "get_tokenizer_rules", lambda: [])
    monkeypatch.setattr(
        main.ModelClientPool,
        "get_model_info",
        lambda model: {"max_tokens": 10, "max_context_tokens": 20},
    )
    body = {
        "model": "test-model",
        "messages": [{"role": "user", "content": "x"}],
        "max_tokens": "100",
    }

    with pytest.raises(main.HTTPException) as exc:
        main._validate_chat_request(body)

    assert exc.value.status_code == 400
    assert "max_tokens" in exc.value.detail


def test_custom_rule_takes_priority_over_builtin_openai_rule(monkeypatch):
    monkeypatch.setattr(main.config.Config, "get_tokenizer_rules", lambda: [{
        "name": "business gpt alias",
        "enabled": True,
        "pattern": "^gpt-5\\.5$",
        "type": "chars",
        "chars_per_token": 10,
    }])

    assert main._estimate_request_part_tokens("gpt-5.5", "x" * 100) == 10
