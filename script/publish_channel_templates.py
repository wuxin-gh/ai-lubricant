"""Publish all persisted channel configurations as safe marketplace templates.

Dry-run is the default.  Pass ``--push`` to write manifests and the merged
``modules/channels/index.json`` to the configured GitHub marketplace repository.
Credentials/accounts and installation-local IDs are never exported.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import io
import json
import re
import sys

# Windows consoles commonly use GBK; force stdout/stderr so JSON reports and
# validation messages are portable when redirected or consumed by other tools.
sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace")
import sys
from urllib.parse import urlsplit, urlunsplit
from typing import Any

import config
from db import PostgresClient
from limit_policy_store import get_effective_provider_policy
from monkeycode_compat.marketplace import config as marketplace_config
from monkeycode_compat.marketplace.github import MarketplaceGitHub
from monkeycode_compat.marketplace.validator import (
    MARKET_INDEX_SCHEMA,
    empty_index,
    index_path,
    index_summary,
    item_path,
    validate_manifest,
)

MODULE = "channels"
SCHEMA = "ai-lubricant.channel-template/v1"
_SAFE_RE = re.compile(r"[^a-z0-9._-]+")
_BUILTIN_BASE_URLS = {"xiaomi": "https://aistudio.xiaomimimo.com"}


def _safe_base_url(value: Any) -> str:
    """Return origin+path only; credentials, query and fragment never leave the host."""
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
    if not normalized:
        normalized = hashlib.sha256(value.encode("utf-8")).hexdigest()[:16]
    return normalized[:120]


def _string_list(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return list(dict.fromkeys(str(item).strip() for item in value if str(item).strip()))


def _protocol_rows(cfg: dict) -> list[dict]:
    raw = cfg.get("chat_protocols") or cfg.get("endpoint_configs") or []
    rows: list[dict] = []
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict):
            continue
        protocol = str(item.get("protocol") or "openai").strip().lower()
        path = str(item.get("path") or "").strip()
        # The template contract intentionally excludes header_template and local
        # header IDs.  A portable semantic name may be exported when present.
        row = {
            "enabled": item.get("enabled") is not False,
            "protocol": protocol,
            "path": path,
            "upstream_stream": item.get("upstream_stream", True),
            "client_preset": str(item.get("client_preset") or "none"),
            "system_type": str(item.get("system_type") or "auto"),
            "send_reasoning_content": item.get("send_reasoning_content") is not False,
            "models": _string_list(item.get("models")),
        }
        header_name = str(item.get("header_template_name") or "").strip()
        if header_name:
            row["header_template_name"] = header_name
        rows.append(row)
    return rows


def _freeze_policy(policy: dict) -> dict:
    raw = policy.get("freeze_policy") if isinstance(policy, dict) else {}
    raw = raw if isinstance(raw, dict) else {}
    rules: list[dict] = []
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
    protocols = _protocol_rows(cfg)
    channel: dict[str, Any] = {
        "name": display_name,
        "enabled": cfg.get("enabled") is not False,
        "base_url": _safe_base_url(cfg.get("base_url") or _BUILTIN_BASE_URLS.get(name, "")),
        "billing_mode": "request" if cfg.get("billing_mode") == "request" else "token",
        "timeout": max(1, min(3600, int(cfg.get("timeout") or 120))),
        "retry_count": cfg.get("retry_count"),
        "extra_retry_status_codes": [
            int(code) for code in (cfg.get("extra_retry_status_codes") or [])
            if isinstance(code, int) and 100 <= code <= 599
        ],
        "chat_protocols": protocols,
        "models_path": str(cfg.get("models_path") or ""),
        "image_path": str(cfg.get("image_path") or ""),
        "video_path": str(cfg.get("video_path") or ""),
        "speech_path": str(cfg.get("speech_path") or ""),
    }
    # null retry_count is portable and means provider/default policy.
    if channel["retry_count"] is not None:
        channel["retry_count"] = max(0, min(10, int(channel["retry_count"])))
    tags = _string_list(cfg.get("tags"))
    item_id = f"local.{_slug(name)}"
    return {
        "schema": SCHEMA,
        "id": item_id,
        "kind": "channel_template",
        "name": _slug(name),
        "display_name": display_name,
        "summary": f"由当前 ai-lubricant 渠道“{display_name}”导出的可移植配置模板",
        "publisher": "local-ai-lubricant",
        "category": str(cfg.get("builtin_type") or cfg.get("type") or "custom"),
        "tags": tags,
        "version": "1.0.0",
        "status": "published",
        "resource": {
            "type": "channel_template",
            "channel": channel,
            "freeze_policy": _freeze_policy(policy),
        },
    }


async def collect() -> tuple[list[dict], list[dict]]:
    await PostgresClient.init(lightweight=True)
    providers = await config.Config.get_providers()
    manifests: list[dict] = []
    failed: list[dict] = []
    for name, cfg in sorted((providers or {}).items()):
        cfg = cfg if isinstance(cfg, dict) else {}
        try:
            policy = await get_effective_provider_policy(name, refresh=True)
            manifest = build_manifest(name, cfg, policy)
            errors = validate_manifest(MODULE, manifest)
            if not manifest["resource"]["channel"]["base_url"]:
                errors.append("resource.channel.base_url 必填")
            if errors:
                failed.append({"provider": name, "errors": errors})
            else:
                manifests.append(manifest)
        except Exception as exc:  # one bad channel must not hide the rest
            failed.append({"provider": name, "errors": [str(exc)]})
    return manifests, failed


async def remote_plan(manifests: list[dict]) -> dict:
    settings = marketplace_config.reload_settings()
    if not settings.enabled:
        return {"existing": [], "create": [m["id"] for m in manifests], "update": []}
    client = MarketplaceGitHub(settings)
    got = await client.read_json_or_none(index_path(MODULE, settings.index_name))
    index = got[0] if got and isinstance(got[0], dict) else empty_index(MODULE)
    existing = {
        str(item.get("id")) for item in (index.get("items") or [])
        if isinstance(item, dict) and item.get("id")
    }
    ids = [str(m["id"]) for m in manifests]
    return {
        "existing": sorted(existing),
        "create": sorted(item_id for item_id in ids if item_id not in existing),
        "update": sorted(item_id for item_id in ids if item_id in existing),
    }


async def publish(manifests: list[dict]) -> dict:
    settings = marketplace_config.reload_settings()
    if not settings.writable:
        raise RuntimeError("市场仓库未配置可写 github_token")
    if MODULE not in settings.modules:
        raise RuntimeError(f"市场 modules 未启用 {MODULE}")
    client = MarketplaceGitHub(settings)
    got = await client.read_json_or_none(index_path(MODULE, settings.index_name))
    index = got[0] if got and isinstance(got[0], dict) else empty_index(MODULE)
    by_id = {
        str(item.get("id")): item
        for item in (index.get("items") or [])
        if isinstance(item, dict) and item.get("id")
    }
    written: list[str] = []
    for manifest in manifests:
        item_id = str(manifest["id"])
        await client.write_json(
            item_path(MODULE, item_id.replace("/", ".")),
            manifest,
            f"market(channels): publish {item_id}",
        )
        by_id[item_id] = index_summary(MODULE, manifest)
        written.append(item_id)
    index = {
        **index,
        "schema": MARKET_INDEX_SCHEMA,
        "module": MODULE,
        "items": sorted(by_id.values(), key=lambda item: str(item.get("id") or "")),
    }
    await client.write_json(
        index_path(MODULE, settings.index_name),
        index,
        f"market(channels): publish {len(written)} local templates",
    )
    return {"written": written, "index_count": len(index["items"])}


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--push", action="store_true", help="write templates to the configured GitHub repository")
    parser.add_argument("--json", action="store_true", help="print full sanitized manifests")
    args = parser.parse_args()
    manifests, failed = await collect()
    report: dict[str, Any] = {
        "mode": "push" if args.push else "dry-run",
        "valid": [{"provider": m["resource"]["channel"]["name"], "id": m["id"]} for m in manifests],
        "failed": failed,
        "remote_plan": await remote_plan(manifests),
    }
    if args.json:
        report["manifests"] = manifests
    if args.push:
        report["result"] = await publish(manifests)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    await PostgresClient.close()
    return 1 if failed else 0


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    raise SystemExit(asyncio.run(main()))
