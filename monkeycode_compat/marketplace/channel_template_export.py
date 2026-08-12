"""将本地 provider 基础配置导出为不含账号/密钥的渠道市场模板。"""
from __future__ import annotations

import hashlib
import re
from typing import Any
from urllib.parse import urlsplit, urlunsplit

SCHEMA = "model-api.channel-template/v1"
_SAFE_RE = re.compile(r"[^a-z0-9._-]+")
_BUILTIN_BASE_URLS = {"xiaomi": "https://aistudio.xiaomimimo.com"}


def _safe_base_url(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    parsed = urlsplit(text)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return ""
    host = parsed.hostname
    if parsed.port:
        host += f":{parsed.port}"
    return urlunsplit((parsed.scheme, host, parsed.path.rstrip("/"), "", ""))


def _slug(value: str) -> str:
    normalized = _SAFE_RE.sub("-", value.lower()).strip("-._")
    return (normalized or hashlib.sha256(value.encode()).hexdigest()[:16])[:120]


def _string_list(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return list(dict.fromkeys(str(item).strip() for item in value if str(item).strip()))


def resolve_requested_providers(requested: Any, available: Any) -> tuple[list[str], list[str]]:
    """把「从当前平台导入」弹框勾选的渠道收敛成最终要导出的清单。

    返回 ``(selected, unknown)``：``requested`` 为空/非列表时导出全部可用渠道
    （脚本与旧调用方沿用此行为）；否则按勾选项去重排序，并把不在 ``available``
    里的挑出来交给调用方报错。纯函数，便于单测。
    """
    avail = {str(name) for name in (available or [])}
    if not isinstance(requested, list) or not requested:
        return sorted(avail), []
    picked = list(dict.fromkeys(str(name).strip() for name in requested if str(name).strip()))
    selected = sorted(set(picked) & avail)
    unknown = [name for name in picked if name not in avail]
    return selected, unknown


def _protocol_rows(cfg: dict) -> list[dict]:
    raw = cfg.get("chat_protocols") or cfg.get("endpoint_configs") or []
    rows = []
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict):
            continue
        rows.append({
            "enabled": item.get("enabled") is not False,
            "protocol": str(item.get("protocol") or "openai").strip().lower(),
            "path": str(item.get("path") or "").strip(),
            "upstream_stream": item.get("upstream_stream", True),
            "client_preset": str(item.get("client_preset") or "none"),
            "system_type": str(item.get("system_type") or "auto"),
            "send_reasoning_content": item.get("send_reasoning_content") is not False,
            "models": _string_list(item.get("models")),
        })
    return rows


def _freeze_policy(policy: dict) -> dict:
    raw = policy.get("freeze_policy") if isinstance(policy, dict) else {}
    raw = raw if isinstance(raw, dict) else {}
    rules = []
    for item in raw.get("rules") or []:
        if not isinstance(item, dict):
            continue
        rules.append({
            "condition": str(item.get("condition") or "status_code"),
            "key": str(item.get("key") or ""),
            "operator": str(item.get("operator") or "=="),
            "value": str(item.get("value") or ""),
            "freeze_mode": str(item.get("freeze_mode") or "fixed_duration"),
            "freeze_seconds": max(0, int(item.get("freeze_seconds") or 60)),
        })
    return {"enabled": raw.get("enabled") is not False, "rules": rules}


def build_manifest(name: str, cfg: dict, policy: dict) -> dict:
    display_name = str(cfg.get("remark") or name).strip() or name
    channel: dict[str, Any] = {
        "name": display_name,
        "enabled": cfg.get("enabled") is not False,
        "base_url": _safe_base_url(cfg.get("base_url") or _BUILTIN_BASE_URLS.get(name, "")),
        "billing_mode": "request" if cfg.get("billing_mode") == "request" else "token",
        "timeout": max(1, min(3600, int(cfg.get("timeout") or 600))),
        "retry_count": cfg.get("retry_count"),
        "extra_retry_status_codes": [int(code) for code in (cfg.get("extra_retry_status_codes") or []) if isinstance(code, int) and 100 <= code <= 599],
        "chat_protocols": _protocol_rows(cfg),
        "models_path": str(cfg.get("models_path") or ""),
        "image_path": str(cfg.get("image_path") or ""),
        "video_path": str(cfg.get("video_path") or ""),
        "speech_path": str(cfg.get("speech_path") or ""),
        "rate_limit": dict(cfg.get("rate_limit") or {}),
        "auto_update_models": bool(cfg.get("auto_update_models", False)),
    }
    if channel["retry_count"] is not None:
        channel["retry_count"] = max(0, min(10, int(channel["retry_count"])))
    item_id = f"local.{_slug(name)}"
    return {
        "schema": SCHEMA, "id": item_id, "kind": "channel_template", "name": _slug(name),
        "display_name": display_name,
        "summary": f"由当前 model-api 渠道“{display_name}”导出的可移植配置模板",
        "publisher": "local-model-api", "category": str(cfg.get("builtin_type") or cfg.get("type") or "custom"),
        "tags": _string_list(cfg.get("tags")), "version": "1.0.0", "status": "published",
        "resource": {"type": "channel_template", "channel": channel, "freeze_policy": _freeze_policy(policy)},
    }
