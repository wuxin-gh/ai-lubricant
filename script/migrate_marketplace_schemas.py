"""One-shot migration: rewrite legacy model-api.* marketplace schemas.

品牌改名（2026-08-30）前发布的市场文件顶层 ``schema`` 仍写
``model-api.node-version/v1`` 等旧值。本脚本把它们精确替换为
``ai-lubricant.*``，只动顶层 schema 字段，不改 id/version/digest/时间戳。
跑完后即可删除 validator 的旧值双认逻辑。

Dry-run 默认：只列出待改文件。``--push`` 才会写 GitHub 仓库（每文件一个
commit）；``--touch-index`` 额外重建受影响模块的 index.json，让管理端
立刻看到新 schema。
"""
from __future__ import annotations

import argparse
import asyncio
import io
import json
import sys
from pathlib import Path

# ``python script/migrate_marketplace_schemas.py`` puts script/ on sys.path;
# add repo root so the live marketplace package is importable.
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "server") not in sys.path:
    sys.path.insert(0, str(ROOT / "server"))
# marketplace github client lazily imports providers.proxy_manager, which imports
# the top-level modules; load .env the same way the server does before first use.
from dotenv_loader import load_project_env  # noqa: E402

load_project_env()

# Windows consoles commonly use GBK; force stdout so file lists are portable.
sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace")

from monkeycode_compat.marketplace import config as mp_config
from monkeycode_compat.marketplace.github import MarketplaceGitHub
from monkeycode_compat.marketplace.validator import (
    MARKET_INDEX_SCHEMA,
    index_path,
    index_summary,
    validate_manifest,
)

# 精确替换表：只认这几个完整字符串，不做子串替换。
SCHEMA_MIGRATIONS = {
    "model-api.channel-template/v1": "ai-lubricant.channel-template/v1",
    "model-api.node-version/v1": "ai-lubricant.node-version/v1",
    "model-api.node-release/v1": "ai-lubricant.node-release/v1",
    "model-api.mobile-version/v1": "ai-lubricant.mobile-version/v1",
    "model-api.mobile-release/v1": "ai-lubricant.mobile-release/v1",
}

# 逐模块：index 里的 item 文件 + 每版本 release manifest + 根 version.json。
MODULE_SPECS = {
    "channels": {
        "item_dir_items": "items",
        "release_dirs": [],
        "version_files": [],
    },
    "node-versions": {
        "item_dir_items": "items",
        "release_dirs": ["node-releases"],
        "version_files": ["node-releases/version.json"],
    },
    "mobile-versions": {
        "item_dir_items": "items",
        "release_dirs": ["mobile-releases"],
        "version_files": ["mobile-releases/version.json"],
    },
}


def _needs_migration(data: dict) -> str | None:
    """Return the legacy schema value if this document needs rewriting."""
    schema = data.get("schema")
    if isinstance(schema, str) and schema in SCHEMA_MIGRATIONS:
        return schema
    return None


async def _collect(client: MarketplaceGitHub) -> list[tuple[str, dict, str]]:
    """List every (path, document, legacy_schema) that still writes model-api.*."""
    pending: list[tuple[str, dict, str]] = []

    async def scan_index_items(module: str) -> dict:
        try:
            index, _sha = await client.read_json(index_path(module, mp_config.settings.index_name), use_cache=False)
        except Exception:  # noqa: BLE001 - 仓库尚无该模块（404）
            return {}
        for item in (index or {}).get("items", []) or []:
            raw_id = str(item.get("id") or "")
            if not raw_id:
                continue
            path = item.get("item_path") or f"modules/{module}/items/{raw_id.replace('/', '.')}.json"
            try:
                data, _ = await client.read_json_or_none(path, use_cache=False)
            except Exception:  # noqa: BLE001 - 个别历史 item 已删除
                continue
            if isinstance(data, dict):
                legacy = _needs_migration(data)
                if legacy:
                    pending.append((path, data, legacy))
        return index or {}

    async def scan_release_dir(dir_root: str) -> None:
        # 每个版本目录 manifest.json + 根指针 version.json 都可能带旧 schema。
        for candidate in (f"{dir_root}/version.json",):
            try:
                data, _ = await client.read_json_or_none(candidate, use_cache=False)
            except Exception:  # noqa: BLE001 - 仓库无该模块时跳过（404）
                continue
            if isinstance(data, dict):
                legacy = _needs_migration(data)
                if legacy:
                    pending.append((candidate, data, legacy))

    for module in MODULE_SPECS:
        index = await scan_index_items(module)
        for vf in MODULE_SPECS[module]["version_files"]:
            await scan_release_dir(vf)
        # 逐版本 release manifest：从 index items 的 release_tag 派生目录名。
        for item in (index or {}).get("items", []) or []:
            tag = str(item.get("release_tag") or "")
            version = str(item.get("latest_version") or item.get("version") or "")
            for v in {tag, version}:
                if not v:
                    continue
                for root in MODULE_SPECS[module]["release_dirs"]:
                    path = f"{root}/{v}/manifest.json"
                    data, _ = await client.read_json_or_none(path, use_cache=False)
                    if isinstance(data, dict):
                        legacy = _needs_migration(data)
                        if legacy:
                            pending.append((path, data, legacy))
    return pending


async def main(push: bool, touch_index: bool) -> int:
    client = MarketplaceGitHub(mp_config.settings)
    pending = await _collect(client)
    if not pending:
        print("no legacy model-api.* schemas found; nothing to do")
        return 0

    print(f"found {len(pending)} files still using model-api.* schemas:")
    for path, data, legacy in pending:
        print(f"  {path}: {legacy} -> {SCHEMA_MIGRATIONS[legacy]}")

    if not push:
        print("\ndry-run only; pass --push to rewrite them on GitHub")
        return 0

    rewritten: dict[str, list[str]] = {}
    for path, data, legacy in pending:
        data = dict(data)
        data["schema"] = SCHEMA_MIGRATIONS[legacy]
        module = path.split("/", 2)[1] if path.startswith("modules/") else ""
        errors = validate_manifest(module, data) if module in MODULE_SPECS else []
        if errors:
            print(f"  SKIP {path}: canonical schema validation failed: {errors}")
            continue
        await client.write_json(path, data, f"migrate schema {legacy} -> {data['schema']} ({path})")
        rewritten.setdefault(module or path.split("/")[0], []).append(path)
        print(f"  OK  {path}")

    if touch_index and rewritten:
        for module in MODULE_SPECS:
            if module not in rewritten:
                continue
            index, _sha = await client.read_json(index_path(module, mp_config.settings.index_name), use_cache=False)
            items = []
            for item in (index or {}).get("items", []) or []:
                raw_id = str(item.get("id") or "")
                path = item.get("item_path") or f"modules/{module}/items/{raw_id.replace('/', '.')}.json"
                data, _ = await client.read_json_or_none(path, use_cache=False)
                if isinstance(data, dict):
                    items.append(index_summary(module, data))
            index.update({
                "schema": MARKET_INDEX_SCHEMA,
                "module": module,
                "items": sorted(items, key=lambda it: str(it.get("id") or "")),
            })
            await client.write_json(index_path(module, mp_config.settings.index_name), index, f"migrate: rebuild {module} index after schema rename")
            print(f"  index rebuilt: modules/{module}/{mp_config.settings.index_name}")

    print("done")
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--push", action="store_true", help="actually write to GitHub (default: dry-run)")
    parser.add_argument("--touch-index", action="store_true", help="after push, rebuild affected module indexes")
    args = parser.parse_args()
    raise SystemExit(asyncio.run(main(args.push, args.touch_index)))
