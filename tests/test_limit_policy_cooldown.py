import pytest

from limit_policy_store import match_cooldown, match_freeze_rules, validate_cooldown_policy, validate_freeze_policy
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


def test_freeze_policy_from_cooldown_modelscope_error_produces_header_rules():
    result = PostgresClient._freeze_policy_from_cooldown("modelscope", {"error": "60"})

    assert result["enabled"] is True
    rules = result["rules"]

    exc_rules = [r for r in rules if r["condition"] == "exception"]
    assert len(exc_rules) == 1
    assert exc_rules[0]["freeze_mode"] == "fixed_duration"
    assert exc_rules[0]["freeze_seconds"] == 60

    header_rules = [r for r in rules if r["condition"] == "headers"]
    assert len(header_rules) == 2

    header_keys = {r["key"] for r in header_rules}
    assert "modelscope-ratelimit-requests-remaining" in header_keys
    assert "modelscope-ratelimit-model-requests-remaining" in header_keys

    assert len(rules) == 3
