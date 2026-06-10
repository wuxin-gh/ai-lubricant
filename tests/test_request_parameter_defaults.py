import main
from message_utils import openai_messages_to_responses_payload
from providers.custom import CustomProvider


def test_global_model_metadata_supplies_max_tokens_and_tools(monkeypatch):
    default_tool = {
        "type": "function",
        "function": {
            "name": "lookup",
            "description": "lookup data",
            "parameters": {"type": "object", "properties": {}},
        },
    }

    monkeypatch.setattr(main, "get_model_metadata", lambda model: ({
        "max_tokens": 123,
        "parameters": {"tools": [default_tool], "temperature": 0.2},
    }, False))

    kwargs = main._apply_global_request_defaults("demo", {"temperature": 0.8})

    assert kwargs["max_tokens"] == 123
    assert kwargs["tools"] == [default_tool]
    assert kwargs["temperature"] == 0.8


def test_provider_model_max_tokens_and_thinking_level_defaults():
    route_info = {"max_tokens": 42, "thinking_level": "low"}

    kwargs = main._apply_request_defaults({}, main._route_request_defaults(route_info))

    assert kwargs["max_tokens"] == 42
    assert kwargs["reasoning_effort"] == "low"
    assert kwargs["thinking_enabled"] is True
    assert kwargs["thinking_mode"] == "Auto"
    assert kwargs["auto_thinking"] is True


def test_provider_model_thinking_level_does_not_override_explicit_client_thinking():
    route_info = {"thinking_level": "high"}

    kwargs = main._apply_request_defaults(
        {"thinking_enabled": False, "thinking_mode": "Fast", "auto_thinking": False, "_thinking_explicit": True},
        main._route_request_defaults(route_info),
    )

    assert kwargs["thinking_enabled"] is False
    assert kwargs["thinking_mode"] == "Fast"
    assert kwargs["auto_thinking"] is False
    assert "reasoning_effort" not in kwargs


def test_custom_provider_openai_payload_includes_defaulted_parameters():
    provider = CustomProvider("user", "key", provider_name="custom-a", base_url="https://example.test")
    kwargs = {"max_tokens": 9, "tools": [{"type": "function", "function": {"name": "tool_a"}}], "top_p": 0.7}

    payload = provider._build_openai_payload("upstream-model", [{"role": "user", "content": "hi"}], False, **kwargs)

    assert payload["max_tokens"] == 9
    assert payload["tools"] == kwargs["tools"]
    assert payload["top_p"] == 0.7


def test_anthropic_conversion_uses_defaulted_max_tokens_and_tools():
    provider = CustomProvider("user", "key", provider_name="custom-a", base_url="https://example.test", protocol="anthropic")
    tool = {
        "type": "function",
        "function": {"name": "search", "description": "", "parameters": {"type": "object", "properties": {}}},
    }
    payload = provider._build_openai_payload("claude-upstream", [{"role": "user", "content": "hi"}], False, max_tokens=321, tools=[tool])

    anthropic = provider._openai_request_to_anthropic(payload)

    assert anthropic["max_tokens"] == 321
    assert anthropic["tools"] == [{"name": "search", "description": "", "input_schema": {"type": "object", "properties": {}}}]


def test_responses_conversion_uses_defaulted_max_tokens_and_tools():
    tool = {
        "type": "function",
        "function": {"name": "search", "description": "", "parameters": {"type": "object", "properties": {}}},
    }

    payload = openai_messages_to_responses_payload(
        "gpt-upstream",
        [{"role": "user", "content": "hi"}],
        False,
        {"max_tokens": 77, "tools": [tool]},
    )

    assert payload["max_output_tokens"] == 77
    assert payload["tools"][0]["name"] == "search"
