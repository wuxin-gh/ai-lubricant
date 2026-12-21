"""请求明细（channel_retry_attempts）与主日志收敛口径的离线回归测试。

全部打桩，不连 DB / ClickHouse / Redis / 上游：

* 一个客户端请求只写一条 request_logs —— `_chat_with_retry_for_model` 无论内层
  同账号重试还是外层换候选，都只 enqueue_started / enqueue_finalized 各一次；
* 每次真实上游请求都在同一条日志的 `channel_retry_attempts` 里留一条明细，
  带这一轮的请求骨架 + 返回体（脱敏、限长）；
* 不可重试的客户端错误 / 重试次数耗尽都只收尾一次；
* 退款语义：新候选失败、内层重试未耗尽时不动候选级资源（不 release、不排除账号、
  不冻结），只有整个请求结束才回滚一次；已服务后取消不退预占；
* 客户端取消走取消收尾，明细仍记一行、主日志仍只写一次。

只测 `llm/gateway/endpoints.py` 现有实现，不修改被测代码。
"""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import aiohttp
import pytest
from fastapi import HTTPException

import main
import retry_policy as rp
from llm.gateway import endpoints as _gw
from providers import outbound_log
from rate_limiter import ModelClientPool

PROVIDER = "p1"
PROVIDER_2 = "p2"
ACCOUNT = "acct-a"
ACCOUNT_2 = "acct-b"
REQUEST_ID = "req-1"


# ── 打桩 ────────────────────────────────────────────────────────────────────

class _FakeAccount:
    """acquire 返回的 account_client：只提供 last_route_info 与 release。"""

    def __init__(self, route_info: dict):
        self.last_route_info = route_info
        self.release_calls = 0

    async def release(self):
        self.release_calls += 1


class _Harness:
    """一次请求的全部假依赖与观测点。"""

    def __init__(self, *, providers, clients):
        self.providers = list(providers)      # acquire 依次返回的渠道
        self.clients = list(clients)          # 与 providers 一一对应的 client
        self.acquire_calls: list[tuple] = []  # 每次 acquire 的 (model, tried_accounts 快照)
        self.accounts: list[_FakeAccount] = []
        self.events: list[tuple] = []         # ("started"/"finalized", kwargs)
        self.health: list[tuple] = []         # 健康度/冻结收口（必须一次都不发生）
        self.freezes: list[dict] = []         # pool.apply_freeze_policy 调用
        self.pool_calls: list[tuple] = []
        self.pool = SimpleNamespace(
            apply_channel_error=lambda username, error, model_id=None: None,
            apply_freeze_policy=self._freeze_policy,
            handle_response_error=self._handle_response_error,
            mark_account_exception=self._mark_account_exception,
        )

    # --- pool 观测 ----------------------------------------------------------
    def _freeze_policy(self, username, **kwargs):
        self.freezes.append({"username": username, **kwargs})
        return True

    def _handle_response_error(self, username, status_code, reason, model_id=None):
        self.pool_calls.append(("handle_response_error", username, status_code))

    def _mark_account_exception(self, username, **kwargs):
        self.pool_calls.append(("mark_account_exception", username))

    # --- 观测结果 -----------------------------------------------------------
    def started(self) -> list[dict]:
        return [kw for kind, kw in self.events if kind == "started"]

    def finalized(self) -> list[dict]:
        return [kw for kind, kw in self.events if kind == "finalized"]

    async def acquire(self, tried_accounts, *args, **kwargs):
        index = len(self.acquire_calls)
        assert index < len(self.providers), "acquire 次数超过测试预设的候选数"
        provider = self.providers[index]
        client = self.clients[index]
        # tried_accounts 是同一个 list 对象：必须快照，否则断言时已被后续追加污染。
        self.acquire_calls.append((provider, list(tried_accounts or [])))
        route_info = {
            "provider": provider,
            "account": getattr(client, "username", ACCOUNT),
            "requested_model": "m1",
            "routed_model": "m1",
            "public_model_id": "m1",
            "upstream_model_id": "upstream-m1",
        }
        account = _FakeAccount(route_info)
        self.accounts.append(account)
        return (client, provider, account), {}


def _install(monkeypatch, harness: _Harness, *, outer_retries: int = 3, inner_retries: int = 0, snapshot_generation: int = 1):
    snapshot = SimpleNamespace(generation=snapshot_generation)

    async def _false_group(cls, model=None, snapshot=None):
        return False

    async def _empty_defaults(model, *, snapshot=None):
        return {}

    async def _no_key_state(api_key, is_test=False):
        return None

    monkeypatch.setattr(main.model_catalog, "current_snapshot", lambda: snapshot)
    monkeypatch.setattr(main.config.Config, "is_model_group", classmethod(_false_group))
    monkeypatch.setattr(main.config.Config, "get_global_retry_count", lambda: outer_retries)
    monkeypatch.setattr(main.config.Config, "get_provider_retry_count", lambda provider: inner_retries)
    monkeypatch.setattr(main.config.Config, "get_provider_extra_retry_status_codes", lambda provider: set())
    monkeypatch.setattr(main.config.Config, "get_non_retryable_parameter_errors", lambda: {})
    monkeypatch.setattr(main.config.Config, "context_overflow_not_retryable_enabled", lambda: True)
    monkeypatch.setattr(main.config.Config, "stream_incomplete_error_enabled", lambda: False)
    monkeypatch.setattr(main.config.Config, "get_compiled_output_interception_patterns", lambda: [])
    monkeypatch.setattr(main.config.Config, "system_debug_enabled", lambda: False)
    monkeypatch.setattr(_gw, "_request_defaults_from_metadata", _empty_defaults)
    monkeypatch.setattr(_gw, "_recheck_api_key_state", _no_key_state)
    # 选路：直接给出 harness 预置的 (client, provider, account)，记录 tried_accounts 快照。
    monkeypatch.setattr(_gw, "_acquire_client_with_routing_timing", harness.acquire)
    monkeypatch.setattr(ModelClientPool, "get_model_providers", lambda model: list(harness.providers))
    monkeypatch.setattr(ModelClientPool, "resolve_upstream_id", lambda provider, model: "upstream-m1")
    monkeypatch.setattr(ModelClientPool, "get_provider_pool", lambda provider: harness.pool)

    def _record_health(kind):
        def _inner(*args, **kwargs):
            harness.health.append((kind, args, kwargs))
        return _inner

    monkeypatch.setattr(ModelClientPool, "record_channel_failure", _record_health("channel_failure"))
    monkeypatch.setattr(ModelClientPool, "record_account_failure", _record_health("account_failure"))
    monkeypatch.setattr(ModelClientPool, "record_account_success", _record_health("account_success"))
    monkeypatch.setattr(ModelClientPool, "record_channel_ttft", _record_health("channel_ttft"))
    # ---- 真实日志链路（只截获入队，不写任何库）----
    monkeypatch.setattr(main.request_log_writer, "enqueue_started", lambda **kwargs: harness.events.append(("started", kwargs)))
    monkeypatch.setattr(main.request_log_writer, "enqueue_finalized", lambda **kwargs: harness.events.append(("finalized", kwargs)))
    monkeypatch.setattr(_gw, "take_outbound_proxy", lambda: None)


class _SequenceClient:
    """按顺序回放每一轮上游行为：Exception 实例=抛出，list/dict=产出响应块。"""

    def __init__(self, username: str, script: list):
        self.username = username
        self.script = list(script)
        self.calls = 0
        self.last_route_info = {
            "provider": PROVIDER,
            "account": username,
            "requested_model": "m1",
            "routed_model": "m1",
            "public_model_id": "m1",
            "upstream_model_id": "upstream-m1",
        }

    async def chat(self, model, messages, **kwargs):
        index = min(self.calls, len(self.script) - 1)
        self.calls += 1
        outcome = self.script[index]
        if isinstance(outcome, Exception):
            raise outcome
        items = outcome if isinstance(outcome, list) else [outcome]
        for item in items:
            yield item


def _ok_body(text: str = "ok", model: str = "upstream-m1") -> dict:
    return {
        "id": "chatcmpl-1",
        "model": model,
        "choices": [{"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18},
    }


def _sse_ok(text: str = "ok") -> str:
    return "data: " + json.dumps({
        "id": "chatcmpl-s",
        "model": "upstream-m1",
        "choices": [{"index": 0, "delta": {"content": text}, "finish_reason": None}],
    }) + "\n\n"


def _upstream_error(status: int, message: str, *, echo: dict | None = None) -> HTTPException:
    body = {"error": {"message": message, "type": "upstream_error"}}
    if echo:
        body["echo"] = echo
    return HTTPException(status_code=status, detail=body)


def _run(coro_factory):
    return asyncio.run(coro_factory())


async def _collect(model: str = "m1", stream: bool = False):
    chunks = []
    async for chunk in main._chat_with_retry_for_model(
        model, [{"role": "user", "content": "hi"}], stream,
        request_id=REQUEST_ID,
        request_headers={"x-client": "pytest"},
        client_request_path="/v1/chat/completions",
        client_request_body={"model": model, "messages": [{"role": "user", "content": "hi"}]},
    ):
        chunks.append(chunk)
    return chunks


def _attempts(finalized_payload: dict) -> list[dict]:
    return finalized_payload["channel_retry_attempts"]

# ── 主日志收敛：一个客户端请求只有一条日志 ───────────────────────────────────

def test_outer_candidate_switch_success_writes_single_log_with_two_attempts(monkeypatch):
    """外层 p1 失败 → p2 成功：started/finalized 各一次，两条明细各带自己的渠道与返回。"""
    first = _SequenceClient(ACCOUNT, [_upstream_error(502, "first upstream boom")])
    second = _SequenceClient(ACCOUNT_2, [_ok_body("from p2")])
    harness = _Harness(providers=[PROVIDER, PROVIDER_2], clients=[first, second])
    _install(monkeypatch, harness, outer_retries=1, inner_retries=0)

    chunks = _run(_collect)

    # 主日志：整个请求只有一条 started + 一条 finalized，且共用同一个 attempt 身份。
    assert [kind for kind, _ in harness.events] == ["started", "finalized"]
    started, finalized = harness.started()[0], harness.finalized()[0]
    assert started["request_id"] == finalized["request_id"] == REQUEST_ID
    assert started["attempt_key"] == finalized["attempt_key"]
    assert started["attempt_no"] == finalized["attempt_no"] == 1
    payload = finalized["payload"]
    assert payload["success"] is True and payload["status"] == "ok"
    assert payload["provider_name"] == PROVIDER_2
    assert payload["account_username"] == ACCOUNT_2
    # 两条明细：第 1 轮 p1 失败、第 2 轮 p2 成功，各自独立。
    attempts = _attempts(payload)
    assert [item["attempt_no"] for item in attempts] == [1, 2]
    assert [(item["status"], item["provider_name"], item["account_username"]) for item in attempts] == [
        ("error", PROVIDER, ACCOUNT),
        ("success", PROVIDER_2, ACCOUNT_2),
    ]
    assert attempts[0]["upstream_status"] == 502
    assert "first upstream boom" in attempts[0]["error"]
    assert attempts[0]["response_body"]["error"]["message"] == "first upstream boom"
    assert attempts[1]["upstream_status"] == 200
    assert attempts[1]["error"] == ""
    assert attempts[1]["response_body"]["choices"][0]["message"]["content"] == "from p2"
    # 两条明细是独立对象，不是同一个 dict 被改两次。
    assert attempts[0] is not attempts[1]
    assert attempts[0]["started_at"] != attempts[1]["started_at"] or attempts[0]["attempt_no"] != attempts[1]["attempt_no"]
    # started payload 在首轮就落库（requesting），明细当时还为空。
    assert _attempts(started["payload"]) == []
    # 重试身份：第一条明细的候选序号是 0，第二条是 1。
    assert attempts[0]["attempt_no"] + 1 == attempts[1]["attempt_no"]
    # 客户端拿到的是 p2 的响应。
    assert any(isinstance(c, dict) and c.get("choices") for c in chunks)
    # 换候选：第一个候选回滚一次、第二个候选成功释放一次。
    assert [a.release_calls for a in harness.accounts] == [1, 1]
    # 正常请求（is_test=False）：失败记健康度（这是既有语义，不在本次收敛范围内）。
    assert ("channel_failure",) == tuple(item[0] for item in harness.health if item[0] == "channel_failure")


def test_inner_same_account_retry_success_writes_single_log_with_two_attempts(monkeypatch):
    """同账号内层失败 → 成功：同样只有一次 started/finalized，明细两条且账号相同。"""
    client = _SequenceClient(ACCOUNT, [_upstream_error(429, "slow down"), _ok_body("recovered")])
    harness = _Harness(providers=[PROVIDER], clients=[client])
    _install(monkeypatch, harness, outer_retries=0, inner_retries=1)

    _run(_collect)

    assert [kind for kind, _ in harness.events] == ["started", "finalized"]
    payload = harness.finalized()[0]["payload"]
    assert payload["success"] is True
    attempts = _attempts(payload)
    assert [item["status"] for item in attempts] == ["error", "success"]
    assert [item["attempt_no"] for item in attempts] == [1, 2]
    assert {item["account_username"] for item in attempts} == {ACCOUNT}
    assert attempts[0]["upstream_status"] == 429
    assert attempts[1]["response_body"]["choices"][0]["message"]["content"] == "recovered"
    # 内层重试复用同一候选：只 acquire 一次、只 release 一次。
    assert len(harness.acquire_calls) == 1
    assert [a.release_calls for a in harness.accounts] == [1]
    # 内层重试期间不做候选级收口：不冻结、不排除账号（tried_accounts 始终为空）。
    assert harness.freezes == []
    assert harness.pool_calls == []
    assert harness.acquire_calls[0][1] == []


def test_inner_retry_exhausted_switch_candidate_keeps_one_log(monkeypatch):
    """内层耗尽后再换候选并成功：仍是同一条日志，明细按真实请求顺序 1..3。"""
    first = _SequenceClient(ACCOUNT, [_upstream_error(502, "boom-1"), _upstream_error(503, "boom-2")])
    second = _SequenceClient(ACCOUNT_2, [_ok_body("p2 ok")])
    harness = _Harness(providers=[PROVIDER, PROVIDER_2], clients=[first, second])
    _install(monkeypatch, harness, outer_retries=1, inner_retries=1)

    _run(_collect)

    assert [kind for kind, _ in harness.events] == ["started", "finalized"]
    payload = harness.finalized()[0]["payload"]
    attempts = _attempts(payload)
    assert [item["attempt_no"] for item in attempts] == [1, 2, 3]
    assert [item["status"] for item in attempts] == ["error", "error", "success"]
    assert [item["provider_name"] for item in attempts] == [PROVIDER, PROVIDER, PROVIDER_2]
    assert [item["upstream_status"] for item in attempts] == [502, 503, 200]
    # 外层换候选时第二个候选要能知道自己被排除：tried_accounts 只在换候选后非空。
    assert harness.acquire_calls[0][1] == []
    assert harness.acquire_calls[1][1] == [(PROVIDER, ACCOUNT)]
# ── 终态：只收尾一次，不再发上游请求 ────────────────────────────────────────

def test_non_retryable_client_error_finalizes_once_and_stops(monkeypatch):
    """不可重试的 400（参数错）：不换候选、不内层重试，日志 exactly once。"""
    detail = {"error": {"type": "invalid_request_error", "param": "metadata", "message": "unsupported parameter"}}
    client = _SequenceClient(ACCOUNT, [HTTPException(status_code=400, detail=detail), _ok_body("never")])
    harness = _Harness(providers=[PROVIDER, PROVIDER_2], clients=[client, client])
    _install(monkeypatch, harness, outer_retries=3, inner_retries=2)
    monkeypatch.setattr(main.config.Config, "get_non_retryable_parameter_errors", lambda: {"params": ["metadata"]})

    with pytest.raises(HTTPException) as excinfo:
        _run(_collect)

    assert excinfo.value.status_code == 400
    assert client.calls == 1, "不可重试错误只发一次上游请求"
    assert len(harness.acquire_calls) == 1
    assert [kind for kind, _ in harness.events] == ["started", "finalized"]
    payload = harness.finalized()[0]["payload"]
    assert payload["success"] is False and payload["status"] == "error"
    attempts = _attempts(payload)
    assert len(attempts) == 1
    assert attempts[0]["status"] == "error" and attempts[0]["upstream_status"] == 400
    assert attempts[0]["response_body"]["error"]["param"] == "metadata"
    # 终态一次：预占回滚一次，不重试也不记成功。
    assert [a.release_calls for a in harness.accounts] == [1]
    assert not any(item[0] == "account_success" for item in harness.health)


def test_outer_retries_exhausted_finalizes_once_with_all_attempts(monkeypatch):
    """外层重试次数耗尽：统一 429 retry_exhausted，日志 exactly once，明细覆盖全部请求。"""
    clients = [
        _SequenceClient(ACCOUNT, [_upstream_error(502, "first boom")]),
        _SequenceClient(ACCOUNT_2, [_upstream_error(503, "second boom")]),
    ]
    harness = _Harness(providers=[PROVIDER, PROVIDER_2], clients=clients)
    _install(monkeypatch, harness, outer_retries=1, inner_retries=0)

    with pytest.raises(HTTPException) as excinfo:
        _run(_collect)

    terminal = excinfo.value
    assert terminal.status_code == 429
    assert terminal.detail["code"] == "retry_exhausted"
    # 上游原文绝不透传给客户端。
    assert "first boom" not in json.dumps(terminal.detail, ensure_ascii=False)
    assert "second boom" not in json.dumps(terminal.detail, ensure_ascii=False)
    assert [kind for kind, _ in harness.events] == ["started", "finalized"]
    payload = harness.finalized()[0]["payload"]
    assert payload["success"] is False
    assert payload["error"], "终态日志必须带上最后一次失败原因"
    attempts = _attempts(payload)
    assert [item["attempt_no"] for item in attempts] == [1, 2]
    assert [item["status"] for item in attempts] == ["error", "error"]
    assert [item["response_body"]["error"]["message"] for item in attempts] == ["first boom", "second boom"]
    assert [a.release_calls for a in harness.accounts] == [1, 1]


def test_terminal_without_any_account_writes_no_log(monkeypatch):
    """acquire 就失败（无可用账号）：没有任何上游请求，不写 started/finalized，原样冒泡。"""
    from rate_limiter import NoAvailableAccountError

    harness = _Harness(providers=[PROVIDER], clients=[_SequenceClient(ACCOUNT, [_ok_body()])])
    _install(monkeypatch, harness, outer_retries=3, inner_retries=2)

    async def _no_account(*args, **kwargs):
        harness.acquire_calls.append(("none", list(args[0]) if args else None))
        raise NoAvailableAccountError(429, "no eligible account", code="no_available_account")

    monkeypatch.setattr(_gw, "_acquire_client_with_routing_timing", _no_account)

    with pytest.raises(NoAvailableAccountError):
        _run(_collect)

    assert harness.events == [], "没有上游请求就不该留下 requesting 行"
    assert len(harness.acquire_calls) == 1, "选路失败不重复 acquire，交给外层组编排"


# ── 明细 helper：脱敏 / 限长 / 冻结（按引用快照）────────────────────────────

def _append(attempts, **overrides):
    kwargs = dict(
        attempt_no=len(attempts) + 1,
        started_at=1000.0,
        success=True,
        upstream_status=200,
        provider_name=PROVIDER,
        account_username=ACCOUNT,
        model="m1",
    )
    kwargs.update(overrides)
    _gw._append_channel_retry_attempt(attempts, **kwargs)
    return attempts[-1]


def test_attempt_entry_drops_credentials_but_keeps_usage_numbers():
    """返回体按键名整体遮蔽凭据；token 用量字段不受影响。"""
    attempts: list[dict] = []
    entry = _append(attempts, response_body={
        "id": "chatcmpl-1",
        "token": "test-token-value",
        "nested": {"secret": "test-secret-value", "password": "test-password-value"},
        "usage": {"prompt_tokens": 12, "completion_tokens": 34, "total_tokens": 46},
    })

    dumped = json.dumps(entry, ensure_ascii=False)
    assert "test-token-value" not in dumped
    assert "test-secret-value" not in dumped
    assert "test-password-value" not in dumped
    assert entry["response_body"]["nested"]["secret"] == "***"
    assert entry["response_body"]["nested"]["password"] == "***"
    # 精确键名口径：只认凭据键，用量字段原样保留。
    assert entry["response_body"]["usage"] == {"prompt_tokens": 12, "completion_tokens": 34, "total_tokens": 46}
    assert not entry.get("response_truncated", False)


def test_attempt_entry_unknown_non_json_values_degrade_to_strings():
    """不可序列化的值不会让整条 jsonb 写入失败（降级成字符串）。"""
    attempts: list[dict] = []
    entry = _append(attempts, response_body={"blob": b"\x00\x01", "when": object()})

    assert isinstance(entry["response_body"]["blob"], str)
    assert isinstance(entry["response_body"]["when"], str)
    json.dumps(entry)  # 必须可序列化


def test_attempt_entry_truncates_oversized_object_body_with_marker():
    """超长对象：有界快照 + 原始长度，不静默丢；条目本身仍可写入 JSON。"""
    attempts: list[dict] = []
    big = {"text": "x" * (_gw._RETRY_ATTEMPT_RESPONSE_MAX_CHARS + 500)}
    entry = _append(attempts, response_body=big)

    assert entry["response_truncated"] is True
    assert entry["response_chars"] > _gw._RETRY_ATTEMPT_RESPONSE_MAX_CHARS
    assert len(json.dumps(entry["response_body"])) < _gw._RETRY_ATTEMPT_RESPONSE_MAX_CHARS + 100
    json.dumps(entry)


def test_attempt_entry_truncates_oversized_text_body():
    """超长文本：截到上限并显式标注。"""
    attempts: list[dict] = []
    entry = _append(attempts, response_body="y" * (_gw._RETRY_ATTEMPT_RESPONSE_MAX_CHARS + 10))

    assert entry["response_truncated"] is True
    assert len(entry["response_body"]) <= _gw._RETRY_ATTEMPT_RESPONSE_MAX_CHARS + len("...[truncated]")


def test_attempt_entry_keeps_small_body_verbatim_and_returns_per_attempt_objects():
    """小返回体原样保留；两条明细互不共享引用（改一条不影响另一条）。"""
    attempts: list[dict] = []
    first = _append(attempts, success=False, upstream_status=502, response_body={"error": {"message": "boom"}})
    second = _append(attempts, response_body={"choices": [{"message": {"content": "ok"}}]})

    assert [item["attempt_no"] for item in attempts] == [1, 2]
    assert first is not second
    assert first["response_body"] == {"error": {"message": "boom"}}
    assert second["response_body"] == {"choices": [{"message": {"content": "ok"}}]}
    assert first["status"] == "error" and second["status"] == "success"
# ── 预占语义：内层重试不动候选资源，整个请求结束才结算一次 ────────────────────

class _LeaseProbe:
    """假 lease：只被 CandidateReservation 读 settled/rolled_back 标志。"""

    test_probe = False
    reservation_id = "reservation-1"
    local_fallback = False
    resolved_amounts: dict = {}

    def __init__(self):
        self.reserved_amounts: dict = {}
        self.window_ids: dict = {}
        self.subject = SimpleNamespace(
            routed_model="m1", model="m1", provider=PROVIDER, account=ACCOUNT,
            account_key=f"acct:{PROVIDER}:{ACCOUNT}",
        )
        self.settled = False
        self.rolled_back = False


class _LeaseAccount(_FakeAccount):
    def __init__(self, route_info: dict, lease: _LeaseProbe):
        super().__init__(route_info)
        self._lease = lease

    def current_limit_lease(self):
        return self._lease


def test_inner_retry_holds_candidate_reservation_until_request_end(monkeypatch):
    """同账号内层重试：重试期间不 release、不回滚；成功时用真实 usage 结算一次后释放一次。"""
    from limits.manager import LimitManager

    settle_calls: list[tuple] = []
    rollback_calls: list[tuple] = []

    async def _reconcile(cls, lease, actual_tokens):
        settle_calls.append((lease, actual_tokens))

    async def _rollback(cls, lease):
        rollback_calls.append((lease,))

    monkeypatch.setattr(LimitManager, "reconcile_account_reservation", classmethod(_reconcile))
    monkeypatch.setattr(LimitManager, "rollback_account_reservation", classmethod(_rollback))

    client = _SequenceClient(ACCOUNT, [_upstream_error(429, "slow down"), _ok_body("recovered")])
    lease = _LeaseProbe()
    harness = _Harness(providers=[PROVIDER], clients=[client])
    _install(monkeypatch, harness, outer_retries=0, inner_retries=1)

    async def _acquire(tried_accounts, *args, **kwargs):
        harness.acquire_calls.append((PROVIDER, list(tried_accounts or [])))
        account = _LeaseAccount(client.last_route_info | {"account": ACCOUNT}, lease)
        harness.accounts.append(account)
        return (client, PROVIDER, account), {}

    monkeypatch.setattr(_gw, "_acquire_client_with_routing_timing", _acquire)

    _run(_collect)

    # 成功一次结算、恰好一次 release、绝不回滚。
    assert len(settle_calls) == 1 and settle_calls[0][0] is lease
    assert settle_calls[0][1] == 18, "按真实 usage.total_tokens 结算"
    assert rollback_calls == []
    assert [a.release_calls for a in harness.accounts] == [1]
    assert harness.events and harness.finalized()[0]["payload"]["success"] is True


def test_client_cancel_after_served_keeps_reservation_and_finalizes_once(monkeypatch):
    """流式已产出后客户端断开：不退预占（已服务），取消收尾一次且明细仍记一行。"""
    from limits.manager import LimitManager

    settle_calls: list[int] = []
    rollback_calls: list[tuple] = []

    async def _reconcile(cls, lease, actual_tokens):
        settle_calls.append(actual_tokens)

    async def _rollback(cls, lease):
        rollback_calls.append((lease,))

    monkeypatch.setattr(LimitManager, "reconcile_account_reservation", classmethod(_reconcile))
    monkeypatch.setattr(LimitManager, "rollback_account_reservation", classmethod(_rollback))

    class _CancellingClient(_SequenceClient):
        async def chat(self, model, messages, **kwargs):
            self.calls += 1
            yield _sse_ok("partial answer")
            raise asyncio.CancelledError()

    client = _CancellingClient(ACCOUNT, [None])
    lease = _LeaseProbe()
    harness = _Harness(providers=[PROVIDER], clients=[client])
    _install(monkeypatch, harness, outer_retries=0, inner_retries=0)

    async def _acquire(tried_accounts, *args, **kwargs):
        harness.acquire_calls.append((PROVIDER, list(tried_accounts or [])))
        account = _LeaseAccount(client.last_route_info | {"account": ACCOUNT}, lease)
        harness.accounts.append(account)
        return (client, PROVIDER, account), {}

    monkeypatch.setattr(_gw, "_acquire_client_with_routing_timing", _acquire)

    async def _collect_until_cancel():
        seen = []
        with pytest.raises(asyncio.CancelledError):
            async for chunk in main._chat_with_retry_for_model(
                "m1", [{"role": "user", "content": "hi"}], True, request_id=REQUEST_ID,
            ):
                seen.append(chunk)
        return seen

    seen = _run(_collect_until_cancel)

    assert any(isinstance(chunk, str) and "partial answer" in chunk for chunk in seen)
    # 主日志：一次 started + 一次 finalized（取消收尾），不重复。
    assert [kind for kind, _ in harness.events] == ["started", "finalized"]
    payload = harness.finalized()[0]["payload"]
    assert payload["status"] == "cancelled"
    attempts = _attempts(payload)
    assert len(attempts) == 1
    assert attempts[0]["status"] == "error"
    # 已服务：保留预占（结算），绝不回滚；并发只释放一次。
    assert rollback_calls == []
    assert len(settle_calls) == 1
    assert [a.release_calls for a in harness.accounts] == [1]


def test_group_fallback_reuses_single_log_and_continues_attempt_numbers(monkeypatch):
    """主组候选失败 → 同组无可用账号 → 备份组成功：仍是一条日志，明细跨组续号。"""
    import main
    from rate_limiter import NoAvailableAccountError

    snapshot = SimpleNamespace(generation=1)
    clients = {
        "primary": _SequenceClient(ACCOUNT, [_upstream_error(502, "primary down")]),
        "backup": _SequenceClient(ACCOUNT_2, [_ok_body("backup ok")]),
    }
    harness = _Harness(providers=[PROVIDER, PROVIDER_2], clients=[clients["primary"], clients["backup"]])
    _install(monkeypatch, harness, outer_retries=1, inner_retries=0)

    async def resolve(cls, model, snapshot=None):
        groups = {
            "primary": {"name": "primary", "backup_group": "backup"},
            "backup": {"name": "backup", "backup_group": ""},
        }
        return groups.get(model)

    async def response_model(cls, model, snapshot=None):
        return model

    async def acquire(tried_accounts, *args, **kwargs):
        group = kwargs["model"]
        harness.acquire_calls.append((group, list(tried_accounts or [])))
        if group == "backup":
            provider, client = PROVIDER_2, clients["backup"]
        elif len(harness.acquire_calls) == 1:
            provider, client = PROVIDER, clients["primary"]
        else:
            # 主组把唯一账号排除后再选路：没有可用账号，交给组编排切备份组。
            raise NoAvailableAccountError(429, "no eligible account", code="no_available_account")
        account = _FakeAccount({
            "provider": provider, "account": client.username, "requested_model": group,
            "routed_model": group, "public_model_id": group, "upstream_model_id": "upstream-" + group,
        })
        harness.accounts.append(account)
        return (client, provider, account), {}

    monkeypatch.setattr(main.model_catalog, "current_snapshot", lambda: snapshot)
    monkeypatch.setattr(main.config.Config, "resolve_model_group", classmethod(resolve))
    monkeypatch.setattr(main.config.Config, "get_model_group_response_model", classmethod(response_model))
    monkeypatch.setattr(main.ModelClientPool, "get_model_providers", lambda model: [PROVIDER, PROVIDER_2])
    monkeypatch.setattr(_gw, "_acquire_client_with_routing_timing", acquire)

    async def collect():
        return [chunk async for chunk in _gw._run_group_fallback_pipeline(
            "primary", [{"role": "user", "content": "hi"}], False,
            api_key=None, api_key_name=None, chat_method="chat",
            base_kwargs={"request_id": REQUEST_ID, "request_headers": {}, "client_request_path": "/v1/chat/completions"},
        )]

    chunks = _run(collect)

    assert [call[0] for call in harness.acquire_calls] == ["primary", "primary", "backup"]
    assert any(isinstance(c, dict) and c.get("choices") for c in chunks)
    # 整个客户端请求（含跨组）只有一条日志。
    assert [kind for kind, _ in harness.events] == ["started", "finalized"]
    started, finalized = harness.started()[0], harness.finalized()[0]
    assert started["attempt_key"] == finalized["attempt_key"]
    payload = finalized["payload"]
    assert payload["success"] is True
    assert payload["provider_name"] == PROVIDER_2
    attempts = _attempts(payload)
    assert [item["attempt_no"] for item in attempts] == [1, 2]
    assert [item["provider_name"] for item in attempts] == [PROVIDER, PROVIDER_2]
    assert [item["status"] for item in attempts] == ["error", "success"]


def test_group_chain_exhausted_after_real_attempt_finalizes_once(monkeypatch):
    """主组真实调用失败后无候选、且没有备份组：单行日志只收尾一次，保留上游失败原因。"""
    import main
    from rate_limiter import NoAvailableAccountError

    snapshot = SimpleNamespace(generation=1)
    client = _SequenceClient(ACCOUNT, [_upstream_error(503, "only account is down")])
    harness = _Harness(providers=[PROVIDER], clients=[client])
    _install(monkeypatch, harness, outer_retries=1, inner_retries=0)

    async def resolve(cls, model, snapshot=None):
        return {"name": model, "backup_group": ""}

    async def response_model(cls, model, snapshot=None):
        return model

    async def acquire(tried_accounts, *args, **kwargs):
        if harness.acquire_calls:
            raise NoAvailableAccountError(429, "no eligible account", code="no_available_account")
        harness.acquire_calls.append((PROVIDER, list(tried_accounts or [])))
        account = _FakeAccount(dict(client.last_route_info))
        harness.accounts.append(account)
        return (client, PROVIDER, account), {}

    monkeypatch.setattr(main.model_catalog, "current_snapshot", lambda: snapshot)
    monkeypatch.setattr(main.config.Config, "resolve_model_group", classmethod(resolve))
    monkeypatch.setattr(main.config.Config, "get_model_group_response_model", classmethod(response_model))
    monkeypatch.setattr(_gw, "_acquire_client_with_routing_timing", acquire)

    async def collect():
        return [chunk async for chunk in _gw._run_group_fallback_pipeline(
            "primary", [{"role": "user", "content": "hi"}], False,
            api_key=None, api_key_name=None, chat_method="chat",
            base_kwargs={"request_id": REQUEST_ID, "request_headers": {}, "client_request_path": "/v1/chat/completions"},
        )]

    with pytest.raises(NoAvailableAccountError):
        _run(collect)

    assert [kind for kind, _ in harness.events] == ["started", "finalized"]
    payload = harness.finalized()[0]["payload"]
    assert payload["success"] is False and payload["provider_name"] == PROVIDER
    assert "only account is down" in payload["error"]
    assert [item["attempt_no"] for item in _attempts(payload)] == [1]


def test_cancel_during_candidate_selection_closes_log_without_fake_attempt(monkeypatch):
    """首个候选失败、下一轮选路期间客户端断开：结束 started 行，且不追加虚构明细。"""
    client = _SequenceClient(ACCOUNT, [_upstream_error(502, "first boom")])
    harness = _Harness(providers=[PROVIDER, PROVIDER_2], clients=[client, client])
    _install(monkeypatch, harness, outer_retries=1, inner_retries=0)

    async def acquire(tried_accounts, *args, **kwargs):
        if harness.acquire_calls:
            raise asyncio.CancelledError()
        harness.acquire_calls.append((PROVIDER, list(tried_accounts or [])))
        account = _FakeAccount(dict(client.last_route_info))
        harness.accounts.append(account)
        return (client, PROVIDER, account), {}

    monkeypatch.setattr(_gw, "_acquire_client_with_routing_timing", acquire)

    with pytest.raises(asyncio.CancelledError):
        _run(_collect)

    assert [kind for kind, _ in harness.events] == ["started", "finalized"]
    payload = harness.finalized()[0]["payload"]
    assert payload["status"] == "cancelled"
    # 只有那次真实发出的上游调用；选路阶段取消不伪造第二轮。
    assert [item["attempt_no"] for item in _attempts(payload)] == [1]
