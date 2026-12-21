"""s3 后端：S3 兼容对象存储（meta / mcp-skill / control 通用）。

覆盖 MinIO / 阿里云 OSS / 腾讯 COS / Cloudflare R2 等 S3 兼容端点。**不引入
boto3**：SigV4 手写（hmac/hashlib），出站走 :mod:`providers.proxy_manager`。

签名口径（刻意选简单可靠的一种，注释即契约）：
- ``x-amz-content-sha256`` 恒 ``UNSIGNED-PAYLOAD``——PUT 大文件不 double-hash，
  S3 与全部主流兼容实现都接受；
- **线上 URL 的 query 与 canonical query 由同一份原始参数生成**（先排序编码出
  canonical，再原样拼上线），杜绝「签的和发的不一致」这类静默 403；
- path-style / virtual-host 两种寻址按 ``path_style`` 配置切换（MinIO 默认
  path-style；AWS 公有云建议 virtual-host）。
- ``list`` 用 ListObjectsV2（分页 continuation-token 拉全）。

- 无乐观锁：写即覆盖（同 local，调用方依赖 PG 真相源 + 发布 job 串行）。
- ReleaseBackend 的 release 存在性用 ``<prefix>.release-ok`` 空对象表达
  （与 local/webdav 同口径：对象存储没有 Release 实体）。
"""
from __future__ import annotations

import datetime
import hashlib
import hmac
import json
import xml.etree.ElementTree as ET
from typing import Any
from urllib.parse import quote, urlsplit

import aiohttp

from .storage import CONTROL_KINDS, ReleaseBackend, StorageError
from .storage_local import json_bytes, safe_key

_META_TIMEOUT = aiohttp.ClientTimeout(total=30)
_PUT_TIMEOUT = aiohttp.ClientTimeout(total=300)
_UNSIGNED = "UNSIGNED-PAYLOAD"
_NS = {"s": "http://s3.amazonaws.com/doc/2006-03-01/"}


def _uri_encode(value: str) -> str:
    """RFC3986 严格编码（ SigV4 query 规范：除 unreserved 全部编码，含 / ）。"""
    return quote(value, safe="-_.~")


def _amz_date(dt: datetime.datetime) -> tuple[str, str]:
    stamp = dt.strftime("%Y%m%dT%H%M%SZ")
    return stamp, stamp[:8]


def _sign(
    secret_access_key: str, stamp: str, datestamp: str, region: str, canonical_request: str
) -> str:
    scope = f"{datestamp}/{region}/s3/aws4_request"
    string_to_sign = "\n".join(
        ["AWS4-HMAC-SHA256", stamp, scope, hashlib.sha256(canonical_request.encode()).hexdigest()]
    )

    def _hmac(key: bytes, msg: str) -> bytes:
        return hmac.new(key, msg.encode(), hashlib.sha256).digest()

    k_date = _hmac(f"AWS4{secret_access_key}".encode(), datestamp)
    k_signing = _hmac(_hmac(_hmac(k_date, region), "s3"), "aws4_request")
    return hmac.new(k_signing, string_to_sign.encode(), hashlib.sha256).hexdigest()


class _S3Base:
    """s3 两个实现共享的配置装载、寻址与签名请求出口。"""

    def __init__(self, config: dict[str, Any]) -> None:
        cfg = config or {}
        endpoint = str(cfg.get("endpoint_url") or "").strip().rstrip("/")
        bucket = str(cfg.get("bucket") or "").strip()
        if not endpoint.lower().startswith(("http://", "https://")):
            raise StorageError("s3 endpoint_url 必须是 http(s) 地址")
        if not bucket:
            raise StorageError("s3 后端缺少 bucket")
        self._endpoint = endpoint
        self._bucket = bucket
        self._region = str(cfg.get("region") or "").strip() or "us-east-1"
        self._access_key = str(cfg.get("access_key_id") or "").strip()
        self._secret_key = str(cfg.get("secret_access_key") or "").strip()
        if not self._access_key or not self._secret_key:
            raise StorageError("s3 后端缺少 access_key_id / secret_access_key")
        self._path_style = cfg.get("path_style") is not False
        self._proxy_id = str(cfg.get("proxy_id") or "").strip()
        self._public_base = str(cfg.get("public_base") or "").strip()
        self._settings: Any = None

    def direct_url(self, key: str) -> str | None:
        """静态直链：仅当配置 public_base（CDN / 公开读桶基址）才成立。"""
        if not self._public_base:
            return None
        return f"{self._public_base.rstrip('/')}/{safe_key(key)}"

    def _signed_request_plan(
        self, method: str, key: str, params: dict[str, str] | None = None
    ) -> tuple[str, dict[str, str]]:
        """生成 (url, headers)：canonical 与线上 URL 出自同一份原始参数。"""
        host = urlsplit(self._endpoint).netloc
        scheme = urlsplit(self._endpoint).scheme
        k = "/".join(safe_key(key).split("/")) if key else ""
        if self._path_style:
            path = f"/{self._bucket}/{k}" if k else f"/{self._bucket}"
        else:
            path = f"/{k}"
        # canonical query：排序 + 严格编码，线上 URL 原样复用。
        canonical_query = "&".join(
            f"{_uri_encode(name)}={_uri_encode(value)}"
            for name, value in sorted((params or {}).items())
        )
        url = f"{scheme}://{host}{path}" + (f"?{canonical_query}" if canonical_query else "")

        stamp, datestamp = _amz_date(datetime.datetime.now(datetime.timezone.utc))
        base_headers = {
            "X-Amz-Date": stamp,
            "X-Amz-Content-Sha256": _UNSIGNED,
        }
        signed_names = sorted(base_headers)
        signed_headers = "host;" + ";".join(n.lower() for n in signed_names)
        canonical_headers = f"host:{host}\n" + "".join(
            f"{n.lower()}:{str(base_headers[n]).strip()}\n" for n in signed_names
        )
        canonical_request = "\n".join(
            [method.upper(), path, canonical_query, canonical_headers, signed_headers, _UNSIGNED]
        )
        signature = _sign(self._secret_key, stamp, datestamp, self._region, canonical_request)
        scope = f"{datestamp}/{self._region}/s3/aws4_request"
        headers = {
            **base_headers,
            "Authorization": (
                f"AWS4-HMAC-SHA256 Credential={self._access_key}/{scope}, "
                f"SignedHeaders={signed_headers}, Signature={signature}"
            ),
        }
        return url, headers

    async def _request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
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
        )

    async def _object_request(
        self,
        method: str,
        key: str,
        *,
        params: dict[str, str] | None = None,
        data: bytes | None = None,
        headers_extra: dict[str, str] | None = None,
        timeout: aiohttp.ClientTimeout | None = None,
    ):
        url, headers = self._signed_request_plan(method, key, params)
        if headers_extra:
            # 非 signed 的附加头（如 Content-Type）直接带上；签名不含它们也成立
            # （sigv4 只签 Authorization 头里列出的 SignedHeaders）。
            headers.update(headers_extra)
        return await self._request(method, url, headers=headers, data=data, timeout=timeout)


class S3Storage(_S3Base):
    """MarketStorage 实现：JSON / 二进制落在 S3 桶对象。"""

    async def read_json(self, path: str, *, use_cache: bool = True) -> tuple[Any, str]:
        resp = await self._object_request("GET", path)
        if resp.status >= 400:
            if resp.status == 404:
                raise StorageError(f"GET {path} returned HTTP 404")
            raise StorageError(f"GET {path} returned HTTP {resp.status}")
        body = await resp.read()
        try:
            return json.loads(body.decode("utf-8")), "s3"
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
        await self.write_bytes(path, json_bytes(data), message)

    async def write_bytes(self, path: str, data: bytes, message: str) -> None:
        resp = await self._object_request(
            "PUT", path, data=data,
            headers_extra={"Content-Type": "application/octet-stream"},
            timeout=_PUT_TIMEOUT,
        )
        if resp.status >= 400:
            raise StorageError(f"PUT {path} returned HTTP {resp.status}")

    async def delete_file(self, path: str, message: str) -> bool:
        resp = await self._object_request("DELETE", path)
        # S3 DELETE 幂等：不存在也 204。404 兜底按 False 处理。
        if resp.status == 404:
            return False
        if resp.status >= 400:
            raise StorageError(f"DELETE {path} returned HTTP {resp.status}")
        return True

    async def exists(self, path: str) -> bool:
        resp = await self._object_request("HEAD", path)
        return resp.status < 400

    async def list(self, prefix: str) -> list[str]:
        """ListObjectsV2：返回 prefix 下的对象键（目录占位对象跳过），分页拉全。"""
        # 只剥首部斜杠；尾部斜杠是 prefix 语义的一部分（node-releases/ 不得误配
        # node-releases-x/），保留。
        prefix = str(prefix or "").strip().strip("/")
        prefix = prefix + "/" if prefix else ""
        out: list[str] = []
        token = ""
        while True:
            params: dict[str, str] = {"list-type": "2"}
            if prefix:
                params["prefix"] = prefix
            if token:
                params["continuation-token"] = token
            url, headers = self._signed_request_plan("GET", "", params)
            resp = await self._request("GET", url, headers=headers)
            if resp.status >= 400:
                raise StorageError(f"ListObjectsV2 returned HTTP {resp.status}")
            root = ET.fromstring(await resp.read())
            for node in root.findall("s:Contents", _NS):
                key = node.findtext("s:Key", default="", namespaces=_NS) or ""
                if key and not key.endswith("/"):
                    out.append(key)
            truncated = (
                root.findtext("s:IsTruncated", default="false", namespaces=_NS) or "false"
            ) == "true"
            token = root.findtext("s:NextContinuationToken", default="", namespaces=_NS) or ""
            if not truncated or not token:
                break
        return sorted(out)


class S3ReleaseBackend(_S3Base, ReleaseBackend):
    """ReleaseBackend 实现：发行物按 ``<kind>-releases/<version>/`` 前缀存放。

    ``release_info`` 契约的 s3 形态：``html_url`` 承载 tag（同 local/webdav）。
    """

    def __init__(self, kind: str, config: dict[str, Any]) -> None:
        if kind not in CONTROL_KINDS:
            raise StorageError(f"unknown control kind: {kind}")
        self.kind = kind
        super().__init__(config)

    @property
    def settings(self):  # noqa: ANN201 - ReleaseRepoSettings 形态（调用方只看 .enabled）
        from .release_repos import ReleaseRepoSettings

        if self._settings is None:
            self._settings = ReleaseRepoSettings(
                repo_url=f"s3:{self._bucket}", github_owner="", github_repo="", github_token="",
            )
        return self._settings

    @property
    def enabled(self) -> bool:
        return True  # 构造成功即可用（endpoint/bucket/凭据已校验）

    def release_tag(self, version: str) -> str:
        return f"{self.kind}-v{version}"

    def release_name(self, version: str) -> str:
        return f"{self.kind}-v{version}"

    async def get_release_by_tag(self, tag: str) -> dict | None:
        version = tag[len(f"{self.kind}-v"):]
        if not await S3Storage.exists(self, f"{self.kind}-releases/{version}/.release-ok"):
            return None
        return {"upload_url": "", "html_url": tag, "assets": []}

    async def create_release(
        self, tag: str, name: str, body: str, draft: bool = False, prerelease: bool = False
    ) -> dict:
        version = tag[len(f"{self.kind}-v"):]
        marker = f"{self.kind}-releases/{version}/.release-ok"
        if not await S3Storage.exists(self, marker):
            await S3Storage.write_bytes(self, marker, (body or "").encode("utf-8"), f"release {tag}")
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
        await S3Storage.write_bytes(self, key, content, f"release asset {filename}")
        return {
            "browser_download_url": self.direct_url(key) or "",
            "size": len(content),
            "name": filename,
            "storage_key": key,
        }
