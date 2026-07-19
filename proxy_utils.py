"""代理池配置到运行时代理 URL 的纯转换工具。"""
from __future__ import annotations

from urllib.parse import quote, urlsplit, urlunsplit


def canonical_proxy(value: str | None) -> str | None:
    """统一运行时“无代理”表示，避免 None/空字符串被误判为变更。"""
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value or None


def proxy_effective_url(proxy: dict | None) -> str | None:
    if not proxy:
        return None
    url = canonical_proxy(proxy.get("url"))
    username = (proxy.get("username") or "").strip()
    password = proxy.get("password") or ""
    if not url or not username:
        return url
    parts = urlsplit(url)
    if not parts.scheme or not parts.netloc:
        return url
    host = parts.hostname or ""
    if not host:
        return url
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    if parts.port:
        host = f"{host}:{parts.port}"
    auth = quote(username, safe="")
    if password:
        auth += ":" + quote(str(password), safe="")
    return urlunsplit((parts.scheme, f"{auth}@{host}", parts.path, parts.query, parts.fragment))


def find_proxy(proxies: list[dict], ref: str | None) -> dict | None:
    value = canonical_proxy(ref)
    if not value:
        return None
    for proxy in proxies or []:
        if value in {proxy.get("id"), proxy.get("name"), proxy.get("url")}:
            return proxy
    return None


def resolve_account_proxy(account: dict, proxies: list[dict]) -> str | None:
    proxy_id = canonical_proxy(account.get("proxy_id"))
    if proxy_id:
        return proxy_effective_url(find_proxy(proxies, proxy_id))

    legacy_proxy = canonical_proxy(account.get("proxy"))
    proxy = find_proxy(proxies, legacy_proxy)
    if proxy:
        return proxy_effective_url(proxy)
    return legacy_proxy


def runtime_accounts(accounts: list[dict], proxies: list[dict]) -> list[dict]:
    result = []
    for account in accounts or []:
        item = dict(account)
        item["proxy"] = resolve_account_proxy(item, proxies)
        result.append(item)
    return result
