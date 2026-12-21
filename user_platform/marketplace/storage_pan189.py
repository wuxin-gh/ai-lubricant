"""pan189 后端：天翼云盘开放平台（meta / mcp-skill / control 通用）。

OAuth2（appKey/appSecret）换 access_token，REST 接口走 ``Date + Signature``
签名头。**不引入第三方 SDK**，出站统一走 :mod:`providers.proxy_manager`。

⚠️ 契约口径（注释即契约，端点/参数以官方开放平台文档为准，上线前需用真实
凭据连通校验一次——本文件把全部端点与流程常量集中在头部，实测偏差只改常量
与小方法，不动流程骨架）：

- **token**：``POST {OAUTH}/emp/oauth2/v3/access_token``（grant_type=
  client_credentials）换 access_token，进程内缓存 + 到期预刷新 + 单飞锁。
  开放平台另有「sessionKey 与 accessToken 分离」的会话面——当前按
  client_credentials 单 token 形态实现（网盘文件面够用；若实测要求
  sessionKey，在 :meth:`_auth_headers` 里追加即可，一处收口）。
- **签名头**：``Date``（RFC1123 GMT）+ ``Signature``（base64(HMAC-SHA1(Date,
  AppSecret))）+ ``AccessToken`` + ``APP_KEY``——开放平台公开文档的固定口径。
- **path→file_id**：网盘按 id 寻址，进程内 ``路径→file_id`` 缓存；写/删即
  更新，未命中沿目录树 list 懒解析（重启即空缓存，首次写稍慢）。
- **上传**：``createUploadFile``（取 uploadUrl/uploadFileId/chunkSize）→
  按 chunkSize 分片 PUT（``partNumber`` 序号拼在 uploadUrl 上）→
  ``commitUploadFile`` 收口。md5 随 create 上报（服务端秒传判定）。
- **覆盖语义**：先按文件名 list 解析同名 file_id，存在即删除后重建。
- **直链**：``resolve_direct_url`` 经 ``getObjectDownloadUrl`` 取短时效直链
  （失败恒 None 不抛，中转路由回落流式）；同步 ``direct_url`` 仅
  ``public_base`` 静态直链成立。

- 无乐观锁：写即覆盖（同 local/s3，调用方依赖 PG 真相源 + 发布 job 串行）。
- ReleaseBackend 的 release 存在性用 ``.release-ok`` 标记文件表达
  （与 local/webdav/s3/aliyundrive 同口径）。
"""
from __future__ import annotations

import asyncio
import base64
import datetime
import hashlib
import hmac
import json
import math
import time
from typing import Any
from urllib.parse import quote

import aiohttp

from .storage import CONTROL_KINDS, ReleaseBackend, StorageError
from .storage_local import json_bytes, safe_key

# ── 端点常量（实测偏差只改这里）────────────────────────────────────────────────
_OAUTH_URL = "https://oauth.api.189.cn/emp/oauth2/v3/access_token"
_API_BASE = "https://open-api.cloud.189.cn"
_EP_LIST = "/open/family/listFiles.action"          # 列目录（family 面）
_EP_MKDIR = "/open/file/createFolder.action"        # 建目录
_EP_CREATE_UPLOAD = "/open/file/createUploadFile.action"  # 开上传会话
_EP_COMMIT_UPLOAD = "/open/file/commitUploadFile.action"  # 上传收口
_EP_DOWNLOAD = "/open/file/getObjectDownloadUrl.action"   # 短时效直链
_EP_DELETE = "/open/file/delete.action"             # 删除（移回收站）
# 分片兜底大小：createUploadFile 未给 chunkSize 时按此切（10MB，社区口径）。
_FALLBACK_CHUNK = 10 * 1024 * 1024
# token 到期预刷新余量（client_credentials token 通常数小时）。
_TOKEN_REFRESH_MARGIN = 60
_META_TIMEOUT = aiohttp.ClientTimeout(total=30)
_PUT_TIMEOUT = aiohttp.ClientTimeout(total=300)
_PART_TIMEOUT = aiohttp.ClientTimeout(total=180)


def _rfc1123_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime(
        "%a, %d %b %Y %H:%M:%S GMT"
    )


class _Pan189Base:
    """pan189 两个实现共享的配置装载、token 管理与请求出口。

    注意：内部请求出口刻意叫 ``_call``——中转路由按方法名探测后端的
    「带认证 GET 出口」（``_request`` / ``_object_request``），网盘的请求
    面与对象存储不同形，绝不能撞名（撞了会被路由误调）。
    """

    def __init__(self, config: dict[str, Any]) -> None:
        cfg = config or {}
        self._app_key = str(cfg.get("app_key") or "").strip()
        self._app_secret = str(cfg.get("app_secret") or "").strip()
        if not self._app_key or not self._app_secret:
            raise StorageError("pan189 后端缺少 app_key / app_secret")
        self._access_token_cfg = str(cfg.get("access_token") or "").strip()
        self._family_id = str(cfg.get("family_id") or "").strip()
        self._root_folder_id = str(cfg.get("parent_folder_id") or "").strip() or "-11"
        self._proxy_id = str(cfg.get("proxy_id") or "").strip()
        self._public_base = str(cfg.get("public_base") or "").strip()
        self._token_lock = asyncio.Lock()
        self._token: str = ""
        self._token_expires_at: float = 0.0
        self._id_cache: dict[str, str] = {}

    def direct_url(self, key: str) -> str | None:
        """静态直链：仅当配置 public_base 才成立（键即网盘相对路径）。"""
        if not self._public_base:
            return None
        return f"{self._public_base.rstrip('/')}/{safe_key(key)}"

    async def _call(
        self,
        method: str,
        path_or_url: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        data: bytes | None = None,
        headers: dict[str, str] | None = None,
        signed: bool = True,
        timeout: aiohttp.ClientTimeout | None = None,
    ):
        """统一出站口：拼接 API URL（或透传完整 URL）+ 签名头 + proxy_manager。"""
        from providers.proxy_manager import get_proxy_manager

        url = path_or_url if path_or_url.startswith("http") else f"{_API_BASE}{path_or_url}"
        hs: dict[str, str] = {"User-Agent": "ai-lubricant-marketplace"}
        if signed:
            hs.update(await self._auth_headers())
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

    async def _auth_headers(self) -> dict[str, str]:
        """开放平台固定签名头：Date + HMAC-SHA1(Date, AppSecret) + AccessToken。"""
        date = _rfc1123_now()
        sig = base64.b64encode(
            hmac.new(self._app_secret.encode(), date.encode(), hashlib.sha1).digest()
        ).decode("ascii")
        return {
            "Date": date,
            "Signature": sig,
            "APP_KEY": self._app_key,
            "AccessToken": await self._access_token(),
        }

    async def _access_token(self) -> str:
        """client_credentials 换 token（缓存 + 预刷新 + 单飞）。"""
        now = time.monotonic()
        if self._token and now < self._token_expires_at - _TOKEN_REFRESH_MARGIN:
            return self._token
        async with self._token_lock:
            now = time.monotonic()
            if self._token and now < self._token_expires_at - _TOKEN_REFRESH_MARGIN:
                return self._token
            if self._access_token_cfg and not self._token:
                # 配置直给 token（诊断/离线场景）：先按无限期用，401 再换。
                self._token = self._access_token_cfg
                self._token_expires_at = now + 3600
                return self._token
            from providers.proxy_manager import get_proxy_manager

            resp = await get_proxy_manager().request(
                url=_OAUTH_URL,
                method="POST",
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                data=(
                    f"grant_type=client_credentials&client_id={quote(self._app_key)}"
                    f"&client_secret={quote(self._app_secret)}"
                ).encode(),
                timeout=_META_TIMEOUT,
                proxy_config_id=self._proxy_id or None,
            )
            if resp.status >= 400:
                raise StorageError(f"pan189 access_token 换取失败: HTTP {resp.status}")
            body = await resp.json()
            token = str(body.get("access_token") or "")
            if not token:
                raise StorageError("pan189 access_token 换取失败: 响应缺 access_token")
            self._token = token
            try:
                ttl = int(body.get("expires_in") or 3600)
            except (TypeError, ValueError):
                ttl = 3600
            self._token_expires_at = time.monotonic() + max(120, ttl)
            return self._token

    async def _api_json(self, method: str, path: str, body: dict[str, Any]) -> dict[str, Any]:
        """JSON 请求 + 200/201 校验 + 对象体断言（错误统一 StorageError）。"""
        resp = await self._call(method, path, json_body=body)
        if resp.status >= 400:
            raise StorageError(f"pan189 {path} 失败: HTTP {resp.status}")
        data = await resp.json()
        if not isinstance(data, dict):
            raise StorageError(f"pan189 {path} 响应不是对象")
        return data

    async def _list_dir(self, folder_id: str) -> dict[str, tuple[str, int]]:
        """列目录 → {name: (file_id, size)}。"""
        out: dict[str, tuple[str, int]] = {}
        page = 1
        while True:
            params: dict[str, Any] = {
                "folderId": folder_id,
                "pageNum": page,
                "pageSize": 100,
                "mediaType": 0,
                "iconOption": 0,
                "orderBy": "1",
                "descending": "false",
            }
            if self._family_id:
                params["familyId"] = self._family_id
            resp = await self._call("GET", _EP_LIST, params=params)
            if resp.status >= 400:
                raise StorageError(f"pan189 {_EP_LIST} 失败: HTTP {resp.status}")
            data = await resp.json()
            dto = data.get("fileListDTO") or data
            items = (dto.get("fileList") or []) if isinstance(dto, dict) else []
            for item in items:
                if not isinstance(item, dict):
                    continue
                name = str(item.get("name") or "")
                fid = str(item.get("id") or item.get("fileId") or "")
                if name and fid:
                    try:
                        out[name] = (fid, int(item.get("size") or 0))
                    except (TypeError, ValueError):
                        out[name] = (fid, 0)
            total = 0
            try:
                total = int((dto.get("fileListSize") if isinstance(dto, dict) else 0) or 0)
            except (TypeError, ValueError):
                pass
            if page * 100 >= total:
                break
            page += 1
        return out

    async def _child_id(self, parent_id: str, name: str) -> str | None:
        return (await self._list_dir(parent_id)).get(name, (None, 0))[0]

    async def _ensure_folder(self, path: str) -> str:
        """解析（必要时逐级创建）key 的父目录链，返回末级 folder id。"""
        parts = safe_key(path).split("/")[:-1]
        parent = self._root_folder_id
        walked = ""
        for part in parts:
            walked = f"{walked}/{part}" if walked else part
            cached = self._id_cache.get(walked)
            if cached:
                parent = cached
                continue
            fid = await self._child_id(parent, part)
            if fid is None:
                data = await self._api_json(
                    "POST", _EP_MKDIR, {"parentFolderId": parent, "folderName": part}
                )
                fid = str(data.get("id") or data.get("folderId") or "")
                if not fid:
                    raise StorageError(f"pan189 建目录失败: {walked}")
            self._id_cache[walked] = fid
            parent = fid
        return parent

    async def _file_id_for(self, key: str) -> str | None:
        """按完整 key 解析文件的 file_id（缓存优先）。"""
        k = safe_key(key)
        cached = self._id_cache.get(k)
        if cached:
            return cached
        parent = await self._ensure_folder(key)
        fid = await self._child_id(parent, k.rsplit("/", 1)[-1])
        if fid:
            self._id_cache[k] = fid
        return fid

    async def resolve_direct_url(self, key: str) -> str | None:
        """短时效直链：失败恒 None 不抛（中转路由回落流式）。"""
        try:
            fid = await self._file_id_for(key)
            if not fid:
                return None
            resp = await self._call(
                "GET", _EP_DOWNLOAD, params={"fileId": fid}
            )
            if resp.status >= 400:
                return None
            data = await resp.json()
            url = str(data.get("downloadUrl") or data.get("fileDownloadUrl") or "")
            return url or None
        except StorageError:
            return None

    async def _remove(self, key: str) -> None:
        """把 key 指向的文件移回收站（覆盖语义的前置删除）。"""
        fid = await self._file_id_for(key)
        if not fid:
            return
        await self._api_json("POST", _EP_DELETE, {"fileIds": fid})
        self._id_cache.pop(safe_key(key), None)

    async def _upload_bytes(self, key: str, data: bytes) -> None:
        """覆盖写一个文件：先清同名 → createUploadFile → 分片 PUT → commit。"""
        await self._remove(key)
        parent = await self._ensure_folder(key)
        name = safe_key(key).rsplit("/", 1)[-1]
        file_md5 = hashlib.md5(data).hexdigest()
        created = await self._api_json(
            "POST", _EP_CREATE_UPLOAD,
            {
                "parentFolderId": parent,
                "fileName": name,
                "fileSize": len(data),
                "fileMd5": file_md5,
            },
        )
        upload_url = str(created.get("uploadUrl") or "")
        upload_file_id = str(created.get("uploadFileId") or created.get("fileId") or "")
        try:
            chunk_size = int(created.get("chunkSize") or _FALLBACK_CHUNK)
        except (TypeError, ValueError):
            chunk_size = _FALLBACK_CHUNK
        if not upload_url or not upload_file_id:
            raise StorageError(f"pan189 createUploadFile 响应缺 uploadUrl/uploadFileId: {key}")
        n_parts = max(1, math.ceil(len(data) / chunk_size))
        for no in range(1, n_parts + 1):
            start = (no - 1) * chunk_size
            chunk = data[start:start + chunk_size]
            sep = "&" if "?" in upload_url else "?"
            url = f"{upload_url}{sep}partNumber={no}&uploadFileId={quote(upload_file_id)}"
            resp = await self._call(
                "PUT", url, data=chunk, signed=False, timeout=_PART_TIMEOUT
            )
            if resp.status >= 400:
                raise StorageError(f"pan189 分片上传失败: HTTP {resp.status} ({key}#{no})")
        await self._api_json(
            "POST", _EP_COMMIT_UPLOAD,
            {
                "uploadFileId": upload_file_id,
                "fileId": created.get("fileId") or "",
                "fileMd5": file_md5,
                "fileSize": len(data),
            },
        )
        final_id = str(created.get("fileId") or "")
        if final_id:
            self._id_cache[safe_key(key)] = final_id

    async def _read_bytes(self, key: str) -> bytes:
        url = await self.resolve_direct_url(key)
        if not url:
            raise StorageError(f"GET {key} returned HTTP 404")
        resp = await self._call("GET", url, signed=False, timeout=_PUT_TIMEOUT)
        if resp.status >= 400:
            raise StorageError(f"GET {key} returned HTTP {resp.status}")
        return await resp.read()


class Pan189Storage(_Pan189Base):
    """MarketStorage 实现：JSON / 二进制落在天翼云盘文件。"""

    async def read_json(self, path: str, *, use_cache: bool = True) -> tuple[Any, str]:
        raw = await self._read_bytes(path)
        try:
            return json.loads(raw.decode("utf-8")), "pan189"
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
        await self._remove(path)
        return True

    async def exists(self, path: str) -> bool:
        return await self._file_id_for(path) is not None

    async def list(self, prefix: str) -> list[str]:
        """prefix 目录下的相对 key 列表（目录名列表）。"""
        prefix = str(prefix or "").strip().strip("/")
        parent = self._root_folder_id
        if prefix:
            parent = await self._ensure_folder(f"{prefix}/x")
        items = await self._list_dir(parent)
        return sorted(
            (f"{prefix}/{name}" if prefix else name) for name in items
        )


class Pan189ReleaseBackend(_Pan189Base, ReleaseBackend):
    """ReleaseBackend 实现：发行物按 ``<kind>-releases/<version>/files/`` 存放。

    ``release_info`` 契约的网盘形态：``html_url`` 承载 tag（同 local/s3）。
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
                repo_url="pan189", github_owner="", github_repo="", github_token="",
            )
        return self._settings

    @property
    def enabled(self) -> bool:
        return True  # 构造成功即可用（app_key/app_secret 已校验）

    def release_tag(self, version: str) -> str:
        return f"{self.kind}-v{version}"

    def release_name(self, version: str) -> str:
        return f"{self.kind}-v{version}"

    def _marker_key(self, version: str) -> str:
        return f"{self.kind}-releases/{version}/.release-ok"

    async def get_release_by_tag(self, tag: str) -> dict | None:
        version = tag[len(f"{self.kind}-v"):]
        if not await Pan189Storage.exists(self, self._marker_key(version)):
            return None
        return {"upload_url": "", "html_url": tag, "assets": []}

    async def create_release(
        self, tag: str, name: str, body: str, draft: bool = False, prerelease: bool = False
    ) -> dict:
        version = tag[len(f"{self.kind}-v"):]
        marker = self._marker_key(version)
        if not await Pan189Storage.exists(self, marker):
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
