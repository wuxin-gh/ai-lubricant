"""Provider limit policy helpers."""
from __future__ import annotations

import time
from datetime import datetime, timedelta
from functools import lru_cache

import config
from db import PostgresClient

DEFAULT_COOLDOWN_POLICY = {"429": "60", "error": "60"}


def _int_value(value, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _parse_cooldown_seconds(value, default: int = 0, *, strict: bool = False) -> int:
    try:
        seconds = int(value)
    except (TypeError, ValueError):
        if strict:
            raise ValueError("冷却秒数必须是整数")
        return default
    if seconds < -2:
        if strict:
            raise ValueError("冷却秒数只能为 -2、-1 或大于等于 0")
        return default
    return seconds


def normalize_cooldown_policy(policy: dict | None) -> dict[str, str]:
    raw = policy if isinstance(policy, dict) else {}
    normalized: dict[str, str] = {}
    for key, value in raw.items():
        key_s = str(key or "").strip().lower()
        if not key_s:
            continue
        if key_s == "error":
            normalized["error"] = str(_parse_cooldown_seconds(value, 60))
            continue
        codes = []
        valid = True
        for part in key_s.split(","):
            part = part.strip()
            try:
                code = int(part)
            except (TypeError, ValueError):
                valid = False
                break
            if code < 100 or code > 599:
                valid = False
                break
            codes.append(str(code))
        if valid and codes:
            normalized[",".join(codes)] = str(_parse_cooldown_seconds(value, 0))
    if "error" not in normalized:
        normalized["error"] = "60"
    if not any("429" in key.split(",") for key in normalized if key != "error"):
        normalized["429"] = "60"
    return normalized


def validate_cooldown_policy(policy: dict | None) -> dict[str, str]:
    if not isinstance(policy, dict):
        raise ValueError("冷却策略必须是 JSON 对象")
    if "error" not in {str(k).strip().lower() for k in policy.keys()}:
        raise ValueError("冷却策略必须包含不可删除的 error")
    for value in policy.values():
        _parse_cooldown_seconds(value, strict=True)
    return normalize_cooldown_policy(policy)


def seconds_until_today_end() -> int:
    now = datetime.now()
    tomorrow = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return max(1, int((tomorrow - now).total_seconds()))


def match_cooldown(status_code: int | None, policy: dict | None) -> dict:
    normalized = normalize_cooldown_policy(policy)
    matched: list[int] = []
    if status_code is not None:
        code_s = str(status_code)
        for key, value in normalized.items():
            if key == "error":
                continue
            if code_s in {part.strip() for part in key.split(",")}:
                matched.append(_int_value(value, 0))
    source = "status" if matched else "error"
    if -2 in matched:
        raw_seconds = -2
    elif -1 in matched:
        raw_seconds = -1
    else:
        raw_seconds = max(matched) if matched else _int_value(normalized.get("error"), 60)
    disable_account = raw_seconds == -2
    seconds = 0 if disable_account else (seconds_until_today_end() if raw_seconds == -1 else max(0, raw_seconds))
    return {"seconds": seconds, "raw_seconds": raw_seconds, "source": source, "policy": normalized, "disable_account": disable_account}


async def _legacy_effective_policy(provider_name: str) -> dict:
    provider_config = (await config.Config.get_providers()).get(provider_name, {})
    rate_limit = provider_config.get("rate_limit") or {}
    balance = provider_config.get("balance") or {}
    cooldown_policy = {
        "429": str(_int_value(rate_limit.get("cooldown_seconds"), 60)),
        "error": str(_int_value(rate_limit.get("exception_cooldown_seconds"), 60)),
    }
    for code in rate_limit.get("status_codes") or []:
        try:
            cooldown_policy[str(int(code))] = str(_int_value(rate_limit.get("cooldown_seconds"), 60))
        except (TypeError, ValueError):
            continue
    return {
        "provider_name": provider_name,
        "name": "default",
        "enabled": True,
        "account_rpm": _int_value(rate_limit.get("rpm_per_account", rate_limit.get("requests_per_minute_per_account", 0)), 0),
        "account_tpm": _int_value(rate_limit.get("tpm_per_account"), 0),
        "model_tpm": _int_value(rate_limit.get("tpm_per_model"), 0),
        "account_concurrent": _int_value(rate_limit.get("concurrent_per_account"), 0),
        "balance_enabled": bool(balance.get("enabled")),
        "balance_method_id": None,
        "balance_min_value": float(balance.get("min_balance") or 0) if balance else None,
        "balance_cache_ttl_seconds": _int_value(balance.get("cache_ttl_seconds"), 300) if balance else 300,
        "cooldown_policy": normalize_cooldown_policy(cooldown_policy),
        "extra": {},
        "legacy_balance": balance,
    }


_policy_cache: dict[str, tuple[float, dict]] = {}


async def get_effective_provider_policy(provider_name: str, *, refresh: bool = False) -> dict:
    now = time.time()
    cached = _policy_cache.get(provider_name)
    if cached and not refresh and now - cached[0] < 30:
        return dict(cached[1])
    try:
        policy = await PostgresClient.get_provider_limit_policy(provider_name)
    except Exception:
        policy = None
    if not policy:
        policy = await _legacy_effective_policy(provider_name)
    else:
        policy = dict(policy)
        policy["cooldown_policy"] = normalize_cooldown_policy(policy.get("cooldown_policy"))
        if policy.get("enabled") is False:
            policy["account_rpm"] = 0
            policy["account_tpm"] = 0
            policy["model_tpm"] = 0
            policy["account_concurrent"] = 0
            policy["balance_enabled"] = False
    _policy_cache[provider_name] = (now, policy)
    return dict(policy)


def get_effective_provider_policy_sync(provider_name: str) -> dict:
    cached = _policy_cache.get(provider_name)
    if cached and time.time() - cached[0] < 30:
        return dict(cached[1])
    return {
        "provider_name": provider_name,
        "name": "default",
        "enabled": True,
        "account_rpm": 0,
        "account_tpm": 0,
        "model_tpm": 0,
        "account_concurrent": 0,
        "balance_enabled": False,
        "balance_method_id": None,
        "balance_min_value": None,
        "balance_cache_ttl_seconds": 300,
        "cooldown_policy": normalize_cooldown_policy(DEFAULT_COOLDOWN_POLICY),
        "extra": {},
        "legacy_balance": {},
    }


def clear_policy_cache(provider_name: str | None = None):
    if provider_name:
        _policy_cache.pop(provider_name, None)
    else:
        _policy_cache.clear()
