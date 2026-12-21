"""渠道内部会话元数据：纯函数 + 网关真实重试编排契约（全 fake，不发任何请求）。"""

import ast
import asyncio
import hashlib
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _helper():
    # 只执行纯函数，避免导入网关时初始化 server/数据库等环境。
    source = ROOT / "llm/gateway/_helpers.py"
    tree = ast.parse(source.read_text())
    func = next(node for node in tree.body if isinstance(node, ast.FunctionDef)
                and node.name == "_build_channel_session_context")
    namespace = {"hashlib": hashlib}
    exec(compile(ast.Module(body=[func], type_ignores=[]), str(source), "exec"), namespace)
    return namespace[func.name]


def test_key_id_is_preferred_and_raw_key_is_not_in_context():
    build = _helper()
    context = build("  conversation-1  ", 42, "test-secret-not-a-real-key")
    assert context == {"session_id": "conversation-1", "caller_id": "api_key_id:42"}
    assert "test-secret-not-a-real-key" not in repr(context)
    assert build("conversation-1", 43, "test-secret-not-a-real-key") != context


def test_fallback_is_stable_digest_and_isolates_callers():
    build = _helper()
    context = build("s", None, "test-caller-a")
    assert context == {
        "session_id": "s",
        "caller_id": "api_key_sha256:" + hashlib.sha256(b"test-caller-a").hexdigest(),
    }
    assert context == build("s", None, "test-caller-a")
    assert context != build("s", None, "test-caller-b")
    assert "test-caller-a" not in repr(context)


def test_missing_identity_is_explicit_and_results_are_fresh():
    build = _helper()
    assert build(None, None, None) == {"session_id": "", "caller_id": ""}
    first = build("s", None, None)
    first["caller_id"] = "changed"
    assert build("s", None, None) == {"session_id": "s", "caller_id": ""}


def _capture_attempt_kwargs(monkeypatch, **retry_kwargs):
    """跑一轮真实网关重试编排（全 fake，不发上游），返回渠道收到的 attempt_kwargs。"""
    import main
    from llm.gateway import endpoints as gw
    from rate_limiter import ModelClientPool

    async def _no_group(cls, model, snapshot=None):
        return False

    async def _no_defaults(model, *, snapshot=None):
        return {}

    async def _no_log(**kwargs):
        return None

    snapshot = SimpleNamespace(generation=1)
    monkeypatch.setattr(main.model_catalog, "current_snapshot", lambda: snapshot)
    monkeypatch.setattr(main.config.Config, "is_model_group", classmethod(_no_group))
    monkeypatch.setattr(main.config.Config, "get_global_retry_count", lambda: 0)
    monkeypatch.setattr(main.config.Config, "get_provider_retry_count", lambda provider: 0)
    monkeypatch.setattr(main.config.Config, "get_provider_extra_retry_status_codes", lambda provider: set())
    monkeypatch.setattr(main.config.Config, "stream_incomplete_error_enabled", lambda: False)
    monkeypatch.setattr(main.config.Config, "get_rate_limit_status_codes",
                        lambda provider: asyncio.sleep(0, result=[]))
    monkeypatch.setattr(main.config.Config, "get_non_retryable_parameter_errors", lambda: {})
    monkeypatch.setattr(main.config.Config, "get_compiled_output_interception_patterns", lambda: [])
    monkeypatch.setattr(main.config.Config, "system_debug_enabled", lambda: False)
    monkeypatch.setattr(gw, "_request_defaults_from_metadata", _no_defaults)

    async def _key_ok(api_key, is_test=False):
        return None

    monkeypatch.setattr(gw, "_recheck_api_key_state", _key_ok)
    monkeypatch.setattr(ModelClientPool, "get_model_providers", lambda model: ["p"])
    monkeypatch.setattr(ModelClientPool, "resolve_upstream_id", lambda provider, model: model)
    for name in ("record_channel_failure", "record_account_failure",
                 "record_account_success", "record_channel_ttft"):
        monkeypatch.setattr(ModelClientPool, name, lambda *args, **kwargs: None)
    monkeypatch.setattr(ModelClientPool, "get_provider_pool", lambda provider: None)
    monkeypatch.setattr(main.request_log_writer, "enqueue_started", lambda **kwargs: None)
    monkeypatch.setattr(gw, "_finalize_channel_attempt_log", _no_log)

    captured: dict = {}

    class _Account:
        last_route_info = {"provider": "p", "account": "acct", "routed_model": "m"}

        async def release(self):
            return None

    class _Client:
        username = "acct"

        async def chat(self, model, messages, **kwargs):
            captured.update(kwargs)
            yield {"choices": [{"message": {"content": "ok"}}]}

    async def _acquire(**kwargs):
        return (_Client(), "p", _Account()), {}

    monkeypatch.setattr(gw, "_acquire_client_with_routing_timing", _acquire)

    async def _collect():
        return [chunk async for chunk in main._chat_with_retry_for_model(
            "m", [{"role": "user", "content": "hi"}], False, **retry_kwargs
        )]

    asyncio.run(_collect())
    return captured


def test_gateway_passes_channel_session_context_without_raw_key(monkeypatch):
    """client_session_id/api_key_id 被网关 pop 掉，改由内部字段成对透传给渠道。"""
    captured = _capture_attempt_kwargs(
        monkeypatch,
        request_id="req_test",
        client_session_id="conv-1",
        api_key_id=12345,
        api_key="test-secret-not-a-real-key",
    )
    assert captured["_channel_session_context"] == {
        "session_id": "conv-1",
        "caller_id": "api_key_id:12345",
    }
    # 原字段仍按既有契约 pop 掉，不重新暴露给渠道。
    assert "client_session_id" not in captured
    assert "session_id" not in captured
    assert "api_key_id" not in captured
    assert "api_key" not in captured
    assert "test-secret-not-a-real-key" not in repr(captured)


def test_gateway_caller_id_falls_back_to_key_digest_and_isolates_callers(monkeypatch):
    first = _capture_attempt_kwargs(
        monkeypatch, client_session_id="conv-1", api_key="test-caller-a"
    )["_channel_session_context"]
    second = _capture_attempt_kwargs(
        monkeypatch, client_session_id="conv-1", api_key="test-caller-b"
    )["_channel_session_context"]
    assert first["session_id"] == "conv-1"
    assert first["caller_id"] == "api_key_sha256:" + hashlib.sha256(b"test-caller-a").hexdigest()
    assert first["caller_id"] != second["caller_id"]


def test_gateway_channel_session_context_is_empty_without_identity(monkeypatch):
    captured = _capture_attempt_kwargs(monkeypatch)
    assert captured["_channel_session_context"] == {"session_id": "", "caller_id": ""}


def test_framework_payload_allowlists_do_not_contain_internal_context():
    tree = ast.parse((ROOT / "providers/custom.py").read_text())
    provider = next(node for node in tree.body if isinstance(node, ast.ClassDef)
                    and node.name == "CustomProvider")
    lists = [node.value for node in provider.body if isinstance(node, ast.Assign)
             and any(isinstance(target, ast.Name) and "PAYLOAD_KEYS" in target.id
                     for target in node.targets)]
    assert lists
    assert all("_channel_session_context" not in ast.literal_eval(keys) for keys in lists)
