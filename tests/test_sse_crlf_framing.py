import asyncio
from types import SimpleNamespace

import pytest

from providers.base import BaseProvider


def _collect_events(chunks):
    """Exercise the real byte framing without network or provider initialization."""
    async def iter_any():
        for chunk in chunks:
            yield chunk

    class ResponseContext:
        async def __aenter__(self):
            return SimpleNamespace(
                status=200, headers={}, content=SimpleNamespace(iter_any=iter_any),
            )

        async def __aexit__(self, *args):
            return False

    async def record_router_response_body(*args):
        pass

    session = SimpleNamespace(request=lambda *args, **kwargs: ResponseContext())
    provider = SimpleNamespace(
        proxy=None,
        _get_session=lambda: session,
        _stream_request_timeout=lambda: None,
        _stream_stall_timeout=lambda: 0,
        record_router_response_body=record_router_response_body,
    )

    async def collect():
        return [event async for event in BaseProvider.send_sse_request(
            provider, "GET", "https://example.test/stream", {},
        )]

    return asyncio.run(collect())


_NEWLINE_PAIRS = [("\n", "\n"), ("\r\n", "\r\n"), ("\n", "\r\n"), ("\r\n", "\n")]


@pytest.mark.parametrize("newlines", _NEWLINE_PAIRS)
@pytest.mark.parametrize("chunk_size", [1, 2, 7, None])
def test_sse_frames_preserve_lf_crlf_and_split_utf8(newlines, chunk_size):
    first, second = newlines
    events = [
        first.join(["event: assistant", 'data: {"text":"你好 🌍"}', "", ""]),
        second.join(["event: done", "data: {}", "", ""]),
    ]
    raw = "".join(events).encode("utf-8")
    size = chunk_size or len(raw)
    chunks = [raw[index:index + size] for index in range(0, len(raw), size)]

    assert _collect_events(chunks) == events


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_sse_frames_handle_every_single_chunk_boundary(newline):
    events = [
        newline.join(["event: assistant", 'data: {"text":"你好"}', "", ""]),
        newline.join(["event: done", "data: {}", "", ""]),
    ]
    raw = "".join(events).encode("utf-8")
    for split_at in range(1, len(raw)):
        assert _collect_events([raw[:split_at], raw[split_at:]]) == events


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_sse_frames_keep_unterminated_eof_tail(newline):
    event = newline.join(["event: assistant", 'data: {"text":"你好"}', "", ""])
    tail = "event: done" + newline + "data: {}"
    assert _collect_events([(event + tail).encode("utf-8")]) == [event, tail]
