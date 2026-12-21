"""上游转发：选渠道 → 轮换账号 → 失败换下一个。

只做协议透传（OpenAI 兼容 / Anthropic 兼容），不做协议转换。
流式响应原样透传（SSE），不缓冲。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import AsyncIterator

import httpx

from .config import Channel, GatewayConfig

logger = logging.getLogger("gateway_lite")


class NoChannelError(RuntimeError):
    """没有任何渠道能服务该模型。"""


class UpstreamError(RuntimeError):
    """所有候选渠道都失败了。"""

    def __init__(self, message: str, status_code: int = 502, body: bytes = b"", content_type: str = "application/json"):
        super().__init__(message)
        self.status_code = status_code
        self.body = body
        self.content_type = content_type


@dataclass
class UpstreamResponse:
    """非流式响应（已读取完 body）。"""

    status_code: int
    body: bytes
    content_type: str


def _is_retryable_status(status: int) -> bool:
    return status in (408, 425, 429) or status >= 500


def _target_url(channel: Channel, path: str) -> str:
    base = channel.base_url.rstrip("/")
    suffix = path if path.startswith("/") else "/" + path
    return base + suffix


def _auth_headers(channel: Channel, account, api_key: str) -> dict[str, str]:
    headers = dict(channel.extra_headers)
    token = account.api_key or api_key
    if token:
        if channel.protocol == "anthropic":
            headers.setdefault("x-api-key", token)
            headers.setdefault("anthropic-version", "2023-06-01")
        else:
            headers.setdefault("Authorization", f"Bearer {token}")
    return headers


class Forwarder:
    """持有 httpx client 与轮换游标。"""

    def __init__(self, config: GatewayConfig, client: httpx.AsyncClient | None = None):
        self.config = config
        self._client = client or httpx.AsyncClient(
            timeout=httpx.Timeout(config.server.request_timeout, connect=15.0),
            follow_redirects=False,
        )
        self._own_client = client is None
        self._cursor: dict[str, int] = {}

    async def aclose(self) -> None:
        if self._own_client:
            await self._client.aclose()

    def _ordered_channels(self, model: str, api_key) -> list[Channel]:
        channels = self.config.candidate_channels(model, api_key)
        if not channels:
            raise NoChannelError(f"没有渠道支持模型 {model!r}")
        # 按 name 排序后从游标处起轮转，保证同模型请求在多个渠道间分摊。
        channels.sort(key=lambda c: c.name)
        start = self._cursor.get(model, 0) % len(channels)
        return channels[start:] + channels[:start]

    def _account_for(self, channel: Channel, model: str):
        accounts = channel.enabled_accounts()
        if not accounts:
            raise UpstreamError(f"渠道 {channel.name} 没有可用账号", 503)
        key = f"{channel.name}:{model}"
        idx = self._cursor.get(key, 0) % len(accounts)
        self._cursor[key] = idx + 1
        return accounts[idx]

    async def post_json(self, *, model: str, path: str, payload: dict, api_key, api_key_str: str) -> UpstreamResponse:
        """非流式 POST。按渠道/账号顺序尝试，全部失败抛 UpstreamError。"""
        channels = self._ordered_channels(model, api_key)
        last: UpstreamError | None = None
        for channel in channels:
            account = self._account_for(channel, model)
            url = _target_url(channel, path)
            headers = {"content-type": "application/json", **_auth_headers(channel, account, api_key_str)}
            body = dict(payload)
            if channel.model_map and body.get("model") in channel.model_map:
                body["model"] = channel.model_map[body["model"]]
            try:
                resp = await self._client.post(url, json=body, headers=headers)
            except httpx.HTTPError as exc:
                last = UpstreamError(f"渠道 {channel.name} 连接失败: {exc}")
                logger.warning("[forward] %s failed: %s", channel.name, exc)
                continue
            if resp.status_code >= 400:
                last = UpstreamError(
                    f"渠道 {channel.name} 返回 {resp.status_code}",
                    status_code=resp.status_code,
                    body=resp.content,
                    content_type=resp.headers.get("content-type", "application/json"),
                )
                if _is_retryable_status(resp.status_code):
                    continue
                raise last
            return UpstreamResponse(
                status_code=resp.status_code,
                body=resp.content,
                content_type=resp.headers.get("content-type", "application/json"),
            )
        assert last is not None
        raise last

    async def stream(self, *, model: str, path: str, payload: dict, api_key, api_key_str: str):
        """流式 POST：返回 (upstream_cm, channel)。调用方负责关闭。"""
        channels = self._ordered_channels(model, api_key)
        last: UpstreamError | None = None
        for channel in channels:
            account = self._account_for(channel, model)
            url = _target_url(channel, path)
            headers = {"content-type": "application/json", **_auth_headers(channel, account, api_key_str)}
            body = dict(payload)
            if channel.model_map and body.get("model") in channel.model_map:
                body["model"] = channel.model_map[body["model"]]
            request = self._client.build_request("POST", url, json=body, headers=headers)
            try:
                resp = await self._client.send(request, stream=True)
            except httpx.HTTPError as exc:
                last = UpstreamError(f"渠道 {channel.name} 连接失败: {exc}")
                logger.warning("[forward] stream %s failed: %s", channel.name, exc)
                continue
            if resp.status_code >= 400:
                content = await resp.aread()
                await resp.aclose()
                last = UpstreamError(
                    f"渠道 {channel.name} 返回 {resp.status_code}",
                    status_code=resp.status_code,
                    body=content,
                    content_type=resp.headers.get("content-type", "application/json"),
                )
                if _is_retryable_status(resp.status_code):
                    continue
                raise last
            return resp, channel
        assert last is not None
        raise last


async def iter_stream(resp: httpx.Response) -> AsyncIterator[bytes]:
    """逐块透传上游流；调用方在 finally 里关闭 resp。"""
    try:
        async for chunk in resp.aiter_raw():
            if chunk:
                yield chunk
    finally:
        await resp.aclose()