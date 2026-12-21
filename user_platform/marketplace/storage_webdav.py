"""webdav 后端：WebDAV 服务器存储（meta / mcp-skill / control 通用）。

覆盖 Alist / 坚果云 / 自建 NAS 等 WebDAV 服务。动词映射：GET / PUT / DELETE
原样；``write`` 前逐级 MKCOL 建目录（进程内缓存已建目录，避免重复请求）；
``list`` / 存在性用 PROPFIND（Depth: 1）。

- 无乐观锁：写即覆盖（同 local，调用方依赖 PG 真相源 + 发布 job 串行）。
- 出站统一走 :mod:`providers.proxy_manager`（``proxy_id`` 可配，空=直连）。
- ReleaseBackend 的 release 存在性用 ``.release-ok`` 对象表达（与 local/s3 同口径）。
"""
from __future__ import annotations

import base64
import json
from typing import Any
from urllib.parse import quote

import aiohttp

from .storage import CONTROL_KINDS, ReleaseBackend, StorageError
from .storage_local import json_bytes, safe_key

# 单请求超时：元数据请求常规档，PUT 大文件放宽（发行资产几 MB 到几十 MB）。
_META_TIMEOUT = aiohttp.ClientTimeout(total=30)
_PUT_TIMEOUT = aiohttp.ClientTimeout(total=300)


class _WebDavBase:
    """webdav 两个实现共享的配置装载与请求出口。"""

    def __init__(self, config: dict[str, Any]) -> None:
        base = str((config or {}).get("base_url") or "").strip().rstrip("/")
        if not base:
            raise StorageError("webdav 后端缺少 base_url")
        if not base.lower().startswith(("http://", "https://")):
            raise StorageError("webdav base_url 必须是 http(s) 地址")
        self._base = base
        self._username = str((config or {}).get("username") or "")
        self._password = str((config or {}).get("password") or "")
        self._proxy_id = str((config or {}).get("proxy_id") or "").strip()
        self._public_base = str((config or {}).get("public_base") or "").strip()
        self._mkcol_done: set[str] = set()  # 已确认存在的父目录（进程内缓存）

    def direct_url(self, key: str) -> str | None:
        """静态直链：仅当配置了 public_base 才成立（键即 WebDAV 路径）。"""
        if not self._public_base:
            return None
        return f"{self._public_base.rstrip('/')}/{safe_key(key)}"

    def _url(self, key: str) -> str:
        return f"{self._base}/{quote(safe_key(key))}"

    def _headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        headers = {"User-Agent": "ai-lubricant-marketplace"}
        if self._username or self._password:
            token = base64.b64encode(f"{self._username}:{self._password}".encode()).decode("ascii")
            headers["Authorization"] = f"Basic {token}"
        if extra:
            headers.update(extra)
        return headers

    async def _request(
        self,
        method: str,
        key: str,
        *,
        headers: dict[str, str] | None = None,
        data: bytes | None = None,
        timeout: aiohttp.ClientTimeout | None = None,
    ):
        from providers.proxy_manager import get_proxy_manager

        return await get_proxy_manager().request(
            url=self._url(key),
            method=method,
            headers=self._headers(headers),
            data=data,
            timeout=timeout or _META_TIMEOUT,
            proxy_config_id=self._proxy_id or None,
        )

    async def _ensure_parents(self, key: str) -> None:
        """逐级 MKCOL（根目录后的每级）。已缓存的目录跳过；405=已存在也算成功。"""
        parts = safe_key(key).split("/")[:-1]
        if not parts:
            return
        current = ""
        for part in parts:
            current = f"{current}/{part}" if current else part
            if current in self._mkcol_done:
                continue
            resp = await self._request("MKCOL", current)
            if resp.status >= 400 and resp.status != 405:
                raise StorageError(f"MKCOL {current} returned HTTP {resp.status}")
            self._mkcol_done.add(current)


class WebDavStorage(_WebDavBase):
    """MarketStorage 实现：JSON / 二进制落在 WebDAV 目录。"""

    async def read_json(self, path: str, *, use_cache: bool = True) -> tuple[Any, str]:
        resp = await self._request("GET", path)
        if resp.status >= 400:
            if resp.status == 404:
                raise StorageError(f"GET {path} returned HTTP 404")
            raise StorageError(f"GET {path} returned HTTP {resp.status}")
        body = await resp.read()
        try:
            return _loads(body), "dav"
        except ValueError as exc:
            raise StorageError(f"{path} 不是合法 JSON") from exc

    async def read_json_or_none(
        self, path: str, *, use_cache: bool = True
    ) -> tuple[Any, str] | None:
        try:
            return await self.read_json(path, use_cache=use_cache)
        except StorageError as exc:
            if "HTTP 404" in str(exc):
                return None
            raise

    async def write_json(self, path: str, data: Any, message: str) -> None:
        await self.write_bytes(path, json_bytes(data), message)

    async def write_bytes(self, path: str, data: bytes, message: str) -> None:
        await self._ensure_parents(path)
        resp = await self._request("PUT", path, data=data, timeout=_PUT_TIMEOUT)
        if resp.status >= 400:
            raise StorageError(f"PUT {path} returned HTTP {resp.status}")

    async def delete_file(self, path: str, message: str) -> bool:
        resp = await self._request("DELETE", path)
        if resp.status == 404:
            return False
        if resp.status >= 400:
            raise StorageError(f"DELETE {path} returned HTTP {resp.status}")
        return True

    async def exists(self, path: str) -> bool:
        """PROPFIND Depth:0 存在性探测（重传路径判 release marker 用）。"""
        resp = await self._request("PROPFIND", path, headers={"Depth": "0"})
        return resp.status < 400


def _loads(body: bytes) -> Any:
    return json.loads(body.decode("utf-8"))


class WebDavReleaseBackend(_WebDavBase, ReleaseBackend):
    """ReleaseBackend 实现：发行物按 ``<kind>-releases/<version>/files/`` 存放。

    ``release_info`` 契约的 webdav 形态：``html_url`` 承载 tag（同 local）。
    """

    def __init__(self, kind: str, config: dict[str, Any]) -> None:
        if kind not in CONTROL_KINDS:
            raise StorageError(f"unknown control kind: {kind}")
        self.kind = kind
        super().__init__(config)
        self._settings: Any = None

    @property
    def settings(self):  # noqa: ANN201 - ReleaseRepoSettings 形态（调用方只看 .enabled）
        from .release_repos import ReleaseRepoSettings

        if self._settings is None:
            self._settings = ReleaseRepoSettings(
                repo_url=f"webdav:{self._base}", github_owner="", github_repo="", github_token="",
            )
        return self._settings

    @property
    def enabled(self) -> bool:
        return True  # 构造成功即可用（base_url 已校验）

    def release_tag(self, version: str) -> str:
        return f"{self.kind}-v{version}"

    def release_name(self, version: str) -> str:
        return f"{self.kind}-v{version}"

    async def get_release_by_tag(self, tag: str) -> dict | None:
        version = tag[len(f"{self.kind}-v"):]
        marker = f"{self.kind}-releases/{version}/.release-ok"
        if not await WebDavStorage.exists(self, marker):
            return None
        return {"upload_url": "", "html_url": tag, "assets": []}

    async def create_release(
        self, tag: str, name: str, body: str, draft: bool = False, prerelease: bool = False
    ) -> dict:
        version = tag[len(f"{self.kind}-v"):]
        marker = f"{self.kind}-releases/{version}/.release-ok"
        if not await WebDavStorage.exists(self, marker):
            await WebDavStorage.write_bytes(self, marker, (body or "").encode("utf-8"), f"release {tag}")
        return {"upload_url": "", "html_url": tag, "assets": []}

    async def upload_asset(
        self,
        release_info: dict,
        filename: str,
        content: bytes,
        content_type: str = "application/octet-stream",
    ) -> dict:
        tag = str(release_info.get("html_url") or "").strip()
        prefix = f"{self.kind}-v"
        if not tag.startswith(prefix):
            raise StorageError("upload_asset 需要 release_info（先 ensure_release）")
        version = tag[len(prefix):]
        key = f"{self.kind}-releases/{version}/files/{safe_key(filename)}"
        await WebDavStorage.write_bytes(
            self, key, content, f"release asset {filename}",
        )
        return {
            "browser_download_url": self.direct_url(key) or "",
            "size": len(content),
            "name": filename,
            "storage_key": key,
        }
