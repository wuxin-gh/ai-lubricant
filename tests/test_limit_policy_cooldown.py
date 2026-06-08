import pytest

from limit_policy_store import match_cooldown, validate_cooldown_policy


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
