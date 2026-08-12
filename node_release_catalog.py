"""预同步并缓存 ``node-releases/version.json``。

这是节点升级链路的唯一真相源。市场管理页上传/删除版本时会写这份文件；
本模块定期从 GitHub raw 拉取并缓存到 PostgreSQL，让节点详情不必每次都打 GitHub。

远端失败时保留最后一次成功快照并标记 ``stale``；消费侧据此显示"版本信息可能过期"
而不是直接判升级不可用。
"""
from __future__ import annotations

import asyncio
import copy
import datetime as _dt
import json
import os
from typing import Any
from urllib.parse import quote

import aiohttp
from loguru import logger

from db import PostgresClient
from monkeycode_compat.marketplace import config as mp_config
from monkeycode_compat.marketplace.validator import validate_node_release

SNAPSHOT_KEY = "node_release_snapshot"
MAX_FILE_BYTES = 256 * 1024
FETCH_TIMEOUT_SECONDS = 20
DEFAULT_SYNC_SECONDS = 600

_lock = asyncio.Lock()
_snapshot: dict[str, Any] = {"version": "", "version_notes": "", "assets": [], "updated_at": "", "stale": True}


async def load_snapshot() -> None:
    global _snapshot
    try:
        stored = await PostgresClient.get_config(SNAPSHOT_KEY)
    except Exception as exc:
        logger.warning("[node-release] load snapshot failed: {}", exc)
        return
    if isinstance(stored, dict) and isinstance(stored.get("assets"), list):
        _snapshot = copy.deepcopy(stored)
        logger.info("[node-release] loaded snapshot version={}", _snapshot.get("version") or "(empty)")


async def get_latest_release() -> dict[str, Any]:
    """返回当前缓存的 version.json（或空骨架）。永远不抛。"""
    return copy.deepcopy(_snapshot)


def _raw_url() -> str:
    settings = mp_config.consumer_settings
    return (
        f"https://raw.githubusercontent.com/{quote(settings.github_owner, safe='')}/"
        f"{quote(settings.github_repo, safe='')}/{quote(settings.github_branch or 'main', safe='')}/"
        f"node-releases/version.json"
    )


def select_upgrade_assets(latest: dict[str, Any], *, node_role: str, os_name: str, arch: str) -> dict[str, Any]:
    """从 version.json 选出该节点升级所需的 runtime 资产与节点程序资产。

    返回 ``{version, version_notes, release_tag, runtime, node}``；缺资产的位为 None。
    调用方据此判断"是否可升级"以及"缺哪一项"。
    """
    assets = [a for a in (latest.get("assets") or []) if isinstance(a, dict)]
    role = (node_role or "").strip()
    wanted_node_role = "management" if role in ("management", "passive_management") else "execution"

    runtime_asset = None
    node_asset = None
    for asset in assets:
        if asset.get("role") == "runtime" and asset.get("platform") == os_name and asset.get("arch") == arch:
            runtime_asset = asset
        elif asset.get("role") == wanted_node_role and asset.get("platform") == os_name and asset.get("arch") == arch:
            node_asset = asset

    return {
        "version": str(latest.get("version") or ""),
        "version_notes": str(latest.get("version_notes") or ""),
        "release_tag": str(latest.get("release_tag") or ""),
        "runtime": runtime_asset,
        "node": node_asset,
    }


async def refresh(*, publish: bool = True) -> dict[str, Any]:
    global _snapshot
    settings = mp_config.consumer_settings
    if not settings.enabled or "node-versions" not in settings.modules:
        return {"ok": False, "error": "节点版本源未启用", **await get_latest_release()}
    async with _lock:
        try:
            timeout = aiohttp.ClientTimeout(total=FETCH_TIMEOUT_SECONDS)
            async with aiohttp.ClientSession(timeout=timeout, headers={"User-Agent": "model-api-node-release"}) as session:
                async with session.get(_raw_url()) as response:
                    if response.status != 200:
                        raise RuntimeError(f"version.json returned HTTP {response.status}")
                    raw = await response.content.read(MAX_FILE_BYTES + 1)
                    if len(raw) > MAX_FILE_BYTES:
                        raise RuntimeError(f"version.json exceeds {MAX_FILE_BYTES} bytes")
                    data = json.loads(raw.decode("utf-8"))
            errors = validate_node_release(data)
            if errors:
                raise RuntimeError("version.json invalid: " + "; ".join(errors))
            now = _dt.datetime.now(_dt.timezone.utc).isoformat()
            next_snapshot = {**data, "updated_at": data.get("updated_at") or now, "stale": False, "fetched_at": now}
            await PostgresClient.set_config(SNAPSHOT_KEY, next_snapshot)
            _snapshot = copy.deepcopy(next_snapshot)
            if publish:
                import runtime_sync
                await runtime_sync.publish(runtime_sync.EVENT_NODE_RELEASE, "__all__")
            logger.info("[node-release] synced version={}", _snapshot.get("version") or "(empty)")
            return {"ok": True, **copy.deepcopy(_snapshot)}
        except Exception as exc:
            _snapshot["stale"] = True
            logger.warning("[node-release] refresh failed; keeping last snapshot: {}", exc)
            return {"ok": False, "error": str(exc), **copy.deepcopy(_snapshot)}


async def reload_from_db() -> None:
    await load_snapshot()


async def sync_loop() -> None:
    interval = max(60, int(os.getenv("NODE_RELEASE_SYNC_INTERVAL", str(DEFAULT_SYNC_SECONDS))))
    while True:
        try:
            await refresh()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("[node-release] sync cycle failed: {}", exc)
        await asyncio.sleep(interval)
