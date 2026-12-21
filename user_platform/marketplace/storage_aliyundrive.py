"""aliyundrive 后端：阿里云盘开放平台（meta / mcp-skill / control 通用）。

开放平台（alipan.com）refresh_token 换 access_token 后走 ``/adrive/v1.0``
文件接口。**不引入第三方 SDK**，出站统一走 :mod:`providers.proxy_manager`。

流程口径（注释即契约，端点以官方文档为准）：
- **token**：``POST /oauth/access_token``（grant_type=refresh_token）换
  access_token（默认 7200s）——开放平台会**轮换 refresh_token**，新值进程内
  续用（单飞锁防并发刷新）；DB 配置仍是真相源，重启后从配置再起。到期前
  60s 预刷新。
- **path→file_id**：网盘按 id 寻址，这里维护进程内 ``路径→file_id`` 缓存；
  写/删即更新，未命中沿目录树 list 懒解析（重启即空缓存，首次写稍慢）。
- **上传**：``create``（带 part_info_list 分片计划）→ 分片 PUT 到 OSS 预签名
  URL（**不带** Authorization 头——预签名 URL 带鉴权头反而验签失败）→
  ``complete``。分片 10MB / 最多 10000 片（开放平台固定口径）。
- **覆盖语义**：先按文件名 list 解析同名 file_id，存在即 ``trash`` 后重建
  （check_name_mode=refuse 不做静默改名）。
- **直链**：``resolve_direct_url`` 经 ``openFile/get`` 取短时效下载直链
  （失败恒 None 不抛，中转路由回落流式）；同步 ``direct_url`` 仅
  ``public_base`` 静态直链成立。

- 无乐观锁：写即覆盖（同 local/s3，调用方依赖 PG 真相源 + 发布 job 串行）。
- ReleaseBackend 的 release 存在性用 ``.release-ok`` 标记文件表达
  （与 local/webdav/s3 同口径）。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import math
import time
from typing import Any
from urllib.parse import quote

import aiohttp

from .storage import CONTROL_KINDS, ReleaseBackend, StorageError
from .storage_local import json_bytes, safe_key

# 开放平台常量（alipan.com 为现行主域；旧 openapi.aliyundrive.com 同形）。
_API_BASE = "https://openapi.alipan.com"
# 上传分片：开放平台固定 10MB，单文件最多 10000 片（≈95GB，远超发行资产规模）。
_PART_SIZE = 10 * 1024 * 1024
_MAX_PARTS = 10000
# access_token 有效期官方默认 7200s；到期前 60s 预刷新避免边缘 401。
_TOKEN_TTL_FALLBACK = 7200
_TOKEN_REFRESH_MARGIN = 60
_META_TIMEOUT = aiohttp.ClientTimeout(total=30)
_PUT_TIMEOUT = aiohttp.ClientTimeout(total=300)
# 单文件分片 PUT 超时按分片大小放宽（10MB 走代理给足）。
_PART_TIMEOUT = aiohttp.ClientTimeout(total=180)


class _AliyunBase:
    """aliyundrive 两个实现共享的配置装载、token 管理与请求出口。

    注意：内部请求出口刻意叫 ``_api``——中转路由会按方法名探测后端的
    「带认证 GET 出口」（``_request`` / ``_object_request``），网盘的请求
    面与对象存储不同形，绝不能撞名（撞了会被路由误调）。
    """

    def __init__(self, config: dict[str, Any]) -> None:
        cfg = config or {}
        self._refresh_token = str(cfg.get("refresh_token") or "").strip()
        if not self._refresh_token:
            raise StorageError("aliyundrive 后端缺少 refresh_token")
        self._client_id = str(cfg.get("client_id") or "").strip()
        self._client_secret = str(cfg.get("client_secret") or "").strip()
        self._drive_id = str(cfg.get("drive_id") or "").strip()
        self._proxy_id = str(cfg.get("proxy_id") or "").strip()
        self._public_base = str(cfg.get("public_base") or "").strip()
        # token 进程内缓存：None=未取 / (token, 过期epoch)
        self._token_lock = asyncio.Lock()
        self._token: str = ""
        self._token_expires_at: float = 0.0
        # 开放平台轮换 refresh_token：最新值进程内续用（见模块 docstring）。
        self._rotated_refresh_token = self._refresh_token
        # 路径 → file_id 缓存（"" 起根，root 恒 "root"）。
        self._id_cache: dict[str, str] = {}
        self._drive_lock = asyncio.Lock()
        self._drive_resolved = ""

    def direct_url(self, key: str) -> str | None:
        """静态直链：仅当配置 public_base 才成立（键即网盘相对路径）。"""
        if not self._public_base:
            return None
        return f"{self._public_base.rstrip('/')}/{safe_key(key)}"

    async def _api(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        json_body: Any = None,
        data: bytes | None = None,
        params: dict[str, str] | None = None,
        auth: bool = True,
        timeout: aiohttp.ClientTimeout | None = None,
    ):
        """统一出站口：proxy_manager + （可选）Bearer 鉴权头。"""
        from providers.proxy_manager import get_proxy_manager

        hs = {"User-Agent": "ai-lubricant-marketplace"}
        if auth:
            hs["Authorization"] = f"Bearer {await self._access_token()}"
        if headers:
            hs.update(headers)
        kwargs: dict[str, Any] = {"params": params} if params else {}
        if json_body is not None:
            kwargs["json"] = json_body
        if data is not None:
            kwargs["data"] = data
        return await get_proxy_manager().request(
            url=url,
            method=method,
            headers=hs,
            timeout=timeout or _META_TIMEOUT,
            proxy_config_id=self._proxy_id or None,
            **kwargs,
        )

    async def _access_token(self) -> str:
        """取 access_token（进程内缓存 + 到期预刷新 + 单飞）。

        单飞语义：并发协程只有第一个真正发刷新请求，其余等结果直接复用。
        """
        now = time.monotonic()
        if self._token and now < self._token_expires_at - _TOKEN_REFRESH_MARGIN:
            return self._token
        async with self._token_lock:
            now = time.monotonic()
            if self._token and now < self._token_expires_at - _TOKEN_REFRESH_MARGIN:
                return self._token  # 别人刚刷完，双检复用
            body: dict[str, Any] = {
                "grant_type": "refresh_token",
                "refresh_token": self._rotated_refresh_token,
            }
            if self._client_id:
                body["client_id"] = self._client_id
            if self._client_secret:
                body["client_secret"] = self._client_secret
            resp = await self._api(
                "POST", f"{_API_BASE}/oauth/access_token", json_body=body, auth=False
            )
            if resp.status >= 400:
                raise StorageError(f"aliyundrive access_token 换取失败: HTTP {resp.status}")
            data = await resp.json()
            token = str(data.get("access_token") or "")
            if not token:
                raise StorageError("aliyundrive access_token 换取失败: 响应缺 access_token")
            self._token = token
            try:
                ttl = int(data.get("expires_in") or _TOKEN_TTL_FALLBACK)
            except (TypeError, ValueError):
                ttl = _TOKEN_TTL_FALLBACK
            self._token_expires_at = time.monotonic() + max(60, ttl)
            rotated = str(data.get("refresh_token") or "").strip()
            if rotated:
                self._rotated_refresh_token = rotated
            return self._token

    async def _drive(self) -> str:
        """drive_id：配置直给或 getDriveInfo 取默认盘（缓存）。"""
        if self._drive_resolved:
            return self._drive_resolved
        async with self._drive_lock:
            if self._drive_resolved:
                return self._drive_resolved
            if self._drive_id:
                self._drive_resolved = self._drive_id
                return self._drive_resolved
            resp = await self._api("POST", f"{_API_BASE}/adrive/v1.0/user/getDriveInfo")
            if resp.status >= 400:
                raise StorageError(f"aliyundrive getDriveInfo 失败: HTTP {resp.status}")
            data = await resp.json()
            drive = str(data.get("default_drive_id") or data.get("resource_drive_id") or "")
            if not drive:
                raise StorageError("aliyundrive getDriveInfo 响应缺 drive_id")
            self._drive_resolved = drive
            return self._drive_resolved

    async def _open(self, path: str, json_body: dict[str, Any]) -> dict[str, Any]:
        """调用 /adrive/v1.0/openFile/* ：带 drive_id 的 JSON 请求，返回响应体。"""
        body = {"drive_id": await self._drive(), **json_body}
        resp = await self._api("POST", f"{_API_BASE}{path}", json_body=body)
        if resp.status >= 400:
            raise StorageError(f"aliyundrive {path} 失败: HTTP {resp.status}")
        data = await resp.json()
        if not isinstance(data, dict):
            raise StorageError(f"aliyundrive {path} 响应不是对象")
        return data

    async def _list_dir(self, parent_id: str) -> dict[str, tuple[str, int]]:
        """列目录 → {name: (file_id, size)}；只分类型 folder/file。"""
        out: dict[str, tuple[str, int]] = {}
        marker = ""
        while True:
            body: dict[str, Any] = {
                "parent_file_id": parent_id,
                "limit": 100,
                "order_by": "name",
                "order_direction": "ASC",
            }
            if marker:
                body["marker"] = marker
            data = await self._open("/adrive/v1.0/openFile/list", body)
            for item in data.get("items") or []:
                if not isinstance(item, dict):
                    continue
                name = str(item.get("name") or "")
                fid = str(item.get("file_id") or "")
                if name and fid:
                    size = item.get("size") or 0
                    try:
                        out[name] = (fid, int(size))
                    except (TypeError, ValueError):
                        out[name] = (fid, 0)
            marker = str(data.get("next_marker") or "")
            if not marker:
                break
        return out

    async def _child_id(self, parent_id: str, name: str) -> str | None:
        """目录里按名找 file_id；不存在返回 None。"""
        return (await self._list_dir(parent_id)).get(name, (None, 0))[0]

    async def _ensure_folder(self, path: str) -> str:
        """解析（必要时逐级创建）key 的父目录链，返回末级 folder 的 file_id。

        根 = "root"；每级缓存命中即跳过请求。
        """
        parts = safe_key(path).split("/")[:-1]
        parent = "root"
        walked = ""
        for part in parts:
            walked = f"{walked}/{part}" if walked else part
            cached = self._id_cache.get(walked)
            if cached:
                parent = cached
                continue
            fid = await self._child_id(parent, part)
            if fid is None:
                data = await self._open(
                    "/adrive/v1.0/openFile/create",
                    {"parent_file_id": parent, "name": part, "type": "folder", "check_name_mode": "refuse"},
                )
                fid = str(data.get("file_id") or "")
                if not fid:
                    raise StorageError(f"aliyundrive 建目录失败: {walked}")
            self._id_cache[walked] = fid
            parent = fid
        return parent

    async def _file_id_for(self, key: str) -> str | None:
        """按完整 key 解析文件的 file_id（缓存优先）。"""
        parts = safe_key(key).split("/")
        parent = await self._ensure_folder(key)
        name = parts[-1]
        cached = self._id_cache.get(safe_key(key))
        if cached:
            return cached
        fid = await self._child_id(parent, name)
        if fid:
            self._id_cache[safe_key(key)] = fid
        return fid

    async def _download_url_for(self, key: str) -> str | None:
        """openFile/get 取短时效下载直链；解析不到/出错恒 None。"""
        try:
            fid = await self._file_id_for(key)
            if not fid:
                return None
            data = await self._open("/adrive/v1.0/openFile/get", {"file_id": fid})
            return str(data.get("url") or data.get("download_url") or "") or None
        except StorageError:
            return None

    async def resolve_direct_url(self, key: str) -> str | None:
        """短时效直链（中转路由/诊断用）：失败恒 None 不抛。"""
        return await self._download_url_for(key)

    async def _trash(self, key: str) -> None:
        """把 key 指向的文件移入回收站（覆盖语义的前置删除）。"""
        fid = await self._file_id_for(key)
        if not fid:
            return
        await self._open(
            "/adrive/v1.0/openFile/recyclebin/trash", {"file_ids": [fid]}
        )
        self._id_cache.pop(safe_key(key), None)

    async def _upload_bytes(self, key: str, data: bytes) -> None:
        """覆盖写一个文件：先清同名 → create（分片计划）→ 分片 PUT → complete。"""
        await self._trash(key)
        parent = await self._ensure_folder(key)
        name = safe_key(key).rsplit("/", 1)[-1]
        n_parts = max(1, math.ceil(len(data) / _PART_SIZE))
        if n_parts > _MAX_PARTS:
            raise StorageError(f"aliyundrive 文件过大（分片 {n_parts} > {_MAX_PARTS}）: {key}")
        part_plan = [{"part_number": i + 1} for i in range(n_parts)]
        created = await self._open(
            "/adrive/v1.0/openFile/create",
            {
                "parent_file_id": parent,
                "name": name,
                "type": "file",
                "size": len(data),
                "check_name_mode": "refuse",
                "part_info_list": part_plan,
            },
        )
        file_id = str(created.get("file_id") or "")
        upload_id = str(created.get("upload_id") or "")
        if created.get("rapid_upload"):
            # 秒传：服务端已按 md5/大小命中，无需传分片（complete 只为收口语义，
            # 实际响应已含 file_id——直接落缓存返回）。
            self._id_cache[safe_key(key)] = file_id
            return
        parts = created.get("part_info_list") or []
        for info in parts:
            if not isinstance(info, dict):
                continue
            no = int(info.get("part_number") or 0)
            url = str(info.get("upload_url") or "")
            if not no or not url:
                continue
            start = (no - 1) * _PART_SIZE
            chunk = data[start:start + _PART_SIZE]
            # OSS 预签名 URL：绝不能带 Authorization 头（验签会把多余头算进去失败）。
            resp = await self._api(
                "PUT", url, data=chunk, auth=False, timeout=_PART_TIMEOUT
            )
            if resp.status >= 400:
                raise StorageError(f"aliyundrive 分片上传失败: HTTP {resp.status} ({key}#{no})")
        completed = await self._open(
            "/adrive/v1.0/openFile/complete",
            {"file_id": file_id, "upload_id": upload_id},
        )
        final_id = str(completed.get("file_id") or file_id)
        if not final_id:
            raise StorageError(f"aliyundrive complete 失败: {key}")
        self._id_cache[safe_key(key)] = final_id

    async def _read_bytes(self, key: str) -> bytes:
        url = await self._download_url_for(key)
        if not url:
            raise StorageError(f"GET {key} returned HTTP 404")
        resp = await self._api("GET", url, auth=False, timeout=_PUT_TIMEOUT)
        if resp.status >= 400:
            raise StorageError(f"GET {key} returned HTTP {resp.status}")
        return await resp.read()


class AliyunDriveStorage(_AliyunBase):
    """MarketStorage 实现：JSON / 二进制落在阿里云盘文件。"""

    async def read_json(self, path: str, *, use_cache: bool = True) -> tuple[Any, str]:
        raw = await self._read_bytes(path)
        try:
            return json.loads(raw.decode("utf-8")), "aliyundrive"
        except (ValueError, UnicodeDecodeError) as exc:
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
        await self._upload_bytes(path, json_bytes(data))

    async def write_bytes(self, path: str, data: bytes, message: str) -> None:
        await self._upload_bytes(path, data)

    async def delete_file(self, path: str, message: str) -> bool:
        fid = await self._file_id_for(path)
        if not fid:
            return False
        await self._trash(path)
        return True

    async def exists(self, path: str) -> bool:
        return await self._file_id_for(path) is not None

    async def list(self, prefix: str) -> list[str]:
        """prefix 目录下的相对 key 列表（递归一层目录树）。"""
        prefix = str(prefix or "").strip().strip("/")
        try:
            parent = await self._ensure_folder(f"{prefix}/x" if prefix else "x")
        except StorageError as exc:
            if "不存在" in str(exc):
                return []
            raise
        if parent == "root" and not prefix:
            parent = "root"
        out: list[str] = []
        marker = ""
        while True:
            body: dict[str, Any] = {"parent_file_id": parent, "limit": 100}
            if marker:
                body["marker"] = marker
            data = await self._open("/adrive/v1.0/openFile/list", body)
            for item in data.get("items") or []:
                if not isinstance(item, dict):
                    continue
                name = str(item.get("name") or "")
                if name:
                    out.append(f"{prefix}/{name}" if prefix else name)
            marker = str(data.get("next_marker") or "")
            if not marker:
                break
        return sorted(out)


class AliyunDriveReleaseBackend(_AliyunBase, ReleaseBackend):
    """ReleaseBackend 实现：发行物按 ``<kind>-releases/<version>/files/`` 存放。

    ``release_info`` 契约的网盘形态：``html_url`` 承载 tag（同 local/webdav/s3）。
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
                repo_url="aliyundrive", github_owner="", github_repo="", github_token="",
            )
        return self._settings

    @property
    def enabled(self) -> bool:
        return True  # 构造成功即可用（refresh_token 已校验）

    def release_tag(self, version: str) -> str:
        return f"{self.kind}-v{version}"

    def release_name(self, version: str) -> str:
        return f"{self.kind}-v{version}"

    def _marker_key(self, version: str) -> str:
        return f"{self.kind}-releases/{version}/.release-ok"

    async def get_release_by_tag(self, tag: str) -> dict | None:
        version = tag[len(f"{self.kind}-v"):]
        if not await AliyunDriveStorage.exists(self, self._marker_key(version)):
            return None
        return {"upload_url": "", "html_url": tag, "assets": []}

    async def create_release(
        self, tag: str, name: str, body: str, draft: bool = False, prerelease: bool = False
    ) -> dict:
        version = tag[len(f"{self.kind}-v"):]
        marker = self._marker_key(version)
        if not await AliyunDriveStorage.exists(self, marker):
            await self._upload_bytes(marker, (body or "").encode("utf-8"))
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
        await self._upload_bytes(key, content)
        return {
            "browser_download_url": self.direct_url(key) or "",
            "size": len(content),
            "name": filename,
            "storage_key": key,
        }
