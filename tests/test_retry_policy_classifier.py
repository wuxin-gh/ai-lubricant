"""retry_policy 纯函数分类器的离线单测（不依赖 PG/Redis）。"""

import retry_policy as rp
from retry_policy import FailureAction, FailureInput, classify_failure


# ── parse_error_detail ──────────────────────────────────────────

def test_parse_error_detail_dict_nested_error():
    t, c, p, m = rp.parse_error_detail(
        {"error": {"type": "Invalid_Request_Error", "code": "X", "param": "metadata", "message": "Bad"}}
    )
    assert (t, c, p) == ("invalid_request_error", "x", "metadata")
    assert m == "bad"


def test_parse_error_detail_json_string():
    t, c, p, m = rp.parse_error_detail('{"error":{"type":"server_error","message":"boom"}}')
    assert t == "server_error"
    assert "boom" in m


def test_parse_error_detail_plain_string():
    assert rp.parse_error_detail("Some Plain Message") == ("", "", "", "some plain message")


# ── is_non_retryable_upstream_error ─────────────────────────────

def test_context_too_large_is_non_retryable_by_marker():
    # 纯函数：不可重试完全取决于注入的规则。默认规则（真实环境从 config 读）里含
    # context 相关 marker，这里显式注入以复现「context 超限不可重试」。
    detail = {"error": {"message": "exceeds the context window", "type": "invalid_request_error", "code": "context_too_large"}}
    rules = {"markers": ["context window", "context_too_large"]}
    assert rp.is_non_retryable_upstream_error(400, detail, rules) is True
    # 不注入任何规则时不命中 → 可重试（与旧默认行为的差异仅由配置决定）
    assert rp.is_non_retryable_upstream_error(400, detail, None) is False


def test_unsupported_param_retryable_unless_configured():
    detail = '{"error":{"message":"Unsupported parameter: metadata","type":"invalid_request_error","param":"metadata"}}'
    # 无规则配置时：虽是参数类错误，但不命中任何注入规则 → 可重试
    assert rp.is_non_retryable_upstream_error(400, detail, None) is False
    # 显式把该 param 列为不可重试 → 命中 → 不可重试
    rules = {"params": ["metadata"]}
    assert rp.is_non_retryable_upstream_error(400, detail, rules) is True


def test_server_error_wrapping_is_retryable():
    detail = {"error": {"message": "auth_unavailable: no auth", "type": "server_error", "code": "internal_server_error"}}
    assert rp.is_non_retryable_upstream_error(400, detail, None) is False


def test_plain_unsupported_model_is_retryable():
    assert rp.is_non_retryable_upstream_error(400, "The 'x/y' model is not supported.", None) is False


def test_configured_status_code_makes_non_retryable():
    detail = {"error": {"message": "invalid parameter foo", "type": "invalid_request_error"}}
    rules = {"status_codes": [422]}
    assert rp.is_non_retryable_upstream_error(422, detail, rules) is True


# ── canonicalize_upstream_error ─────────────────────────────────

def test_canonicalize_context_overflow_by_generic_message():
    # 上游把语义丢进通用包装（bad_response_status_code），仅靠 message 也要归类。
    detail = {
        "error": {
            "message": "This model's maximum context length is 202752 tokens. However, your messages resulted in 312644 tokens. Please reduce the length of the messages.",
            "type": "bad_response_status_code",
            "code": "bad_response_status_code",
        }
    }
    result = rp.canonicalize_upstream_error(400, detail)
    assert result is not None
    assert result.category == "context_length_exceeded"
    assert result.openai_type == "invalid_request_error"
    assert result.openai_code == "context_length_exceeded"
    assert result.anthropic_type == "invalid_request_error"
    assert result.status_code == 400


def test_canonicalize_context_overflow_by_code():
    detail = {"error": {"message": "too big", "type": "invalid_request_error", "code": "context_too_large"}}
    result = rp.canonicalize_upstream_error(413, detail)
    assert result is not None
    assert result.openai_code == "context_length_exceeded"


def test_canonicalize_context_overflow_from_plain_string():
    result = rp.canonicalize_upstream_error(502, "Request too large for this model")
    assert result is not None
    assert result.category == "context_length_exceeded"


def test_canonicalize_returns_none_for_unrelated_errors():
    # 鉴权/限流/普通参数错误都不属于可归一类别 → None → 原样透传。
    assert rp.canonicalize_upstream_error(401, "invalid api key") is None
    assert rp.canonicalize_upstream_error(429, {"error": {"message": "rate limited", "code": "rate_limit"}}) is None
    assert rp.canonicalize_upstream_error(400, {"error": {"message": "bad metadata", "param": "metadata"}}) is None
    assert rp.canonicalize_upstream_error(500, "internal server error") is None


# ── classify_failure ────────────────────────────────────────────

def _mk(**kw) -> FailureInput:
    base = dict(
        is_http_exception=True,
        status_code=500,
        detail="boom",
        downstream_started=False,
        stream=False,
        cancelled=False,
        candidates_remaining=True,
        upstream_started=True,
        non_retryable_rules=None,
        rate_limit_status_codes=set(),
    )
    base.update(kw)
    return FailureInput(**base)


def test_cancel_takes_priority():
    d = classify_failure(_mk(cancelled=True, downstream_started=True))
    assert d.action == FailureAction.CANCEL_AND_STOP


def test_downstream_started_stops_with_sse():
    d = classify_failure(_mk(downstream_started=True, status_code=500))
    assert d.action == FailureAction.STREAM_ERROR_AND_STOP
    assert d.rollback_reservation is False


def test_non_retryable_client_error_passthrough():
    detail = {"error": {"type": "invalid_request_error", "param": "metadata", "message": "bad"}}
    # 注入规则命中该 param → 判为不可重试客户端错误 → 原样透传
    d = classify_failure(_mk(status_code=400, detail=detail, non_retryable_rules={"params": ["metadata"]}))
    assert d.action == FailureAction.RETURN_CLIENT_ERROR
    assert d.client_status == 400
    assert d.client_detail == detail


def test_param_error_without_rules_retries():
    # 参数类错误但无规则命中 → 按可重试处理（与旧默认行为一致，差异仅由配置决定）
    detail = {"error": {"type": "invalid_request_error", "param": "metadata", "message": "bad"}}
    d = classify_failure(_mk(status_code=400, detail=detail))
    assert d.action == FailureAction.RETRY


def test_non_retryable_override_respects_compatibility_wrapper():
    detail = {"error": {"type": "invalid_request_error", "param": "metadata", "message": "bad"}}
    # 即使 rules 本身会命中，调用方显式覆盖 False 时仍重试（兼容 monkeypatch/特殊 rate code）。
    d = classify_failure(_mk(
        status_code=400,
        detail=detail,
        non_retryable_override=False,
        non_retryable_rules={"params": ["metadata"]},
    ))
    assert d.action == FailureAction.RETRY
    # 显式覆盖 True 时无需规则即可透传。
    d = classify_failure(_mk(status_code=400, detail=detail, non_retryable_override=True))
    assert d.action == FailureAction.RETURN_CLIENT_ERROR


def test_upstream_5xx_retries_when_candidates_remain():
    d = classify_failure(_mk(status_code=500, candidates_remaining=True))
    assert d.action == FailureAction.RETRY
    assert d.exclusion_scope == "candidate"


def test_rate_limit_excludes_account():
    d = classify_failure(_mk(status_code=429, candidates_remaining=True))
    assert d.action == FailureAction.RETRY
    assert d.exclusion_scope == "account"
    assert d.details["is_rate_limit"] is True


def test_configured_rate_code_excludes_account():
    d = classify_failure(_mk(status_code=529, rate_limit_status_codes={529}, candidates_remaining=True))
    assert d.exclusion_scope == "account"


def test_exhausted_candidates_final_429():
    d = classify_failure(_mk(status_code=500, candidates_remaining=False))
    assert d.action == FailureAction.NO_RESOURCE_429


def test_non_retryable_beats_retry_but_not_downstream():
    # 已输出优先于「不可重试透传」
    detail = {"error": {"type": "invalid_request_error", "param": "x", "message": "bad"}}
    d = classify_failure(_mk(status_code=400, detail=detail, downstream_started=True))
    assert d.action == FailureAction.STREAM_ERROR_AND_STOP
