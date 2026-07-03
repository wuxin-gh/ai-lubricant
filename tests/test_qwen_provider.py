import asyncio
import json

from providers import qwen
from providers.qwen import QwenProvider


def _make_provider(monkeypatch):
    monkeypatch.setattr(qwen, "make_insecure_connector", lambda: None)
    provider = QwenProvider("u", "p")
    provider.token = "fake-token"
    return provider


def test_qwen_auth_headers_carry_full_cookies(monkeypatch):
    provider = _make_provider(monkeypatch)
    provider.token = "tok"
    provider._full_cookies = "token=tok; cna=abc; ssxmod_itna=def"
    headers = provider._build_auth_headers()
    assert "Authorization" not in headers
    assert "Source" not in headers
    assert "Version" not in headers
    assert "Timezone" not in headers
    assert headers["Cookie"] == "token=tok; cna=abc; ssxmod_itna=def"
    assert headers["Origin"] == "https://chat.qwen.ai"
    assert headers["Referer"] == "https://chat.qwen.ai/"
    assert headers["Accept"] == "application/json, text/plain, */*"
    assert headers["sec-fetch-site"] == "same-origin"


def test_qwen_auth_headers_fallback_to_token_only(monkeypatch):
    provider = _make_provider(monkeypatch)
    provider.token = "tok"
    provider._full_cookies = None
    headers = provider._build_auth_headers()
    assert headers["Cookie"] == "token=tok"


def test_qwen_feature_config_supported_keys(monkeypatch):
    provider = _make_provider(monkeypatch)

    config = provider._build_feature_config({
        "thinking_enabled": False,
        "auto_search": True,
    })

    assert config["thinking_enabled"] is False
    assert config["auto_search"] is True
    assert config["thinking_mode"] == "Fast"
    # 思考关闭时不附加 thinking_format/thinking_budget
    assert "thinking_format" not in config
    assert "thinking_budget" not in config


def test_qwen_request_body_has_no_extra_top_level_params(monkeypatch):
    """Qwen 上游只接受固定字段，不能下发 temperature/metadata 等公共参数。"""
    provider = _make_provider(monkeypatch)

    captured = {}

    async def _create_chat(model_id):
        return "chat-id"

    async def _send_sse_request(method, url, headers, **kwargs):
        captured["url"] = url
        captured["params"] = kwargs.get("params")
        captured["body"] = json.loads(kwargs.get("data"))
        return
        yield  # make it a generator

    async def _delete_chat(chat_id):
        return None

    monkeypatch.setattr(provider, "_create_chat", _create_chat)
    monkeypatch.setattr(provider, "_delete_chat", _delete_chat)
    monkeypatch.setattr(provider, "send_sse_request", _send_sse_request)
    monkeypatch.setattr(provider, "prepare_messages", lambda messages, tools_prompt: "hello")

    async def run():
        gen = provider._do_stream_chat("qwen3.6-plus", [{"role": "user", "content": "hi"}],
                                       temperature=0.9,
                                       top_p=0.8,
                                       stop=["END"],
                                       metadata={"k": "v"})
        async for _ in gen:
            pass

    asyncio.run(run())

    body = captured["body"]
    # 顶层只允许这些字段
    allowed = {"stream", "version", "incremental_output", "chat_id", "chat_mode",
               "model", "parent_id", "messages", "timestamp"}
    assert set(body.keys()) <= allowed, body.keys()
    assert "temperature" not in body
    assert "metadata" not in body
    assert "top_p" not in body
    assert "stop" not in body

    # message 内 feature_config 只含上游支持字段
    msg = body["messages"][0]
    fc = msg["feature_config"]
    fc_allowed = {"thinking_enabled", "output_schema", "research_mode",
                  "auto_thinking", "thinking_mode", "auto_search"}
    assert set(fc.keys()) <= fc_allowed, fc.keys()



def test_qwen_stream_emits_only_final_usage(monkeypatch):
    provider = _make_provider(monkeypatch)

    async def _create_chat(model_id):
        return "chat-id"

    async def _delete_chat(chat_id):
        return None

    async def _send_sse_request(method, url, headers, **kwargs):
        yield 'data: {"choices":[{"delta":{"content":"a"}}],"usage":{"input_tokens":10,"output_tokens":1,"total_tokens":11}}\n\n'
        yield 'data: {"choices":[{"delta":{"content":"b"}}],"usage":{"input_tokens":10,"output_tokens":3,"total_tokens":13}}\n\n'
        yield 'data: {"choices":[{"delta":{"role":"function","content":"Tool TaskUpdate does not exists."}}],"usage":{}}\n\n'

    monkeypatch.setattr(provider, "_create_chat", _create_chat)
    monkeypatch.setattr(provider, "_delete_chat", _delete_chat)
    monkeypatch.setattr(provider, "send_sse_request", _send_sse_request)
    monkeypatch.setattr(provider, "prepare_messages", lambda messages, tools_prompt: "hello")

    async def run():
        chunks = []
        async for chunk in provider._do_stream_chat("qwen3.6-plus", [{"role": "user", "content": "hi"}]):
            chunks.append(chunk)
        return chunks

    chunks = asyncio.run(run())
    usage_chunks = [chunk for chunk in chunks if chunk.get("usage")]

    assert len(usage_chunks) == 1
    assert usage_chunks[0]["usage"]["prompt_tokens"] == 10
    assert usage_chunks[0]["usage"]["completion_tokens"] == 3
    assert usage_chunks[0]["usage"]["total_tokens"] == 13
    assert all("usage" not in chunk for chunk in chunks if chunk.get("content"))


def test_qwen_tools_prompt_prefers_local_xml_tools(monkeypatch):
    provider = _make_provider(monkeypatch)
    prompt = provider.build_tools_prompt([
        {
            "type": "function",
            "function": {
                "name": "TaskUpdate",
                "description": "Update task status",
                "parameters": {
                    "type": "object",
                    "properties": {"taskId": {"type": "string"}},
                    "required": ["taskId"],
                },
            },
        }
    ])

    assert "TaskUpdate" in prompt
    assert "local client tools" in prompt
    assert "Do not call or emit Qwen/server-side function_call" in prompt
    assert "<tool_call>" in prompt
