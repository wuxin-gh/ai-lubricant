"""Qoder-only regression tests for text calls, including log 723257's shape."""
import asyncio
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

PATH = Path(__file__).resolve().parents[1] / "specs/channels/qoderwork.py"
if not PATH.exists():
    pytest.skip("Local Qoder spec not installed", allow_module_level=True)
spec = importlib.util.spec_from_file_location("qoder_recovery_test", PATH)
q = importlib.util.module_from_spec(spec)
spec.loader.exec_module(q)
TOOLS = [{"type": "function", "function": {"name": "Bash", "parameters": {
    "type": "object", "properties": {"command": {"type": "string"}}, "required": ["command"]}}}]
TEXT = json.dumps({"name": "Bash", "arguments": {"command": "pytest", "timeout": 150000}}) + "\n</tool_call>"


def test_recovers_exact_log_shape_without_altering_arguments():
    calls = q._recover_qoder_text_call(TEXT, TOOLS)
    assert calls[0]["function"]["name"] == "Bash"
    assert json.loads(calls[0]["function"]["arguments"]) == {"command": "pytest", "timeout": 150000}


@pytest.mark.parametrize("text", ["Example: " + TEXT, "```json\n" + TEXT + "\n```", TEXT[:-1],
    TEXT.replace('"Bash"', '"Unknown"'), TEXT.replace('"command"', '"other"'),
    '{"name":"Bash","arguments":[]}\n</tool_call>', TEXT + " explanation"])
def test_does_not_promote_examples_or_invalid_calls(text):
    assert q._recover_qoder_text_call(text, TOOLS) == []


def test_tag_inside_arguments_is_preserved():
    text = json.dumps({"name": "Bash", "arguments": {"command": "print('</tool_call>')"}}) + "</tool_call>"
    call = q._recover_qoder_text_call(text, TOOLS)[0]
    assert json.loads(call["function"]["arguments"])["command"] == "print('</tool_call>')"


def _event(delta=None, finish=None):
    chunk = {"choices": [{"delta": delta or {}, "finish_reason": finish}]}
    return "data:" + json.dumps({"body": json.dumps(chunk), "statusCodeValue": 200}) + "\n\n"


@pytest.mark.parametrize("mode", ["recover", "no_tools", "native", "length", "none"])
def test_stream_chat_wiring_and_terminal_order(monkeypatch, mode):
    async def ensure(*args, **kwargs):
        return False
    monkeypatch.setattr(q, "_ensure_dt", ensure)
    monkeypatch.setattr(q, "_ensure_machine_fields", lambda p: False)
    monkeypatch.setattr(q, "_cosy_headers", lambda *a, **k: {})

    async def send(*args, **kwargs):
        yield _event({"reasoning_content": "reason"})
        if mode == "native":
            yield _event({"tool_calls": [{"index": 0, "id": "native", "type": "function",
                                          "function": {"name": "Bash", "arguments": "{}"}}]})
        # Character boundaries exercise split JSON keys and closing tags.
        for char in TEXT:
            yield _event({"content": char})
        yield _event(finish="length" if mode == "length" else "stop")
        yield 'data:{"body":"[DONE]"}\n\n'

    p = SimpleNamespace(base_url="https://api1.qoder.sh", uid="test", send_sse_request=send,
                        tools_for_payload=lambda tools: tools)
    async def collect():
        return [frame async for frame in q.QoderWorkChannel.stream_chat(
            p, "test", [], tools=[] if mode == "no_tools" else TOOLS,
            tool_choice="none" if mode == "none" else "auto")]
    frames = asyncio.run(collect())
    calls = [c for f in frames for c in f.get("tool_calls", [])]
    content = "".join(f.get("content", "") for f in frames)
    if mode == "recover":
        assert len(calls) == 1 and content == ""
        assert [f["finish_reason"] for f in frames if "finish_reason" in f] == ["tool_calls"]
    else:
        assert content == TEXT
        assert len(calls) == (1 if mode == "native" else 0)
    assert frames[-1] == {"done": True}
    assert {"thinking": "reason"} in frames
