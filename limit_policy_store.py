"""Provider limit policy helpers."""
from __future__ import annotations

import json
import time
from datetime import datetime, timedelta
from functools import lru_cache

import config
from db import PostgresClient

DEFAULT_COOLDOWN_POLICY = {"429": "60", "error": "60"}
DEFAULT_FREEZE_POLICY = {
    "enabled": True,
    "rules": [
        {
            "condition": "status_code",
            "key": "",
            "operator": "==",
            "value": "403",
            "freeze_mode": "account_daily",
            "freeze_seconds": 0,
        },
        {
            "condition": "exception",
            "key": "",
            "operator": "",
            "value": "",
            "freeze_mode": "fixed_duration",
            "freeze_seconds": 60,
        },
        {
            "condition": "status_code",
            "key": "",
            "operator": "==",
            "value": "429",
            "freeze_mode": "fixed_duration",
            "freeze_seconds": 60,
        },
    ],
}


def default_freeze_policy() -> dict:
    return {
        "enabled": bool(DEFAULT_FREEZE_POLICY["enabled"]),
        "rules": [dict(rule) for rule in DEFAULT_FREEZE_POLICY["rules"]],
    }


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
    # 自动补齐默认 error 键，避免冻结策略-only 提交时抛错
    if "error" not in {str(k).strip().lower() for k in policy.keys()}:
        policy = dict(policy)
        policy["error"] = "60"
    for value in policy.values():
        _parse_cooldown_seconds(value, strict=True)
    return normalize_cooldown_policy(policy)


def seconds_until_today_end() -> int:
    now = datetime.now()
    tomorrow = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return max(1, int((tomorrow - now).total_seconds()))


def seconds_until_week_end() -> int:
    """到本周日 23:59:59 的秒数（周一为一周起点）。"""
    now = datetime.now()
    # weekday(): 周一=0 ... 周日=6；本周日 = 今天 + (6 - weekday) 天
    days_to_sunday = 6 - now.weekday()
    sunday_end = (now + timedelta(days=days_to_sunday)).replace(hour=23, minute=59, second=59, microsecond=0)
    return max(1, int((sunday_end - now).total_seconds()))


def seconds_until_month_end() -> int:
    """到当月最后一天 23:59:59 的秒数。"""
    now = datetime.now()
    # 下月 1 号 0 点 减 1 秒 = 本月最后一天 23:59:59
    if now.month == 12:
        next_month_first = now.replace(year=now.year + 1, month=1, day=1, hour=0, minute=0, second=0, microsecond=0)
    else:
        next_month_first = now.replace(month=now.month + 1, day=1, hour=0, minute=0, second=0, microsecond=0)
    month_end = next_month_first - timedelta(seconds=1)
    return max(1, int((month_end - now).total_seconds()))


# 冻结条件类型
FREEZE_CONDITION_TYPES = ("status_code", "headers", "exception", "error_type", "body")
# 比较运算符
#   in       "包括"：value 为逗号分隔的多值列表，actual 命中其中任意一个即为真（默认运算符，状态码可填 501,502 等）
#   contains "包含"：actual 字符串包含 expected 子串（用于 error.message 文本匹配）
FREEZE_OPERATORS = ("in", "==", "!=", "<=", ">=", "<", ">", "exists", "contains")
# 冻结方式：
#   no_freeze             不冻结（命中规则后跳过冻结）
#   account_daily          账号当天不可用（到当天结束）
#   account_model_daily    账号对应模型当天不可用（到当天结束）
#   account_permanent      账号永久不可用（需人工解冻）
#   fixed_duration         账号冻结固定时长（freeze_seconds 秒）
#   account_model_fixed    账号对应模型固定时长冻结（freeze_seconds 秒）
#   account_model_weekly   账号对应模型本周内不可用（到本周日结束）
#   account_model_monthly  账号对应模型本月内不可用（到本月结束）
#   channel_fixed          渠道固定时长：冻结渠道内所有账号（freeze_seconds 秒）
#   channel_model_fixed    渠道-模型固定时长：冻结渠道内所有账号对应模型（不冻结账号本身，freeze_seconds 秒）
FREEZE_MODES = (
    "no_freeze",
    "account_daily",
    "account_model_daily",
    "account_permanent",
    "fixed_duration",
    "account_model_fixed",
    "account_model_weekly",
    "account_model_monthly",
    "channel_fixed",
    "channel_model_fixed",
)

# 永久冻结用一个很大的 TTL 表示（约 10 年），渠道侧只看 key 是否存在/TTL。
PERMANENT_FREEZE_SECONDS = 10 * 365 * 24 * 3600


def _to_number(value):
    """尽量把值转成数字以便比较；失败返回 None。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return value
    try:
        text = str(value).strip()
    except Exception:
        return None
    if text == "":
        return None
    try:
        if "." in text or "e" in text or "E" in text:
            return float(text)
        return int(text)
    except (TypeError, ValueError):
        try:
            return float(text)
        except (TypeError, ValueError):
            return None


def _compare(actual, operator: str, expected) -> bool:
    """按 operator 比较 actual 与 expected。

    - exists：只判断 actual 是否存在（非 None）。
    - in（包括）：expected 为逗号分隔的多值列表，actual 命中其中任意一个即为真。
      数值优先按数字比较，退化时按字符串比较，便于状态码填写 501,502 这类多值。
    - 其余数值优先按数字比较，否则退化为字符串比较（仅 == / != 有意义）。
    """
    op = str(operator or "").strip()
    if op == "exists":
        return actual is not None
    if actual is None:
        return False

    if op == "contains":
        return str(expected or "") in str(actual)

    if op == "in":
        actual_num = _to_number(actual)
        actual_s = str(actual).strip()
        for part in str(expected or "").split(","):
            part = part.strip()
            if part == "":
                continue
            part_num = _to_number(part)
            if actual_num is not None and part_num is not None:
                if actual_num == part_num:
                    return True
            elif actual_s == part:
                return True
        return False

    actual_num = _to_number(actual)
    expected_num = _to_number(expected)
    if actual_num is not None and expected_num is not None:
        if op == "==":
            return actual_num == expected_num
        if op == "!=":
            return actual_num != expected_num
        if op == "<=":
            return actual_num <= expected_num
        if op == ">=":
            return actual_num >= expected_num
        if op == "<":
            return actual_num < expected_num
        if op == ">":
            return actual_num > expected_num
        return False

    # 非数值：仅支持相等/不等的字符串比较
    actual_s = str(actual).strip()
    expected_s = str(expected).strip()
    if op == "==":
        return actual_s == expected_s
    if op == "!=":
        return actual_s != expected_s
    return False


def normalize_freeze_rule(rule: dict | None) -> dict | None:
    """规范化单条冻结规则；非法返回 None。"""
    if not isinstance(rule, dict):
        return None
    condition = str(rule.get("condition") or "").strip().lower()
    if condition not in FREEZE_CONDITION_TYPES:
        return None
    freeze_mode = str(rule.get("freeze_mode") or "").strip().lower()
    if freeze_mode not in FREEZE_MODES:
        return None

    key = str(rule.get("key") or "").strip()
    # status_code / error_type 条件不需要 key（默认比较状态码/错误码本身）；
    # headers / body 条件必须有 key（headers 是响应头名，body 是响应体点分路径如 error.code）。
    if condition in ("headers", "body") and not key:
        return None
    if condition in ("status_code", "exception", "error_type"):
        key = ""

    operator = str(rule.get("operator") or "").strip()
    if condition == "exception":
        operator = ""
    elif operator not in FREEZE_OPERATORS:
        return None

    value = rule.get("value")
    if condition == "exception":
        value = ""
    elif operator != "exists":
        if value is None:
            return None
        value = str(value).strip()
        if value == "":
            return None
        if operator == "in":
            # "包括"：value 为逗号分隔多值，规范化为去空白、去空项、去重后的列表。
            parts = [p.strip() for p in value.split(",")]
            parts = list(dict.fromkeys(p for p in parts if p))
            if not parts:
                return None
            value = ",".join(parts)
    else:
        value = ""

    freeze_seconds = _int_value(rule.get("freeze_seconds"), 0)
    if freeze_mode == "no_freeze":
        freeze_seconds = 0
    if freeze_mode in ("fixed_duration", "account_model_fixed", "channel_fixed", "channel_model_fixed") and freeze_seconds <= 0:
        return None
    if freeze_seconds < 0:
        freeze_seconds = 0

    return {
        "condition": condition,
        "key": key,
        "operator": operator,
        "value": value,
        "freeze_mode": freeze_mode,
        "freeze_seconds": freeze_seconds,
    }


def normalize_freeze_policy(policy: dict | None) -> dict:
    """规范化冻结策略；丢弃非法规则。"""
    raw = policy if isinstance(policy, dict) else {}
    rules_in = raw.get("rules")
    rules_out: list[dict] = []
    if isinstance(rules_in, list):
        for rule in rules_in:
            normalized = normalize_freeze_rule(rule)
            if normalized is not None:
                rules_out.append(normalized)
    return {"enabled": bool(raw.get("enabled", False)), "rules": rules_out}


def validate_freeze_policy(policy: dict | None) -> dict:
    """校验冻结策略；非法直接抛 ValueError。"""
    if policy is None:
        return default_freeze_policy()
    if not isinstance(policy, dict):
        raise ValueError("冻结策略必须是 JSON 对象")
    rules_in = policy.get("rules")
    if rules_in is not None and not isinstance(rules_in, list):
        raise ValueError("冻结策略 rules 必须是数组")
    for idx, rule in enumerate(rules_in or []):
        if not isinstance(rule, dict):
            raise ValueError(f"第 {idx + 1} 条冻结规则必须是 JSON 对象")
        condition = str(rule.get("condition") or "").strip().lower()
        if condition not in FREEZE_CONDITION_TYPES:
            raise ValueError(f"第 {idx + 1} 条冻结规则 condition 非法（只能是 status_code/headers/exception/error_type）")
        freeze_mode = str(rule.get("freeze_mode") or "").strip().lower()
        if freeze_mode not in FREEZE_MODES:
            raise ValueError(f"第 {idx + 1} 条冻结规则 freeze_mode 非法")
        if condition == "exception":
            pass
        else:
            operator = str(rule.get("operator") or "").strip()
            if operator not in FREEZE_OPERATORS:
                raise ValueError(f"第 {idx + 1} 条冻结规则 operator 非法")
            if condition in ("headers", "body") and not str(rule.get("key") or "").strip():
                raise ValueError(f"第 {idx + 1} 条冻结规则 {condition} 条件必须填写 key")
            if operator != "exists" and (rule.get("value") is None or str(rule.get("value")).strip() == ""):
                raise ValueError(f"第 {idx + 1} 条冻结规则缺少 value")
            if operator == "in" and not [p for p in str(rule.get("value") or "").split(",") if p.strip()]:
                raise ValueError(f"第 {idx + 1} 条冻结规则「包括」运算至少需要一个匹配值")
        if freeze_mode in ("fixed_duration", "account_model_fixed", "channel_fixed", "channel_model_fixed") and _int_value(rule.get("freeze_seconds"), 0) <= 0:
            raise ValueError(f"第 {idx + 1} 条冻结规则 {freeze_mode} 必须填写正整数 freeze_seconds")
    return normalize_freeze_policy(policy)


def freeze_mode_to_action(freeze_mode: str, freeze_seconds: int = 0) -> dict:
    """把冻结方式翻译为冷却动作。

    返回:
      scope: "account" | "account_model" | "channel" | "channel_model"
      seconds: 实际冷却秒数（永久用 PERMANENT_FREEZE_SECONDS）
      permanent: 是否为人工解冻的永久冻结
    """
    mode = str(freeze_mode or "").strip().lower()
    if mode == "no_freeze":
        return {"scope": "account", "seconds": 0, "permanent": False}
    if mode == "account_daily":
        return {"scope": "account", "seconds": seconds_until_today_end(), "permanent": False}
    if mode == "account_model_daily":
        return {"scope": "account_model", "seconds": seconds_until_today_end(), "permanent": False}
    if mode == "account_permanent":
        return {"scope": "account", "seconds": PERMANENT_FREEZE_SECONDS, "permanent": True}
    if mode == "fixed_duration":
        return {"scope": "account", "seconds": max(1, int(freeze_seconds or 0)), "permanent": False}
    if mode == "account_model_fixed":
        return {"scope": "account_model", "seconds": max(1, int(freeze_seconds or 0)), "permanent": False}
    if mode == "account_model_weekly":
        return {"scope": "account_model", "seconds": seconds_until_week_end(), "permanent": False}
    if mode == "account_model_monthly":
        return {"scope": "account_model", "seconds": seconds_until_month_end(), "permanent": False}
    if mode == "channel_fixed":
        return {"scope": "channel", "seconds": max(1, int(freeze_seconds or 0)), "permanent": False}
    if mode == "channel_model_fixed":
        return {"scope": "channel_model", "seconds": max(1, int(freeze_seconds or 0)), "permanent": False}
    return {"scope": "account", "seconds": 0, "permanent": False}


def _resolve_body_field(body, key: str):
    """从上游响应体按点分路径取字段值。

    body 支持已解析的 dict 或 JSON 字符串（上游错误响应体文本）；
    key 为点分路径，如 ``error.code`` / ``error.message`` / ``request_id``。
    解析失败或路径不存在时返回 None。
    """
    if isinstance(body, str):
        try:
            body = json.loads(body)
        except (TypeError, ValueError, json.JSONDecodeError):
            return None
    cur = body
    for part in str(key or "").split("."):
        part = part.strip()
        if not part:
            return None
        if isinstance(cur, dict):
            cur = cur.get(part)
        else:
            return None
    return cur


def match_freeze_rules(
    policy: dict | None,
    *,
    status_code: int | None = None,
    headers: dict | None = None,
    exception: bool = False,
    error_code: str | None = None,
    body=None,
) -> dict | None:
    """根据响应上下文匹配冻结规则，返回第一条命中的冻结动作。

    返回 None 表示无命中。命中返回:
      {
        "rule": <规范化后的规则>,
        "scope": "account" | "account_model",
        "seconds": int,
        "permanent": bool,
        "freeze_mode": str,
      }
    """
    normalized = normalize_freeze_policy(policy)
    if not normalized.get("enabled"):
        return None
    rules = normalized.get("rules") or []
    if not rules:
        return None

    # headers 统一成小写 key 便于匹配
    header_map: dict[str, str] = {}
    if isinstance(headers, dict):
        for hk, hv in headers.items():
            header_map[str(hk or "").strip().lower()] = hv

    for rule in rules:
        condition = rule["condition"]
        operator = rule["operator"]
        if condition == "status_code":
            if status_code is None:
                continue
            actual = status_code
        elif condition == "headers":
            actual = header_map.get(rule["key"].strip().lower())
        elif condition == "body":
            actual = _resolve_body_field(body, rule["key"])
            if actual is None and operator != "exists":
                continue
        elif condition == "error_type":
            if not error_code:
                continue
            actual = error_code
        else:  # exception
            if not exception:
                continue
            action = freeze_mode_to_action(rule["freeze_mode"], rule["freeze_seconds"])
            return {
                "rule": rule,
                "scope": action["scope"],
                "seconds": action["seconds"],
                "permanent": action["permanent"],
                "freeze_mode": rule["freeze_mode"],
            }
            continue
        if not _compare(actual, operator, rule["value"]):
            continue
        action = freeze_mode_to_action(rule["freeze_mode"], rule["freeze_seconds"])
        return {
            "rule": rule,
            "scope": action["scope"],
            "seconds": action["seconds"],
            "permanent": action["permanent"],
            "freeze_mode": rule["freeze_mode"],
        }
    return None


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
        "cooldown_policy": normalize_cooldown_policy(cooldown_policy),
        "freeze_policy": default_freeze_policy(),
        "extra": {},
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
        policy["freeze_policy"] = normalize_freeze_policy(policy.get("freeze_policy"))
        if policy.get("enabled") is False:
            policy["account_rpm"] = 0
            policy["account_tpm"] = 0
            policy["model_tpm"] = 0
            policy["account_concurrent"] = 0
    _policy_cache[provider_name] = (now, policy)
    return dict(policy)


def get_effective_provider_policy_sync(provider_name: str) -> dict:
    cached = _policy_cache.get(provider_name)
    if cached:
        return dict(cached[1])
    return {
        "provider_name": provider_name,
        "name": "default",
        "enabled": True,
        "account_rpm": 0,
        "account_tpm": 0,
        "model_tpm": 0,
        "account_concurrent": 0,
        "cooldown_policy": normalize_cooldown_policy(DEFAULT_COOLDOWN_POLICY),
        "freeze_policy": default_freeze_policy(),
        "extra": {},
    }


def clear_policy_cache(provider_name: str | None = None):
    if provider_name:
        _policy_cache.pop(provider_name, None)
    else:
        _policy_cache.clear()
