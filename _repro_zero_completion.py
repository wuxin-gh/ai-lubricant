"""Reproduce v2: exercise the DICT-chunk path (what custom._do_stream_chat really yields)
and the chat_anthropic client-protocol path, with usage=None everywhere.
"""
import asyncio
import json
import sys

sys.path.insert(0, ".")

from providers.base import BaseProvider, IncompleteStreamError
from main import _accumulate_stream_usage, _chunk_has_stream_content, _validate_stream_completion

TOOL_CALL = {
    "index": 0, "id": "62ded5f5", "type": "function",
    "function": {"name": "Read", "arguments": '{"file_path":"d:\\\\code\\\\x.tsx","limit":40,"offset":1925}'},
}

# Exactly what custom._do_stream_chat's OpenAI branch yields for the user's upstream stream
DICT_CHUNKS = [
    {"content": "The", "thinking": "", "tool_calls": [], "usage": None, "finish_reason": None, "done": False},
    {"content": " classifier is temporarily", "thinking": "", "tool_calls": [], "usage": None, "finish_reason": None, "done": False},
    {"content": " unavailable for", "thinking": "", "tool_calls": [], "usage": None, "finish_reason": None, "done": False},
    {"content": " ", "thinking": "", "tool_calls": [], "usage": None, "finish_reason": None, "done": False},
    {"content": "Bash. Let me", "thinking": "", "tool_calls": [], "usage": None, "finish_reason": None, "done": False},
    {"content": " wait a", "thinking": "", "tool_calls": [], "usage": None, "finish_reason": None, "done": False},
    {"content": " moment and retry", "thinking": "", "tool_calls": [], "usage": None, "finish_reason": None, "done": False},
    {"content": ".", "thinking": "", "tool_calls": [], "usage": None, "finish_reason": None, "done": False},
    {"content": "", "thinking": "", "tool_calls": [TOOL_CALL], "usage": None, "finish_reason": "tool_calls", "done": False},
    {"content": "", "thinking": "", "tool_calls": [], "usage": None, "finish_reason": None, "done": True},
]


class _FakeDictProvider(BaseProvider):
    PROVIDER_NAME = "fake"

    def __init__(self, chunks):
        super().__init__("user", "password")
        self._chunks = chunks

    async def init_auth(self, is_check: bool = False) -> bool:
        return True

    async def check_auth(self) -> bool:
        return True

    async def fetch_upstream_model_list(self):
        return []

    async def _do_stream_chat(self, model_id, messages, **kwargs):
        yield {}
        for chunk in self._chunks:
            yield chunk

    async def _do_non_stream_chat(self, model_id, messages, **kwargs):  # pragma: no cover
        return {}


def replay_main_validation(out, label):
    accumulated_usage = {}
    stream_had_content = False
    for chunk in out:
        _accumulate_stream_usage(accumulated_usage, chunk)
        if not stream_had_content and _chunk_has_stream_content(chunk):
            stream_had_content = True
    print(f"[{label}] pieces={len(out)} stream_had_content={stream_had_content} accumulated={json.dumps(accumulated_usage, ensure_ascii=False)}")
    if accumulated_usage:
        try:
            _validate_stream_completion(accumulated_usage, stream_had_content)
            print(f"[{label}] => _validate_stream_completion PASS")
        except IncompleteStreamError as e:
            print(f"[{label}] => RAISED: {e}")
    else:
        print(f"[{label}] => accumulated empty, validation skipped")


async def _drain(gen):
    out = []
    async for piece in gen:
        out.append(piece)
    return out


def main():
    msgs = [{"role": "user", "content": "hi"}]

    print("=== 1) dict-chunk path via BaseProvider.chat (openai client protocol) ===")
    provider = _FakeDictProvider(DICT_CHUNKS)
    try:
        out = asyncio.run(_drain(provider.chat("z-ai/glm-5.2", msgs, stream=True, tools=[])))
        replay_main_validation(out, "openai-dict")
    except IncompleteStreamError as e:
        print(f"[openai-dict] chat RAISED: {e}")

    print()
    print("=== 2) chat_anthropic path (anthropic client protocol, e.g. Claude Code) ===")
    provider2 = _FakeDictProvider(DICT_CHUNKS)
    try:
        out2 = asyncio.run(_drain(provider2.chat_anthropic("z-ai/glm-5.2", msgs, stream=True, tools=[])))
        # print a compact view of anthropic events
        for piece in out2:
            if isinstance(piece, str):
                head = piece.split("\n")[0][:100]
                print("   ", head)
        replay_main_validation(out2, "anthropic")
    except IncompleteStreamError as e:
        print(f"[anthropic] chat_anthropic RAISED: {e}")


if __name__ == "__main__":
    main()
