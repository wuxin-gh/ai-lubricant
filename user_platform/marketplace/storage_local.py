"""local 后端：服务端本地目录存储（meta / mcp-skill / control 通用）。

内网部署、零依赖兜底：``root_dir`` 是存储根目录，键即根内相对路径。适合
``meta`` / ``mcp-skill`` 的仓库文件型读写，也适合 ``control`` 的发行物二进制
（路径约定 ``<kind>-releases/<version>/files/<filename>``）。

- 无乐观锁：写即覆盖（调用方依赖 PG 真相源 + 发布 job 串行，见设计文档 §6）。
- ``direct_url``：``public_base`` 配置了静态直链基址才给直链，否则 None（回落
  平台中转路由）。
- ReleaseBackend 的 release 存在性用 ``.release-ok`` 标记文件表达（对齐
  webdav / s3 的口径：对象存储没有 Release 实体，用标记对象代替）。
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .storage import CONTROL_KINDS, ReleaseBackend, StorageError


def json_bytes(data: Any) -> bytes:
    """与 github.write_json 的产物形态一致：ensure_ascii=False + indent=2 + 尾换行。"""
    return (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def safe_key(key: str) -> str:
    """键只允许正斜杠相对路径，杜绝 ``..`` 逃出根目录。webdav / s3 共用。"""
    parts = [p for p in str(key or "").split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        raise StorageError(f"invalid storage key: {key}")
    return "/".join(parts)


class _LocalBase:
    """local 两个实现共享的配置装载与文件原语。"""

    def __init__(self, config: dict[str, Any]) -> None:
        root = str((config or {}).get("root_dir") or "").strip()
        if not root:
            raise StorageError("local 后端缺少 root_dir")
        self._root = Path(root).expanduser()
        self._public_base = str((config or {}).get("public_base") or "").strip()
        self._settings: Any = None

    @property
    def root(self) -> Path:
        return self._root

    def _path_for(self, key: str) -> Path:
        return self._root / Path(*safe_key(key).split("/"))

    def direct_url(self, key: str) -> str | None:
        """静态直链：仅当配置了 public_base（反代把根目录挂出去）才成立。"""
        if not self._public_base:
            return None
        return f"{self._public_base.rstrip('/')}/{safe_key(key)}"

    # ── 文件原语（同进程文件系统，无需 async IO）──────────────────────────────

    def _read_bytes(self, key: str) -> bytes:
        try:
            return self._path_for(key).read_bytes()
        except FileNotFoundError:
            raise StorageError(f"GET {key} returned HTTP 404") from None
        except OSError as exc:
            raise StorageError(f"read {key} failed: {exc.__class__.__name__}") from exc

    def _write_bytes(self, key: str, data: bytes) -> None:
        p = self._path_for(key)
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(data)
        except OSError as exc:
            raise StorageError(f"write {key} failed: {exc.__class__.__name__}") from exc

    def _delete(self, key: str) -> bool:
        p = self._path_for(key)
        if not p.is_file():
            return False
        try:
            p.unlink()
            return True
        except OSError as exc:
            raise StorageError(f"delete {key} failed: {exc.__class__.__name__}") from exc

    def _exists(self, key: str) -> bool:
        return self._path_for(key).is_file()


class LocalDirStorage(_LocalBase):
    """MarketStorage 实现：JSON / 二进制落在本地目录。"""

    async def read_json(self, path: str, *, use_cache: bool = True) -> tuple[Any, str]:
        data_bytes = self._read_bytes(path)
        try:
            return json.loads(data_bytes.decode("utf-8")), "local"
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
        self._write_bytes(path, json_bytes(data))

    async def write_bytes(self, path: str, data: bytes, message: str) -> None:
        self._write_bytes(path, data)

    async def delete_file(self, path: str, message: str) -> bool:
        return self._delete(path)

    async def list(self, prefix: str) -> list[str]:
        """根内相对路径列表（目录递归）。prefix 为空 = 全部。"""
        prefix = str(prefix or "").strip().strip("/")
        base = self._path_for(prefix) if prefix else self._root
        if not base.is_dir():
            return []
        out: list[str] = []
        for p in base.rglob("*"):
            if p.is_file():
                out.append(p.relative_to(self._root).as_posix())
        return sorted(out)


class LocalDirReleaseBackend(_LocalBase, ReleaseBackend):
    """ReleaseBackend 实现：发行物按 ``<kind>-releases/<version>/files/`` 落盘。

    ``release_info`` 契约的本地形态：``html_url`` 承载版本号（github 实现承载
    Release 页地址），``upload_asset`` 从中取回版本拼存储键。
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
                repo_url=f"local:{self._root}", github_owner="", github_repo="", github_token="",
            )
        return self._settings

    @property
    def enabled(self) -> bool:
        return True  # 构造成功即可用（root_dir 已校验）

    def release_tag(self, version: str) -> str:
        return f"{self.kind}-v{version}"

    def release_name(self, version: str) -> str:
        return f"{self.kind}-v{version}"

    def _version_dir(self, version: str) -> Path:
        return self._path_for(f"{self.kind}-releases/{version}")

    async def get_release_by_tag(self, tag: str) -> dict | None:
        version = tag[len(f"{self.kind}-v"):]
        if not self._exists(f"{self.kind}-releases/{version}/.release-ok"):
            return None
        return {"upload_url": "", "html_url": tag, "assets": []}

    async def create_release(
        self, tag: str, name: str, body: str, draft: bool = False, prerelease: bool = False
    ) -> dict:
        version = tag[len(f"{self.kind}-v"):]
        marker_key = f"{self.kind}-releases/{version}/.release-ok"
        if not self._exists(marker_key):
            self._write_bytes(marker_key, (body or "").encode("utf-8"))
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
        self._write_bytes(key, content)
        return {
            "browser_download_url": self.direct_url(key) or "",
            "size": len(content),
            "name": filename,
            "storage_key": key,
        }
