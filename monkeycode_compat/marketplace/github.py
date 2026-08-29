"""GitHub Contents API 客户端（市场写侧）。

GitHub 仓库是市场数据的唯一真相源。本模块用服务端保存的 token 调 Contents API：
读 index.json / items/*.json、带 sha 写文件、删除文件。token 只在服务端，
前端与消费侧都不接触；错误统一走 GitClientError，异常信息里绝不含 token。

出站请求一律走 :mod:`providers.proxy_manager`，代理取资源中心配置的 ``proxy_id``
（市场拉取/写入共用同一条代理池条目，留空=直连）。这样服务端代理能通到 GitHub，
浏览器/前端不再直连 raw。

布局与消费侧（user-frontend/src/api/marketplaceRaw.ts）约定一致：
  modules/<module>/index.json
  modules/<module>/items/<id>.json
"""
from __future__ import annotations

import base64
import json
from typing import Any
from urllib.parse import quote

import aiohttp

from ..git_clients import GitClientError, _HTTP_TIMEOUT
from .config import MarketplaceSettings


def _headers(token: str) -> dict[str, str]:
    return {
        "Authorization": f"token {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "ai-lubricant-marketplace",
    }


def _contents_url(settings: MarketplaceSettings, path: str) -> str:
    owner = settings.github_owner
    repo = settings.github_repo
    return f"https://api.github.com/repos/{owner}/{repo}/contents/{quote(path, safe='/')}"


def _decode_content(raw: str) -> str:
    return base64.b64decode(raw.replace("\n", "")).decode("utf-8")


def _encode_content(text: str) -> str:
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


class MarketplaceGitHub:
    """薄封装：读/写/删 GitHub 上的市场 JSON 文件。

    所有出站请求经 ``proxy_manager``，``proxy_config_id`` 取自资源中心配置的
    ``proxy_id``（写侧与拉取侧共用），空则隐式直连。这样 GitHub 不可达时只需在
    资源中心配一条代理，读写两侧同时生效。
    """

    def __init__(self, settings: MarketplaceSettings) -> None:
        self._settings = settings

    @property
    def _ref(self) -> str:
        return self._settings.github_branch or "main"

    @property
    def _proxy_config_id(self) -> str | None:
        return self._settings.proxy_id or None

    async def _request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        json_body: Any = None,
        data: bytes | None = None,
        params: dict[str, Any] | None = None,
        timeout: aiohttp.ClientTimeout | None = None,
    ):
        """统一出口：经 proxy_manager 发请求，返回 OutboundResponse。

        ``proxy_config_id`` 空时 proxy_manager 隐式直连，无需特判。透传 aiohttp
        风格的 ``json``/``data``/``params`` 给底层 session。
        """
        from providers.proxy_manager import get_proxy_manager

        kwargs: dict[str, Any] = {}
        if json_body is not None:
            kwargs["json"] = json_body
        if data is not None:
            kwargs["data"] = data
        if params is not None:
            kwargs["params"] = params
        return await get_proxy_manager().request(
            url=url,
            method=method,
            headers=headers or {},
            timeout=timeout or aiohttp.ClientTimeout(total=_HTTP_TIMEOUT),
            proxy_config_id=self._proxy_config_id,
            **kwargs,
        )

    async def read_json(self, path: str) -> tuple[Any, str]:
        """读文件，返回 ``(data, sha)``。404 抛 GitClientError（调用方决定是否当空）。"""
        url = f"{_contents_url(self._settings, path)}?ref={quote(self._ref, safe='')}"
        resp = await self._request("GET", url, headers=_headers(self._settings.github_token))
        if resp.status >= 400:
            raise GitClientError(f"GET {path} returned HTTP {resp.status}")
        body = await resp.json()
        if not isinstance(body, dict) or body.get("type") != "file":
            raise GitClientError(f"{path} 不是文件")
        content = _decode_content(body.get("content") or "") if body.get("encoding") == "base64" else ""
        return json.loads(content), str(body.get("sha") or "")

    async def read_json_or_none(self, path: str) -> tuple[Any, str] | None:
        """读文件；文件不存在（404）返回 None，其余错误照抛。"""
        try:
            return await self.read_json(path)
        except GitClientError as exc:
            if "HTTP 404" in str(exc):
                return None
            raise

    async def write_json(self, path: str, data: Any, message: str) -> None:
        """带 sha 创建/更新文件。若已存在先取 sha 再 PUT。"""
        sha = ""
        existing = await self.read_json_or_none(path)
        if existing is not None:
            sha = existing[1]
        payload: dict[str, Any] = {
            "message": message,
            "branch": self._ref,
            "content": _encode_content(json.dumps(data, ensure_ascii=False, indent=2) + "\n"),
        }
        if sha:
            payload["sha"] = sha
        resp = await self._request(
            "PUT",
            _contents_url(self._settings, path),
            headers=_headers(self._settings.github_token),
            json_body=payload,
        )
        if resp.status >= 400:
            text = await resp.text()
            raise GitClientError(f"PUT {path} returned HTTP {resp.status}: {text[:300]}")

    async def get_or_create_release(self, tag: str, name: str, body: str, *, prerelease: bool = False, draft: bool = False) -> dict:
        headers = _headers(self._settings.github_token)
        api = f"https://api.github.com/repos/{self._settings.github_owner}/{self._settings.github_repo}"
        try:
            resp = await self._request("GET", f"{api}/releases/tags/{quote(tag, safe='')}", headers=headers)
            if resp.status < 400:
                release = await resp.json()
                if isinstance(release, dict):
                    return release
        except GitClientError as exc:
            if "HTTP 404" not in str(exc):
                raise
        payload = {"tag_name": tag, "target_commitish": self._ref, "name": name, "body": body, "prerelease": prerelease, "draft": draft}
        resp = await self._request("POST", f"{api}/releases", headers=headers, json_body=payload)
        text = await resp.text()
        if resp.status >= 400:
            raise GitClientError(f"create release returned HTTP {resp.status}: {text[:300]}")
        return json.loads(text)

    async def upload_release_asset(self, release: dict, name: str, data: bytes, content_type: str) -> dict:
        headers = _headers(self._settings.github_token)
        api = f"https://api.github.com/repos/{self._settings.github_owner}/{self._settings.github_repo}"
        for asset in release.get("assets") or []:
            if asset.get("name") == name and asset.get("id"):
                await self.delete_release_asset(int(asset["id"]))
        upload_url = str(release.get("upload_url") or "").split("{", 1)[0]
        if not upload_url:
            raise GitClientError("release upload_url missing")
        upload_headers = {**headers, "Content-Type": content_type or "application/octet-stream", "Content-Length": str(len(data))}
        resp = await self._request(
            "POST",
            f"{upload_url}?name={quote(name, safe='')}",
            headers=upload_headers,
            data=data,
            timeout=aiohttp.ClientTimeout(total=max(_HTTP_TIMEOUT, 300)),
        )
        text = await resp.text()
        if resp.status >= 400:
            raise GitClientError(f"upload release asset returned HTTP {resp.status}: {text[:300]}")
        return json.loads(text)

    async def delete_release_asset(self, asset_id: int) -> bool:
        url = f"https://api.github.com/repos/{self._settings.github_owner}/{self._settings.github_repo}/releases/assets/{asset_id}"
        resp = await self._request("DELETE", url, headers=_headers(self._settings.github_token))
        if resp.status not in (204, 404):
            text = await resp.text()
            raise GitClientError(f"delete release asset returned HTTP {resp.status}: {text[:300]}")
        return resp.status == 204

    async def delete_file(self, path: str, message: str) -> bool:
        """删除文件；文件不存在返回 False，删除成功返回 True。

        GitHub Contents API 的 DELETE 需要 JSON body（message/sha/branch）。
        """
        existing = await self.read_json_or_none(path)
        if existing is None:
            return False
        sha = existing[1]
        body = {"message": message, "branch": self._ref, "sha": sha}
        url = _contents_url(self._settings, path)
        resp = await self._request("DELETE", url, headers=_headers(self._settings.github_token), json_body=body)
        if resp.status >= 400 and resp.status != 404:
            text = await resp.text()
            raise GitClientError(f"DELETE {path} returned HTTP {resp.status}: {text[:300]}")
        return resp.status < 400
