"""Unit tests for thinking system classification and parameter resolution."""
import pytest
from message_utils import classify_thinking_system
from providers.custom import apply_thinking_system_params


class TestClassifyThinkingSystem:
    """Test classify_thinking_system() from message_utils.py"""

    def test_openai_to_reasoning(self):
        """OpenAI should be classified as reasoning"""
        result = classify_thinking_system("openai", ["openai", "deepseek", "google"])
        assert result == "reasoning"

    def test_qwen_to_thinking(self):
        """Qwen should be classified as thinking"""
        result = classify_thinking_system("qwen", ["openai", "deepseek", "google"])
        assert result == "thinking"

    def test_none_to_thinking(self):
        """None owned_by should default to thinking"""
        result = classify_thinking_system(None, ["openai", "deepseek", "google"])
        assert result == "thinking"

    def test_empty_string_to_thinking(self):
        """Empty string should default to thinking"""
        result = classify_thinking_system("", ["openai", "deepseek", "google"])
        assert result == "thinking"

    def test_whitespace_to_thinking(self):
        """Whitespace-only string should default to thinking"""
        result = classify_thinking_system("   ", ["openai", "deepseek", "google"])
        assert result == "thinking"

    def test_case_insensitive_openai(self):
        """Should match case-insensitively: OpenAI, OPENAI, openai"""
        reasoning_list = ["openai", "deepseek", "google"]
        assert classify_thinking_system("OpenAI", reasoning_list) == "reasoning"
        assert classify_thinking_system("OPENAI", reasoning_list) == "reasoning"
        assert classify_thinking_system("openai", reasoning_list) == "reasoning"

    def test_case_insensitive_deepseek(self):
        """Should match case-insensitively: DeepSeek, DEEPSEEK"""
        reasoning_list = ["openai", "deepseek", "google"]
        assert classify_thinking_system("DeepSeek", reasoning_list) == "reasoning"
        assert classify_thinking_system("DEEPSEEK", reasoning_list) == "reasoning"

    def test_exact_match_no_substring(self):
        """Should use exact match, not substring match"""
        reasoning_list = ["openai", "deepseek", "google"]
        # "openai-proxy" does NOT match "openai"
        assert classify_thinking_system("openai-proxy", reasoning_list) == "thinking"
        # "deepseek-chat" does NOT match "deepseek"
        assert classify_thinking_system("deepseek-chat", reasoning_list) == "thinking"

    def test_google_to_reasoning(self):
        """Google should be classified as reasoning"""
        result = classify_thinking_system("google", ["openai", "deepseek", "google"])
        assert result == "reasoning"

    def test_empty_reasoning_list(self):
        """Empty reasoning list should classify everything as thinking"""
        assert classify_thinking_system("openai", []) == "thinking"
        assert classify_thinking_system("qwen", []) == "thinking"

    def test_none_reasoning_list(self):
        """None reasoning list should classify everything as thinking"""
        assert classify_thinking_system("openai", None) == "thinking"
        assert classify_thinking_system("qwen", None) == "thinking"


class TestApplyThinkingSystemParams:
    """Test apply_thinking_system_params() from providers/custom.py"""

    def test_is_thinking_false_reasoning_system(self):
        """When is_thinking=False and system=reasoning, return empty dict"""
        kwargs = {}
        result = apply_thinking_system_params(
            kwargs,
            system="reasoning",
            is_thinking=False,
            global_enabled=True,
            thinking_defaults={"thinking_enabled": True},
            reasoning_defaults={"reasoning_effort": "high"},
        )
        assert result == {}

    def test_is_thinking_false_thinking_system(self):
        """When is_thinking=False and system=thinking, return disable params"""
        kwargs = {}
        result = apply_thinking_system_params(
            kwargs,
            system="thinking",
            is_thinking=False,
            global_enabled=True,
            thinking_defaults={"thinking_enabled": True},
            reasoning_defaults={},
        )
        assert result == {
            "thinking_enabled": False,
            "thinking_mode": "Fast",
            "auto_thinking": False,
        }

    def test_global_enabled_true_thinking_system(self):
        """When global_enabled=True, should apply thinking defaults"""
        kwargs = {}
        thinking_defaults = {
            "thinking_enabled": True,
            "thinking_mode": "Deep",
            "auto_thinking": True,
        }
        result = apply_thinking_system_params(
            kwargs,
            system="thinking",
            is_thinking=True,
            global_enabled=True,
            thinking_defaults=thinking_defaults,
            reasoning_defaults={},
        )
        assert result == {
            "thinking_enabled": True,
            "thinking_mode": "Deep",
            "auto_thinking": True,
        }

    def test_global_enabled_false_thinking_system(self):
        """When global_enabled=False, should not apply defaults"""
        kwargs = {}
        thinking_defaults = {
            "thinking_enabled": True,
            "thinking_mode": "Deep",
        }
        result = apply_thinking_system_params(
            kwargs,
            system="thinking",
            is_thinking=True,
            global_enabled=False,
            thinking_defaults=thinking_defaults,
            reasoning_defaults={},
        )
        assert result == {}

    def test_client_params_override_thinking(self):
        """Client-provided params should override defaults"""
        kwargs = {
            "thinking_enabled": False,
            "thinking_mode": "Fast",
        }
        thinking_defaults = {
            "thinking_enabled": True,
            "thinking_mode": "Deep",
            "auto_thinking": True,
        }
        result = apply_thinking_system_params(
            kwargs,
            system="thinking",
            is_thinking=True,
            global_enabled=True,
            thinking_defaults=thinking_defaults,
            reasoning_defaults={},
        )
        # Client params override defaults
        assert result["thinking_enabled"] is False
        assert result["thinking_mode"] == "Fast"
        # Default still applied for non-overridden params
        assert result["auto_thinking"] is True

    def test_global_enabled_true_reasoning_system(self):
        """When global_enabled=True, should apply reasoning defaults"""
        kwargs = {}
        reasoning_defaults = {
            "reasoning_effort": "high",
            "research_mode": True,
        }
        result = apply_thinking_system_params(
            kwargs,
            system="reasoning",
            is_thinking=True,
            global_enabled=True,
            thinking_defaults={},
            reasoning_defaults=reasoning_defaults,
        )
        assert result == {
            "reasoning_effort": "high",
            "research_mode": True,
        }

    def test_global_enabled_false_reasoning_system(self):
        """When global_enabled=False, should not apply reasoning defaults"""
        kwargs = {}
        reasoning_defaults = {
            "reasoning_effort": "high",
        }
        result = apply_thinking_system_params(
            kwargs,
            system="reasoning",
            is_thinking=True,
            global_enabled=False,
            thinking_defaults={},
            reasoning_defaults=reasoning_defaults,
        )
        assert result == {}

    def test_client_params_override_reasoning(self):
        """Client-provided params should override reasoning defaults"""
        kwargs = {
            "reasoning_effort": "low",
        }
        reasoning_defaults = {
            "reasoning_effort": "high",
            "research_mode": True,
        }
        result = apply_thinking_system_params(
            kwargs,
            system="reasoning",
            is_thinking=True,
            global_enabled=True,
            thinking_defaults={},
            reasoning_defaults=reasoning_defaults,
        )
        # Client param overrides default
        assert result["reasoning_effort"] == "low"
        # Default still applied for non-overridden params
        assert result["research_mode"] is True

    def test_none_values_ignored(self):
        """None values in kwargs should be ignored"""
        kwargs = {
            "thinking_enabled": None,
            "thinking_mode": "Fast",
        }
        thinking_defaults = {
            "thinking_enabled": True,
            "thinking_mode": "Deep",
        }
        result = apply_thinking_system_params(
            kwargs,
            system="thinking",
            is_thinking=True,
            global_enabled=True,
            thinking_defaults=thinking_defaults,
            reasoning_defaults={},
        )
        # None value ignored, default used
        assert result["thinking_enabled"] is True
        # Non-None value used
        assert result["thinking_mode"] == "Fast"

    def test_priority_is_thinking_overrides_global(self):
        """is_thinking=False should override global_enabled=True"""
        kwargs = {}
        thinking_defaults = {"thinking_enabled": True}
        result = apply_thinking_system_params(
            kwargs,
            system="thinking",
            is_thinking=False,
            global_enabled=True,
            thinking_defaults=thinking_defaults,
            reasoning_defaults={},
        )
        # is_thinking=False takes priority
        assert result == {
            "thinking_enabled": False,
            "thinking_mode": "Fast",
            "auto_thinking": False,
        }

    def test_client_params_preserved_when_global_disabled(self):
        """Client explicit values should be preserved even when global_enabled=False"""
        kwargs = {
            "thinking_enabled": True,
            "thinking_mode": "Deep",
        }
        result = apply_thinking_system_params(
            kwargs,
            system="thinking",
            is_thinking=True,
            global_enabled=False,
            thinking_defaults={},
            reasoning_defaults={},
        )
        # Client explicit values preserved
        assert result == {
            "thinking_enabled": True,
            "thinking_mode": "Deep",
        }

    def test_none_defaults_ignored(self):
        """None values in defaults should be ignored"""
        kwargs = {}
        thinking_defaults = {
            "thinking_enabled": True,
            "thinking_mode": None,
            "auto_thinking": False,
        }
        result = apply_thinking_system_params(
            kwargs,
            system="thinking",
            is_thinking=True,
            global_enabled=True,
            thinking_defaults=thinking_defaults,
            reasoning_defaults={},
        )
        # None value in defaults not included
        assert result == {
            "thinking_enabled": True,
            "auto_thinking": False,
        }
        assert "thinking_mode" not in result
