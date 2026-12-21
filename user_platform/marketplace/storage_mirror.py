"""存储镜像复制 worker（P3）：发布后把资产异步复制到源绑定的镜像源。

主源写成功后，发布链路调用 :func:`schedule_mirror_for_source` 把同一份字节推给
该源的 ``mirror`` 字段列出的镜像源——不阻塞调用方，失败重试一次后告警放弃。
无镜像配置时 schedule 直接 no-op。

旧口径 ``schedule_mirror(zone, …)``（zone 逗号绑定）保留为兼容 shim：内部换算成
zone 代表模块的源再走新路径，既有测试（test_storage_mirror.py 按 zone 配置镜像）
继续生效。
"""
from __future__ import annotations

import asyncio
from typing import Any

from loguru import logger

from . import storage as mp_storage
from .storage import StorageError

# 内存镜像队列：等待写入镜像源的 (mirror_ids, key, data)。进程重启即丢，可接受——
# 镜像复制是尽力而为的冗余增强，不是真相源；主源永远优先。
_queue: "asyncio.Queue[tuple[tuple[str, ...], str, bytes]] | None" = None
_drain_task: asyncio.Task | None = None


def _q() -> "asyncio.Queue[tuple[tuple[str, ...], str, bytes]]":
    global _queue
    if _queue is None:
        _queue = asyncio.Queue()
    return _queue


async def mirror_now(dest_entry: dict[str, Any], key: str, data: bytes) -> None:
    """同步复制一个 key 到指定镜像源（dest 是 backend 配置条目）。"""
    dest = mp_storage._new_storage_for(dest_entry)  # noqa: SLF001 - 同包协作
    await dest.write_bytes(key, data, "mirror sync")


def schedule_mirror_for_source(source_id: str, key: str, data: bytes) -> None:
    """统一源模型入口：按源条目的 ``mirror`` 字段（逗号分隔镜像源 id）异步复制。

    - 源是内置 official/github → 无 mirror 字段 → no-op（官方源自身就是公共只读面）。
    - 无运行 loop（同步测试场景）→ 同步 drain，行为等价且不留跨 loop 孤儿任务。
    """
    try:
        mirrors = _source_mirrors(source_id)
    except StorageError:
        return
    if not mirrors:
        return
    _q().put_nowait((mirrors, key, data))
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        _drain_sync()
        return
    _ensure_drain()


def schedule_mirror(zone_or_source: str, key: str, data: bytes) -> None:
    """兼容 shim：旧口径传 zone、新口径传源 id 均可。

    zone 值（meta/mcp-skill/control）优先按旧 zones 逗号绑定取镜像位（老配置/老
    测试语义），没有再换算成代表模块绑定的源走新路径。
    """
    from .storage import ZONE_ALL

    if zone_or_source in ZONE_ALL:
        from . import storage_config

        gzb = getattr(storage_config, "get_zone_binding", None)
        if gzb is not None:
            try:
                _, mirrors = gzb(zone_or_source)
            except StorageError:
                mirrors = ()
            if mirrors:
                _q().put_nowait((mirrors, key, data))
                try:
                    asyncio.get_running_loop()
                except RuntimeError:
                    _drain_sync()
                    return
                _ensure_drain()
                return
        from .storage import _ZONE_REPRESENTATIVE_MODULE, module_source_id

        source_id = module_source_id(_ZONE_REPRESENTATIVE_MODULE[zone_or_source])
    else:
        source_id = zone_or_source
    schedule_mirror_for_source(source_id, key, data)


def _source_mirrors(source_id: str) -> tuple[str, ...]:
    """源条目的镜像 id 列表。

    优先读条目 ``mirror`` 字段（统一源模型）；条目没配 mirror 时回落旧 zones
    逗号绑定（``get_zone_binding(zone)[1]``，兼容期老配置）。内置源 → 无镜像。
    """
    if source_id in mp_storage.BUILTIN_SOURCES:
        return ()
    entry = mp_storage._source_entry_sync(source_id)  # noqa: SLF001 - 同包协作
    if entry is None:
        return ()
    raw = str(entry.get("mirror") or "").strip()
    if raw:
        tokens: list[str] = []
        for token in raw.split(","):
            token = token.strip()
            if token and token not in tokens:
                tokens.append(token)
        return tuple(tokens)
    # 旧 zones 逗号绑定兼容：把该源在 zone 绑定里的镜像位读出来。
    from . import storage_config

    for zone in mp_storage.ZONE_ALL:
        try:
            primary, mirrors = storage_config.get_zone_binding(zone)
        except StorageError:
            continue
        if primary in (source_id, "github" if source_id == "official" else source_id) and mirrors:
            return mirrors
    return ()


def _drain_sync() -> None:
    """无 loop 场景的同步 drain：逐条直接处理。"""
    q = _q()
    while not q.empty():
        mirrors, key, data = q.get_nowait()
        try:
            for mirror_id in mirrors:
                dest = _mirror_storage(mirror_id)
                if dest is None:
                    logger.warning("[storage-mirror] mirror backend not configured: {}", mirror_id)
                    continue
                if not _write_with_retry_sync_entry(dest, key, data):
                    logger.warning("[storage-mirror] mirror {} failed for {}", mirror_id, key)
        except Exception as exc:  # noqa: BLE001 - 镜像失败绝不影响主链路
            logger.warning("[storage-mirror] drain error for {}: {}", key, exc)
        finally:
            q.task_done()


def _mirror_storage(mirror_id: str) -> mp_storage.MarketStorage | None:
    """镜像源 id → 存储实例（内置 official/github / 源条目）；不可用返回 None。"""
    if mirror_id in mp_storage.BUILTIN_SOURCES:
        return mp_storage.GitHubContentsStorage()
    try:
        entry = mp_storage._source_entry_sync(mirror_id)  # noqa: SLF001 - 同包协作
    except StorageError:
        return None
    if entry is None:
        return None
    return mp_storage._new_storage_for(entry)  # noqa: SLF001 - 同包协作


def _write_with_retry_sync_entry(dest: "mp_storage.MarketStorage", key: str, data: bytes) -> bool:
    """无运行 loop 的同步 drain 场景：所有后端 write_bytes 都是 async，这里用
    独立一次性 loop 跑（仅 local 型后端实际可达——网盘/s3 的实例化不依赖 loop，
    写本身在独立 loop 里也安全）。失败重试一次。"""
    for attempt in (1, 2):
        try:
            asyncio.run(dest.write_bytes(key, data, "mirror sync"))
            return True
        except Exception as exc:  # noqa: BLE001
            if attempt == 2:
                logger.warning("[storage-mirror] write {} failed twice: {}", key, exc)
                return False
    return False


def _ensure_drain() -> None:
    global _drain_task
    if _drain_task is not None and not _drain_task.done():
        return
    _drain_task = asyncio.ensure_future(_drain_loop())


async def _drain_loop() -> None:
    q = _q()
    while True:
        mirrors, key, data = await q.get()
        try:
            for mirror_id in mirrors:
                dest = _mirror_storage(mirror_id)
                if dest is None:
                    logger.warning("[storage-mirror] mirror backend not configured: {}", mirror_id)
                    continue
                ok = await _write_with_retry(dest, key, data)
                if not ok:
                    logger.warning("[storage-mirror] mirror {} failed for {}", mirror_id, key)
        except Exception as exc:  # noqa: BLE001 - 镜像失败绝不影响主链路
            logger.warning("[storage-mirror] drain error for {}: {}", key, exc)
        finally:
            q.task_done()


async def _write_with_retry(dest: "mp_storage.MarketStorage", key: str, data: bytes) -> bool:
    """写镜像源，失败重试一次。返回是否成功。"""
    for attempt in (1, 2):
        try:
            await dest.write_bytes(key, data, "mirror sync")
            return True
        except Exception as exc:  # noqa: BLE001
            if attempt == 2:
                logger.warning("[storage-mirror] write {} failed twice: {}", key, exc)
                return False
            await asyncio.sleep(0.2)
    return False


async def drain_mirror_queue() -> None:
    """等队列清空（测试 / 收尾用）。"""
    q = _q()
    if q is not None:
        await q.join()


class MirroringStorage(mp_storage.MarketStorage):
    """发布链路用的写镜像包装：写主源成功后把同一份内容异步入镜像队列。

    读/删直接透传（镜像只做冗余，不做读分发/删除同步——镜像源里保留旧副本
    无害，主源删除后 failover 读到旧副本属可接受的降级语义，注释说明）。
    无镜像绑定时 :func:`schedule_mirror_for_source` 直接 no-op，行为与裸存储
    完全一致。
    """

    def __init__(self, inner: "mp_storage.MarketStorage", zone_or_source: str) -> None:
        self._inner = inner
        self._zone_or_source = zone_or_source

    async def read_json(self, path: str, *, use_cache: bool = True):
        return await self._inner.read_json(path, use_cache=use_cache)

    async def read_json_or_none(self, path: str, *, use_cache: bool = True):
        return await self._inner.read_json_or_none(path, use_cache=use_cache)

    async def write_json(self, path: str, data: Any, message: str) -> None:
        await self._inner.write_json(path, data, message)
        import json as _json

        # 镜像源写的是文件字节（各后端 write_bytes），序列化口径对齐 github.write_json。
        payload = (_json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        schedule_mirror(self._zone_or_source, path, payload)

    async def write_bytes(self, path: str, data: bytes, message: str) -> None:
        await self._inner.write_bytes(path, data, message)
        schedule_mirror(self._zone_or_source, path, data)

    async def delete_file(self, path: str, message: str) -> bool:
        return await self._inner.delete_file(path, message)

    async def resolve_direct_url(self, key: str) -> str | None:
        return await self._inner.resolve_direct_url(key)



# ── 发布链路挂接说明（已由主会话接线）────────────────────────────────────────
# publisher.publish_module 拿到 module_storage(module) 后包一层
# MirroringStorage(client, source_id=module_source_id(module))。
# routes 四条上传线在 upload_asset 成功分支对带 storage_key 的返回体调
# schedule_mirror_for_source(source_id, storage_key, data)（github 主源无
# storage_key，天然跳过）。
