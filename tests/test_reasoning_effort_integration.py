"""Integration tests for reasoning_effort compatibility feature.

Tests the complete request flow from client request through provider classification
to final payload building, covering:
- OpenAI, Anthropic, Responses protocols
- codex-cli client simulation filling system parameters
- is_thinking=False force-disabling thinking/reasoning parameters
- Global switch ON/OFF behavior
"""
import pytest
from unittest.mock import patch, MagicMock

from providers.custom import CustomProvider


@pytest.fixture
def mock_model_pool():
    """Mock ModelClientPool.get_model_info"""
    with patch('rate_limiter.ModelClientPool') as mock_pool:
        mock_pool.get_model_info.return_value = {"owned_by": "test", "is_thinking": True}
        yield mock_pool


@pytest.fixture
def mock_config():
    """Mock Config methods"""
    with patch('providers.custom.Config') as mock:
        mock.get_reasoning_owned_by.return_value = ["openai", "deepseek", "google"]
        mock.get_thinking_defaults.return_value = {
            "thinking_mode": "Fast",
            "thinking_enabled": False,
            "auto_thinking": False,
            "thinking_format": "summary",
            "auto_search": False,
        }
        mock.get_reasoning_defaults.return_value = {
            "reasoning_effort": "xhigh",
            "research_mode": "normal",
        }
        mock.get_thinking_global_enabled.return_value = True
        yield mock


class TestOpenAIProtocolIntegration:
    """OpenAI 协议集成测试"""

    def test_reasoning_model_receives_reasoning_effort(self, mock_model_pool, mock_config):
        """Scenario 1: OpenAI model (reasoning system) receives reasoning_effort"""
        mock_model_pool.get_model_info.return_value = {
            "owned_by": "openai",
            "is_thinking": True,
        }
        
        provider = CustomProvider(
            "user", "key",
            base_url="https://example.com",
            protocol="openai",
            api_key="test-key"
        )
        
        kwargs = {"reasoning_effort": "high"}
        payload = provider._build_openai_payload(
            "gpt-4",
            [{"role": "user", "content": "test"}],
            False,
            **kwargs
        )
        
        # Verify: payload contains reasoning_effort, not thinking_enabled
        assert payload.get("reasoning_effort") == "high"
        assert "thinking_enabled" not in payload
        assert "thinking_mode" not in payload

    def test_qwen_model_receives_thinking_params(self, mock_model_pool, mock_config):
        """Scenario 2: Qwen model (thinking system) receives thinking parameters"""
        mock_model_pool.get_model_info.return_value = {
            "owned_by": "qwen",
            "is_thinking": True,
        }
        
        provider = CustomProvider(
            "user", "key",
            base_url="https://example.com",
            protocol="openai",
            api_key="test-key"
        )
        
        kwargs = {"thinking_enabled": True}
        payload = provider._build_openai_payload(
            "qwen-plus",
            [{"role": "user", "content": "test"}],
            False,
            **kwargs
        )
        
        # Verify: payload contains thinking_enabled, not reasoning_effort
        assert payload.get("thinking_enabled") is True
        assert "reasoning_effort" not in payload
        assert "research_mode" not in payload

    def test_is_thinking_false_disables_thinking_params(self, mock_model_pool, mock_config):
        """Scenario 3: is_thinking=False force-disables thinking parameters for thinking system"""
        mock_model_pool.get_model_info.return_value = {
            "owned_by": "qwen",
            "is_thinking": False,
        }
        
        provider = CustomProvider(
            "user", "key",
            base_url="https://example.com",
            protocol="openai",
            api_key="test-key"
        )
        
        kwargs = {"thinking_enabled": True, "thinking_mode": "Thinking"}
        payload = provider._build_openai_payload(
            "some-model",
            [{"role": "user", "content": "test"}],
            False,
            **kwargs
        )
        
        # Verify: thinking params are overridden to disabled state
        assert payload.get("thinking_enabled") is False
        assert payload.get("thinking_mode") == "Fast"
        assert payload.get("auto_thinking") is False

    def test_codex_cli_fills_reasoning_defaults(self, mock_model_pool, mock_config):
        """Scenario 4: codex-cli client fills reasoning defaults"""
        mock_model_pool.get_model_info.return_value = {
            "owned_by": "openai",
            "is_thinking": True,
        }
        
        provider = CustomProvider(
            "user", "key",
            base_url="https://example.com",
            protocol="openai",
            api_key="test-key",
            client_preset="codex-cli"
        )
        
        kwargs = {}
        payload = provider._build_openai_payload(
            "gpt-4",
            [{"role": "user", "content": "test"}],
            False,
            **kwargs
        )
        
        # Verify: all reasoning defaults are filled
        assert payload.get("reasoning_effort") == "xhigh"
        assert payload.get("research_mode") == "normal"
        assert "thinking_enabled" not in payload

    def test_codex_cli_fills_thinking_defaults(self, mock_model_pool, mock_config):
        """Scenario 4b: codex-cli client fills thinking defaults"""
        mock_model_pool.get_model_info.return_value = {
            "owned_by": "qwen",
            "is_thinking": True,
        }
        
        provider = CustomProvider(
            "user", "key",
            base_url="https://example.com",
            protocol="openai",
            api_key="test-key",
            client_preset="codex-cli"
        )
        
        kwargs = {}
        payload = provider._build_openai_payload(
            "qwen-plus",
            [{"role": "user", "content": "test"}],
            False,
            **kwargs
        )
        
        # Verify: all thinking defaults are filled
        assert payload.get("thinking_mode") == "Fast"
        assert payload.get("thinking_enabled") is False
        assert payload.get("auto_thinking") is False
        assert payload.get("thinking_format") == "summary"
        assert payload.get("auto_search") is False
        assert "reasoning_effort" not in payload

    def test_global_switch_off_no_defaults(self, mock_model_pool, mock_config):
        """Scenario 5: Global switch OFF, no default filling"""
        mock_config.get_thinking_global_enabled.return_value = False
        mock_model_pool.get_model_info.return_value = {
            "owned_by": "openai",
            "is_thinking": True,
        }
        
        provider = CustomProvider(
            "user", "key",
            base_url="https://example.com",
            protocol="openai",
            api_key="test-key"
        )
        
        kwargs = {}
        payload = provider._build_openai_payload(
            "gpt-4",
            [{"role": "user", "content": "test"}],
            False,
            **kwargs
        )
        
        # Verify: no default filling
        assert "reasoning_effort" not in payload
        assert "research_mode" not in payload
        assert "thinking_enabled" not in payload
        assert "thinking_mode" not in payload

    def test_explicit_values_override_defaults(self, mock_model_pool, mock_config):
        """Client explicit values override defaults"""
        mock_model_pool.get_model_info.return_value = {
            "owned_by": "openai",
            "is_thinking": True,
        }
        
        provider = CustomProvider(
            "user", "key",
            base_url="https://example.com",
            protocol="openai",
            api_key="test-key"
        )
        
        kwargs = {"reasoning_effort": "low"}
        payload = provider._build_openai_payload(
            "gpt-4",
            [{"role": "user", "content": "test"}],
            False,
            **kwargs
        )
        
        # Verify: use client value, not default
        assert payload.get("reasoning_effort") == "low"


class TestAnthropicProtocolIntegration:
    """Anthropic 协议集成测试"""

    def test_claude_model_receives_thinking_params(self, mock_model_pool, mock_config):
        """Scenario 6: Claude model (thinking system) receives thinking parameters via Anthropic protocol"""
        mock_model_pool.get_model_info.return_value = {
            "owned_by": "anthropic",
            "is_thinking": True,
        }
        
        provider = CustomProvider(
            "user", "key",
            base_url="https://example.com",
            protocol="anthropic",
            api_key="test-key"
        )
        
        kwargs = {"thinking_enabled": True}
        payload = provider._build_anthropic_payload(
            "claude-3-opus",
            [{"role": "user", "content": "test"}],
            False,
            **kwargs
        )
        
        # Verify: Anthropic payload contains thinking structure
        assert payload.get("thinking") is not None
        assert payload["thinking"]["type"] == "enabled"
        # Should not contain reasoning_effort (OpenAI-specific)
        assert "reasoning_effort" not in payload

    def test_anthropic_protocol_no_reasoning_effort_field(self, mock_model_pool, mock_config):
        """Anthropic protocol should not contain reasoning_effort field"""
        mock_model_pool.get_model_info.return_value = {
            "owned_by": "openai",  # reasoning system
            "is_thinking": True,
        }
        
        provider = CustomProvider(
            "user", "key",
            base_url="https://example.com",
            protocol="anthropic",
            api_key="test-key"
        )
        
        kwargs = {"reasoning_effort": "high"}
        payload = provider._build_anthropic_payload(
            "gpt-4",
            [{"role": "user", "content": "test"}],
            False,
            **kwargs
        )
        
        # Verify: Anthropic payload does not contain reasoning_effort
        assert "reasoning_effort" not in payload


class TestResponsesProtocolIntegration:
    """Responses 协议集成测试"""

    def test_responses_protocol_thinking_model(self, mock_model_pool, mock_config):
        """Scenario 7: Responses protocol thinking model"""
        mock_model_pool.get_model_info.return_value = {
            "owned_by": "qwen",
            "is_thinking": True,
        }
        
        provider = CustomProvider(
            "user", "key",
            base_url="https://example.com",
            protocol="responses",
            api_key="test-key"
        )
        
        kwargs = {"thinking_enabled": True}
        payload = provider._build_responses_payload(
            "qwen-plus",
            [{"role": "user", "content": "test"}],
            False,
            **kwargs
        )
        
        # Verify: Responses payload uses instructions/input structure
        assert payload.get("model") is not None
        assert "input" in payload or "instructions" in payload

    def test_responses_protocol_reasoning_model(self, mock_model_pool, mock_config):
        """Responses protocol reasoning model"""
        mock_model_pool.get_model_info.return_value = {
            "owned_by": "openai",
            "is_thinking": True,
        }
        
        provider = CustomProvider(
            "user", "key",
            base_url="https://example.com",
            protocol="responses",
            api_key="test-key"
        )
        
        kwargs = {"reasoning_effort": "high"}
        payload = provider._build_responses_payload(
            "gpt-4",
            [{"role": "user", "content": "test"}],
            False,
            **kwargs
        )
        
        # Verify: Responses payload structure is correct
        assert payload.get("model") is not None
        assert payload.get("stream") is False


class TestCrossProtocolConsistency:
    """跨协议一致性测试"""

    def test_same_model_different_protocols_consistent_classification(self, mock_model_pool, mock_config):
        """Same model has consistent classification across different protocols"""
        mock_model_pool.get_model_info.return_value = {
            "owned_by": "openai",
            "is_thinking": True,
        }
        
        # OpenAI protocol
        openai_provider = CustomProvider(
            "user", "key",
            base_url="https://example.com",
            protocol="openai",
            api_key="test-key"
        )
        
        openai_payload = openai_provider._build_openai_payload(
            "gpt-4",
            [{"role": "user", "content": "test"}],
            False,
            reasoning_effort="high",
        )
        
        # Anthropic protocol
        anthropic_provider = CustomProvider(
            "user", "key",
            base_url="https://example.com",
            protocol="anthropic",
            api_key="test-key"
        )
        
        anthropic_payload = anthropic_provider._build_anthropic_payload(
            "gpt-4",
            [{"role": "user", "content": "test"}],
            False,
            reasoning_effort="high",
        )
        
        # OpenAI payload has reasoning_effort
        assert openai_payload.get("reasoning_effort") == "high"
        # Anthropic payload should not have reasoning_effort (protocol doesn't support it)
        assert "reasoning_effort" not in anthropic_payload


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
