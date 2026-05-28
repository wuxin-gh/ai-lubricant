"""Balance checking service with Redis caching."""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, asdict
from typing import Any

import aiohttp

from db import PostgresClient
from limit_policy_store import get_effective_provider_policy, match_cooldown
from providers.base import format_aiohttp_error
from rd import JdbcClient


@dataclass
class BalanceCheckResult:
    ok: bool
    is_valid: bool | None = None
    balance: float | None = None
    remaining: float | None = None
    unit: str | None = None
    usage: Any = None
    model_stats: Any = None
    raw: Any = None
    error: str = ""
    checked_at: float = 0
    from_cache: bool = False

    def to_dict(self) -> dict:
        return asdict(self)


def _get_path_value(data: Any, path: str, default=None):
    if not path:
        return default
    cur = data
    for part in str(path).split("."):
        if isinstance(cur, dict):
            cur = cur.get(part)
        else:
            return default
    return cur if cur is not None else default


def _to_float(value) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _to_bool(value) -> bool | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"true", "1", "yes", "valid"}:
            return True
        if lowered in {"false", "0", "no", "invalid"}:
            return False
    return bool(value)


def _render_template(value: Any, variables: dict) -> Any:
    if isinstance(value, str):
        result = value
        for key, val in variables.items():
            result = result.replace("{{" + key + "}}", str(val or ""))
        return result
    if isinstance(value, dict):
        return {k: _render_template(v, variables) for k, v in value.items()}
    if isinstance(value, list):
        return [_render_template(v, variables) for v in value]
    return value


def _parse_headers_mapping(headers: dict, mapping: dict) -> dict:
    lower = {str(k).lower(): v for k, v in (headers or {}).items()}
    return {field: lower.get(str(header).lower()) for field, header in (mapping or {}).items()}


class BalanceService:
    @staticmethod
    def cache_key(provider_name: str, username: str, method_id: int | None) -> str:
        return f"balance:{provider_name}:{username}:{method_id or 'legacy'}"

    @classmethod
    async def get_cached(cls, provider_name: str, username: str, method_id: int | None) -> dict | None:
        redis = JdbcClient.redis
        if redis is None:
            return None
        raw = await redis.get(cls.cache_key(provider_name, username, method_id))
        if not raw:
            return None
        text = raw.decode("utf-8") if isinstance(raw, bytes) else raw
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            return None
        data["from_cache"] = True
        return data

    @classmethod
    async def set_cached(cls, provider_name: str, username: str, method_id: int | None, data: dict, ttl: int):
        redis = JdbcClient.redis
        if redis is None:
            return
        await redis.set(cls.cache_key(provider_name, username, method_id), json.dumps(data, ensure_ascii=False), ex=max(1, int(ttl or 300)))

    @classmethod
    async def clear_cache(cls, provider_name: str, username: str, method_id: int | None):
        redis = JdbcClient.redis
        if redis is not None:
            await redis.delete(cls.cache_key(provider_name, username, method_id))

    @classmethod
    async def check_account(cls, provider_name: str, account_client, force: bool = False) -> BalanceCheckResult:
        policy = await get_effective_provider_policy(provider_name)
        method_id = policy.get("balance_method_id")
        ttl = int(policy.get("balance_cache_ttl_seconds") or 300)
        username = account_client.username
        if not force:
            cached = await cls.get_cached(provider_name, username, method_id)
            if cached:
                return BalanceCheckResult(**{k: cached.get(k) for k in BalanceCheckResult.__dataclass_fields__.keys() if k in cached})
        method = await PostgresClient.get_balance_method(int(method_id)) if method_id else None
        if method and not method.get("enabled", True):
            return BalanceCheckResult(ok=False, error="余额方式已关闭", checked_at=time.time())
        if not method:
            return await cls._legacy_check(account_client)
        result = await cls._execute_method(account_client, method)
        result.checked_at = time.time()
        min_value = _to_float(policy.get("balance_min_value"))
        if result.is_valid is False:
            result.ok = False
        elif min_value is not None:
            value = result.remaining if result.remaining is not None else result.balance
            if value is not None and value < min_value:
                result.ok = False
                result.error = result.error or f"余额不足: {value} < {min_value}"
        await cls.set_cached(provider_name, username, method_id, result.to_dict(), ttl)
        return result

    @classmethod
    async def _legacy_check(cls, account_client) -> BalanceCheckResult:
        if not hasattr(account_client.provider, "check_balance"):
            return BalanceCheckResult(ok=True, checked_at=time.time())
        ok, balance, error = await account_client.provider.check_balance()
        return BalanceCheckResult(ok=bool(ok), balance=balance, remaining=balance, error=error or "", checked_at=time.time())

    @classmethod
    async def _execute_method(cls, account_client, method: dict) -> BalanceCheckResult:
        provider = account_client.provider
        variables = {
            "username": account_client.username,
            "password": getattr(provider, "password", ""),
            "api_key": getattr(provider, "api_key", getattr(provider, "password", "")),
            "base_url": getattr(provider, "base_url", ""),
        }
        url = _render_template(method.get("url") or "", variables)
        if not url:
            return BalanceCheckResult(ok=True)
        headers = _render_template(method.get("headers") or {}, variables)
        if not headers and hasattr(provider, "_headers"):
            headers = provider._headers()
        body = _render_template(method.get("body"), variables)
        req_method = str(method.get("method") or "GET").upper()
        timeout = aiohttp.ClientTimeout(total=int(method.get("timeout_seconds") or 20))
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.request(req_method, url, headers=headers, json=body if body is not None else None, proxy=getattr(provider, "proxy", None)) as resp:
                    text = await resp.text()
                    headers_data = dict(resp.headers or {})
                    if resp.status >= 400:
                        return BalanceCheckResult(ok=False, error=f"Balance check failed: HTTP {resp.status} {text[:120]}")
                    if method.get("type") == "headers":
                        parsed = _parse_headers_mapping(headers_data, (method.get("parser") or {}).get("headers_mapping") or method.get("result_mapping") or {})
                        return cls._result_from_mapping(parsed, parsed)
                    try:
                        data = json.loads(text) if text else {}
                    except json.JSONDecodeError:
                        return BalanceCheckResult(ok=False, error="Balance check returned non-JSON", raw=text[:500])
                    return cls._parse_body(method, data)
        except Exception as e:
            return BalanceCheckResult(ok=False, error=f"Balance check error: {format_aiohttp_error(e, url)}")

    @classmethod
    def _parse_body(cls, method: dict, data: Any) -> BalanceCheckResult:
        kind = method.get("type") or "json_path"
        parser = method.get("parser") or {}
        if kind == "usage":
            paths = {"balance": "balance", "is_valid": "isValid", "remaining": "remaining", "unit": "unit", "model_stats": "model_stats", "usage": "usage"}
        elif kind == "subscription":
            paths = {"is_valid": "has_payment_method", "balance": "hard_limit_usd", "remaining": "hard_limit_usd", "unit": "unit"}
        else:
            paths = parser.get("paths") or method.get("result_mapping") or {"balance": "balance"}
        values = {field: _get_path_value(data, path) for field, path in paths.items()}
        return cls._result_from_mapping(values, data)

    @staticmethod
    def _result_from_mapping(values: dict, raw: Any) -> BalanceCheckResult:
        return BalanceCheckResult(
            ok=True,
            is_valid=_to_bool(values.get("is_valid")),
            balance=_to_float(values.get("balance")),
            remaining=_to_float(values.get("remaining")),
            unit=values.get("unit"),
            usage=values.get("usage"),
            model_stats=values.get("model_stats"),
            raw=raw,
        )


async def balance_cooldown_seconds(provider_name: str) -> int:
    policy = await get_effective_provider_policy(provider_name)
    return int(match_cooldown(None, policy.get("cooldown_policy"))["seconds"])
