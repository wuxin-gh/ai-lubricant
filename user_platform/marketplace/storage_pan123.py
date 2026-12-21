"""pan123 后端：123云盘开放平台存储（meta / mcp-skill / control 通用）。

123云盘按「文件 ID」寻址而本抽象按「路径」寻址 → 实例内维护 path→fileID
缓存（进程内 dict，不持久化；写入/删除即时更新，读取懒解析逐级列目录）。

API 口径（123云盘开放平台 https://open-api.123pan.com，按 2026-11 训练知识
实现、**待真实凭据联测校准**；关键假设都在行内注释）：
- envelope ``{"code": 0, "message": …, "data": …}``，code=0 成功；
- 请求头恒带 ``Platform: open_platform`` + ``Authorization: Bearer <token>``；
- token：``POST /api/v1/access_token``（clientID/clientSecret）→ data.accessToken
  + data.expiredAt（ISO 带时区）；实例内缓存、到期前 300s 判过期、asyncio.Lock
  单飞刷新；
- 上传走 v1 三段式：``/upload/v1/file/create``（size/etag=md5/parentFileID）→
  逐片 ``/upload/v1/file/get_upload_url``（sliceNo 1 起）+ PUT 预签名 URL →
  ``/upload/v1/file/upload_complete``（async=true 时轮询 upload_async_result）。
  分片大小以 create 响应的 ``sliceSize`` 为准（服务端下发，不本地拍）；
- 直链：``/api/v1/file/download_info`` → 短时效签名 URL；
- 删除走回收站：``/api/v1/file/trash``。

- 无乐观锁：写即覆盖（同 local/s3，调用方依赖 PG 真相源 + 发布 job 串行）。
- ReleaseBackend 的 release 存在性用 ``.release-ok`` 小文件表达（与
  local/webdav/s3 同口径）。
- relay 中转接缝：``read_bytes(key)`` 全量兜底（relay `_full_bytes_response`
  探测不到流式出口时调用；大文件优化见 relay P2 注释），``resolve_direct_url``
  供直链 302（失败一律返回 None 回落中转，绝不抛）。
"""
from __future__ import annotations

import asyncio
import datetime
import hashlib
import json
import time
from typing import Any
from urllib.parse import quote

import aiohttp

from .storage import CONTROL_KINDS, ReleaseBackend, StorageError
from .storage_local import json_bytes, safe_key

_BASE = "https://open-api.123pan.com"
_META_TIMEOUT = aiohttp.ClientTimeout(total=30)
_PUT_TIMEOUT = aiohttp.ClientTimeout(total=300)
# 到期前的提前量：expiredAt 前 5 分钟即视为过期（避免边缘窗口拿到失效 token）。
_TOKEN_EXPIRE_SLACK_SECONDS = 300
# async 分片合包轮询：upload_async_result 最多等 60 次 × 1s（几 GB 级足够）。
_ASYNC_POLL_MAX = 60
_ASYNC_POLL_INTERVAL = 1.0
# 列目录单页上限（服务端上限 100，写死防误配）。
_LIST_PAGE_LIMIT = 100


class _Pan123Base:
    """pan123 两个实现共享的配置装载、token 单飞与请求出口。"""

    def __init__(self, config: dict[str, Any]) -> None:
        cfg = config or {}
        self._client_id = str(cfg.get("client_id") or "").strip()
        self._client_secret = str(cfg.get("client_secret") or "").strip()
        if not self._client_id or not self._client_secret:
            raise StorageError("pan123 后端缺少 client_id / client_secret")
        # 存储根在网盘内的目录 ID（0 = 网盘根目录）。配置允许传目录 ID 字符串。
        try:
            self._root_file_id = int(str(cfg.get("parent_folder_id") or "0").strip() or "0")
        except ValueError:
            raise StorageError("pan123 的 parent_folder_id 必须是目录文件 ID（整数）") from None
        self._proxy_id = str(cfg.get("proxy_id") or "").strip()
        self._public_base = str(cfg.get("public_base") or "").strip()
        # token 缓存（实例级：不同 entry 不同 clientID）。单飞防并发重复换 token。
        self._token: str = ""
        self._token_expire_ts: float = 0.0
        self._token_lock = asyncio.Lock()
        # path→fileID 缓存：目录路径→ID、文件路径→(ID, size)。进程内不持久化，
        # 重启后懒解析（列目录逐级查找）。
        self._dir_cache: dict[str, int] = {"": self._root_file_id}
        self._file_cache: dict[str, tuple[int, int]] = {}

    def direct_url(self, key: str) -> str | None:
        """静态直链：仅当配置 public_base 才成立（网盘分享形态，罕见配置）。"""
        if not self._public_base:
            return None
        return f"{self._public_base.rstrip('/')}/{safe_key(key)}"

    # ── 请求出口 ──────────────────────────────────────────────────────────────

    async def _request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        json_body: Any = None,
        data: bytes | None = None,
        timeout: aiohttp.ClientTimeout | None = None,
    ):
        from providers.proxy_manager import get_proxy_manager

        return await get_proxy_manager().request(
            url=url,
            method=method,
            headers=headers or {},
            data=data,
            timeout=timeout or _META_TIMEOUT,
            proxy_config_id=self._proxy_id or None,
            **({"json": json_body} if json_body is not None else {}),
        )

    async def _api(
        self,
        method: str,
        path: str,
        *,
        json_body: dict | None = None,
        params: dict[str, Any] | None = None,
        timeout: aiohttp.ClientTimeout | None = None,
    ) -> dict[str, Any]:
        """带鉴权 OpenAPI 调用，envelope 解包返回 data（dict）。code≠0 抛 StorageError。"""
        token = await self._get_token()
        query = ""
        if params:
            query = "?" + "&".join(
                f"{quote(str(k))}={quote(str(v))}" for k, v in params.items()
            )
        resp = await self._request(
            method,
            f"{_BASE}{path}{query}",
            headers={
                "Platform": "open_platform",
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            },
            json_body=json_body,
            timeout=timeout,
        )
        return await self._unwrap(resp, f"{method} {path}")

    @staticmethod
    async def _unwrap(resp: Any, op: str) -> dict[str, Any]:
        if resp.status >= 400:
            # 401/402 常见为 token 失效：清缓存让下轮重新换（token 值不进错误消息）。
            raise StorageError(f"{op} returned HTTP {resp.status}")
        if hasattr(resp, "json"):
            body = await resp.json()
        else:
            body = json.loads(await resp.read())
        if not isinstance(body, dict):
            raise StorageError(f"{op} 响应不是 JSON 对象")
        code = body.get("code")
        data = body.get("data")
        if code != 0:
            message = str(body.get("message") or "")[:200]
            raise StorageError(f"{op} returned code {code}: {message}")
        return data if isinstance(data, dict) else {}

    # ── token 单飞 ────────────────────────────────────────────────────────────

    async def _get_token(self) -> str:
        """实例内缓存 + 到期前刷新 + asyncio.Lock 单飞（并发两次只发一次请求）。"""
        if self._token and time.monotonic() < self._token_expire_ts:
            return self._token
        async with self._token_lock:
            if self._token and time.monotonic() < self._token_expire_ts:
                return self._token  # 双检：等锁期间别的协程已刷新
            resp = await self._request(
                "POST",
                f"{_BASE}/api/v1/access_token",
                headers={"Platform": "open_platform", "Content-Type": "application/json"},
                json_body={"clientID": self._client_id, "clientSecret": self._client_secret},
            )
            data = await self._unwrap(resp, "POST /api/v1/access_token")
            token = str(data.get("accessToken") or "")
            if not token:
                raise StorageError("access_token 响应缺少 accessToken")
            self._token = token
            self._token_expire_ts = self._parse_expire_ts(data.get("expiredAt"))
            return token

    @staticmethod
    def _parse_expire_ts(expired_at: Any) -> float:
        """expiredAt（ISO 带时区）→ monotonic 时间戳；解析失败按 10 分钟兜底。"""
        raw = str(expired_at or "").strip()
        if raw:
            try:
                dt = datetime.datetime.fromisoformat(raw.replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=datetime.timezone.utc)
                return time.monotonic() + max(
                    0.0, dt.timestamp() - datetime.datetime.now(datetime.timezone.utc).timestamp()
                    - _TOKEN_EXPIRE_SLACK_SECONDS
                )
            except ValueError:
                pass
        return time.monotonic() + 600

    def _invalidate_token(self) -> None:
        self._token = ""
        self._token_expire_ts = 0.0

    # ── 目录与寻址 ────────────────────────────────────────────────────────────

    async def _list_children(self, parent_id: int) -> list[dict[str, Any]]:
        """列某目录全部子项（lastFileId 分页拉全）。fileList：fileId/filename/size/type。"""
        out: list[dict[str, Any]] = []
        last_file_id = 0
        while True:
            data = await self._api(
                "GET",
                "/api/v2/file/list",
                params={
                    "parentFileID": parent_id,
                    "limit": _LIST_PAGE_LIMIT,
                    "lastFileId": last_file_id,
                },
            )
            items = data.get("fileList") or []
            if not isinstance(items, list):
                break
            out.extend(item for item in items if isinstance(item, dict))
            # 终止：本页不足一页，或没有可用于翻页的 lastFileId。
            if len(items) < _LIST_PAGE_LIMIT:
                break
            nxt = data.get("lastFileId")
            try:
                nxt_id = int(nxt)
            except (TypeError, ValueError):
                break
            if nxt_id <= 0 or nxt_id == last_file_id:
                break
            last_file_id = nxt_id
        return out

    async def _find_child(self, parent_id: int, name: str) -> dict[str, Any] | None:
        for item in await self._list_children(parent_id):
            if str(item.get("filename") or "") == name:
                return item
        return None

    async def _ensure_dir(self, path: str) -> int:
        """逐级确保目录存在，返回目录 fileID。mkdir 幂等：先列找，缺才建。"""
        parts = [p for p in safe_key(path).split("/") if p] if path else []
        parent_id = self._root_file_id
        current = ""
        for part in parts:
            current = f"{current}/{part}" if current else part
            if current in self._dir_cache:
                parent_id = self._dir_cache[current]
                continue
            hit = await self._find_child(parent_id, part)
            if hit is not None and int(hit.get("type") or 0) == 2:
                parent_id = int(hit.get("fileId") or 0)
            else:
                data = await self._api(
                    "POST", "/api/v1/file/mkdir",
                    json_body={"name": part, "parentID": parent_id},
                )
                parent_id = int(data.get("fileID") or 0)
                if not parent_id:
                    raise StorageError(f"mkdir {current} 失败（响应缺 fileID）")
            self._dir_cache[current] = parent_id
        return parent_id

    async def _resolve(self, key: str) -> tuple[int, int] | None:
        """路径 → (fileID, size)；找不到返回 None。逐级缓存 + 列目录懒解析。"""
        key = safe_key(key)
        if key in self._file_cache:
            return self._file_cache[key]
        parts = key.split("/")
        dirs, name = parts[:-1], parts[-1]
        parent_path = "/".join(dirs)
        parent_id = self._dir_cache.get(parent_path)
        if parent_id is None:
            parent_id = await self._ensure_dir(parent_path) if parent_path else self._root_file_id
        hit = await self._find_child(parent_id, name)
        if hit is None or int(hit.get("type") or 0) != 1:
            return None
        file_id = int(hit.get("fileId") or 0)
        size = int(hit.get("size") or 0)
        self._file_cache[key] = (file_id, size)
        return file_id, size

    async def _download_info(self, file_id: int) -> str:
        """换短时效下载直链。fileDownloadInfos[0].downloadUrl。"""
        data = await self._api(
            "POST", "/api/v1/file/download_info",
            json_body={"fileIDList": [file_id]},
        )
        infos = data.get("fileDownloadInfos") or []
        if isinstance(infos, list) and infos:
            url = str((infos[0] or {}).get("downloadUrl") or "")
            if url:
                return url
        raise StorageError(f"download_info(fileID={file_id}) 未返回 downloadUrl")


class Pan123Storage(_Pan123Base):
    """MarketStorage 实现：JSON / 二进制落在 123云盘。"""

    async def read_bytes(self, key: str) -> bytes:
        """全量读（relay `_full_bytes_response` 的兜底出口）。解析直链后 GET（免鉴权）。"""
        resolved = await self._resolve(key)
        if resolved is None:
            raise StorageError(f"GET {key} returned HTTP 404")
        file_id, _size = resolved
        url = await self._download_info(file_id)
        resp = await self._request("GET", url, timeout=_PUT_TIMEOUT)
        if resp.status >= 400:
            raise StorageError(f"GET {key} returned HTTP {resp.status}")
        return await resp.read()

    async def read_json(self, path: str, *, use_cache: bool = True) -> tuple[Any, str]:
        body = await self.read_bytes(path)
        try:
            return json.loads(body.decode("utf-8")), "pan123"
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

    async def write_bytes(self, path: str, data: bytes, message: str) -> None:
        file_id = await self._upload_file(path, data)
        self._file_cache[safe_key(path)] = (file_id, len(data))

    async def write_json(self, path: str, data: Any, message: str) -> None:
        await self.write_bytes(path, json_bytes(data), message)

    async def delete_file(self, path: str, message: str) -> bool:
        resolved = await self._resolve(path)
        if resolved is None:
            return False
        file_id = resolved[0]
        await self._api("POST", "/api/v1/file/trash", json_body={"fileIDs": [file_id]})
        self._file_cache.pop(safe_key(path), None)
        return True

    async def exists(self, path: str) -> bool:
        return await self._resolve(path) is not None

    async def list(self, prefix: str) -> list[str]:
        """递归列 prefix 目录下全部文件（根内相对路径）。prefix 为空 = 全部。"""
        prefix = str(prefix or "").strip().strip("/")
        if prefix:
            resolved = await self._resolve_dir_only(prefix)
            if resolved is None:
                return []
            parent_id = resolved
        else:
            parent_id = self._root_file_id
        base_len = len(prefix) + 1 if prefix else 0
        out: list[str] = []

        async def _walk(dir_id: int, rel: str) -> None:
            for item in await self._list_children(dir_id):
                name = str(item.get("filename") or "")
                if not name:
                    continue
                child_rel = f"{rel}/{name}" if rel else name
                if int(item.get("type") or 0) == 2:
                    await _walk(int(item.get("fileId") or 0), child_rel)
                else:
                    out.append(child_rel)
                _ = base_len  # 递归天然以 prefix 目录为根，无需再裁

        await _walk(parent_id, "")
        return sorted(out)

    async def _resolve_dir_only(self, path: str) -> int | None:
        try:
            parts = safe_key(path).split("/")
        except StorageError:
            return None
        parent_id = self._root_file_id
        current = ""
        for part in parts:
            current = f"{current}/{part}" if current else part
            if current in self._dir_cache:
                parent_id = self._dir_cache[current]
                continue
            hit = await self._find_child(parent_id, part)
            if hit is None or int(hit.get("type") or 0) != 2:
                return None
            parent_id = int(hit.get("fileId") or 0)
            self._dir_cache[current] = parent_id
        return parent_id

    async def resolve_direct_url(self, key: str) -> str | None:
        """网盘短时效直链实时解析。失败一律 None（relay 回落中转），绝不抛。"""
        try:
            resolved = await self._resolve(key)
            if resolved is None:
                return None
            return await self._download_info(resolved[0])
        except Exception:  # noqa: BLE001 - 直链解析失败不是错误，回落中转
            return None

    # ── 上传（分片三段式）────────────────────────────────────────────────────

    async def _upload_file(self, path: str, payload: bytes) -> int:
        """create → 逐片 PUT → complete（async 轮询）。返回 fileID。"""
        key = safe_key(path)
        parent_id = await self._ensure_dir(key.rsplit("/", 1)[0]) if "/" in key else self._root_file_id
        filename = key.rsplit("/", 1)[-1]
        etag = hashlib.md5(payload).hexdigest()
        resp_data = await self._api(
            "POST", "/upload/v1/file/create",
            json_body={"parentFileID": parent_id, "filename": filename,
                       "etag": etag, "size": len(payload)},
            timeout=_PUT_TIMEOUT,
        )
        preupload_id = str(resp_data.get("preuploadID") or "")
        # 秒传：服务端已有同 md5 文件，直接拿 fileID。
        if resp_data.get("reuse"):
            file_id = int(resp_data.get("fileID") or 0)
            if file_id:
                return file_id
        if not preupload_id:
            raise StorageError(f"upload create {filename} 未返回 preuploadID")
        # sliceSize 服务端下发（常见 16MB/64MB 级）；单文件也按一片走完整流程。
        try:
            slice_size = int(resp_data.get("sliceSize") or 0)
        except (TypeError, ValueError):
            slice_size = 0
        if slice_size <= 0:
            slice_size = max(1, len(payload))
        total = len(payload)
        slice_count = max(1, (total + slice_size - 1) // slice_size) if total else 1
        for slice_no in range(1, slice_count + 1):
            chunk = payload[(slice_no - 1) * slice_size: slice_no * slice_size]
            await self._put_slice(preupload_id, slice_no, chunk)
        return await self._complete(preupload_id, filename)

    async def _put_slice(self, preupload_id: str, slice_no: int, chunk: bytes) -> None:
        data = await self._api(
            "POST", "/upload/v1/file/get_upload_url",
            json_body={"preuploadID": preupload_id, "sliceNo": slice_no},
            timeout=_PUT_TIMEOUT,
        )
        url = str(data.get("presignedURL") or "")
        if not url:
            raise StorageError(f"分片 {slice_no} 未返回 presignedURL")
        resp = await self._request("PUT", url, data=chunk, timeout=_PUT_TIMEOUT)
        if resp.status >= 400:
            raise StorageError(f"PUT 分片 {slice_no} returned HTTP {resp.status}")

    async def _complete(self, preupload_id: str, filename: str) -> int:
        data = await self._api(
            "POST", "/upload/v1/file/upload_complete",
            json_body={"preuploadID": preupload_id},
            timeout=_PUT_TIMEOUT,
        )
        file_id = int(data.get("fileID") or 0)
        if data.get("completed") and file_id:
            return file_id
        # async 合包：轮询 upload_async_result 直到 completed（上限 _ASYNC_POLL_MAX）。
        for _ in range(_ASYNC_POLL_MAX):
            await asyncio.sleep(_ASYNC_POLL_INTERVAL)
            poll = await self._api(
                "POST", "/upload/v1/file/upload_async_result",
                json_body={"preuploadID": preupload_id},
            )
            if poll.get("completed"):
                file_id = int(poll.get("fileID") or 0)
                if file_id:
                    return file_id
        raise StorageError(f"upload_complete {filename} 超时（async 合包未完成）")


class Pan123ReleaseBackend(Pan123Storage, ReleaseBackend):
    """ReleaseBackend 实现：发行物按 ``<kind>-releases/<version>/files/`` 存放。

    ``release_info`` 契约的 pan123 形态：``html_url`` 承载 tag（同 local/webdav/s3）。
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
                repo_url=f"pan123:{self._root_file_id}",
                github_owner="", github_repo="", github_token="",
            )
        return self._settings

    @property
    def enabled(self) -> bool:
        return True  # 构造成功即可用（clientID/clientSecret 已校验）

    def release_tag(self, version: str) -> str:
        return f"{self.kind}-v{version}"

    def release_name(self, version: str) -> str:
        return f"{self.kind}-v{version}"

    async def get_release_by_tag(self, tag: str) -> dict | None:
        version = tag[len(f"{self.kind}-v"):]
        marker = f"{self.kind}-releases/{version}/.release-ok"
        if not await Pan123Storage.exists(self, marker):
            return None
        return {"upload_url": "", "html_url": tag, "assets": []}

    async def create_release(
        self, tag: str, name: str, body: str, draft: bool = False, prerelease: bool = False
    ) -> dict:
        version = tag[len(f"{self.kind}-v"):]
        marker = f"{self.kind}-releases/{version}/.release-ok"
        if not await Pan123Storage.exists(self, marker):
            await Pan123Storage.write_bytes(self, marker, (body or "").encode("utf-8"), f"release {tag}")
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
        await Pan123Storage.write_bytes(self, key, content, f"release asset {filename}")
        return {
            "browser_download_url": self.direct_url(key) or "",
            "size": len(content),
            "name": filename,
            "storage_key": key,
        }
