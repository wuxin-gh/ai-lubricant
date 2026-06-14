"""Relay site administration adapters and scheduler."""
from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass, asdict
from datetime import datetime
from typing import Any
from urllib.parse import urljoin

import aiohttp
from loguru import logger

from db import PostgresClient
from providers.base import format_aiohttp_error


@dataclass
class RelayActionResult:
    ok: bool
    data: Any = None
    error: str = ""
    raw: Any = None
    checked_at: float = 0

    def to_dict(self) -> dict:
        d = asdict(self)
        d["checked_at"] = d["checked_at"] or time.time()
        return d


def _get_path_value(data: Any, path: str, default=None):
    if not path:
        return default
    cur = data
    for part in str(path).split("."):
        if isinstance(cur, dict):
            cur = cur.get(part)
        elif isinstance(cur, list):
            try:
                cur = cur[int(part)]
            except (ValueError, IndexError):
                return default
        else:
            return default
    return cur if cur is not None else default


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


def _truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in {"true", "1", "ok", "success", "yes"}
    return bool(value)


def _mask_token(value: Any) -> str:
    s = str(value or "")
    if len(s) <= 8:
        return "*" * len(s)
    return f"{s[:4]}...{s[-4:]}"


def _mask_summary(value: Any) -> str:
    text = str(value or "")
    if not text:
        return ""
    if len(text) <= 8:
        return "*" * len(text)
    return f"{text[:4]}...{text[-4:]}"


NEWAPI_TOKEN_HEADERS = {
    "user-agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/149.0.0.0 Safari/537.36",
    "referer": "https://api.pie-xian.com/profile",
}


class RelaySiteClient:
    FRAMEWORK = "generic"

    def __init__(self, site: dict):
        self.site = site
        self.config = site.get("config") or {}
        self.session_data = site.get("session") or {}
        self.base_url = (site.get("base_url") or "").rstrip("/")
        self.username = site.get("username") or ""
        self.password = site.get("password") or ""
        self.access_token = site.get("access_token") or ""
        self.user_id = site.get("user_id") or ""
        self.timeout = aiohttp.ClientTimeout(total=int(self.config.get("timeout_seconds") or 30))

    def variables(self) -> dict:
        token = self.session_data.get("token") or self.session_data.get("access_token") or self.access_token or ""
        return {
            "base_url": self.base_url,
            "username": self.username,
            "password": self.password,
            "access_token": self.access_token,
            "user_id": self.user_id,
            "token": token,
        }

    def endpoint(self, key: str, default: dict) -> dict:
        endpoints = self.config.get("endpoints") or {}
        merged = dict(default)
        merged.update(endpoints.get(key) or {})
        return merged

    def _url(self, path: str) -> str:
        if str(path).startswith(("http://", "https://")):
            return str(path)
        return urljoin(self.base_url + "/", str(path or "").lstrip("/"))

    def _session_headers(self) -> dict:
        headers = {}
        token = self.session_data.get("token") or self.session_data.get("access_token")
        if token:
            headers["Authorization"] = f"Bearer {token}"
        headers.update(self.session_data.get("headers") or {})
        return headers

    def _cookies(self) -> dict:
        return self.session_data.get("cookies") or {}

    async def request_endpoint(self, key: str, default: dict, extra_vars: dict | None = None) -> RelayActionResult:
        spec = self.endpoint(key, default)
        variables = {**self.variables(), **(extra_vars or {})}
        method = str(spec.get("method") or "GET").upper()
        path = _render_template(spec.get("path") or spec.get("url") or "", variables)
        if not path:
            return RelayActionResult(ok=False, error=f"{key} endpoint 未配置", checked_at=time.time())
        headers = {**self._session_headers(), **(_render_template(spec.get("headers") or {}, variables) or {})}
        body = _render_template(spec.get("body"), variables) if spec.get("body") is not None else None
        params = _render_template(spec.get("params"), variables) if spec.get("params") is not None else None
        try:
            async with aiohttp.ClientSession(timeout=self.timeout, cookie_jar=aiohttp.CookieJar(unsafe=True), cookies=self._cookies()) as session:
                async with session.request(method, self._url(path), headers=headers, json=body, params=params) as resp:
                    text = await resp.text()
                    try:
                        raw = json.loads(text) if text else {}
                    except json.JSONDecodeError:
                        raw = text
                    if resp.status >= 400:
                        return RelayActionResult(ok=False, error=f"HTTP {resp.status}: {text[:200]}", raw=raw, checked_at=time.time())
                    cookies = {k: v.value for k, v in session.cookie_jar.filter_cookies(self.base_url).items()}
                    if cookies and isinstance(raw, dict):
                        raw = {**raw, "_cookies": cookies}
                    parser = spec.get("parser") or {}
                    ok_path = parser.get("ok_path") or spec.get("ok_path")
                    ok = _truthy(_get_path_value(raw, ok_path, True)) if ok_path else True
                    data_path = parser.get("data_path") or spec.get("data_path")
                    data = _get_path_value(raw, data_path, raw) if data_path else raw
                    error = ""
                    if not ok and isinstance(raw, dict):
                        error_value = raw.get("message") or raw.get("error")
                        error = error_value if isinstance(error_value, str) else json.dumps(error_value, ensure_ascii=False)
                    return RelayActionResult(ok=ok, data=data, error=error, raw=raw, checked_at=time.time())
        except Exception as e:
            return RelayActionResult(ok=False, error=format_aiohttp_error(e, self._url(path)), checked_at=time.time())

    async def login(self) -> RelayActionResult:
        default = {"method": "POST", "path": "/api/user/login", "body": {"username": "{{username}}", "password": "{{password}}"}, "parser": {"token_path": "data.token"}}
        spec = self.endpoint("login", default)
        result = await self.request_endpoint("login", default)
        if not result.ok:
            return result
        parser = spec.get("parser") or {}
        token = _get_path_value(result.raw, parser.get("token_path") or "data.token") or _get_path_value(result.raw, "token")
        session = dict(self.session_data)
        if token:
            session["token"] = token
        cookies = result.raw.get("_cookies") if isinstance(result.raw, dict) else None
        if cookies:
            session["cookies"] = cookies
        session["logged_in_at"] = time.time()
        session["last_login"] = result.to_dict()
        await PostgresClient.update_relay_site_session(int(self.site["id"]), session)
        self.session_data = session
        result.data = {"token_present": bool(token), "session": {k: v for k, v in session.items() if k != "token"}}
        return result

    async def ensure_login(self) -> RelayActionResult | None:
        has_session = bool(self.session_data.get("token") or self.session_data.get("access_token") or self.session_data.get("cookies"))
        if has_session and self.session_data.get("logged_in_at", 0) > time.time() - int(self.config.get("session_ttl_seconds") or 86400):
            return None
        return await self.login()

    async def checkin(self) -> RelayActionResult:
        login_result = await self.ensure_login()
        if login_result and not login_result.ok:
            return login_result
        return await self.request_endpoint("checkin", {"method": "POST", "path": "/api/user/check_in", "parser": {"data_path": "data"}})

    async def get_balance(self) -> RelayActionResult:
        login_result = await self.ensure_login()
        if login_result and not login_result.ok:
            return login_result
        result = await self.request_endpoint("balance", {"method": "GET", "path": "/api/user/self", "parser": {"data_path": "data"}})
        if result.ok and isinstance(result.data, dict):
            result.data = {
                "quota": result.data.get("quota"),
                "used_quota": result.data.get("used_quota"),
                "request_count": result.data.get("request_count"),
                "raw": result.data,
            }
        return result

    async def list_groups(self) -> RelayActionResult:
        login_result = await self.ensure_login()
        if login_result and not login_result.ok:
            return login_result
        result = await self.request_endpoint("groups", {"method": "GET", "path": "/api/group/", "parser": {"data_path": "data"}})
        if result.ok:
            data = result.data
            if isinstance(data, dict):
                data = data.get("groups") or data.get("data") or data
            if isinstance(data, list):
                result.data = [self.normalize_group(g) for g in data]
        return result

    def normalize_group(self, item: Any) -> dict:
        if isinstance(item, str):
            return {"id": item, "name": item}
        if isinstance(item, dict):
            return {
                "id": item.get("id") or item.get("name") or item.get("group"),
                "name": item.get("name") or item.get("group") or item.get("id"),
                "ratio": item.get("ratio") or item.get("倍率"),
                "raw": item,
            }
        return {"id": str(item), "name": str(item)}

    async def create_api_key(self, data: dict) -> RelayActionResult:
        login_result = await self.ensure_login()
        if login_result and not login_result.ok:
            return login_result
        extra = {
            "key_name": data.get("name") or data.get("key_name") or "model-api",
            "quota": data.get("quota") or "",
            "group": data.get("group") or data.get("group_id") or "",
            "expired_time": data.get("expired_time") or data.get("expires_at") or "",
        }
        result = await self.request_endpoint("create_api_key", {
            "method": "POST",
            "path": "/api/token/",
            "body": {"name": "{{key_name}}", "remain_quota": "{{quota}}", "group": "{{group}}", "expired_time": "{{expired_time}}"},
            "parser": {"data_path": "data"},
        }, extra)
        if result.ok:
            key = None
            if isinstance(result.data, dict):
                key = result.data.get("key") or result.data.get("token") or result.data.get("value")
            result.data = {"api_key": key, "raw": result.data}
        return result

    async def list_api_keys(self, page: int = 1, size: int = 10) -> RelayActionResult:
        login_result = await self.ensure_login()
        if login_result and not login_result.ok:
            return login_result
        result = await self.request_endpoint("list_api_keys", {
            "method": "GET",
            "path": "/api/token/?p={{page}}&size={{size}}",
            "parser": {"data_path": "data"},
        }, {"page": page, "size": size})
        if result.ok and isinstance(result.data, dict):
            items = result.data.get("items") or result.data.get("tokens") or result.data.get("data") or []
            result.data = {**result.data, "items": items}
        return result

    async def update_api_key(self, token_id: int, data: dict) -> RelayActionResult:
        login_result = await self.ensure_login()
        if login_result and not login_result.ok:
            return login_result
        payload = dict(data or {})
        payload["id"] = token_id
        return await self.request_endpoint("update_api_key", {
            "method": "PUT",
            "path": "/api/token/",
            "body": payload,
            "parser": {"data_path": "data"},
        })

    async def delete_api_key(self, token_id: int) -> RelayActionResult:
        login_result = await self.ensure_login()
        if login_result and not login_result.ok:
            return login_result
        return await self.request_endpoint("delete_api_key", {
            "method": "DELETE",
            "path": "/api/token/{{token_id}}",
            "parser": {"ok_path": "success"},
        }, {"token_id": token_id})

    def for_account(self, account: dict) -> "RelaySiteClient":
        site = dict(self.site)
        site["access_token"] = account.get("access_token") or ""
        site["user_id"] = account.get("user_id") or ""
        site["session"] = account.get("last_validation") or {}
        return build_relay_client(site)

    def channel_base_url(self) -> str:
        return (self.config.get("channel_base_url") or self.base_url).rstrip("/")


class NewApiRelayClient(RelaySiteClient):
    FRAMEWORK = "newapi"

    def has_token_credentials(self) -> bool:
        return bool(self.access_token and self.user_id)

    def _session_headers(self) -> dict:
        if self.has_token_credentials():
            return {
                **NEWAPI_TOKEN_HEADERS,
                "Authorization": f"Bearer {self.access_token}",
                "new-api-user": str(self.user_id),
            }
        return super()._session_headers()

    async def _detect_checkin_capability(self) -> bool:
        status = await self.get_status()
        if not status.ok:
            return False
        if isinstance(status.data, dict) and status.data.get("checkin_enabled") is False:
            return False
        return True

    async def login(self) -> RelayActionResult:
        if self.has_token_credentials():
            result = await self.request_endpoint("validate_token", {
                "method": "GET",
                "path": "/api/user/self",
                "parser": {"ok_path": "success", "data_path": "data"},
            })
            if not result.ok:
                return result
            session = dict(self.session_data)
            existing_capabilities = session.get("capabilities") if isinstance(session.get("capabilities"), dict) else {}
            first_success = session.get("auth_source") != "access_token" or "checkin_supported" not in existing_capabilities
            session["logged_in_at"] = time.time()
            session["auth_source"] = "access_token"
            session["token_summary"] = _mask_summary(self.access_token)
            session["user_id"] = self.user_id
            session["last_login"] = {"ok": True, "data": {"user_id": self.user_id, "token_present": True}, "checked_at": result.checked_at or time.time()}
            if first_success:
                capabilities = dict(existing_capabilities)
                capabilities["checkin_supported"] = await self._detect_checkin_capability()
                session["capabilities"] = capabilities
                config = dict(self.config)
                config_capabilities = config.get("capabilities") if isinstance(config.get("capabilities"), dict) else {}
                config["capabilities"] = {**config_capabilities, "checkin_supported": capabilities["checkin_supported"]}
                await PostgresClient.update_relay_site_config(int(self.site["id"]), config)
                self.config = config
            await PostgresClient.update_relay_site_session(int(self.site["id"]), session)
            self.session_data = session
            result.data = {"user": result.data, "token_present": True, "user_id": self.user_id, "session": dict(session)}
            return result

        result = await self.request_endpoint("login", {
            "method": "POST",
            "path": "/api/user/login?turnstile=",
            "body": {"username": "{{username}}", "password": "{{password}}"},
            "parser": {"ok_path": "success", "data_path": "data"},
        })
        if not result.ok:
            return result
        session = dict(self.session_data)
        cookies = result.raw.get("_cookies") if isinstance(result.raw, dict) else None
        if cookies:
            session["cookies"] = cookies
            if cookies.get("session"):
                session["session_cookie_present"] = True
        session["logged_in_at"] = time.time()
        session["last_login"] = result.to_dict()
        await PostgresClient.update_relay_site_session(int(self.site["id"]), session)
        self.session_data = session
        result.data = {"session_cookie_present": bool((cookies or {}).get("session")), "cookies_present": bool(cookies)}
        return result

    async def ensure_login(self) -> RelayActionResult | None:
        if self.has_token_credentials():
            return None
        return await super().ensure_login()

    async def get_status(self) -> RelayActionResult:
        return await self.request_endpoint("status", {
            "method": "GET",
            "path": "/api/status",
            "parser": {"ok_path": "success", "data_path": "data"},
        })

    async def checkin_status(self) -> RelayActionResult:
        login_result = await self.ensure_login()
        if login_result and not login_result.ok:
            return login_result
        return await self.request_endpoint("checkin_status", {
            "method": "GET",
            "path": "/api/user/checkin?month={{month}}",
        }, {"month": datetime.now().strftime("%Y-%m")})

    async def checkin(self) -> RelayActionResult:
        status = await self.get_status()
        if status.ok and isinstance(status.data, dict) and status.data.get("checkin_enabled") is False:
            return RelayActionResult(ok=False, data=status.data, error="站点未开启签到", raw=status.raw, checked_at=time.time())
        current = await self.checkin_status()
        if current.ok and isinstance(current.data, dict):
            stats = current.data.get("stats") or {}
            if stats.get("checked_in_today") is True:
                return RelayActionResult(ok=True, data={"already_checked_in": True, "stats": stats}, raw=current.raw, checked_at=time.time())
        return await self.request_endpoint("checkin", {
            "method": "POST",
            "path": "/api/user/checkin",
            "body": {},
            "parser": {"ok_path": "success", "data_path": "data"},
        })

    async def get_balance(self) -> RelayActionResult:
        login_result = await self.ensure_login()
        if login_result and not login_result.ok:
            return login_result
        result = await self.request_endpoint("balance", {
            "method": "GET",
            "path": "/api/user/self",
            "parser": {"ok_path": "success", "data_path": "data"},
        })
        if result.ok and isinstance(result.data, dict):
            result.data = {
                "available_quota": result.data.get("quota"),
                "quota": result.data.get("quota"),
                "used_quota": result.data.get("used_quota"),
                "request_count": result.data.get("request_count"),
                "group": result.data.get("group"),
                "username": result.data.get("username"),
                "display_name": result.data.get("display_name"),
                "raw": result.data,
            }
        return result

    async def list_groups(self) -> RelayActionResult:
        login_result = await self.ensure_login()
        if login_result and not login_result.ok:
            return login_result
        result = await self.request_endpoint("groups", {
            "method": "GET",
            "path": "/api/user/self/groups",
            "parser": {"ok_path": "success", "data_path": "data"},
        })
        if result.ok and isinstance(result.data, dict):
            result.data = [
                {"id": name, "name": name, "desc": (info or {}).get("desc") if isinstance(info, dict) else name, "ratio": (info or {}).get("ratio") if isinstance(info, dict) else None, "raw": info}
                for name, info in result.data.items()
            ]
        return result

    async def list_api_keys(self, page: int = 1, size: int = 10) -> RelayActionResult:
        login_result = await self.ensure_login()
        if login_result and not login_result.ok:
            return login_result
        result = await self.request_endpoint("list_api_keys", {
            "method": "GET",
            "path": "/api/token/?p={{page}}&size={{size}}",
            "parser": {"ok_path": "success", "data_path": "data"},
        }, {"page": page, "size": size})
        if result.ok and isinstance(result.data, dict):
            items = result.data.get("items") or []
            result.data = {**result.data, "items": items}
        return result

    async def _resolve_api_key_group(self, requested_group: Any) -> RelayActionResult:
        groups_result = await self.list_groups()
        if not groups_result.ok:
            return groups_result
        groups = groups_result.data if isinstance(groups_result.data, list) else []
        requested = str(requested_group or "").strip()
        if not groups:
            return RelayActionResult(ok=True, data=requested or "default", checked_at=time.time())
        group_ids = {str(g.get("id") or g.get("name") or "") for g in groups if isinstance(g, dict)}
        if requested:
            if requested not in group_ids:
                return RelayActionResult(ok=False, error=f"中转站分组不存在: {requested}", data={"groups": groups}, checked_at=time.time())
            return RelayActionResult(ok=True, data=requested, checked_at=time.time())
        first = groups[0]
        group = first.get("id") or first.get("name") if isinstance(first, dict) else str(first)
        return RelayActionResult(ok=True, data=group or "default", checked_at=time.time())

    async def create_api_key(self, data: dict) -> RelayActionResult:
        login_result = await self.ensure_login()
        if login_result and not login_result.ok:
            return login_result
        group_result = await self._resolve_api_key_group(data.get("group") or data.get("group_id"))
        if not group_result.ok:
            return group_result
        payload = {
            "remain_quota": int(data.get("remain_quota", data.get("quota", 0)) or 0),
            "remain_amount": int(data.get("remain_amount", 0) or 0),
            "expired_time": int(data.get("expired_time", data.get("expires_at", -1)) or -1),
            "unlimited_quota": data.get("unlimited_quota", True) is not False,
            "model_limits_enabled": bool(data.get("model_limits_enabled", False)),
            "model_limits": data.get("model_limits") or "",
            "cross_group_retry": bool(data.get("cross_group_retry", False)),
            "name": data.get("name") or data.get("key_name") or "model-api",
            "group": str(group_result.data or "default"),
            "allow_ips": data.get("allow_ips") or "",
        }
        result = await self.request_endpoint("create_api_key", {
            "method": "POST",
            "path": "/api/token/",
            "body": payload,
            "parser": {"ok_path": "success", "data_path": "data"},
        })
        key = None
        if isinstance(result.data, dict):
            key = result.data.get("key") or result.data.get("token") or result.data.get("value")
        result.data = {"api_key": key, "raw": result.data, "message": "NewAPI 创建令牌接口通常不返回明文 key，需要在中转站页面复制完整 key 后用于关联渠道。" if result.ok and not key else ""}
        return result

    async def update_api_key(self, token_id: int, data: dict) -> RelayActionResult:
        login_result = await self.ensure_login()
        if login_result and not login_result.ok:
            return login_result
        payload = {
            "remain_quota": int(data.get("remain_quota", data.get("quota", 0)) or 0),
            "remain_amount": int(data.get("remain_amount", 0) or 0),
            "expired_time": int(data.get("expired_time", data.get("expires_at", -1)) or -1),
            "unlimited_quota": data.get("unlimited_quota", True) is not False,
            "model_limits_enabled": bool(data.get("model_limits_enabled", False)),
            "model_limits": data.get("model_limits") or "",
            "cross_group_retry": bool(data.get("cross_group_retry", False)),
            "name": data.get("name") or "model-api",
            "group": data.get("group") or "default",
            "allow_ips": data.get("allow_ips") or "",
            "id": token_id,
        }
        return await self.request_endpoint("update_api_key", {
            "method": "PUT",
            "path": "/api/token",
            "body": payload,
            "parser": {"ok_path": "success", "data_path": "data"},
        })

    async def delete_api_key(self, token_id: int) -> RelayActionResult:
        login_result = await self.ensure_login()
        if login_result and not login_result.ok:
            return login_result
        return await self.request_endpoint("delete_api_key", {
            "method": "DELETE",
            "path": "/api/token/{{token_id}}",
            "parser": {"ok_path": "success"},
        }, {"token_id": token_id})


class Sub2ApiRelayClient(RelaySiteClient):
    FRAMEWORK = "sub2api"

    async def checkin(self) -> RelayActionResult:
        login_result = await self.ensure_login()
        if login_result and not login_result.ok:
            return login_result
        return await self.request_endpoint("checkin", {"method": "POST", "path": "/api/user/checkin", "parser": {"data_path": "data"}})


CLIENTS = {
    "generic": RelaySiteClient,
    "newapi": NewApiRelayClient,
    "sub2api": Sub2ApiRelayClient,
}


def build_relay_client(site: dict, account: dict | None = None) -> RelaySiteClient:
    """Build a relay client. If account is provided, use its access_token/user_id credentials."""
    cls = CLIENTS.get((site.get("framework") or "generic").lower(), RelaySiteClient)
    if account:
        acc_site = dict(site)
        acc_site["access_token"] = account.get("access_token") or site.get("access_token") or ""
        acc_site["user_id"] = account.get("user_id") or site.get("user_id") or ""
        acc_site["account_id"] = account.get("id")
        return cls(acc_site)
    return cls(site)


class RelayAccountClient:
    """Account-scoped relay client — wraps RelaySiteClient with per-account credentials."""

    def __init__(self, site: dict, account: dict):
        self.site = site
        self.account = account
        self._client = build_relay_client(site, account)

    @property
    def access_token(self) -> str:
        return self.account.get("access_token") or self.site.get("access_token") or ""

    @property
    def user_id(self) -> str:
        return self.account.get("user_id") or self.site.get("user_id") or ""

    @property
    def account_id(self) -> int | None:
        return self.account.get("id")

    async def validate(self) -> RelayActionResult:
        return await self._client.login()

    async def checkin(self) -> RelayActionResult:
        return await self._client.checkin()

    async def get_balance(self) -> RelayActionResult:
        return await self._client.get_balance()

    async def create_api_key(self, data: dict) -> RelayActionResult:
        return await self._client.create_api_key(data)

    async def list_api_keys(self, page: int = 1, size: int = 10) -> RelayActionResult:
        return await self._client.list_api_keys(page=page, size=size)

    async def update_api_key(self, token_id: int, data: dict) -> RelayActionResult:
        return await self._client.update_api_key(token_id, data)

    async def delete_api_key(self, token_id: int) -> RelayActionResult:
        return await self._client.delete_api_key(token_id)

    def channel_base_url(self) -> str:
        return self._client.channel_base_url()


class RelayTaskScheduler:
    _task: asyncio.Task | None = None
    _stop = False

    @classmethod
    def start(cls):
        if cls._task and not cls._task.done():
            return
        cls._stop = False
        cls._task = asyncio.create_task(cls.loop())

    @classmethod
    async def stop(cls):
        cls._stop = True
        if cls._task:
            cls._task.cancel()
            try:
                await cls._task
            except asyncio.CancelledError:
                pass
            cls._task = None

    @classmethod
    async def loop(cls):
        logger.info("中转站定时任务启动")
        while not cls._stop:
            try:
                due = await PostgresClient.list_due_relay_tasks()
                for task in due:
                    await cls.run_task(task)
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"中转站定时任务失败: {e}")
            await asyncio.sleep(60)

    @classmethod
    async def run_task(cls, task: dict):
        site = {
            "id": task["relay_site_id"],
            "name": task.get("name"),
            "framework": task.get("framework"),
            "base_url": task.get("base_url"),
            "username": task.get("username"),
            "password": task.get("password"),
            "access_token": task.get("access_token"),
            "user_id": task.get("user_id"),
            "config": task.get("config") or {},
            "session": task.get("session") or {},
        }
        client = build_relay_client(site)
        task_type = task.get("task_type")
        if task_type == "checkin":
            result = await client.checkin()
            await PostgresClient.update_relay_site_result(int(site["id"]), "checkin", result.to_dict())
        elif task_type == "balance":
            result = await client.get_balance()
            await PostgresClient.update_relay_site_result(int(site["id"]), "balance", result.to_dict())
        else:
            return
        await PostgresClient.update_relay_task_result(int(site["id"]), task_type, result.to_dict())
        logger.info(f"中转站任务完成: site={site.get('name')} type={task_type} ok={result.ok}")
