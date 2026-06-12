import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from providers.custom import CustomProvider


def test_custom_provider_headers_maps_claude_code_session_id():
    provider = CustomProvider("user", "key", provider_name="test", base_url="https://example.test", client_preset="claude-code")
    headers = provider._headers({"client_session_id": "s123"})
    assert headers["x-claude-code-session-id"] == "s123"
    assert "x-client-request-id" not in headers


def test_custom_provider_headers_maps_codex_cli_session_id():
    provider = CustomProvider("user", "key", provider_name="test", base_url="https://example.test", client_preset="codex-cli")
    headers = provider._headers({"client_session_id": "s456"})
    assert headers["session-id"] == "s456"


def test_custom_provider_headers_maps_opencode_session_affinity():
    provider = CustomProvider("user", "key", provider_name="test", base_url="https://example.test", client_preset="opencode")
    headers = provider._headers({"client_session_id": "s789"})
    assert headers["x-session-affinity"] == "s789"


def test_custom_provider_headers_defaults_to_x_session_id():
    provider = CustomProvider("user", "key", provider_name="test", base_url="https://example.test", client_preset="other")
    headers = provider._headers({"client_session_id": "s000"})
    assert headers["x-session-id"] == "s000"


def test_custom_provider_headers_only_sets_client_request_id_when_explicitly_provided():
    provider = CustomProvider("user", "key", provider_name="test", base_url="https://example.test")
    headers = provider._headers({"client_request_id": "req_client_123"})
    assert headers["x-client-request-id"] == "req_client_123"


def test_custom_provider_headers_does_not_use_internal_request_id_as_client_request_id():
    provider = CustomProvider("user", "key", provider_name="test", base_url="https://example.test")
    headers = provider._headers({"request_id": "req_internal_456"})
    assert "x-client-request-id" not in headers, "internal request_id should not be used as x-client-request-id"




def test_custom_provider_detects_restricted_client_message_response():
    body = {
        "choices": [{
            "message": {"content": "Access Denied: This service is restricted to authorized use through the official Claude Code client only."},
            "finish_reason": "stop",
        }]
    }
    assert CustomProvider._is_restricted_client_response(body) is True


def test_custom_provider_does_not_treat_normal_content_as_restricted():
    body = {"choices": [{"message": {"content": "Access granted."}, "finish_reason": "stop"}]}
    assert CustomProvider._is_restricted_client_response(body) is False
