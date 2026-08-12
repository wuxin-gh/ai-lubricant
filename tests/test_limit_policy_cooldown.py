import pytest
from fastapi import HTTPException

import admin
from limit_policy_store import match_cooldown, match_freeze_rules, validate_cooldown_policy, validate_freeze_policy
from rate_limiter import ProviderPool
from db import PostgresClient


def test_match_cooldown_minus_two_disables_account():
    matched = match_cooldown(429, {"429": "-2", "error": "60"})

    assert matched["raw_seconds"] == -2
    assert matched["seconds"] == 0
    assert matched["disable_account"] is True


def test_validate_cooldown_policy_allows_minus_two():
    policy = validate_cooldown_policy({"429": "-2", "error": "60"})

    assert policy["429"] == "-2"


def test_validate_cooldown_policy_rejects_below_minus_two():
    with pytest.raises(ValueError, match="冷却秒数只能为 -2"):
        validate_cooldown_policy({"429": "-3", "error": "60"})


# ---- match_freeze_rules - exception condition ----

def test_match_freeze_rules_matches_exception_condition():
    policy = {"enabled": True, "rules": [{
        "condition": "exception", "key": "", "operator": "", "value": "",
        "freeze_mode": "fixed_duration", "freeze_seconds": 30,
    }]}
    result = match_freeze_rules(policy, exception=True)

    assert result is not None
    assert result["rule"]["condition"] == "exception"
    assert result["rule"]["key"] == ""
    assert result["rule"]["operator"] == ""
    assert result["rule"]["value"] == ""
    assert result["rule"]["freeze_mode"] == "fixed_duration"
    assert result["rule"]["freeze_seconds"] == 30
    assert result["scope"] == "account"
    assert result["seconds"] == 30
    assert result["permanent"] is False
    assert result["freeze_mode"] == "fixed_duration"


def test_match_freeze_rules_no_match_when_exception_is_false():
    policy = {"enabled": True, "rules": [{
        "condition": "exception", "key": "", "operator": "", "value": "",
        "freeze_mode": "fixed_duration", "freeze_seconds": 30,
    }]}
    result = match_freeze_rules(policy, exception=False)

    assert result is None


def test_no_freeze_rule_is_terminal_and_normalizes_seconds():
    policy = validate_freeze_policy({"enabled": True, "rules": [
        {
            "condition": "status_code", "key": "", "operator": "==", "value": "429",
            "freeze_mode": "no_freeze", "freeze_seconds": 60,
        },
        {
            "condition": "status_code", "key": "", "operator": "==", "value": "429",
            "freeze_mode": "fixed_duration", "freeze_seconds": 30,
        },
    ]})

    assert policy["rules"][0]["freeze_seconds"] == 0
    matched = match_freeze_rules(policy, status_code=429)
    assert matched is not None
    assert matched["freeze_mode"] == "no_freeze"
    assert matched["seconds"] == 0


def test_apply_no_freeze_policy_skips_freeze(monkeypatch):
    pool = ProviderPool("test-provider", object)
    monkeypatch.setattr(
        pool.channel,
        "match_freeze",
        lambda **_kwargs: {
            "scope": "account",
            "seconds": 0,
            "permanent": False,
            "freeze_mode": "no_freeze",
        },
    )
    monkeypatch.setattr(pool, "_freeze_account", lambda *_args, **_kwargs: pytest.fail("不应冻结账号"))
    monkeypatch.setattr(pool, "_freeze_account_model", lambda *_args, **_kwargs: pytest.fail("不应冻结模型"))

    assert pool.apply_freeze_policy("account-1", status_code=429) == "no_freeze"


# ---- validate_freeze_policy - exception rule ----

def test_validate_freeze_policy_allows_exception_rule_empty_fields():
    policy = {"enabled": True, "rules": [{
        "condition": "exception", "key": "", "operator": "", "value": "",
        "freeze_mode": "fixed_duration", "freeze_seconds": 60,
    }]}
    result = validate_freeze_policy(policy)

    assert result["enabled"] is True
    assert len(result["rules"]) == 1
    rule = result["rules"][0]
    assert rule["condition"] == "exception"
    assert rule["key"] == ""
    assert rule["operator"] == ""
    assert rule["value"] == ""
    assert rule["freeze_mode"] == "fixed_duration"
    assert rule["freeze_seconds"] == 60


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("policy", "message"),
    [
        (
            {
                "cooldown_policy": {},
                "freeze_policy": {"enabled": True, "rules": [{
                    "condition": "status_code", "key": "", "operator": "==", "value": "429",
                    "freeze_mode": "fixed_duration", "freeze_seconds": 0,
                }]},
            },
            "第 1 条冻结规则 fixed_duration 必须填写正整数 freeze_seconds",
        ),
        (
            {"cooldown_policy": {"429": "-3"}, "freeze_policy": {}},
            "冷却秒数只能为 -2、-1 或大于等于 0",
        ),
    ],
)
async def test_update_provider_limit_policy_returns_400_for_invalid_policy(monkeypatch, policy, message):
    async def allow_admin(_token):
        return None

    async def provider_exists(_name):
        return True

    async def get_policy(_name, *, refresh=False):
        return {}

    upsert_called = False

    async def upsert_policy(_name, _payload):
        nonlocal upsert_called
        upsert_called = True
        return {}

    monkeypatch.setattr(admin, "_require_admin", allow_admin)
    monkeypatch.setattr(admin, "_provider_config_exists", provider_exists)
    monkeypatch.setattr(admin, "get_effective_provider_policy", get_policy)
    monkeypatch.setattr(admin.PostgresClient, "upsert_provider_limit_policy", upsert_policy)

    with pytest.raises(HTTPException) as exc_info:
        await admin.update_provider_limit_policy("test-provider", policy)

    assert exc_info.value.status_code == 400
    assert exc_info.value.detail == message
    assert upsert_called is False


# ---- _freeze_policy_from_cooldown - migration helper ----

def test_freeze_policy_from_cooldown_429_plus_error():
    result = PostgresClient._freeze_policy_from_cooldown("x", {"429": "60", "error": "60"})

    assert result["enabled"] is True
    assert len(result["rules"]) == 2
    sc_rule = [r for r in result["rules"] if r["condition"] == "status_code"]
    exc_rule = [r for r in result["rules"] if r["condition"] == "exception"]
    assert len(sc_rule) == 1
    assert len(exc_rule) == 1
    assert sc_rule[0]["key"] == ""
    assert sc_rule[0]["operator"] == "=="
    assert sc_rule[0]["value"] == "429"
    assert sc_rule[0]["freeze_mode"] == "fixed_duration"
    assert sc_rule[0]["freeze_seconds"] == 60
    assert exc_rule[0]["key"] == ""
    assert exc_rule[0]["operator"] == ""
    assert exc_rule[0]["value"] == ""
    assert exc_rule[0]["freeze_mode"] == "fixed_duration"
    assert exc_rule[0]["freeze_seconds"] == 60


# ---- match_freeze_rules - body condition (响应体字段匹配) ----

ALIYUN_QUOTA_BODY = '{"error":{"code":"insufficient_quota","message":"You exceeded your current quota, please check your plan and billing details. For details, see: https://help.aliyun.com/zh/model-studio/error-code#token-limit","param":null,"type":"insufficient_quota"},"request_id":"57553be3-dea8-49f1-ba1e-7a820c152999"}'


def test_match_freeze_rules_body_condition_matches_error_code_string():
    policy = {"enabled": True, "rules": [{
        "condition": "body", "key": "error.code", "operator": "==", "value": "insufficient_quota",
        "freeze_mode": "account_permanent", "freeze_seconds": 0,
    }]}
    result = match_freeze_rules(policy, body=ALIYUN_QUOTA_BODY)

    assert result is not None
    assert result["rule"]["condition"] == "body"
    assert result["rule"]["key"] == "error.code"
    assert result["freeze_mode"] == "account_permanent"
    assert result["permanent"] is True


def test_match_freeze_rules_body_condition_matches_dict_body():
    """body 也可以是已解析的 dict（如 error.detail 恰好是 dict）。"""
    policy = {"enabled": True, "rules": [{
        "condition": "body", "key": "error.code", "operator": "==", "value": "insufficient_quota",
        "freeze_mode": "account_permanent", "freeze_seconds": 0,
    }]}
    import json as _json
    result = match_freeze_rules(policy, body=_json.loads(ALIYUN_QUOTA_BODY))

    assert result is not None
    assert result["permanent"] is True


def test_match_freeze_rules_body_condition_no_match_on_different_value():
    policy = {"enabled": True, "rules": [{
        "condition": "body", "key": "error.code", "operator": "==", "value": "rate_limit",
        "freeze_mode": "fixed_duration", "freeze_seconds": 60,
    }]}
    result = match_freeze_rules(policy, body=ALIYUN_QUOTA_BODY)

    assert result is None


def test_match_freeze_rules_body_condition_missing_path_returns_none():
    """字段路径不存在时跳过该规则（不命中）。"""
    policy = {"enabled": True, "rules": [{
        "condition": "body", "key": "error.missing", "operator": "==", "value": "x",
        "freeze_mode": "fixed_duration", "freeze_seconds": 60,
    }]}
    result = match_freeze_rules(policy, body=ALIYUN_QUOTA_BODY)

    assert result is None


def test_match_freeze_rules_body_condition_contains_operator():
    """contains 对 message 做子串匹配。"""
    policy = {"enabled": True, "rules": [{
        "condition": "body", "key": "error.message", "operator": "contains", "value": "exceeded your current quota",
        "freeze_mode": "account_daily", "freeze_seconds": 0,
    }]}
    result = match_freeze_rules(policy, body=ALIYUN_QUOTA_BODY)

    assert result is not None
    assert result["freeze_mode"] == "account_daily"


def test_match_freeze_rules_body_condition_non_json_body_returns_none():
    """非 JSON 字符串（如带前缀的纯文本错误）解析失败 → 不命中且不抛错。"""
    policy = {"enabled": True, "rules": [{
        "condition": "body", "key": "error.code", "operator": "==", "value": "insufficient_quota",
        "freeze_mode": "fixed_duration", "freeze_seconds": 60,
    }]}
    result = match_freeze_rules(policy, body="HTTP 500 Internal Server Error")

    assert result is None


def test_match_freeze_rules_body_condition_none_body_skips_rule():
    """无 body（如纯异常路径）时 body 规则被跳过。"""
    policy = {"enabled": True, "rules": [{
        "condition": "body", "key": "error.code", "operator": "==", "value": "insufficient_quota",
        "freeze_mode": "fixed_duration", "freeze_seconds": 60,
    }]}
    result = match_freeze_rules(policy, body=None)

    assert result is None


def test_match_freeze_rules_body_condition_in_operator_multi_value():
    policy = {"enabled": True, "rules": [{
        "condition": "body", "key": "error.code", "operator": "in", "value": "rate_limit,insufficient_quota",
        "freeze_mode": "account_permanent", "freeze_seconds": 0,
    }]}
    result = match_freeze_rules(policy, body=ALIYUN_QUOTA_BODY)

    assert result is not None


def test_normalize_freeze_rule_body_requires_key():
    """body 条件缺 key 时被规范化丢弃。"""
    from limit_policy_store import normalize_freeze_rule
    rule = normalize_freeze_rule({
        "condition": "body", "key": "", "operator": "==", "value": "insufficient_quota",
        "freeze_mode": "fixed_duration", "freeze_seconds": 60,
    })
    assert rule is None


def test_validate_freeze_policy_body_requires_key():
    """body 条件缺 key 时校验抛错。"""
    with pytest.raises(ValueError, match="body 条件必须填写 key"):
        validate_freeze_policy({"enabled": True, "rules": [{
            "condition": "body", "key": "", "operator": "==", "value": "insufficient_quota",
            "freeze_mode": "fixed_duration", "freeze_seconds": 60,
        }]})
