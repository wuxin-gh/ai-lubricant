import asyncio
import os
import sys
from unittest.mock import AsyncMock, Mock

import pytest

# Ensure the worktree root is on sys.path so that
# ``from agent.llm_bridge import LLMBridge`` resolves.
_proj = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _proj not in sys.path:
    sys.path.insert(0, _proj)

from agent.llm_bridge import LLMBridge, LLMResponse


def _run(coro):
    return asyncio.run(coro)


async def _single_response(response):
    yield response


async def _raiseing_chat(exc):
    raise exc
    yield  # pragma: no cover


def _mock_bridge_dependencies(monkeypatch, *, response=None, chat_exception=None):
    client = Mock()
    if chat_exception is not None:
        client.chat = Mock(return_value=_raiseing_chat(chat_exception))
    else:
        client.chat = Mock(return_value=_single_response(response))

    account_client = Mock()
    account_client.last_route_info = {
        "public_model_id": "public-model",
        "upstream_model_id": "upstream-model",
    }
    account_client.release = AsyncMock()

    acquire = AsyncMock(return_value=(client, "mock-provider", account_client))
    validate = AsyncMock(return_value=True)
    api_key_name = AsyncMock(return_value="test-key-name")
    resolve_route = AsyncMock(return_value={"provider": "mock-provider"})
    apply_defaults = AsyncMock(side_effect=lambda model, kwargs: kwargs)
    build_kwargs = Mock(side_effect=lambda body: {"tools": body.get("tools")})
    resolve_upstream = Mock(return_value="resolved-upstream")

    import agent.llm_bridge as llm_bridge

    monkeypatch.setattr(llm_bridge, "validate_api_key", validate)
    monkeypatch.setattr(llm_bridge, "_api_key_name", api_key_name)
    monkeypatch.setattr(llm_bridge.config.Config, "resolve_model_route", resolve_route)
    monkeypatch.setattr(llm_bridge.ModelClientPool, "acquire_client_with_provider", acquire)
    monkeypatch.setattr(llm_bridge.ModelClientPool, "resolve_upstream_id", resolve_upstream)
    monkeypatch.setattr(llm_bridge, "_build_openai_kwargs", build_kwargs)
    monkeypatch.setattr(llm_bridge, "_apply_global_request_defaults", apply_defaults)

    return {
        "client": client,
        "account_client": account_client,
        "acquire": acquire,
        "validate": validate,
        "api_key_name": api_key_name,
        "resolve_route": resolve_route,
        "apply_defaults": apply_defaults,
        "build_kwargs": build_kwargs,
        "resolve_upstream": resolve_upstream,
    }


def test_fork_inherits_values_and_applies_overrides():
    bridge = LLMBridge(api_key="key-a", model="model-a")

    inherited = bridge.fork()
    overridden = bridge.fork(api_key="key-b", model="model-b")
    partial = bridge.fork(model="model-c")

    assert inherited is not bridge
    assert inherited.api_key == "key-a"
    assert inherited.model == "model-a"
    assert overridden.api_key == "key-b"
    assert overridden.model == "model-b"
    assert partial.api_key == "key-a"
    assert partial.model == "model-c"


def test_chat_returns_content_and_tool_calls_from_provider_response(monkeypatch):
    messages = [{"role": "user", "content": "call a tool"}]
    tools = [{"type": "function", "function": {"name": "lookup"}}]
    tool_calls = [
        {
            "id": "call_1",
            "type": "function",
            "function": {"name": "lookup", "arguments": "{\"q\":\"x\"}"},
        }
    ]
    provider_response = {
        "id": "chatcmpl-1",
        "object": "chat.completion",
        "choices": [
            {
                "index": 0,
                "message": {
                    "role": "assistant",
                    "content": "I'll use a tool.",
                    "tool_calls": tool_calls,
                },
                "finish_reason": "tool_calls",
            }
        ],
        "usage": {"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7},
    }
    deps = _mock_bridge_dependencies(monkeypatch, response=provider_response)

    result = _run(LLMBridge(api_key="sk-test", model="public-model").chat(messages, tools=tools))

    assert isinstance(result, LLMResponse)
    assert result.content == "I'll use a tool."
    assert result.tool_calls == tool_calls
    assert result.usage == provider_response["usage"]
    assert result.raw == provider_response
    deps["validate"].assert_awaited_once_with("sk-test")
    deps["api_key_name"].assert_awaited_once_with("sk-test")
    deps["resolve_route"].assert_awaited_once_with("public-model", "sk-test", "test-key-name")
    deps["acquire"].assert_awaited_once_with(
        "public-model",
        messages=messages,
        route={"provider": "mock-provider"},
        api_key="sk-test",
        operation="chat",
    )
    deps["build_kwargs"].assert_called_once_with(
        {"model": "public-model", "messages": messages, "stream": False, "tools": tools}
    )
    deps["apply_defaults"].assert_awaited_once_with("public-model", {"tools": tools})
    deps["client"].chat.assert_called_once_with(
        "upstream-model",
        messages,
        stream=False,
        public_model_id="public-model",
        tools=tools,
    )
    deps["account_client"].release.assert_awaited_once()


def test_chat_releases_account_client_when_provider_raises(monkeypatch):
    boom = RuntimeError("provider failed")
    deps = _mock_bridge_dependencies(monkeypatch, chat_exception=boom)

    with pytest.raises(RuntimeError, match="provider failed"):
        _run(LLMBridge(api_key="sk-test", model="public-model").chat([{"role": "user", "content": "hi"}]))

    deps["account_client"].release.assert_awaited_once()


def test_chat_handles_finish_reason_tool_calls_with_empty_content(monkeypatch):
    tool_calls = [
        {
            "id": "call_2",
            "type": "function",
            "function": {"name": "get_weather", "arguments": "{\"city\":\"Paris\"}"},
        }
    ]
    provider_response = {
        "choices": [
            {
                "message": {"role": "assistant", "content": None, "tool_calls": tool_calls},
                "finish_reason": "tool_calls",
            }
        ],
        "usage": None,
    }
    _mock_bridge_dependencies(monkeypatch, response=provider_response)

    result = _run(LLMBridge(api_key="sk-test", model="public-model").chat([{"role": "user", "content": "weather"}]))

    assert result.content == ""
    assert result.tool_calls == tool_calls
    assert result.usage is None
    assert result.raw == provider_response
