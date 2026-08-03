"""请求主链路重构接线测试（全 fake，无 PG/Redis/provider）。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import aiohttp
from fastapi import HTTPException

import main
from rate_limiter import ModelClientPool


class _Account:
    def __init__(self, route_info):
        self.last_route_info = route_info
        self.release_calls = 0

    async def release(self):
        self.release_calls += 1


async def _false_group(cls, model, snapshot=None):
    return False


async def _empty_defaults(model, *, snapshot=None):
    return {}


def _patch_common(monkeypatch, *, retries=1):
    snapshot = SimpleNamespace(generation=1)
    monkeypatch.setattr(main.model_catalog, "current_snapshot", lambda: snapshot)
    monkeypatch.setattr(main.config.Config, "is_model_group", classmethod(_false_group))
    monkeypatch.setattr(main.config.Config, "get_provider_retry_count", lambda provider: retries)
    monkeypatch.setattr(main.config.Config, "stream_incomplete_error_enabled", lambda: False)
    monkeypatch.setattr(main.config.Config, "get_rate_limit_status_codes", lambda provider: asyncio.sleep(0, result=[]))
    monkeypatch.setattr(main.config.Config, "get_non_retryable_parameter_errors", lambda: {})
    monkeypatch.setattr(main, "_request_defaults_from_metadata", _empty_defaults)
    monkeypatch.setattr(ModelClientPool, "get_model_providers", lambda model: ["p"])
    monkeypatch.setattr(ModelClientPool, "resolve_upstream_id", lambda provider, model: model)
    monkeypatch.setattr(ModelClientPool, "record_channel_failure", lambda *a, **k: None)
    monkeypatch.setattr(ModelClientPool, "record_account_failure", lambda *a, **k: None)
    monkeypatch.setattr(ModelClientPool, "record_account_success", lambda *a, **k: None)
    monkeypatch.setattr(ModelClientPool, "record_channel_ttft", lambda *a, **k: None)
    monkeypatch.setattr(ModelClientPool, "get_provider_pool", lambda provider: None)
    monkeypatch.setattr(main.request_log_writer, "enqueue_started", lambda **kwargs: None)
    monkeypatch.setattr(main, "_finalize_channel_attempt_log", lambda **kwargs: asyncio.sleep(0))


def test_dispatch_builds_request_context_without_applying_model_defaults(monkeypatch):
    defaults_called = []

    async def validate(body, api_key=None):
        return body["model"], body["messages"]

    async def defaults(model, kwargs, *, snapshot=None):
        defaults_called.append(model)
        return kwargs

    monkeypatch.setattr(main, "_validate_chat_request", validate)
    monkeypatch.setattr(main, "_apply_global_request_defaults", defaults)

    body = {"model": "m", "messages": [{"role": "user", "content": "hi"}], "stream": False}
    dispatch = asyncio.run(main.dispatch_entry(
        endpoint="/v1/chat/completions",
        body=body,
        headers={},
        api_key=None,
        api_key_name=None,
        request_protocol="openai",
        chat_method="chat",
    ))
    context = dispatch["context"]
    assert isinstance(context, main.RequestContext)
    assert context.original_model == "m"
    assert context.original_body == body
    assert defaults_called == []  # 入口不再固定模型默认参数；选中候选后才应用
    asyncio.run(dispatch["generator"].aclose())


def test_attempt_defaults_use_selected_routed_model_and_fresh_snapshot(monkeypatch):
    _patch_common(monkeypatch, retries=1)
    seen_defaults = []
    acquired = []

    async def defaults(model, *, snapshot=None):
        seen_defaults.append((model, snapshot.generation))
        return {"temperature": 0.7}

    monkeypatch.setattr(main, "_request_defaults_from_metadata", defaults)

    class Client:
        username = "acct"
        async def chat(self, model, messages, **kwargs):
            acquired.append((model, kwargs.get("temperature")))
            if len(acquired) == 1:
                raise aiohttp.ClientConnectionError("retry")
            yield {"choices": [{"message": {"content": "ok"}}]}

    accounts = []
    async def acquire(**kwargs):
        account = _Account({"provider": "p", "account": "acct", "routed_model": "routed"})
        accounts.append(account)
        return (Client(), "p", account), {}

    monkeypatch.setattr(main, "_acquire_client_with_routing_timing", acquire)

    async def collect():
        return [x async for x in main._chat_with_retry_for_model("requested", [], False)]

    asyncio.run(collect())
    assert seen_defaults == [("routed", 1), ("routed", 1)]
    assert acquired == [("routed", 0.7), ("routed", 0.7)]
    assert [a.release_calls for a in accounts] == [1, 1]


def test_empty_non_stream_response_does_not_retry(monkeypatch):
    _patch_common(monkeypatch, retries=2)
    acquire_calls = 0

    class Client:
        username = "acct"

        async def chat(self, model, messages, **kwargs):
            nonlocal acquire_calls
            acquire_calls += 1
            raise main.EmptyNonStreamResponseError("empty")
            yield

    account = _Account({"provider": "p", "account": "acct", "routed_model": "m"})

    async def acquire(**kwargs):
        return (Client(), "p", account), {}

    monkeypatch.setattr(main, "_acquire_client_with_routing_timing", acquire)

    async def collect():
        return [chunk async for chunk in main._chat_with_retry_for_model("m", [], False)]

    try:
        asyncio.run(collect())
    except main.HTTPException as exc:
        assert exc.status_code == 429
    assert acquire_calls == 1


def test_response_model_reloads_with_attempt_snapshot(monkeypatch):
    _patch_common(monkeypatch, retries=1)
    snapshots = [SimpleNamespace(generation=0), SimpleNamespace(generation=1), SimpleNamespace(generation=2)]
    snapshot_index = 0
    rewritten = []
    calls = 0

    def current_snapshot():
        nonlocal snapshot_index
        value = snapshots[min(snapshot_index, len(snapshots) - 1)]
        snapshot_index += 1
        return value

    async def is_group(cls, model, snapshot=None):
        return True

    async def resolve_group(cls, model, snapshot=None):
        return {"name": "group", "response_model": f"public-{snapshot.generation}"}

    async def response_model(cls, model, snapshot=None):
        return f"public-{snapshot.generation}"

    monkeypatch.setattr(main.model_catalog, "current_snapshot", current_snapshot)
    monkeypatch.setattr(main.config.Config, "is_model_group", classmethod(is_group))
    monkeypatch.setattr(main.config.Config, "resolve_model_group", classmethod(resolve_group))
    monkeypatch.setattr(main.config.Config, "get_model_group_response_model", classmethod(response_model))
    monkeypatch.setattr(main.config.Config, "get_model_group_models", classmethod(lambda cls, model, snapshot=None: asyncio.sleep(0, result=["m"])))

    class Client:
        username = "acct"
        async def chat(self, model, messages, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise aiohttp.ClientConnectionError("retry")
            yield {"choices": [{"message": {"content": "ok"}}]}

    async def acquire(**kwargs):
        account = _Account({"provider": "p", "account": "acct", "routed_model": "m"})
        return (Client(), "p", account), {}

    def rewrite(chunk, model, rewrite_nested=False):
        rewritten.append((model, rewrite_nested))
        return chunk

    monkeypatch.setattr(main, "_acquire_client_with_routing_timing", acquire)
    monkeypatch.setattr(main, "_stream_chunk_with_public_model", rewrite)

    async def collect():
        return [x async for x in main._chat_with_retry_for_model(
            "alias", [], False,
            _response_model_source="alias",
            _group_request_identity=True,
        )]

    asyncio.run(collect())
    # 第一次 attempt 使用 generation=1 但失败无输出；第二次使用 generation=2 并输出。
    assert rewritten == [("public-2", True)]


def test_stream_error_after_downstream_started_does_not_retry(monkeypatch):
    _patch_common(monkeypatch, retries=2)
    acquire_calls = 0

    class Client:
        username = "acct"
        async def chat(self, model, messages, **kwargs):
            yield "data: {\"choices\":[{\"delta\":{\"content\":\"hi\"}}]}\n\n"
            raise RuntimeError("broken after output")

    account = _Account({"provider": "p", "account": "acct", "routed_model": "m"})
    async def acquire(**kwargs):
        nonlocal acquire_calls
        acquire_calls += 1
        return (Client(), "p", account), {}

    monkeypatch.setattr(main, "_acquire_client_with_routing_timing", acquire)

    async def collect():
        chunks = []
        try:
            async for chunk in main._chat_with_retry_for_model("m", [], True):
                chunks.append(chunk)
        except main.StreamStartedChannelError as exc:
            return chunks, exc
        raise AssertionError("expected StreamStartedChannelError")

    chunks, exc = asyncio.run(collect())
    assert acquire_calls == 1
    assert any(isinstance(c, str) and "hi" in c for c in chunks)
    # 流已开始输出后上游报错：无法重试只能收尾，但绝不透传上游原始错误文案，
    # 与非流式最终 429 口径一致——统一 rate_limit + 标准 RETRYABLE_CLIENT_MESSAGE。
    assert "broken after output" not in str(exc)
    assert str(exc) == main.RETRYABLE_CLIENT_MESSAGE
    assert exc.status_code == 429
    assert exc.error_type == "rate_limit_error"
    assert account.release_calls == 1


def test_incomplete_stream_before_output_retries_next_candidate(monkeypatch):
    """空流/零 completion 在未向客户端输出前应切下一个候选重试，而不是直接 429。"""
    _patch_common(monkeypatch, retries=2)
    acquire_calls = 0

    class Client:
        username = "acct"

        async def chat(self, model, messages, **kwargs):
            nonlocal acquire_calls
            if acquire_calls == 1:
                raise main.IncompleteStreamError(
                    main.UPSTREAM_ZERO_COMPLETION_MESSAGE, "upstream_incomplete_usage"
                )
                yield
            else:
                yield 'data: {"choices":[{"delta":{"content":"ok"}}]}\n\n'

    account = _Account({"provider": "p", "account": "acct", "routed_model": "m"})

    async def acquire(**kwargs):
        nonlocal acquire_calls
        acquire_calls += 1
        return (Client(), "p", account), {}

    monkeypatch.setattr(main, "_acquire_client_with_routing_timing", acquire)

    async def collect():
        return [chunk async for chunk in main._chat_with_retry_for_model("m", [], True)]

    chunks = asyncio.run(collect())

    assert acquire_calls == 2, "不完整流应换下一个候选重试"
    assert any(isinstance(c, str) and "ok" in c for c in chunks)


def test_incomplete_stream_after_downstream_started_does_not_retry(monkeypatch):
    """已经向客户端发过字节后再判不完整：只能收尾，绝不能换渠道拼接输出。"""
    _patch_common(monkeypatch, retries=2)
    acquire_calls = 0

    class Client:
        username = "acct"

        async def chat(self, model, messages, **kwargs):
            yield 'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n'
            raise main.IncompleteStreamError(
                main.UPSTREAM_ZERO_COMPLETION_MESSAGE, "upstream_incomplete_usage"
            )

    account = _Account({"provider": "p", "account": "acct", "routed_model": "m"})

    async def acquire(**kwargs):
        nonlocal acquire_calls
        acquire_calls += 1
        return (Client(), "p", account), {}

    monkeypatch.setattr(main, "_acquire_client_with_routing_timing", acquire)

    async def collect():
        chunks = []
        try:
            async for chunk in main._chat_with_retry_for_model("m", [], True):
                chunks.append(chunk)
        except main.StreamStartedChannelError as exc:
            return chunks, exc
        raise AssertionError("expected StreamStartedChannelError")

    chunks, exc = asyncio.run(collect())
    assert acquire_calls == 1
    assert any(isinstance(c, str) and "hi" in c for c in chunks)
    assert exc.status_code == 429


def test_non_retryable_4xx_passthrough_without_retry(monkeypatch):
    _patch_common(monkeypatch, retries=2)
    monkeypatch.setattr(
        main.config.Config,
        "get_non_retryable_parameter_errors",
        lambda: {"params": ["metadata"]},
    )
    acquire_calls = 0

    class Client:
        username = "acct"
        async def chat(self, model, messages, **kwargs):
            raise HTTPException(
                status_code=400,
                detail={"error": {"type": "invalid_request_error", "param": "metadata", "message": "bad"}},
            )
            yield

    account = _Account({"provider": "p", "account": "acct", "routed_model": "m"})
    async def acquire(**kwargs):
        nonlocal acquire_calls
        acquire_calls += 1
        return (Client(), "p", account), {}

    monkeypatch.setattr(main, "_acquire_client_with_routing_timing", acquire)

    async def collect():
        with_status = None
        try:
            async for _ in main._chat_with_retry_for_model("m", [], False):
                pass
        except HTTPException as exc:
            with_status = exc.status_code
        return with_status

    assert asyncio.run(collect()) == 400
    assert acquire_calls == 1
    assert account.release_calls == 1
