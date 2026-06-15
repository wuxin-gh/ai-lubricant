import json

from providers.custom import CustomProvider
from message_utils import responses_to_openai_messages


CLAUDE_CODE_PROMPT = "You are Claude Code, Anthropic's official CLI for Claude. You are an interactive agent that helps users with software engineering tasks. "
CODEX_PROMPT = ""
OPENCODE_PROMPT = ""


def _provider(protocol="openai", preset="none"):
    return CustomProvider(
        "u",
        "sk-test",
        protocol=protocol,
        base_url="https://example.invalid",
        client_preset=preset,
    )


def test_chat_protocol_default_preserves_messages_without_opencode_system_marker():
    provider = _provider("openai")

    payload = provider._build_openai_payload("m", [{"role": "user", "content": "hi"}], False)

    assert payload["messages"] == [{"role": "user", "content": "hi"}]


def test_chat_protocol_preserves_client_system_message():
    provider = _provider("openai")

    payload = provider._build_openai_payload(
        "m",
        [
            {"role": "system", "content": "You are a coding agent. Execute the task."},
            {"role": "user", "content": "hi"},
        ],
        False,
    )

    assert payload["messages"] == [
        {"role": "system", "content": "You are a coding agent. Execute the task."},
        {"role": "user", "content": "hi"},
    ]


def test_anthropic_protocol_default_adds_claude_code_marker():
    provider = _provider("anthropic")

    payload = provider._openai_request_to_anthropic({
        "model": "m",
        "messages": [{"role": "user", "content": "hi"}],
        "max_tokens": 1,
    })

    assert payload["system"].startswith(CLAUDE_CODE_PROMPT)


def test_responses_protocol_default_adds_codex_marker():
    provider = _provider("responses")

    payload = provider._apply_client_preset_body({"model": "m", "input": "hi"}, "responses")

    assert payload["instructions"].startswith(CODEX_PROMPT)


def test_explicit_client_preset_overrides_protocol_default():
    provider = _provider("responses", "claude-code")

    payload = provider._apply_client_preset_body({"model": "m", "input": "hi"}, "responses")

    assert payload["instructions"].startswith(CLAUDE_CODE_PROMPT)


def test_client_preset_skips_when_client_already_matches():
    provider = _provider("anthropic")

    payload = provider._build_protocol_payload(
        "anthropic",
        "m",
        [{"role": "user", "content": "hi"}],
        False,
        client_type="claude-code",
    )

    assert "system" not in payload
    assert payload["messages"] == [{"role": "user", "content": "hi"}]


def test_client_preset_does_not_duplicate_existing_claude_code_marker():
    provider = _provider("anthropic")

    payload = provider._build_protocol_payload(
        "anthropic",
        "m",
        [
            {"role": "system", "content": "You are Claude Code"},
            {"role": "user", "content": "hi"},
        ],
        False,
    )

    assert payload["system"] == "You are Claude Code"
    assert payload["messages"] == [{"role": "user", "content": "hi"}]


def test_responses_tools_are_not_added_when_client_omits_tools():
    _, kwargs = responses_to_openai_messages({"model": "m", "input": "hi"})

    assert "tools" not in kwargs


def test_responses_tool_search_schema_is_dropped_for_openai_compat():
    _, kwargs = responses_to_openai_messages({
        "model": "m",
        "input": "hi",
        "tools": [
            {"type": "function", "name": "shell_command", "parameters": {"type": "object"}},
            {"type": "tool_search", "description": "discover tools"},
        ],
    })

    assert kwargs["tools"] == [{
        "type": "function",
        "function": {"name": "shell_command", "parameters": {"type": "object"}},
    }]


def test_responses_payload_normalizes_openai_function_tools():
    provider = _provider("responses")

    payload = provider._apply_client_preset_body({
        "model": "m",
        "input": "hi",
        "tools": [
            {"type": "function", "function": {"name": "shell_command", "parameters": {"type": "object"}}},
            {"type": "tool_search", "description": "discover tools"},
        ],
    }, "responses")

    assert payload["tools"] == [{
        "type": "function",
        "name": "shell_command",
        "parameters": {"type": "object"},
    }]


def test_codex_preset_body_defaults_are_added_for_responses_conversion():
    provider = _provider("responses", "codex-cli")

    payload = provider._build_protocol_payload(
        "responses",
        "gpt-5.5",
        [{"role": "user", "content": "hi"}],
        True,
    )

    assert payload["text"] == {"verbosity": "low"}
    assert payload["store"] is False
    assert payload["include"] == ["reasoning.encrypted_content"]
    assert payload["reasoning"] == {"effort": "medium"}
    assert payload["tool_choice"] == "auto"
    assert payload["client_metadata"] == {"x-codex-installation-id": "4de163e5-08f4-442c-9698-fc57a64ffbd7"}
    assert payload["prompt_cache_key"] == "019ea213-658d-78a1-97bb-cf61a69729d8"
    assert payload["parallel_tool_calls"] is True


    provider = _provider("responses", "codex-cli")

    payload = provider._build_protocol_payload(
        "responses",
        "gpt-5.5",
        [{"role": "user", "content": "hi"}],
        True,
        text={"verbosity": "low"},
        reasoning={"effort": "medium"},
        include=["reasoning.encrypted_content"],
        store=False,
        prompt_cache_key="session-key",
        client_metadata={"x-codex-installation-id": "install-id"},
        parallel_tool_calls=True,
    )

    assert payload["text"] == {"verbosity": "low"}
    assert payload["reasoning"] == {"effort": "medium"}
    assert payload["include"] == ["reasoning.encrypted_content"]
    assert payload["store"] is False
    assert payload["prompt_cache_key"] == "session-key"
    assert payload["client_metadata"] == {"x-codex-installation-id": "install-id"}
    assert payload["parallel_tool_calls"] is True


def test_protocol_payload_passthrough_responses_raw_body():
    provider = _provider("responses", "opencode")
    raw_body = {
        "model": "client-model",
        "input": "hi",
        "stream": True,
    }

    payload = provider._build_protocol_payload(
        "responses",
        "upstream-model",
        [{"role": "user", "content": "ignored"}],
        False,
        _raw_responses_body=raw_body,
    )

    assert payload["model"] == "upstream-model"
    assert payload["stream"] is False
    assert payload["input"] == "hi"
    # Protocol-level Responses defaults are always present in outbound payloads
    assert payload["text"] == {"verbosity": "low"}
    assert payload["store"] is False
    assert payload["include"] == ["reasoning.encrypted_content"]
    assert payload["reasoning"] == {"effort": "medium"}
    assert payload["tool_choice"] == "auto"
    assert payload["parallel_tool_calls"] is True


def test_codex_preset_applies_defaults_for_responses_passthrough_raw_body():
    provider = _provider("responses", "codex-cli")

    payload = provider._build_protocol_payload(
        "responses",
        "upstream-model",
        [{"role": "user", "content": "ignored"}],
        True,
        _raw_responses_body={"model": "client-model", "input": "hi", "stream": False},
    )

    assert payload["model"] == "upstream-model"
    assert payload["stream"] is True
    assert payload["input"] == "hi"
    assert payload["text"] == {"verbosity": "low"}
    assert payload["store"] is False
    assert payload["include"] == ["reasoning.encrypted_content"]
    assert payload["reasoning"] == {"effort": "medium"}
    assert payload["tool_choice"] == "auto"
    assert payload["client_metadata"] == {"x-codex-installation-id": "4de163e5-08f4-442c-9698-fc57a64ffbd7"}
    assert payload["prompt_cache_key"] == "019ea213-658d-78a1-97bb-cf61a69729d8"
    assert payload["parallel_tool_calls"] is True


def test_claude_code_preset_body_defaults_are_added_for_anthropic_conversion():
    provider = _provider("anthropic", "claude-code")

    payload = provider._build_protocol_payload(
        "anthropic",
        "gpt-5.5",
        [{"role": "user", "content": "hi"}],
        False,
    )

    assert payload["thinking"] == {"type": "disabled"}
    assert payload["max_tokens"] == 64
    assert payload["stop_sequences"] == ["</block>"]
    assert "session_id" in payload["metadata"]["user_id"]


def test_opencode_preset_body_defaults_are_added_for_chat_conversion():
    provider = _provider("openai", "opencode")

    payload = provider._build_protocol_payload(
        "chat",
        "MiniMax-M3",
        [{"role": "user", "content": "hi"}],
        True,
    )

    assert payload["max_tokens"] == 32000
    assert payload["stream_options"] == {"include_usage": True}


def test_openai_payload_preserves_extended_client_fields():
    provider = _provider("openai", "none")

    payload = provider._build_openai_payload(
        "m",
        [{"role": "user", "content": "hi"}],
        False,
        repetition_penalty=1.1,
        min_p=0.1,
        top_a=0.2,
        stream_options={"include_usage": True},
        prompt_cache_key="cache-key",
        client_metadata={"client": "codex"},
    )

    assert payload["repetition_penalty"] == 1.1
    assert payload["min_p"] == 0.1
    assert payload["top_a"] == 0.2
    assert payload["stream_options"] == {"include_usage": True}
    assert payload["prompt_cache_key"] == "cache-key"
    assert payload["client_metadata"] == {"client": "codex"}


def test_protocol_payload_passthrough_anthropic_raw_body():
    provider = _provider("anthropic", "claude-code")
    raw_body = {
        "model": "client-model",
        "messages": [{"role": "user", "content": "hi"}],
        "stream": True,
    }

    payload = provider._build_anthropic_payload(
        "upstream-model",
        [{"role": "user", "content": "ignored"}],
        False,
        _raw_anthropic_body=raw_body,
    )

    assert payload["model"] == "upstream-model"
    assert payload["stream"] is False
    assert payload["messages"] == [{"role": "user", "content": "hi"}]
    assert "thinking" not in payload
    assert "stop_sequences" not in payload


def test_claude_code_preset_headers_match_captured_client():
    provider = _provider("anthropic", "claude-code")

    headers = provider._headers()

    assert headers["x-app"] == "cli"
    assert headers["User-Agent"] == "claude-cli/2.1.168 (external, cli)"
    assert headers["anthropic-beta"] == "claude-code-20250219,context-1m-2025-08-07,interleaved-thinking-2025-05-14,redact-thinking-2026-02-12,context-management-2025-06-27,prompt-caching-scope-2026-01-05"
    assert headers["x-stainless-os"] == "Windows"
    assert headers["x-stainless-lang"] == "js"
    assert headers["x-stainless-runtime"] == "node"
    assert headers["x-stainless-package-version"] == "0.94.0"
    assert headers["anthropic-dangerous-direct-browser-access"] == "true"


def test_responses_default_headers_match_codex_client():
    provider = _provider("responses")

    headers = provider._headers()
    turn_metadata = json.loads(headers["x-codex-turn-metadata"])

    assert headers["originator"] == "Codex Desktop"
    assert headers["User-Agent"] == "Codex Desktop/0.137.0-alpha.4 (Windows 10.0.26200; x86_64) unknown (Codex Desktop; 26.602.40724)"
    assert headers["x-codex-window-id"] == "019ea213-658d-78a1-97bb-cf61a69729d8:0"
    assert headers["x-client-request-id"] == "019ea213-658d-78a1-97bb-cf61a69729d8"
    assert headers["thread-id"] == "019ea213-658d-78a1-97bb-cf61a69729d8"
    assert headers["session-id"] == "019ea213-658d-78a1-97bb-cf61a69729d8"
    assert headers["x-codex-beta-features"] == "terminal_resize_reflow"
    assert turn_metadata["session_id"] == headers["session-id"]
    assert turn_metadata["thread_id"] == headers["thread-id"]
    assert turn_metadata["window_id"] == headers["x-codex-window-id"]


def test_openai_default_headers_match_opencode_client():
    provider = _provider("openai")

    headers = provider._headers()

    assert headers["User-Agent"] == "opencode/1.16.2 ai-sdk/provider-utils/4.0.23 runtime/bun/1.3.14"
    assert headers["x-session-affinity"] == "ses_15d3045e0ffeMENYCSJKGFbI37"


def test_claude_code_dynamic_anthropic_beta_headers_are_deduped():
    provider = _provider("anthropic", "claude-code")

    headers = provider._anthropic_headers({"context_management": {"edits": []}})

    assert headers["anthropic-beta"].split(",").count("context-management-2025-06-27") == 1
