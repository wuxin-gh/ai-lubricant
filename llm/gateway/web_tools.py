"""Web Search / Fetch API —— A 方案：把 DSH 的网页搜索/抓取接入本平台网关。

契约对齐 DSH 的 @deepseek-ai/dsh-web-deepseek-api 提供方：

- POST <base>/search  入参 {query, count?, need_content?, ori_question?}，
  出参 {results: [{url, title, snippet, summary?, date}]}。
- POST <base>/fetch   入参 {url}，出参 {content}。

鉴权与本平台其余 /v1 端点同源（API Key，Bearer / x-api-key），由
endpoints.py 的 _extract_api_key 统一校验，本模块不做密钥判断。

搜索后端可插拔，由环境变量选择（详见 docs/web-tools-api.md）：

- bing（默认，零 key）：抓 Bing 搜索结果页 HTML。
- searxng：自建/公共实例的 ?format=json 接口。
- deepseek：转发到 DeepSeek 官方 Search API（需官方 key）。

设计取舍：

1. 搜索与抓取共享一个 aiohttp 会话策略（每请求独立会话，与 register_forward_on
   转发面同策）。搜索走外部网络，不新增异步全局池，避免与模型出站连接池争抢。
2. 抓取始终走本地 HTTP（SSRF 守卫 + HTML 转纯文本），不依赖搜索后端——DSH 的
   本地抓取本就能用，这里多给一条可统一指向中转的通道。
3. 失败一律 502/503 + OpenAI 错误信封；不做 token 计费（搜索不是模型请求）。
   Key 级 RPM 限额由端点层 _acquire_api_key_limit 复用既有链路。

为什么放 llm/gateway/：/v1 端点只有这一处（内嵌 main 与独立网关进程都用
register_on），放这里才能两种部署形态都覆盖；裸路径转发（register_forward_on）
的枚举表也要同步加 tools/search / tools/fetch。

SSRF 守卫：抓取只允许 http/https，且目标与每次重定向的解析地址都必须是公网地址
（拒绝回环/私网/链路本地/CGNAT/组播/未指定）。getaddrinfo 在 executor 里跑，
不阻塞事件循环。注意这是「解析后再连」的检查，DNS 重绑定理论上仍可绕过——
本端点面向受信 API Key，且默认只用于公网页面，风险按此口径接受。
"""
from __future__ import annotations

import asyncio
import ipaddress
import json
import os
import socket
from dataclasses import dataclass
from typing import Any
from urllib.parse import urljoin, urlparse

import aiohttp

_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# 抓取正文上限（避免超大页/二进制把内存打爆；超出截断）。
_MAX_FETCH_BYTES = 4 * 1024 * 1024
# 抓取重定向最多跳数，防环。
_MAX_REDIRECTS = 5
# 单次抓取返回给模型的文本上限（字符）。
_MAX_CONTENT_CHARS = 200_000
# 允许的抓取端口：只放行常见 web 端口，堵掉借道其它服务的 SSRF。
_ALLOWED_PORTS = frozenset({80, 443, 8000, 8080, 8443})


class WebToolsError(Exception):
    """搜索/抓取统一业务错误：带 HTTP 状态码与机器可读 code。

    端点层把它转成 HTTPException(detail=_openai_error(...))，客户端（DSH）读
    error.message 展示。
    """

    def __init__(self, status_code: int, message: str, code: str = "web_tools_error") -> None:
        super().__init__(message)
        self.status_code = status_code
        self.message = message
        self.code = code


@dataclass(frozen=True)
class _Settings:
    backend: str
    timeout: float
    fetch_timeout: float
    max_results: int
    searxng_url: str
    searxng_token: str
    deepseek_base_url: str
    deepseek_api_key: str
    # channel 后端：可选显式指定模型（逗号分隔）。留空 = 自动用元数据 auto_search=true 的模型。
    channel_models: tuple[str, ...] = ()
    # 抓取后端：local（默认，本进程直连 + SSRF 守卫）/ channel（派给实现了 web_fetch 的渠道）。
    fetch_backend: str = "local"
    # 抓取渠道白名单（渠道名，逗号分隔）。留空 = 自动扫实现了 web_fetch 的渠道。
    fetch_channels: tuple[str, ...] = ()


def _env(name: str, default: str) -> str:
    value = os.environ.get(name)
    if value is None or value == "":
        return default
    return value


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return value if value > 0 else default


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value > 0 else default


def settings() -> _Settings:
    """每次调用读取一次当前环境（.env 由 dotenv_loader 预载入 os.environ）。"""
    return _Settings(
        backend=_env("WEB_TOOLS_SEARCH_BACKEND", "bing").strip().lower(),
        timeout=_env_float("WEB_TOOLS_SEARCH_TIMEOUT", 15.0),
        fetch_timeout=_env_float("WEB_TOOLS_FETCH_TIMEOUT", 15.0),
        max_results=_env_int("WEB_TOOLS_SEARCH_MAX_RESULTS", 50),
        searxng_url=_env("WEB_TOOLS_SEARXNG_URL", "").strip(),
        searxng_token=_env("WEB_TOOLS_SEARXNG_TOKEN", "").strip(),
        deepseek_base_url=_env(
            "WEB_TOOLS_DEEPSEEK_BASE_URL", "https://api.deepseek.com/v1/tools"
        ).strip(),
        deepseek_api_key=_env("WEB_TOOLS_DEEPSEEK_API_KEY", "").strip(),
        channel_models=tuple(
            item.strip() for item in _env("WEB_TOOLS_SEARCH_CHANNEL_MODELS", "").split(",")
            if item.strip()
        ),
        fetch_backend=_env("WEB_TOOLS_FETCH_BACKEND", "local").strip().lower(),
        fetch_channels=tuple(
            item.strip() for item in _env("WEB_TOOLS_FETCH_CHANNELS", "").split(",")
            if item.strip()
        ),
    )


def _session(timeout: float) -> aiohttp.ClientSession:
    return aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=timeout, sock_connect=10),
        headers={"user-agent": _USER_AGENT},
    )


def _is_http_url(url: str) -> bool:
    parts = urlparse(url)
    return parts.scheme in ("http", "https") and bool(parts.netloc)


def _backend_issues(s: _Settings) -> tuple[int, str, str] | None:
    """后端就绪检查：未配置/非法后端返回 (status, message, code)，就绪返回 None。"""
    if s.backend == "bing":
        return None
    if s.backend == "searxng":
        if not s.searxng_url:
            return (
                503,
                "搜索后端为 SearXNG，但未配置 WEB_TOOLS_SEARXNG_URL。请在 .env 填入实例地址"
                "（含协议，如 https://searx.example.com），或把 WEB_TOOLS_SEARCH_BACKEND 改成 bing / deepseek。",
                "web_search_searxng_unconfigured",
            )
        if not _is_http_url(s.searxng_url):
            return 503, "WEB_TOOLS_SEARXNG_URL 必须是 http(s) 地址。", "web_search_searxng_bad_url"
        return None
    if s.backend == "channel":
        # 渠道搜索不读外部 key：候选来自平台自己的账号池（模型元数据 auto_search=true，
        # 且渠道 spec 实现了 web_search 钩子）。池里没有候选属于「没配服务器」，
        # 由 _search_channel 抛带原因的 503，不在这里提前判。
        return None
    if s.backend == "deepseek":
        if not s.deepseek_api_key:
            return (
                503,
                "搜索后端为 DeepSeek Search API，但未配置 WEB_TOOLS_DEEPSEEK_API_KEY。请在 .env 填入一把"
                "真的官方 DeepSeek key，或把 WEB_TOOLS_SEARCH_BACKEND 改成 bing / searxng。",
                "web_search_deepseek_unconfigured",
            )
        if not _is_http_url(s.deepseek_base_url):
            return 503, "WEB_TOOLS_DEEPSEEK_BASE_URL 必须是 http(s) 地址。", "web_search_deepseek_bad_url"
        return None
    return (
        503,
        f"未知的搜索后端：{s.backend}（可选 bing / searxng / deepseek）",
        "web_search_backend_unknown",
    )


async def search(
    query: str, count: int, ori_question: str | None = None, api_key: str | None = None
) -> list[dict[str, Any]]:
    """执行一次搜索，返回规范化 results 列表（已去重、上限裁剪）。

    ``api_key`` 只在 channel 后端用得上：渠道搜索走平台账号池，必须继承这把 Key 的
    渠道白/黑名单（与 /v1/chat/completions 同口径），否则等于绕过 Key 的渠道授权。

    :raises WebToolsError: 后端未配置 / 上游失败 / 响应不可解析。
    """
    s = settings()
    issue = _backend_issues(s)
    if issue is not None:
        raise WebToolsError(*issue)

    limit = max(1, min(int(count), s.max_results))
    if s.backend == "channel":
        # 渠道后端不走外部 HTTP：它把查询派给平台内的「搜索模型」账号（见 _search_channel）。
        return await _search_channel(query, limit, ori_question, s, api_key)
    async with _session(s.timeout) as http:
        if s.backend == "bing":
            return await _search_bing(http, query, limit)
        if s.backend == "searxng":
            return await _search_searxng(http, query, limit, s)
        if s.backend == "deepseek":
            return await _search_deepseek(http, query, limit, ori_question, s)
    # _backend_issues 已拦截未知后端，这里不可达。
    raise WebToolsError(503, f"未知的搜索后端：{s.backend}", "web_search_backend_unknown")


# ─────────────────────────── 渠道后端 ───────────────────────────


def _search_capable_models(explicit: tuple[str, ...]) -> list[str]:
    """列出可作为搜索后端的模型：显式白名单优先，否则扫元数据 auto_search=true。

    「搜索模型」是**模型级标记**，不是渠道级：同一渠道里可能只有个别模型能联网搜。
    标记落在模型元数据 auto_search（管理端「模型元数据」勾选，/v1/models 会带），
    与选路层 _metadata_allows_operation 用的是同一份口径。
    """
    try:
        from server.rate_limiter import ModelClientPool
    except Exception:  # noqa: BLE001 - 独立网关进程没加载池时按「无候选」处理
        return list(explicit)
    if explicit:
        return [m for m in explicit if m]
    out: list[str] = []
    try:
        model_ids = sorted(ModelClientPool.all_model_ids())
    except Exception:  # noqa: BLE001
        return out
    # 渠道级开关 SEARCH_CHANNEL：整个渠道都是搜索源（纯搜索 API 渠道没有「模型」概念，
    # 挂一个占位模型行只为进候选）。这些渠道的模型免逐个勾 auto_search。
    search_channels: set[str] = set()
    try:
        for name, pool in getattr(ModelClientPool, "_provider_pools", {}).items():
            if getattr(pool.client_class, "SEARCH_CHANNEL", False) is True:
                search_channels.add(name)
    except Exception:  # noqa: BLE001
        search_channels = set()
    for model_id in model_ids:
        info = ModelClientPool.get_model_info(model_id) or {}
        if info.get("auto_search") is True:
            out.append(model_id)
            continue
        if search_channels:
            try:
                routes = ModelClientPool.get_model_routes(model_id) or []
            except Exception:  # noqa: BLE001
                routes = []
            if any((r.get("provider") in search_channels) for r in routes):
                out.append(model_id)
    return out


def _tool_search_client(model_client_pool, model_id: str):
    """工具型搜索渠道（SEARCH_CHANNEL=True、无账号）的渠道级实例。

    纯搜索 API（Keenable / AnySearch）免登录，渠道没有账号行。这类渠道不能走
    acquire_client_with_provider（没有账号可挑），改走 provider 池的 tool_client()。
    返回 ``(client, provider_name)``；找不到则 ``(None, None)``。"""
    try:
        routes = model_client_pool.get_model_routes(model_id) or []
    except Exception:  # noqa: BLE001
        return None, None
    for route in routes:
        provider = route.get("provider")
        if not provider:
            continue
        pool = model_client_pool.get_provider_pool(provider)
        if pool is None:
            continue
        if getattr(pool.client_class, "SEARCH_CHANNEL", False) is not True:
            continue
        return pool.tool_client(), provider
    return None, None

async def _search_channel(
    query: str, limit: int, ori_question: str | None, s: _Settings, api_key: str | None = None
) -> list[dict[str, Any]]:
    """走平台内的「搜索模型」做一次搜索（WEB_TOOLS_SEARCH_BACKEND=channel）。

    与 bing/searxng/deepseek 的区别：这里不是外部搜索 API，而是**把查询当成一次
    渠道能力调用**——候选必须同时满足（1）模型元数据 auto_search=true、（2）渠道 spec
    实现了 web_search 钩子（选路层 _provider_supports_operation 判定）。

    失败语义与其它后端一致：没候选 → 503 指名原因；候选都失败 → 502 带最后一个错误。
    绝不静默返回空结果，也不用 chat 兜底编造（prompt 出的 URL 是假的）。
    """
    try:
        from server.rate_limiter import ModelClientPool
    except Exception as exc:  # noqa: BLE001
        raise WebToolsError(
            503,
            f"搜索后端为 channel，但当前进程没有渠道账号池（{type(exc).__name__}: {exc}）——"
            "该后端只在内嵌部署 / 独立网关进程里可用。",
            "web_search_channel_unavailable",
        ) from exc

    models = _search_capable_models(s.channel_models)
    if not models:
        raise WebToolsError(
            503,
            "搜索后端为 channel，但平台里没有任何**搜索模型**：请到管理端「模型元数据」把某个"
            "支持联网搜索的模型勾上 auto_search，并确保它所在渠道实现了 web_search 能力。"
            "（也可以用 WEB_TOOLS_SEARCH_CHANNEL_MODELS 显式指定模型名，逗号分隔。）",
            "web_search_channel_no_model",
        )

    errors: list[str] = []
    for model_id in models:
        client = None
        account_client = None
        provider_name = None
        try:
            client, provider_name, account_client = await ModelClientPool.acquire_client_with_provider(
                model_id,
                operation="web_search",
                api_key=api_key,
            )
        except Exception:  # noqa: BLE001 - 没账号/不支持该能力都只是「这个模型用不了」，
            # 工具型搜索渠道（SEARCH_CHANNEL=True）没有账号，走渠道级实例兜底。
            client, provider_name = _tool_search_client(ModelClientPool, model_id)
            if client is None:
                continue
        try:
            raw = await client.web_search(query, limit, ori_question=ori_question)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{model_id}: {_collapse(str(getattr(exc, 'detail', exc)))[:160]}")
            continue
        finally:
            if account_client is not None:
                try:
                    await account_client.release()
                except Exception:  # noqa: BLE001 - 释放失败不影响本次结果
                    pass
        results: list[dict[str, Any]] = []
        for item in raw if isinstance(raw, (list, tuple)) else []:
            normalized = _result_from_item(item)
            if normalized is not None:
                results.append(normalized)
            if len(results) >= limit:
                break
        if results:
            return results
        errors.append(f"{model_id}: 未返回符合契约的结果（url/title/snippet 至少一条完整）")

    raise WebToolsError(
        502,
        "渠道搜索全部失败：" + "；".join(errors[:3]),
        "web_search_channel_failed",
    )

async def _fetch_channel(url: str, s: _Settings, api_key: str | None = None) -> dict[str, str]:
    """抓取后端为 channel：把抓取派给实现了 web_fetch 的渠道。

    与搜索不同，抓取**不筛模型元数据**——渠道能实现 web_fetch 就能用，不挑模型。
    SSRF 守卫在 fetch() 里已经对目标地址做过，渠道只负责取回正文。
    失败语义：没候选 → 503；候选都失败 → 502 带前几条原因。不静默返回空。
    """
    try:
        from server.rate_limiter import ModelClientPool
    except Exception as exc:  # noqa: BLE001
        raise WebToolsError(
            503,
            f"抓取后端为 channel，但当前进程没有渠道账号池（{type(exc).__name__}: {exc}）—"
            "——该后端只在内嵌部署 / 独立网关进程里可用。",
            "web_fetch_channel_unavailable",
        ) from exc

    from providers.base import BaseProvider

    candidates: list[str] = list(s.fetch_channels)
    if not candidates:
        for name, pool in getattr(ModelClientPool, "_provider_pools", {}).items():
            method = getattr(pool.client_class, "web_fetch", None)
            if method is not None and method is not BaseProvider.web_fetch:
                candidates.append(name)
        # 抓取渠道必须明确声明工具型（TOOL_CHANNEL / SEARCH_CHANNEL），否则即便实现了
        # web_fetch 也不入候选——避免把普通渠道的抓取能力当默认可用。
        tool_only = getattr(ModelClientPool, "_channel_is_tool_only", None)
        if tool_only is not None:
            candidates = [c for c in candidates if tool_only(c)]
    if not candidates:
        raise WebToolsError(
            503,
            "抓取后端为 channel，但平台里没有任何实现了 web_fetch 的渠道：请部署一个"
            "抓取渠道（spec 声明 web_fetch(p, url, **kw) -> {content}），或把"
            "WEB_TOOLS_FETCH_BACKEND 改成 local。",
            "web_fetch_channel_no_channel",
        )

    errors: list[str] = []
    for name in candidates:
        pool = ModelClientPool.get_provider_pool(name)
        if pool is None:
            errors.append(f"{name}: 渠道未注册")
            continue
        model_id = None
        for row in getattr(pool.channel, "models", []) or []:
            if row.get("model_id") and row.get("enabled") is not False:
                model_id = row["model_id"]
                break
        if not model_id:
            errors.append(f"{name}: 渠道没有可用模型行")
            continue
        client = None
        account_client = None
        try:
            if pool.clients:
                client, _provider, account_client = await ModelClientPool.acquire_client_with_provider(
                    model_id,
                    operation="web_fetch",
                    api_key=api_key,
                )
            else:
                # 无账号工具渠道：直接用渠道级实例（tool_client），不走账号池。
                client = pool.tool_client()
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{name}: {_collapse(str(exc))[:160]}")
            continue
        try:
            raw = await client.web_fetch(url)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{name}: {_collapse(str(getattr(exc, 'detail', exc)))[:160]}")
            continue
        finally:
            if account_client is not None:
                try:
                    await account_client.release()
                except Exception:  # noqa: BLE001
                    pass
        content = raw.get("content") if isinstance(raw, dict) else None
        if isinstance(content, str) and content.strip():
            return {"content": content[:_MAX_CONTENT_CHARS]}
        errors.append(f"{name}: 未返回符合契约的内容（需非空 content 字符串）")

    raise WebToolsError(
        502,
        "渠道抓取全部失败：" + "；".join(errors[:3]),
        "web_fetch_channel_failed",
    )


# ─────────────────────────── 后端实现 ───────────────────────────


async def _search_bing(http: aiohttp.ClientSession, query: str, limit: int) -> list[dict[str, Any]]:
    url = "https://www.bing.com/search"
    params = {"q": query, "setlang": "en"}
    try:
        async with http.get(url, params=params, allow_redirects=True) as resp:
            if resp.status != 200:
                raise WebToolsError(502, f"Bing 搜索返回 HTTP {resp.status}", "web_search_upstream_error")
            html = await resp.read()
    except aiohttp.ClientError as exc:
        raise WebToolsError(502, f"Bing 搜索请求失败：{exc}", "web_search_upstream_error") from exc
    return _parse_bing_html(html, limit)


def _parse_bing_html(html: bytes, limit: int) -> list[dict[str, Any]]:
    """解析 Bing 结果页 HTML。

    bs4 延迟 import：本模块挂在网关常驻进程，不把解析开销加到请求面启动。
    """
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "html.parser")
    results: list[dict[str, Any]] = []
    for li in soup.select("li.b_algo"):
        anchor = li.select_one("h2 a")
        if anchor is None:
            continue
        href = (anchor.get("href") or "").strip()
        title = anchor.get_text(" ", strip=True)
        if not href or not title or not _is_http_url(href):
            continue
        snippet_el = li.select_one(".b_caption p") or li.select_one("p")
        snippet = snippet_el.get_text(" ", strip=True) if snippet_el is not None else ""
        results.append(_result(href, title, snippet))
        if len(results) >= limit:
            break
    return results


async def _search_searxng(
    http: aiohttp.ClientSession, query: str, limit: int, s: _Settings
) -> list[dict[str, Any]]:
    url = s.searxng_url.rstrip("/") + "/search"
    params = {"q": query, "format": "json", "safesearch": "0"}
    headers = {}
    if s.searxng_token:
        headers["authorization"] = f"Bearer {s.searxng_token}"
    try:
        async with http.get(url, params=params, headers=headers) as resp:
            if resp.status != 200:
                raise WebToolsError(
                    502, f"SearXNG 搜索返回 HTTP {resp.status}", "web_search_upstream_error"
                )
            data = await resp.json(content_type=None)
    except aiohttp.ClientError as exc:
        raise WebToolsError(502, f"SearXNG 搜索请求失败：{exc}", "web_search_upstream_error") from exc
    except ValueError as exc:
        raise WebToolsError(502, "SearXNG 返回了无法解析的 JSON", "web_search_upstream_error") from exc

    if not isinstance(data, dict) or not isinstance(data.get("results"), list):
        raise WebToolsError(502, "SearXNG 响应缺少 results 数组", "web_search_upstream_error")

    results: list[dict[str, Any]] = []
    for item in data["results"]:
        if len(results) >= limit:
            break
        if not isinstance(item, dict):
            continue
        item_url = str(item.get("url") or "").strip()
        title = str(item.get("title") or "").strip()
        snippet = str(item.get("content") or "").strip()
        if not item_url or not title or not _is_http_url(item_url):
            continue
        published = item.get("publishedDate")
        date_str = str(published) if isinstance(published, str) and published else None
        results.append(_result(item_url, title, snippet, date=date_str))
    return results


async def _search_deepseek(
    http: aiohttp.ClientSession,
    query: str,
    limit: int,
    ori_question: str | None,
    s: _Settings,
) -> list[dict[str, Any]]:
    """转发到 DeepSeek 官方 Search API，响应按本平台契约规范化。

    官方返回体本就是我们约定的 {results:[...]}，这里仍逐项校验，坏数据直接报错，
    不把上游原文透传（与渠道侧「fetch_models 失败只许报错、禁止静态兜底」同口径）。
    """
    payload: dict[str, Any] = {"query": query, "count": limit, "need_content": False}
    if ori_question:
        payload["ori_question"] = _collapse(ori_question)[:128]
    url = s.deepseek_base_url.rstrip("/") + "/search"
    headers = {
        "authorization": f"Bearer {s.deepseek_api_key}",
        "content-type": "application/json",
        "accept": "application/json",
    }
    try:
        async with http.post(url, json=payload, headers=headers) as resp:
            text = await resp.text()
            if resp.status != 200:
                raise WebToolsError(
                    502,
                    f"DeepSeek Search API 返回 HTTP {resp.status}：{_collapse(text)[:300]}",
                    "web_search_upstream_error",
                )
    except aiohttp.ClientError as exc:
        raise WebToolsError(
            502, f"DeepSeek Search API 请求失败：{exc}", "web_search_upstream_error"
        ) from exc
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise WebToolsError(
            502, "DeepSeek Search API 返回了无法解析的 JSON", "web_search_upstream_error"
        ) from exc

    if not isinstance(data, dict) or not isinstance(data.get("results"), list):
        raise WebToolsError(
            502, "DeepSeek Search API 响应缺少 results 数组", "web_search_upstream_error"
        )

    results: list[dict[str, Any]] = []
    for item in data["results"]:
        if len(results) >= limit:
            break
        normalized = _result_from_item(item)
        if normalized is not None:
            results.append(normalized)
    return results


# ─────────────────────────── 结果规范化 ───────────────────────────


def _result_from_item(item: Any) -> dict[str, Any] | None:
    """把上游单条结果校验成契约要求的最小字段。

    DSH 侧 mapSearchResponse 要求 url/title/snippet 为非空字符串、summary 可选
    字符串、date 为 null 或字符串；缺这些会整次调用判无效。所以这里任何一条缺
    url/title/snippet 都丢弃，绝不伪造。
    """
    if not isinstance(item, dict):
        return None
    url = item.get("url")
    title = item.get("title")
    snippet = item.get("snippet")
    if not isinstance(url, str) or not url.strip():
        return None
    if not isinstance(title, str) or not isinstance(snippet, str):
        return None
    summary = item.get("summary")
    if summary is not None and not isinstance(summary, str):
        summary = None
    date = item.get("date")
    date_str = str(date) if isinstance(date, str) and date else None
    return _result(url.strip(), title, snippet, summary=summary, date=date_str)


def _result(
    url: str,
    title: str,
    snippet: str,
    summary: str | None = None,
    date: str | None = None,
) -> dict[str, Any]:
    item: dict[str, Any] = {
        "url": url,
        "title": title.strip(),
        "snippet": snippet.strip(),
        "date": date,
    }
    if summary:
        item["summary"] = summary
    return item


def _collapse(value: str) -> str:
    return " ".join(value.split()).strip()


# ─────────────────────────── 抓取 ───────────────────────────


async def fetch(url: str, api_key: str | None = None) -> dict[str, str]:
    """抓取一个公网页面，返回 {"content": 纯文本}。

    只允许 http/https；每次重定向重新做 SSRF 校验；响应体超 _MAX_FETCH_BYTES 截断。
    fetch_backend=channel 时把抓取派给实现了 web_fetch 的渠道（能抓就抓，不挑模型）。
    """
    s = settings()
    await _assert_public_http_url(url, "目标地址")
    if s.fetch_backend == "channel":
        # 渠道后端：SSRF 守卫已在上面做过（不把内网地址交给渠道），渠道只负责取回正文。
        return await _fetch_channel(url, s, api_key)
    current = url
    async with _session(s.fetch_timeout) as http:
        for _ in range(_MAX_REDIRECTS + 1):
            async with http.get(
                current,
                headers={"accept": "text/html,application/xhtml+xml,text/plain;q=0.9,*/*;q=0.8"},
                allow_redirects=False,
            ) as resp:
                if resp.status in (301, 302, 303, 307, 308):
                    location = resp.headers.get("location")
                    if not location:
                        raise WebToolsError(
                            502,
                            f"抓取失败：HTTP {resp.status} 但缺少 Location",
                            "web_fetch_upstream_error",
                        )
                    current = urljoin(current, location)
                    await _assert_public_http_url(current, "重定向地址")
                    continue
                if resp.status >= 400:
                    raise WebToolsError(
                        502, f"抓取失败：目标返回 HTTP {resp.status}", "web_fetch_upstream_error"
                    )
                body = await resp.read()
                if len(body) > _MAX_FETCH_BYTES:
                    body = body[:_MAX_FETCH_BYTES]
                content = _html_to_text(body, resp.headers.get("content-type") or "")
                return {"content": content[:_MAX_CONTENT_CHARS]}
    raise WebToolsError(
        502, f"抓取失败：重定向超过 {_MAX_REDIRECTS} 次", "web_fetch_too_many_redirects"
    )


def _html_to_text(body: bytes, content_type: str) -> str:
    """把抓到的正文转成可读纯文本。HTML 时剥掉 script/style 等再取文本。"""
    from bs4 import BeautifulSoup

    ctype = content_type.split(";")[0].strip().lower()
    text = body.decode("utf-8", errors="replace")
    looks_html = "html" in ctype or text.lstrip().startswith(("<!", "<html", "<div", "<p"))
    if looks_html:
        soup = BeautifulSoup(body, "html.parser")
        for tag in soup(["script", "style", "noscript", "svg", "template"]):
            tag.decompose()
        text = soup.get_text("\n")
    # 折叠连续空行，保留段落感。
    out: list[str] = []
    blank = False
    for line in (raw.rstrip() for raw in text.splitlines()):
        if not line:
            if out and not blank:
                out.append("")
            blank = True
            continue
        blank = False
        out.append(line)
    return "\n".join(out).strip()


# ─────────────────────────── SSRF 守卫 ───────────────────────────

_IPV4_BLOCKED_NETS = (
    ipaddress.ip_network("0.0.0.0/8"),
    ipaddress.ip_network("100.64.0.0/10"),
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.0.0.0/24"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("198.18.0.0/15"),
    ipaddress.ip_network("224.0.0.0/4"),
    ipaddress.ip_network("240.0.0.0/4"),
)


async def _assert_public_http_url(url: str, label: str) -> None:
    parts = urlparse(url)
    if parts.scheme not in ("http", "https"):
        raise WebToolsError(400, f"{label}必须是 http/https 地址", "web_fetch_invalid_url")
    host = parts.hostname
    if not host:
        raise WebToolsError(400, f"{label}缺少主机名", "web_fetch_invalid_url")
    try:
        port = parts.port
    except ValueError:
        raise WebToolsError(400, f"{label}的端口不合法", "web_fetch_invalid_url") from None
    if port is not None and port not in _ALLOWED_PORTS:
        raise WebToolsError(400, f"{label}的端口不受支持", "web_fetch_invalid_url")

    try:
        _assert_public_ip(ipaddress.ip_address(host), label)
        return
    except ValueError:
        pass  # 不是字面 IP，走域名解析。

    try:
        loop = asyncio.get_running_loop()
        infos = await loop.run_in_executor(
            None, socket.getaddrinfo, host, None, socket.AF_UNSPEC, socket.SOCK_STREAM
        )
    except (OSError, socket.gaierror):
        raise WebToolsError(502, f"{label}的域名解析失败", "web_fetch_dns_error") from None
    resolved = False
    for info in infos:
        raw = info[4][0]
        try:
            ip = ipaddress.ip_address(raw)
        except ValueError:
            continue
        resolved = True
        _assert_public_ip(ip, label)
    if not resolved:
        raise WebToolsError(502, f"{label}的域名没有可用的解析地址", "web_fetch_dns_error")


def _assert_public_ip(ip: Any, label: str) -> None:
    blocked = (
        ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            _assert_public_ip(ip.ipv4_mapped, label)
            return
        if blocked or ip.is_private:
            raise WebToolsError(
                400, f"{label}指向内网/保留地址，禁止抓取", "web_fetch_ssrf_blocked"
            )
        return
    if blocked or ip.is_private:
        raise WebToolsError(400, f"{label}指向内网/保留地址，禁止抓取", "web_fetch_ssrf_blocked")
    for net in _IPV4_BLOCKED_NETS:
        if ip in net:
            raise WebToolsError(
                400, f"{label}指向内网/保留地址，禁止抓取", "web_fetch_ssrf_blocked"
            )
