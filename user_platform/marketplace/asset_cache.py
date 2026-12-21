"""Release 资产本地缓存：consumer 下载优先读本地磁盘，GitHub 只做回源。

## 为什么需要它

GitHub Release 资产（`github.com/.../releases/download/*`）直连在国内被墙
（实测 504），走出口代理也时通时断——设备/App 的「检查更新 → 下载」全部
失败，而**上传发布时二进制本来就完整地经过服务端一次**（管理页拖入的
tmp 文件）。把它落一份到本地磁盘，下载端点优先读缓存，GitHub 断了也照常
分发。缓存键带版本：新版本发布后旧缓存自然失效，无过期清理需求（APK
几十 MB，量级可控）。

正确性约束：**缓存文件大小必须与 manifest 记录的 size_bytes 一致**才可用
（写入是整文件落盘+原子替换，size 不匹配视为半截/脏文件，回落上游回源）。
"""
from __future__ import annotations

import hashlib
import os
import re
from pathlib import Path

# 缓存根目录：默认 <repo>/data/marketplace-release-assets/（data 目录已有
# bind-mount 持久化先例，见 docker-compose），可用环境变量改。
_CACHE_ROOT = Path(
    os.getenv("MARKETPLACE_ASSET_CACHE_DIR")
    or (Path(__file__).resolve().parents[2] / "data" / "marketplace-release-assets")
)

_SAFE = re.compile(r"[^A-Za-z0-9._-]+")


def _safe_part(value: str) -> str:
    """路径段清洗：只留 [A-Za-z0-9._-]，防目录穿越。"""
    return _SAFE.sub("_", str(value or ""))[:180] or "asset"


def cache_path(asset_id: str, filename: str) -> Path:
    """``<root>/<asset_id>/<filename>``；目录懒创建。"""
    d = _CACHE_ROOT / _safe_part(asset_id)
    d.mkdir(parents=True, exist_ok=True)
    return d / _safe_part(filename)


def store(asset_id: str, filename: str, data: bytes, *, expected_digest: str = "") -> Path:
    """整文件落盘（.part 临时文件 + 原子替换，防半截文件）。digest 有值时先校验，
    不匹配拒存（宁缺毋错——脏缓存比没缓存更难排障）。"""
    if expected_digest.startswith("sha256:"):
        actual = hashlib.sha256(data).hexdigest()
        if actual != expected_digest[len("sha256:"):].lower():
            raise ValueError(f"asset digest mismatch: expected {expected_digest}, got sha256:{actual}")
    path = cache_path(asset_id, filename)
    tmp = path.with_suffix(path.suffix + ".part")
    tmp.write_bytes(data)
    os.replace(tmp, path)
    return path


def store_file(asset_id: str, filename: str, src_path: Path, *, expected_size: int = 0) -> Path:
    """从已有文件落缓存（URL 模式资产已下载到 tmp 的场景），边读边算 sha256。"""
    path = cache_path(asset_id, filename)
    tmp = path.with_suffix(path.suffix + ".part")
    digest = hashlib.sha256()
    size = 0
    with open(src_path, "rb") as src, open(tmp, "wb") as dst:
        while True:
            chunk = src.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
            size += len(chunk)
            dst.write(chunk)
    if expected_size and size != expected_size:
        tmp.unlink(missing_ok=True)
        raise ValueError(f"asset size mismatch: expected {expected_size}, got {size}")
    os.replace(tmp, path)
    return path


def find(asset_id: str, filename: str, *, expected_size: int = 0) -> Path | None:
    """命中并 size 一致返回缓存路径；否则 None（调用方回落上游回源）。

    只校验大小不重算 sha256：落盘时已校验过（store/store_file），下载热路径
    不该为 17MB 文件每请求重算哈希。
    """
    path = cache_path(asset_id, filename)
    if not path.is_file():
        return None
    if expected_size and path.stat().st_size != expected_size:
        return None
    return path


__all__ = ["cache_path", "store", "store_file", "find"]
