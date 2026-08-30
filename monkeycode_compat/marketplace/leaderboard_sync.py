"""外部榜单同步（Agent-Leaderboard）。

**只有配置了市场管理并显式打开 ``leaderboard_sync_enabled`` 的部署才会运行。**
其余部署只消费已配置的市场仓库，不抓外部榜单——所以这里所有入口都先查开关，
关闭时直接返回，不建连接、不写库。

同步做的事只有一件：把上游「仓库元数据」落成候选池草稿。它**从不发布**，
``upsert_item`` 也永不改已发布行的状态。发布始终是管理员的显式点击。

归类口径（关键，别按 board 直接映射模块）：上游 board 是**主题**（skills / mcp /
prompts / frameworks / research），我们的四类是**安装形态**（mcp / skill / prompt /
plugin）。一个 skills 榜的仓库可能是插件包，一个 mcp 榜的第一名可能只是 awesome
目录。所以这里只做保守预归类 + 打标签，最终归类由管理员收口。
"""
from __future__ import annotations

import asyncio
import base64
import json
import re
from datetime import datetime, timezone
from typing import Any

import aiohttp
from loguru import logger

from . import config as mp_config
from .source_config import (
    DEFAULT_LEADERBOARD_BOARDS,
    DEFAULT_LEADERBOARD_REPO,
    get_source_config_async,
)

# board -> 上游数据文件。全同步这五个（frameworks/research 也拉，但多为仅浏览）。
BOARD_FILES = {
    "skills": "data/data.json",
    "mcp": "data/mcp_data.json",
    "prompts": "data/prompts_data.json",
    "frameworks": "data/frameworks_data.json",
    "research": "data/auto_research_data.json",
}

# frameworks / research 的绝大多数是开发库（langchain）或独立研究程序，
# 不是给编辑器装的扩展——四类里没有它们的安装形态，默认仅浏览。
_BROWSE_ONLY_BOARDS = frozenset({"frameworks", "research"})

# awesome 目录：一篇 README 列别人的东西，本身不是可装物。命名与描述都很有辨识度。
_DIRECTORY_RE = re.compile(
    r"\bawesome\b|\bcurated\b|\bcollection\b|\blist of\b|\bdirectory\b|\bresources\b",
    re.IGNORECASE,
)

_FETCH_TIMEOUT = aiohttp.ClientTimeout(total=120)
_MAX_BYTES = 32 * 1024 * 1024  # 上游单个 board 文件最大 ~16MB

_lock = asyncio.Lock()
_last_result: dict[str, Any] = {"ran_at": "", "ok": None, "detail": "从未同步"}


def last_result() -> dict[str, Any]:
    return dict(_last_result)


async def _settings() -> dict[str, Any]:
    return await get_source_config_async()


async def is_enabled() -> bool:
    """同步开关。未配置市场仓库时也视为关闭——没有市场就没有候选池的意义。"""
    source = await _settings()
    if not source.get("leaderboard_sync_enabled"):
        return False
    return bool(mp_config.settings.enabled)


def resolve_boards(source: dict[str, Any]) -> list[str]:
    """要同步的 board 列表（过滤掉不认识的名字）。"""
    raw = str(source.get("leaderboard_boards") or DEFAULT_LEADERBOARD_BOARDS)
    boards = [b.strip() for b in raw.split(",") if b.strip()]
    return [b for b in boards if b in BOARD_FILES]


def _repo(source: dict[str, Any]) -> str:
    return str(source.get("leaderboard_repo") or DEFAULT_LEADERBOARD_REPO).strip()


async def _fetch_board(session: aiohttp.ClientSession, repo: str, path: str) -> Any:
    """取一个 board 的 JSON。

    走 GitHub Contents/Blobs API 而不是 raw：raw 在部分网络下不可达，而 API 主机
    通常可达；Contents API 对超过 ~1MB 的文件只回 sha，需要再取 blob（board 文件
    普遍 1–16MB，所以这条分支是常态而非兜底）。出站统一经 proxy_manager，
    代理取资源中心配置的 ``proxy_id``（与市场读写同源）。
    """
    from providers.proxy_manager import get_proxy_manager

    proxy_id = mp_config.settings.proxy_id or None
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "ai-lubricant-leaderboard-sync"}
    token = mp_config.settings.github_token
    if token:
        headers["Authorization"] = f"token {token}"

    manager = get_proxy_manager()
    url = f"https://api.github.com/repos/{repo}/contents/{path}?ref=main"
    resp = await manager.request(
        url=url, method="GET", headers=headers, timeout=_FETCH_TIMEOUT, proxy_config_id=proxy_id
    )
    if resp.status >= 400:
        raise RuntimeError(f"GET {path} HTTP {resp.status}")
    meta = await resp.json()
    if not isinstance(meta, dict):
        raise RuntimeError(f"{path}: unexpected payload")
    if meta.get("content") and meta.get("encoding") == "base64":
        return json.loads(base64.b64decode(meta["content"]).decode("utf-8", "replace"))
    blob_sha = meta.get("sha")
    if not blob_sha:
        raise RuntimeError(f"{path}: no content and no sha")
    blob_url = f"https://api.github.com/repos/{repo}/git/blobs/{blob_sha}"
    resp = await manager.request(
        url=blob_url, method="GET", headers=headers, timeout=_FETCH_TIMEOUT, proxy_config_id=proxy_id
    )
    if resp.status >= 400:
        raise RuntimeError(f"GET blob {blob_sha[:8]} HTTP {resp.status}")
    blob = await resp.json()
    content = blob.get("content") if isinstance(blob, dict) else None
    if not content:
        raise RuntimeError(f"{path}: blob has no content")
    raw = base64.b64decode(content)
    if len(raw) > _MAX_BYTES:
        raise RuntimeError(f"{path}: payload too large ({len(raw)} bytes)")
    return json.loads(raw.decode("utf-8", "replace"))


def _parse_ts(value: Any) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone(timezone.utc)
    except ValueError:
        return None


def classify(board: str, repo: dict) -> dict[str, Any]:
    """按上游榜单预归类 + 打标签。榜单就是类型——board 一比一决定 target_module，
    不再留空让管理员手填（手动归类是重复劳动，上游榜单已经把类型给全了）。

    * frameworks / research → 仅浏览（installable=false），开发库/研究程序不是编辑器扩展
    * 命中 awesome 目录特征 → 仅浏览 + directory_list 标签
    * mcp 榜 → mcp，并标 needs_launch_spec（启动方式必须补）
    * skills 榜 → skill；prompts 榜 → prompt
    """
    full_name = str(repo.get("full_name") or "")
    text = f"{full_name} {repo.get('description') or ''}"
    labels: list[str] = []

    if _DIRECTORY_RE.search(text):
        labels.append("directory_list")
        return {"target_module": "", "installable": False, "labels": labels}

    if board in _BROWSE_ONLY_BOARDS:
        return {"target_module": "", "installable": False, "labels": labels}

    if board == "mcp":
        # 真 MCP server 仓库：可装，但 endpoint/命令上游没给，必须补。
        labels.append("needs_launch_spec")
        return {"target_module": "mcp", "installable": True, "labels": labels}

    if board == "prompts":
        return {"target_module": "prompt", "installable": True, "labels": labels}

    # skills 榜：默认按 skill 安装；真要把某条改成插件/集合，发布后在用户侧再收口。
    return {"target_module": "skill", "installable": True, "labels": labels}


def to_item(board: str, repo: dict) -> dict | None:
    full_name = str(repo.get("full_name") or "").strip()
    if not full_name or "/" not in full_name:
        return None
    verdict = classify(board, repo)
    return {
        "source": "agent-leaderboard",
        "board": board,
        "repo_full_name": full_name,
        "repo_url": str(repo.get("url") or f"https://github.com/{full_name}"),
        "description": str(repo.get("description") or ""),
        "stars": int(repo.get("stars") or 0),
        "forks": int(repo.get("forks") or 0),
        "language": str(repo.get("language") or ""),
        "topics": repo.get("topics") or [],
        "upstream_category": str(repo.get("category") or ""),
        "use_cases": repo.get("use_cases") or [],
        "upstream_updated_at": _parse_ts(repo.get("updated_at")),
        **verdict,
    }


async def sync_once() -> dict[str, Any]:
    """跑一次全量同步。关闭时直接返回，不建连接、不写库。"""
    global _last_result

    if not await is_enabled():
        result = {"ok": False, "skipped": True, "detail": "外部榜单同步未启用"}
        return result

    import marketplace_leaderboard_store as store

    source = await _settings()
    repo = _repo(source)
    boards = resolve_boards(source)
    if not boards:
        return {"ok": False, "skipped": True, "detail": "未配置要同步的 board"}

    async with _lock:
        total = 0
        per_board: dict[str, int] = {}
        errors: list[str] = []
        async with aiohttp.ClientSession(timeout=_FETCH_TIMEOUT) as session:
            for board in boards:
                path = BOARD_FILES[board]
                try:
                    payload = await _fetch_board(session, repo, path)
                except Exception as exc:  # noqa: BLE001 — 单 board 失败不拖垮其余
                    errors.append(f"{board}: {exc}")
                    logger.warning("[leaderboard] fetch {} failed: {}", board, exc)
                    continue
                repos = payload.get("repos") if isinstance(payload, dict) else None
                if not isinstance(repos, list):
                    errors.append(f"{board}: 上游没有 repos[]")
                    continue
                count = 0
                for entry in repos:
                    if not isinstance(entry, dict):
                        continue
                    item = to_item(board, entry)
                    if item is None:
                        continue
                    try:
                        await store.upsert_item(item)
                        count += 1
                    except Exception as exc:  # noqa: BLE001
                        errors.append(f"{board}/{item['repo_full_name']}: {exc}")
                per_board[board] = count
                total += count
                logger.info("[leaderboard] {} synced {} repos", board, count)

        ran_at = datetime.now(timezone.utc).isoformat()
        ok = total > 0 and not errors
        detail = f"同步 {total} 条（{', '.join(f'{k}:{v}' for k, v in per_board.items()) or '无'}）"
        if errors:
            detail += f"；{len(errors)} 项失败"
        _last_result = {"ran_at": ran_at, "ok": ok, "detail": detail}
        return {
            "ok": ok,
            "total": total,
            "per_board": per_board,
            "errors": errors[:20],
            "ran_at": ran_at,
            "detail": detail,
        }


async def sync_loop() -> None:
    """后台定时同步。开关关闭时空转（每小时复查一次配置，便于热开启）。"""
    while True:
        try:
            if await is_enabled():
                source = await _settings()
                hours = int(source.get("leaderboard_sync_interval_hours") or 24)
                await sync_once()
                await asyncio.sleep(max(1, hours) * 3600)
                continue
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — 循环绝不能因单次异常退出
            logger.warning("[leaderboard] sync loop error: {}", exc)
        await asyncio.sleep(3600)
