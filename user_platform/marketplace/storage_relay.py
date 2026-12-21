"""市场存储中转路由（P1）：稳定平台 URL —— 302 直链优先 + 回落流中转。

设计文档 §5。地址形态（消费端永远只见这一种）::

    GET|HEAD /api/v1/public/storage/{backend_id}/{zone}/{key...}

内部流程：

1. **直链优先**（``direct_link_prefer`` 为 True）：两级解析——①
   ``resolve_direct_url(key)``（网盘类 OpenAPI 现场换**短时效**签名 URL，失败/抛错
   一律当「无直链」，绝不 500）；② ``direct_url(key)``（public_base / CDN 基址
   静态拼接）。命中即 ``302``。进程内 TTL 缓存按来源区分：网盘签名 URL 60s、
   静态基址 120s（容量 512）——直链过期后消费端重打平台 URL 即重新解析，无需
   感知网盘/直链细节；
2. **回落流中转**：直链为 None 或被关闭 → 服务端实时向后端取流（带认证出口 +
   ``proxy_manager``），``StreamingResponse`` 透传 Content-Type / Content-Length。
   local 型直接流本地文件（64KB 分块）。
3. **直链健康度降级**：每 backend 滑动窗口（20 样本 / 10 分钟）统计直链解析失败率
   （仅 relay 可观测的信号：解析抛异常、可选 HEAD 预检非 2xx）；样本 ≥5 且失败率
   >50% → 冷却 5 分钟恒走中转，到期自动恢复探测。``direct_link_probe``（条目级布尔，
   默认关）开启时才做 HEAD 预检。消费端 302 后下载失败服务端不可观测，不算失败信号。

错误口径：unknown zone / backend 未配置 → 404；key 非法（穿越/反斜杠/空段）→
400；后端读 404 → 404 ``{"detail": "not found"}``；其余 StorageError → 502。
默认 github 部署 zones 全绑 github，本端点对未配置 backend 恒 404，无副作用，
因此常驻挂载。
"""
from __future__ import annotations

import datetime
import time
from pathlib import Path
from typing import Any, AsyncIterator

import aiohttp
from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import RedirectResponse, StreamingResponse

from .storage import ZONE_ALL, StorageError

router = APIRouter(prefix="/api/v1/public/storage", tags=["storage-relay"])

# 直链缓存：命中后 TTL 内不再重新解析（省 RTT，也让「直链刚好过期」的窗口
# 稳定可控——消费端重试平台 URL 必然拿到新解析）。TTL 按解析来源区分：
# resolve（网盘 OpenAPI 现场换的签名 URL，时效短）60s；direct_url（public_base
# 静态拼接，无时效）120s。缓存条目 = (expires_at, url)。
_DIRECT_CACHE_TTL_RESOLVE_SECONDS = 60.0
_DIRECT_CACHE_TTL_STATIC_SECONDS = 120.0
_DIRECT_CACHE_MAX_ENTRIES = 512
_direct_cache: dict[tuple[str, str, str], tuple[float, str]] = {}


def invalidate_direct_cache() -> None:
    """清空直链缓存（测试 / 管理端配置变更后将来可用）。"""
    _direct_cache.clear()


# ── 直链健康度：滑动窗口失败率 → 自动降级恒中转 ────────────────────────────────
# 直链 302 后消费端下载失败（网盘吊销签名、Referer 校验等）服务端**不可观测**，
# 不是降级信号。可观测的失败只有两类：① resolve_direct_url / direct_url 抛异常
# （网盘接口炸 / 实现违约）；② 主动 HEAD 预检非 2xx（``direct_link_probe=True`` 时）。
# 窗口内样本达最小数且失败率超阈值 → 该 backend 进入冷却（跳过直链解析恒中转），
# 冷却结束自动恢复直链探测（清空统计重新积累）。仅 asyncio 单线程模型下普通 dict
# 够用，无需锁——所有写入都发生在请求协程内。
_HEALTH_WINDOW_SECONDS = 10.0 * 60.0   # 滑动窗口时长
_HEALTH_MAX_SAMPLES = 20               # 窗口内最大样本数
_HEALTH_MIN_SAMPLES = 5                # 触发判定的最小样本数
_HEALTH_FAILURE_THRESHOLD = 0.5        # 失败率 > 50% → 降级
_HEALTH_COOLDOWN_SECONDS = 5.0 * 60.0  # 降级冷却时长（后自动恢复直链探测）
_DIRECT_PROBE_TIMEOUT = aiohttp.ClientTimeout(total=10, connect=5)


class _DirectHealth:
    """每 backend 直链健康度（模块级单例）。"""

    def __init__(self) -> None:
        self._samples: dict[str, list[tuple[float, bool]]] = {}  # backend_id -> [(monotonic, ok)]
        self._cooldown_until: dict[str, float] = {}              # backend_id -> monotonic

    def _prune(self, backend_id: str, now: float) -> list[tuple[float, bool]]:
        window = [s for s in self._samples.get(backend_id, ()) if now - s[0] <= _HEALTH_WINDOW_SECONDS]
        if len(window) > _HEALTH_MAX_SAMPLES:
            window = window[-_HEALTH_MAX_SAMPLES:]
        if window:
            self._samples[backend_id] = window
        else:
            self._samples.pop(backend_id, None)
        return window

    def is_degraded(self, backend_id: str) -> bool:
        """是否降级中。冷却到期自动解除并清空统计，等下轮重新积累。"""
        until = self._cooldown_until.get(backend_id)
        if until is None:
            return False
        if time.monotonic() >= until:
            self._cooldown_until.pop(backend_id, None)
            self._samples.pop(backend_id, None)
            return False
        return True

    def record(self, backend_id: str, ok: bool) -> None:
        now = time.monotonic()
        window = self._prune(backend_id, now)
        window.append((now, ok))
        self._samples[backend_id] = window
        if len(window) >= _HEALTH_MIN_SAMPLES:
            failures = sum(1 for _, _ok in window if not _ok)
            if failures / len(window) > _HEALTH_FAILURE_THRESHOLD:
                self._cooldown_until[backend_id] = now + _HEALTH_COOLDOWN_SECONDS
                self._samples.pop(backend_id, None)

    def snapshot(self) -> dict[str, dict[str, Any]]:
        """可观测快照（管理端将来挂）: {backend_id: {degraded, recent, failure_rate, cooldown_until}}。"""
        now = time.monotonic()
        ids = set(self._samples) | set(self._cooldown_until)
        out: dict[str, dict[str, Any]] = {}
        for bid in ids:
            window = self._prune(bid, now)
            failures = sum(1 for _, ok in window if not ok)
            remaining = (self._cooldown_until.get(bid, 0.0) or 0.0) - now
            out[bid] = {
                "degraded": self.is_degraded(bid),
                "recent": [ok for _, ok in window],
                "failure_rate": (failures / len(window)) if window else 0.0,
                # monotonic 计时的冷却剩余秒 → 墙钟 ISO（估算，仅供展示口径）。
                "cooldown_until": (
                    (datetime.datetime.now() + datetime.timedelta(seconds=remaining)).isoformat()
                    if remaining > 0 else ""
                ),
            }
        return out


_direct_health = _DirectHealth()


def reset_direct_health() -> None:
    """清空健康度统计（测试用）。"""
    _direct_health._samples.clear()      # noqa: SLF001 - 同模块测试复位
    _direct_health._cooldown_until.clear()  # noqa: SLF001


def direct_health_snapshot() -> dict[str, dict[str, Any]]:
    return _direct_health.snapshot()


async def _probe_direct_url(url: str, proxy_config_id: str | None) -> bool:
    """直链主动 HEAD 预检（``direct_link_probe=True`` 才走）。2xx=可用，其余/异常=失败。

    仅当条目显式开预检才触发——每次多一次 RTT，默认关（后端的 direct_url 为
    public_base 静态拼接时基本无用；网盘签名 URL 可能已被吊销时才有价值）。
    """
    from providers.proxy_manager import get_proxy_manager

    try:
        resp = await get_proxy_manager().request(
            url=url,
            method="HEAD",
            headers={},
            timeout=_DIRECT_PROBE_TIMEOUT,
            proxy_config_id=proxy_config_id or None,
        )
    except Exception:  # noqa: BLE001 - 预检失败即「直链不可用」
        return False
    ok = 200 <= resp.status < 300
    closer = getattr(resp, "__aexit__", None)
    if closer is not None:
        try:
            await closer(None, None, None)
        except Exception:  # noqa: BLE001
            pass
    return ok


def _cache_lookup(cache_key: tuple[str, str, str]) -> str | None:
    entry = _direct_cache.get(cache_key)
    if entry is None:
        return None
    expires_at, url = entry
    if time.monotonic() > expires_at:
        _direct_cache.pop(cache_key, None)
        return None
    return url


def _cache_put(cache_key: tuple[str, str, str], url: str, ttl: float) -> None:
    if len(_direct_cache) >= _DIRECT_CACHE_MAX_ENTRIES:
        oldest = min(_direct_cache, key=lambda k: _direct_cache[k][0])
        _direct_cache.pop(oldest, None)
    _direct_cache[cache_key] = (time.monotonic() + ttl, url)


def _safe_key(key: str) -> str:
    """键只允许正斜杠相对路径；``..`` / 反斜杠 / 空段一律拒绝（防穿越）。"""
    raw = str(key or "")
    if "\\" in raw:
        raise HTTPException(status_code=400, detail="invalid storage key")
    parts = [p for p in raw.split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        raise HTTPException(status_code=400, detail="invalid storage key")
    return "/".join(parts)


async def _storage_for(backend_id: str) -> tuple[Any, dict[str, Any]]:
    """backend_id → (MarketStorage 实例, 配置条目)。github 内置后端没有中转形态。"""
    from . import storage as mp_storage

    try:
        entry = mp_storage._resolve_backend(backend_id)  # noqa: SLF001 - 同包协作（同步版）
    except StorageError:
        raise HTTPException(status_code=404, detail="storage backend not found") from None
    if entry is None:
        raise HTTPException(status_code=404, detail="storage backend not found")
    return mp_storage._new_storage_for(entry), entry  # noqa: SLF001 - 同包协作


def _filename_of(key: str) -> str:
    return key.rsplit("/", 1)[-1].replace('"', "_") or "download"


def _pick_header(headers: Any, name: str) -> str:
    """从（大小写不明的）响应头里取单值，缺失返回空串。"""
    for key, value in (headers or {}).items():
        if str(key).lower() == name:
            return str(value).strip()
    return ""


def _is_local(backend: Any) -> bool:
    return hasattr(backend, "_path_for")


def _remote_get(backend: Any, method: str, key: str):
    """按后端类型挑「带认证的 GET/HEAD 出口」，返回协程；都不是则 None。

    - S3Storage：``_object_request``（SigV4 计划 + 发送一体）；
    - WebDavStorage：``_request``（Basic 认证 + 代理出口）。
    两者都返回 OutboundResponse（流式可 iter_any）。其余类型返回 None，
    调用方回落 ``read_bytes`` 全量（P2 换成统一 streaming 出口）。
    """
    if hasattr(backend, "_object_request"):
        return backend._object_request(method, key)  # noqa: SLF001 - 同包协作
    if hasattr(backend, "_request"):
        return backend._request(method, key)  # noqa: SLF001 - 同包协作
    return None


def _local_file_response(backend: Any, key: str, *, head: bool) -> Response:
    """local 型：直接流本地文件。``_path_for`` 内部会再跑一遍 safe_key 校验。"""
    path: Path = backend._path_for(key)  # noqa: SLF001 - 同包协作
    if not path.is_file():
        raise HTTPException(status_code=404, detail="not found")
    headers = {
        "Content-Disposition": f'attachment; filename="{_filename_of(key)}"',
        "Content-Length": str(path.stat().st_size),
    }
    if head:
        return Response(status_code=200, headers=headers)
    size = path.stat().st_size

    def _iter_file() -> Any:
        with open(path, "rb") as fh:
            while True:
                chunk = fh.read(64 * 1024)
                if not chunk:
                    break
                yield chunk

    # Content-Length 再带一遍（StreamingResponse 不重复计算，避免某些客户端等 chunked）。
    return StreamingResponse(_iter_file(), media_type="application/octet-stream", headers=headers)


async def _remote_stream_response(
    backend: Any, key: str, *, head: bool
) -> Response:
    """远端型（webdav / s3）：带认证 GET → OutboundResponse 流式透传。

    生命周期对齐 routes._proxy_download：拿到响应后任何路径（异常/非 2xx/HEAD）
    都要 ``__aexit__`` 归还底层连接；流式 finally 兜底。
    """
    coro = _remote_get(backend, "HEAD" if head else "GET", key)
    if coro is None:
        # 未知远端类型：全量读兜底（P1 二进制 ~56MB 上限可接受；P2 优化点：
        # MarketStorage 接口加 open_stream 后端方法，统一流式出口）。
        return await _full_bytes_response(backend, key, head=head)
    resp = await coro
    try:
        status = resp.status
        if status == 404:
            await resp.__aexit__(None, None, None)
            raise HTTPException(status_code=404, detail="not found")
        if status >= 400:
            await resp.__aexit__(None, None, None)
            raise HTTPException(status_code=502, detail=f"上游读取失败（HTTP {status}）")
        headers = {
            "Content-Disposition": f'attachment; filename="{_filename_of(key)}"',
        }
        media_type = _pick_header(resp.headers, "content-type") or "application/octet-stream"
        length = _pick_header(resp.headers, "content-length")
        if length.isdigit() and int(length) > 0:
            headers["Content-Length"] = length
        if head:
            await resp.__aexit__(None, None, None)
            return Response(status_code=200, headers=headers, media_type=media_type)

        async def stream() -> AsyncIterator[bytes]:
            try:
                async for chunk in resp.content.iter_any():
                    yield chunk
            finally:
                await resp.__aexit__(None, None, None)

        return StreamingResponse(stream(), media_type=media_type, headers=headers)
    except BaseException:
        # 拿到响应但没流出去（构造失败/异常冒泡）：先关连接再抛。
        await resp.__aexit__(None, None, None)
        raise


async def _full_bytes_response(backend: Any, key: str, *, head: bool) -> Response:
    data = await backend.read_bytes(key)
    headers = {
        "Content-Disposition": f'attachment; filename="{_filename_of(key)}"',
        "Content-Length": str(len(data)),
    }
    if head:
        return Response(status_code=200, headers=headers)
    return Response(content=data, media_type="application/octet-stream", headers=headers)


@router.get("/{backend_id}/{zone}/{key:path}")
@router.head("/{backend_id}/{zone}/{key:path}")
async def relay(backend_id: str, zone: str, key: str, request: Request) -> Response:
    """中转主入口：校验 → 直链 302 → 回落流中转。HEAD 只出头不出体。"""
    return await _relay(backend_id, zone, key, head=request.method == "HEAD")


async def _relay(backend_id: str, zone: str, key: str, *, head: bool) -> Response:
    if zone not in ZONE_ALL:
        raise HTTPException(status_code=404, detail="unknown zone")
    safe = _safe_key(key)
    backend, entry = await _storage_for(backend_id)

    # ── 直链优先 ────────────────────────────────────────────────────────────
    if entry.get("direct_link_prefer") is True and not _direct_health.is_degraded(backend_id):
        cache_key = (backend_id, zone, safe)
        cached = _cache_lookup(cache_key)
        if cached:
            return RedirectResponse(cached, status_code=302)
        probe = entry.get("direct_link_probe") is True
        # ① 异步实时解析（网盘类 OpenAPI 现场换短时效签名 URL）。解析失败/抛错
        #    一律当「无直链」回落——500 不该由直链解析引发，中转永远能走。
        resolver = getattr(backend, "resolve_direct_url", None)
        if resolver is not None:
            try:
                resolved = await resolver(safe)
            except Exception:  # noqa: BLE001 - StorageError 与实现违约的异常都兜住
                resolved = None
                _direct_health.record(backend_id, False)  # 网盘接口炸 / 实现违约 → 失败
            if resolved:
                ok = not probe or await _probe_direct_url(resolved, entry.get("proxy_id"))
                _direct_health.record(backend_id, ok)
                if ok:
                    _cache_put(cache_key, resolved, _DIRECT_CACHE_TTL_RESOLVE_SECONDS)
                    return RedirectResponse(resolved, status_code=302)
        # ② 静态拼接（public_base / CDN 基址）。后端没实现 direct_url（纯网盘解析型）
        #    同样当「无直链」走中转。
        static_getter = getattr(backend, "direct_url", None)
        if static_getter is not None:
            try:
                direct = static_getter(safe)
            except StorageError:
                _direct_health.record(backend_id, False)  # 键非法/实现违约 → 失败
                raise HTTPException(status_code=400, detail="invalid storage key") from None
            if direct:
                ok = not probe or await _probe_direct_url(direct, entry.get("proxy_id"))
                _direct_health.record(backend_id, ok)
                if ok:
                    _cache_put(cache_key, direct, _DIRECT_CACHE_TTL_STATIC_SECONDS)
                    return RedirectResponse(direct, status_code=302)
        # 两级都无直链 → 回落流中转（不缓存否定结果：public_base/凭据可能刚配上）

    # ── 回落流中转 ──────────────────────────────────────────────────────────
    try:
        if _is_local(backend):
            return _local_file_response(backend, safe, head=head)
        return await _remote_stream_response(backend, safe, head=head)
    except StorageError as exc:
        # 后端读失败统一映射：404 语义 → 404 not found；其余 → 502（消息不含凭据，
        # 各后端实现已保证）。
        if "HTTP 404" in str(exc):
            raise HTTPException(status_code=404, detail="not found") from None
        raise HTTPException(status_code=502, detail=str(exc)) from None
