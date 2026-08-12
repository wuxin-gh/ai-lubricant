"""预同步并缓存统一渠道目录。

GitHub 仅是渠道定义发布源；添加渠道时前端只读本模块的本地快照。远端失败时
保留 PostgreSQL 中最后一次成功快照，系统内置渠道与通用渠道始终可用。
"""
from __future__ import annotations

import asyncio
import copy
import datetime as dt
import json
import os
from typing import Any, Callable
from urllib.parse import quote

import aiohttp
from loguru import logger

from channel import default_config_with_chat_protocols
from db import PostgresClient

from . import config as mp_config
from .validator import validate_manifest

SNAPSHOT_KEY = "channel_catalog_snapshot"
MAX_FILE_BYTES = 256 * 1024
FETCH_TIMEOUT_SECONDS = 20
DEFAULT_SYNC_SECONDS = 600

_lock = asyncio.Lock()
_snapshot: dict[str, Any] = {"remote_items": [], "updated_at": "", "stale": True}
_builtin_loader: Callable[[], list[dict[str, Any]]] | None = None


def configure_builtin_loader(loader: Callable[[], list[dict[str, Any]]]) -> None:
    global _builtin_loader
    _builtin_loader = loader


def _default_protocol_path(protocol: str) -> str:
    return {
        "openai": "/v1/chat/completions",
        "anthropic": "/v1/messages",
        "responses": "/v1/responses",
        "gemini": "/v1beta/models/{model}:{method}",
    }.get(protocol, "/v1/chat/completions")


def _preset_from_config(cfg: dict[str, Any]) -> dict[str, Any]:
    normalized = default_config_with_chat_protocols(copy.deepcopy(cfg)) or {}
    rows = normalized.get("chat_protocols")
    if not isinstance(rows, list) or not rows:
        proto = str(cfg.get("protocol") or "openai").lower()
        rows = [{
            "enabled": True,
            "protocol": proto,
            "path": str(cfg.get("chat_path") or _default_protocol_path(proto)),
            "upstream_stream": cfg.get("upstream_stream", True),
            "client_preset": str(cfg.get("client_preset") or "none"),
            "system_type": "auto",
            "send_reasoning_content": cfg.get("send_reasoning_content") is not False,
            "models": [],
        }]
    return {
        "remark": str(cfg.get("remark") or ""),
        "tags": list(cfg.get("tags") or []),
        "enabled": cfg.get("enabled", True) is not False,
        "base_url": str(cfg.get("base_url") or ""),
        "models_path": str(cfg.get("models_path") or ""),
        "image_path": str(cfg.get("image_path") or "/v1/images/generations"),
        "video_path": str(cfg.get("video_path") or "/v1/videos/generations"),
        "speech_path": str(cfg.get("speech_path") or "/v1/audio/speech"),
        "timeout": int(cfg.get("timeout") or 600),
        "retry_count": cfg.get("retry_count"),
        "extra_retry_status_codes": list(cfg.get("extra_retry_status_codes") or []),
        "billing_mode": str(cfg.get("billing_mode") or "token"),
        "chat_protocols": rows,
        "rate_limit": dict(cfg.get("rate_limit") or {}),
        "account_priority": int(cfg.get("account_priority") or 0),
        "account_weight": int(cfg.get("account_weight") or 1),
        "auto_update_models": bool(cfg.get("auto_update_models", False)),
        "freeze_policy": copy.deepcopy(cfg.get("freeze_policy") or {"enabled": True, "rules": []}),
    }


def _generic_entry() -> dict[str, Any]:
    return {
        "id": "custom",
        "name": "自定义渠道",
        "description": "配置任意 OpenAI、Anthropic、Responses 或 Gemini 兼容服务",
        "category": "通用",
        "tags": ["兼容接口"],
        "builtin_type": "",
        "preset": {
            "remark": "",
            "enabled": True,
            "billing_mode": "token",
            "base_url": "",
            "timeout": 600,
            "chat_protocols": [{
                "enabled": True,
                "protocol": "openai",
                "path": "/v1/chat/completions",
                "upstream_stream": "auto",
                "client_preset": "none",
                "system_type": "auto",
                "send_reasoning_content": True,
                "models": [],
            }],
            "models_path": "/v1/models",
            "image_path": "/v1/images/generations",
            "video_path": "/v1/videos/generations",
            "speech_path": "/v1/audio/speech",
        },
    }


def _system_entries() -> list[dict[str, Any]]:
    if _builtin_loader is None:
        return []
    try:
        return copy.deepcopy(_builtin_loader())
    except Exception as exc:
        logger.warning("[channel-catalog] build system entries failed: {}", exc)
        return []


def _resolve_header_names(items: list[dict[str, Any]], templates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by_name: dict[str, list[str]] = {}
    for template in templates:
        name = str(template.get("name") or "").strip()
        template_id = str(template.get("id") or "").strip()
        if name and template_id:
            by_name.setdefault(name, []).append(template_id)
    result = copy.deepcopy(items)
    for item in result:
        warnings: list[str] = []
        rows = (item.get("preset") or {}).get("chat_protocols") or []
        for row in rows:
            name = str(row.pop("header_template_name", "") or "").strip()
            if not name:
                continue
            matches = by_name.get(name, [])
            if len(matches) == 1:
                row["header_template"] = matches[0]
            else:
                row["header_template"] = ""
                warnings.append(f"未解析到唯一的本地 Header 模板「{name}」，请手动选择")
        if warnings:
            item.setdefault("preset", {})["template_warnings"] = warnings
    return result


async def get_catalog() -> dict[str, Any]:
    remote = copy.deepcopy(_snapshot.get("remote_items") or [])
    merged: dict[str, dict[str, Any]] = {"custom": _generic_entry()}
    for item in _system_entries():
        merged[str(item.get("id") or item.get("builtin_type"))] = item
    for item in remote:
        builtin_type = str(item.get("builtin_type") or "")
        key = builtin_type or str(item.get("id") or "")
        if not key:
            continue
        if builtin_type and key in merged:
            base = merged[key]
            preset = {**(base.get("preset") or {}), **(item.get("preset") or {})}
            merged[key] = {**base, **item, "id": key, "builtin_type": builtin_type, "preset": preset}
        else:
            merged[key] = item
    templates = await PostgresClient.get_header_templates()
    items = _resolve_header_names(list(merged.values()), templates)
    return {
        "items": items,
        "updated_at": _snapshot.get("updated_at") or "",
        "stale": bool(_snapshot.get("stale", True)),
    }


async def load_snapshot() -> None:
    global _snapshot
    try:
        stored = await PostgresClient.get_config(SNAPSHOT_KEY)
    except Exception as exc:
        logger.warning("[channel-catalog] load snapshot failed: {}", exc)
        return
    if isinstance(stored, dict) and isinstance(stored.get("remote_items"), list):
        _snapshot = copy.deepcopy(stored)
        logger.info("[channel-catalog] loaded {} remote channels from snapshot", len(_snapshot["remote_items"]))


def _raw_url(path: str) -> str:
    settings = mp_config.settings
    return (
        f"https://raw.githubusercontent.com/{quote(settings.github_owner, safe='')}/"
        f"{quote(settings.github_repo, safe='')}/{quote(settings.github_branch or 'main', safe='')}/{path}"
    )


async def _fetch_json(session: aiohttp.ClientSession, path: str) -> Any:
    async with session.get(_raw_url(path)) as response:
        if response.status != 200:
            raise RuntimeError(f"{path} returned HTTP {response.status}")
        raw = await response.content.read(MAX_FILE_BYTES + 1)
        if len(raw) > MAX_FILE_BYTES:
            raise RuntimeError(f"{path} exceeds {MAX_FILE_BYTES} bytes")
        return json.loads(raw.decode("utf-8"))


def _manifest_entry(manifest: dict[str, Any]) -> dict[str, Any]:
    resource = manifest.get("resource") or {}
    channel = copy.deepcopy(resource.get("channel") or {})
    builtin_type = str(channel.pop("builtin_type", "") or "").strip()
    channel["freeze_policy"] = copy.deepcopy(resource.get("freeze_policy") or {"enabled": True, "rules": []})
    return {
        "id": str(manifest.get("id") or ""),
        "name": str(manifest.get("display_name") or manifest.get("name") or manifest.get("id") or ""),
        "description": str(manifest.get("summary") or manifest.get("description") or ""),
        "category": str(manifest.get("category") or ""),
        "tags": list(manifest.get("tags") or []),
        "icon": str(manifest.get("icon") or "").strip(),
        "builtin_type": builtin_type,
        "preset": channel,
    }


async def refresh(*, publish: bool = True) -> dict[str, Any]:
    global _snapshot
    settings = mp_config.settings
    if not settings.enabled or "channels" not in settings.modules:
        return {"ok": False, "error": "渠道目录源未启用", **await get_catalog()}
    async with _lock:
        try:
            timeout = aiohttp.ClientTimeout(total=FETCH_TIMEOUT_SECONDS)
            async with aiohttp.ClientSession(timeout=timeout, headers={"User-Agent": "model-api-channel-catalog"}) as session:
                index = await _fetch_json(session, f"modules/channels/{settings.index_name}")
                rows = index.get("items") if isinstance(index, dict) else None
                if not isinstance(rows, list):
                    raise RuntimeError("channels index.items must be an array")
                visible = [row for row in rows if isinstance(row, dict) and row.get("status") not in ("hidden", "deleted", "draft")]
                semaphore = asyncio.Semaphore(6)

                async def load(row: dict[str, Any]) -> dict[str, Any]:
                    raw_id = str(row.get("id") or "")
                    path = str(row.get("item_path") or f"modules/channels/items/{raw_id.replace('/', '.')}.json")
                    async with semaphore:
                        manifest = await _fetch_json(session, path)
                    errors = validate_manifest("channels", manifest)
                    if errors:
                        raise RuntimeError(f"{raw_id}: {'; '.join(errors)}")
                    return _manifest_entry(manifest)

                remote_items = await asyncio.gather(*(load(row) for row in visible))
            now = dt.datetime.now(dt.timezone.utc).isoformat()
            next_snapshot = {"remote_items": remote_items, "updated_at": now, "stale": False}
            await PostgresClient.set_config(SNAPSHOT_KEY, next_snapshot)
            _snapshot = copy.deepcopy(next_snapshot)
            if publish:
                import runtime_sync
                await runtime_sync.publish(runtime_sync.EVENT_CHANNEL_CATALOG, "__all__")
            logger.info("[channel-catalog] synced {} remote channels", len(remote_items))
            return {"ok": True, **await get_catalog()}
        except Exception as exc:
            _snapshot["stale"] = True
            logger.warning("[channel-catalog] refresh failed; keeping last snapshot: {}", exc)
            return {"ok": False, "error": str(exc), **await get_catalog()}


async def reload_from_db() -> None:
    await load_snapshot()


async def sync_loop() -> None:
    """按市场源配置的自动同步开关与周期跑；配置改了下一轮即生效。

    环境变量 ``CHANNEL_CATALOG_SYNC_INTERVAL``（秒）仍作为兜底下限，管理端配的分钟数
    优先。关掉自动同步后循环不退出，只是不再拉取（管理端随时能再打开）。
    """
    from .source_config import DEFAULT_SYNC_INTERVAL_MINUTES, get_source_config_async

    env_interval = max(60, int(os.getenv("CHANNEL_CATALOG_SYNC_INTERVAL", str(DEFAULT_SYNC_SECONDS))))
    while True:
        interval = env_interval
        try:
            source = await get_source_config_async()
            interval = max(60, int(source.get("sync_interval_minutes") or DEFAULT_SYNC_INTERVAL_MINUTES) * 60)
            if source.get("auto_sync_enabled", True) is not False:
                await refresh()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("[channel-catalog] sync cycle failed: {}", exc)
        await asyncio.sleep(interval)
