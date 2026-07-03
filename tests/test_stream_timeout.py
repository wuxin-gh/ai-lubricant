import asyncio
from types import SimpleNamespace

from providers.base import BaseProvider


class DummyProvider(BaseProvider):
    PROVIDER_NAME = "dummy"
    BASE_URL = "https://example.com"

    async def init_auth(self, is_check: bool = False) -> bool:
        return True

    async def check_auth(self) -> bool:
        return True

    async def fetch_upstream_model_list(self, retry=0) -> list[dict]:
        return []

    async def _do_stream_chat(self, model_id: str, messages: list[dict], **kwargs):
        if False:
            yield {}

    async def _do_non_stream_chat(self, model_id: str, messages: list[dict], **kwargs) -> dict:
        return {}


class FakeResponse:
    def __init__(self):
        self.status = 200
        self.headers = {}
        self.charset = "utf-8"
        self.content = SimpleNamespace(iter_any=self._iter_any)

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def read(self):
        return b""

    async def _iter_any(self):
        if False:
            yield b""


class FakeSession:
    def __init__(self):
        self.closed = False
        self.request_calls = []

    def request(self, method, url, **kwargs):
        self.request_calls.append((method, url, kwargs))
        return FakeResponse()


class FakeClientSessionFactory:
    def __init__(self):
        self.sessions = []
        self.timeout = None

    def __call__(self, *args, **kwargs):
        self.timeout = kwargs.get("timeout")
        session = FakeSession()
        self.sessions.append(session)
        return session


async def _collect_events(provider: BaseProvider):
    events = []
    async for event in provider.send_sse_request(
        "POST",
        "https://example.com/stream",
        {"accept": "text/event-stream"},
        data="{}",
    ):
        events.append(event)
    return events


def test_send_sse_request_applies_stream_timeout(monkeypatch):
    provider = DummyProvider("u", "p", timeout=45)
    factory = FakeClientSessionFactory()
    monkeypatch.setattr("providers.base.aiohttp.ClientSession", factory)
    monkeypatch.setattr("providers.base.make_insecure_connector", lambda: None)

    asyncio.run(_collect_events(provider))

    assert factory.sessions, "expected a client session to be created"
    assert factory.timeout is not None
    assert factory.timeout.total is None
    assert factory.timeout.sock_read == 45
    method, url, request_kwargs = factory.sessions[0].request_calls[0]
    assert method == "POST"
    assert url == "https://example.com/stream"
    assert request_kwargs["timeout"].sock_read == 45


def test_send_sse_request_without_timeout(monkeypatch):
    provider = DummyProvider("u", "p")
    factory = FakeClientSessionFactory()
    monkeypatch.setattr("providers.base.aiohttp.ClientSession", factory)
    monkeypatch.setattr("providers.base.make_insecure_connector", lambda: None)

    asyncio.run(_collect_events(provider))

    assert factory.timeout is not None
    assert factory.timeout.total is None
    assert factory.timeout.sock_read is None
    _, _, request_kwargs = factory.sessions[0].request_calls[0]
    assert request_kwargs["timeout"] is None
