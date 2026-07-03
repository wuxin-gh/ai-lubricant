import asyncio
import json
import os
import sys
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

# Ensure the worktree root is on sys.path so that
# ``from agent.llm_bridge import LLMBridge`` resolves.
_proj = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _proj not in sys.path:
    sys.path.insert(0, _proj)

from agent.llm_bridge import LLMBridge, LLMResponse, _LLMHttpError  # noqa: E402


def _run(coro):
    return asyncio.run(coro)


def _llm_config(**overrides) -> dict:
    cfg = {
        "id": 1,
        "name": "test-llm",
        "base_url": "https://example.com/v1",
        "chat_path": "/chat/completions",
        "api_key": "sk-test",
        "protocol": "openai",
        "enabled": True,
    }
    cfg.update(overrides)
    return cfg


def _make_response(status: int, body: dict | str | None = None):
    """构造一个伪 aiohttp 响应对象。"""
    resp = MagicMock()
    resp.status = status
    if isinstance(body, (dict, list)):
        resp.json = AsyncMock(return_value=body)
        resp.text = AsyncMock(return_value=json.dumps(body))
    elif isinstance(body, str):
        resp.json = AsyncMock(side_effect=ValueError("not json"))
        resp.text = AsyncMock(return_value=body)
    else:
        resp.json = AsyncMock(return_value={})
        resp.text = AsyncMock(return_value="")
    return resp


def _patch_aiohttp_post(monkeypatch, response):
    """拦截 LLMBridge._make_session，返回受控的 session/post。"""
    post_ctx = MagicMock()
    post_ctx.__aenter__ = AsyncMock(return_value=response)
    post_ctx.__aexit__ = AsyncMock(return_value=None)

    session = MagicMock()
    session.post = MagicMock(return_value=post_ctx)
    session.close = AsyncMock(return_value=None)
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=None)

    import agent.llm_bridge as llm_bridge
    monkeypatch.setattr(llm_bridge.LLMBridge, "_make_session", MagicMock(return_value=session))
    return session, post_ctx


def test_fork_inherits_config_and_overrides_model():
    bridge = LLMBridge(_llm_config(), "model-a")
    inherited = bridge.fork()
    overridden = bridge.fork(model="model-b")

    assert inherited is not bridge
    assert inherited.model == "model-a"
    assert inherited.base_url == "https://example.com/v1"
    assert inherited.api_key == "sk-test"
    assert overridden.model == "model-b"
    assert overridden.llm_config is bridge.llm_config


def test_endpoint_joins_base_url_and_path():
    bridge = LLMBridge(_llm_config(base_url="https://x.com/v1/", chat_path="/chat/completions"), "m")
    assert bridge._endpoint() == "https://x.com/v1/chat/completions"

    bridge2 = LLMBridge(_llm_config(base_url="https://x.com/v1", chat_path="chat/completions"), "m")
    assert bridge2._endpoint() == "https://x.com/v1/chat/completions"


def test_chat_returns_content_and_tool_calls(monkeypatch):
    tool_calls = [{"id": "call_1", "type": "function", "function": {"name": "lookup", "arguments": "{}"}}]
    payload = {
        "choices": [{"message": {"role": "assistant", "content": "hi", "tool_calls": tool_calls}}],
        "usage": {"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7},
    }
    # 让 _record_log 不依赖 DB
    monkeypatch.setattr(
        "agent.llm_bridge.PostgresClient",
        MagicMock(pool=None),
        raising=False,
    )
    _patch_aiohttp_post(monkeypatch, _make_response(200, payload))

    bridge = LLMBridge(_llm_config(), "public-model")
    result = _run(bridge.chat([{"role": "user", "content": "hi"}], tools=[{"type": "function", "function": {"name": "lookup"}}]))

    assert isinstance(result, LLMResponse)
    assert result.content == "hi"
    assert result.tool_calls == tool_calls
    assert result.usage == payload["usage"]
    assert result.raw == payload


def test_chat_propagates_upstream_error(monkeypatch):
    err_body = {"error": {"message": "Token locked due to a potential leak"}}
    monkeypatch.setattr(
        "agent.llm_bridge.PostgresClient",
        MagicMock(pool=None),
        raising=False,
    )
    _patch_aiohttp_post(monkeypatch, _make_response(403, err_body))

    bridge = LLMBridge(_llm_config(), "m")
    with pytest.raises(_LLMHttpError) as exc_info:
        _run(bridge.chat([{"role": "user", "content": "x"}]))

    assert exc_info.value.status_code == 403
    assert "Token locked" in exc_info.value.message


def test_chat_handles_tool_calls_with_empty_content(monkeypatch):
    tool_calls = [{"id": "c2", "type": "function", "function": {"name": "g", "arguments": "{}"}}]
    payload = {"choices": [{"message": {"content": None, "tool_calls": tool_calls}}], "usage": None}
    monkeypatch.setattr(
        "agent.llm_bridge.PostgresClient",
        MagicMock(pool=None),
        raising=False,
    )
    _patch_aiohttp_post(monkeypatch, _make_response(200, payload))

    result = _run(LLMBridge(_llm_config(), "m").chat([{"role": "user", "content": "x"}]))
    assert result.content == ""
    assert result.tool_calls == tool_calls
    assert result.usage is None
