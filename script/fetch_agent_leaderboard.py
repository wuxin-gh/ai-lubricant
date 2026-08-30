"""Fetch Agent-Leaderboard boards and normalize them for the discovery view.

Agent-Leaderboard (https://github.com/jaychempan/Agent-Leaderboard) publishes
five GitHub-repo leaderboards as JSON under ``data/``. Each board has the same
shape::

    { meta, categories, use_case_stats, repos: [{ id, full_name, description,
    stars, forks, language, topics, url, created_at, updated_at, category,
    categories, use_cases }] }

``url`` is the **repository home page**, never an MCP endpoint / skill package
/ prompt body — so these are *discovery* data, not installable manifests. This
script pulls all five boards, normalizes each repo into one common card shape,
dedupes by repo id across boards (a repo can appear under both Skills and
MCP), and writes a single ``leaderboard.json`` plus per-board shards.

Stdlib only; intended to be cheap enough to run from a marketplace read route
or a cron, mirroring the 5-minute cache cadence of ``marketplaceRaw.ts``.

Usage::

    python script/fetch_agent_leaderboard.py            # fetch all, write data/
    python script/fetch_agent_leaderboard.py --board mcp # one board
    python script/fetch_agent_leaderboard.py --limit 100 # top-N per board by stars
    python script/fetch_agent_leaderboard.py --flush    # ignore cache TTL
"""
from __future__ import annotations

import argparse
import io
import json
import os
import sys
import time
import urllib.request
import urllib.error
from typing import Any

# Windows consoles commonly use GBK; force stdout/stderr so JSON reports are
# portable when redirected or consumed by other tools. (Same convention as
# publish_channel_templates.py.)
sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT_DIR = os.path.join(ROOT, "data", "leaderboard")
TTL_SECONDS = 5 * 60  # mirror marketplaceRaw's 5-minute cache window.

SOURCE_OWNER = "jaychempan"
SOURCE_REPO = "Agent-Leaderboard"
SOURCE_BRANCH = "main"

# Fetch strategy: raw.githubusercontent first (fast, no rate limit), then fall
# back to the GitHub Contents API (api.github.com). Some networks block raw
# (read timeouts) while the API host is reachable; the reverse is also common.
# The Contents API is rate-limited (60/hr unauthenticated) and returns base64,
# so it's only used when raw fails.

# board_key -> (remote path, display label). Keep keys stable: the discovery
# view and any future manifest-conversion step key off them.
BOARDS: dict[str, tuple[str, str]] = {
    "skills": ("data/data.json", "Agent Skills"),
    "mcp": ("data/mcp_data.json", "MCP Servers"),
    "prompts": ("data/prompts_data.json", "Prompt Library"),
    "frameworks": ("data/frameworks_data.json", "AI Frameworks"),
    "research": ("data/auto_research_data.json", "Auto Research"),
}

UserAgent = "ai-lubricant-leaderboard-fetch/1.0"


def _raw_url(path: str) -> str:
    return (
        f"https://raw.githubusercontent.com/{SOURCE_OWNER}/{SOURCE_REPO}"
        f"/{SOURCE_BRANCH}/{path}"
    )


def _cache_path(board: str) -> str:
    return os.path.join(OUT_DIR, f"{board}.json")


def _http_get_json(url: str, timeout: int = 20) -> Any:
    """GET a JSON document with a tiny retry. raw.githubusercontent returns 200
    for the real file and 404 for a path that doesn't exist on the branch."""
    req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": UserAgent})
    last_err: Exception | None = None
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as e:
            # 404 is a hard failure (wrong path/branch); don't retry.
            if e.code == 404:
                raise
            last_err = e
        except (urllib.error.URLError, TimeoutError) as e:
            last_err = e
        if attempt < 2:
            time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"failed to fetch {url}: {last_err}")


def _fetch_via_contents_api(path: str, timeout: int = 20) -> Any:
    """Fallback when raw is unreachable. The Contents API inlines files up to
    ~1MB as base64; larger files come back with ``encoding: none`` and only a
    ``download_url`` (which points back at raw, so it's useless here). For
    those we resolve the file's git blob SHA via the trees API and fetch the
    blob, which returns base64 content regardless of size.
    """
    import base64

    url = (
        f"https://api.github.com/repos/{SOURCE_OWNER}/{SOURCE_REPO}"
        f"/contents/{path}?ref={SOURCE_BRANCH}"
    )
    req = urllib.request.Request(url, headers={"Accept": "application/vnd.github+json", "User-Agent": UserAgent})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        meta = json.loads(r.read().decode("utf-8", "replace"))
    if not isinstance(meta, dict):
        raise RuntimeError(f"Contents API returned non-object for {path}")

    # Small file: content is inlined.
    if meta.get("content") and meta.get("encoding") == "base64":
        return json.loads(base64.b64decode(meta["content"]).decode("utf-8", "replace"))

    # Large file: go through the blob API by SHA. meta["sha"] is the blob SHA
    # for this file at this ref.
    blob_sha = meta.get("sha")
    if not blob_sha:
        raise RuntimeError(f"Contents API returned no content and no sha for {path}")
    return _fetch_via_blobs_api(blob_sha, timeout=timeout)


def _fetch_via_blobs_api(blob_sha: str, timeout: int = 20) -> Any:
    """Fetch a git blob by SHA. Always returns base64 content regardless of
    file size, so this is the reliable path for the multi-megabyte board files.
    """
    import base64

    url = f"https://api.github.com/repos/{SOURCE_OWNER}/{SOURCE_REPO}/git/blobs/{blob_sha}"
    req = urllib.request.Request(url, headers={"Accept": "application/vnd.github+json", "User-Agent": UserAgent})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        meta = json.loads(r.read().decode("utf-8", "replace"))
    if not isinstance(meta, dict) or not meta.get("content") or meta.get("encoding") != "base64":
        raise RuntimeError(f"blob {blob_sha} returned no base64 content")
    return json.loads(base64.b64decode(meta["content"]).decode("utf-8", "replace"))


def _fetch_board_payload(path: str, flush: bool) -> Any:
    """Fetch one board's JSON, preferring raw and falling back to the API."""
    try:
        return _http_get_json(_raw_url(path))
    except Exception as raw_err:
        # Read timeout / DNS failure on raw → try the Contents API. 404 from
        # raw is re-raised above and won't land here.
        print(f"[raw] {path} failed ({raw_err}); trying Contents API…", file=sys.stderr)
        return _fetch_via_contents_api(path)


def _read_board(board: str, flush: bool) -> list[dict]:
    """Return the normalized repo list for one board.

    Cache lives next to the output so a downstream read route can share it:
    if the cached shard is younger than TTL_SECONDS, reuse it without hitting
    GitHub. ``flush`` forces a re-fetch.
    """
    path, _label = BOARDS[board]
    cache = _cache_path(board)
    if not flush and os.path.exists(cache):
        age = time.time() - os.path.getmtime(cache)
        if age < TTL_SECONDS:
            with open(cache, "r", encoding="utf-8") as f:
                return json.load(f).get("repos", [])
    data = _fetch_board_payload(path, flush)
    repos = data.get("repos") if isinstance(data, dict) else None
    if not isinstance(repos, list):
        print(f"[{board}] unexpected payload (no repos[]), skipping", file=sys.stderr)
        return []
    normalized = [_normalize_repo(r, board) for r in repos if isinstance(r, dict)]
    return normalized


def _normalize_repo(raw: dict, board: str) -> dict:
    """Flatten one repo to the card shape the discovery view renders.

    Kept field-for-field compatible with ``MarketItem`` so the existing
    ResourceMarketPanel card grid can render it without a second mapper.
    ``market_id`` is namespaced by board to keep dedup honest across boards
    (the same GitHub repo id can surface under Skills and MCP simultaneously).
    """
    full_name = str(raw.get("full_name") or "")
    owner = full_name.split("/", 1)[0] if "/" in full_name else full_name
    stars = raw.get("stars")
    try:
        stars = int(stars) if stars is not None else 0
    except (TypeError, ValueError):
        stars = 0
    return {
        "id": f"{board}:{full_name or raw.get('id')}",  # namespaced; card key
        "market_id": f"{board}:{full_name or raw.get('id')}",
        "module": "leaderboard",
        "board": board,
        "kind": "github_repo",  # not an installable manifest kind
        "name": full_name,
        "display_name": full_name.split("/", 1)[-1] if "/" in full_name else full_name,
        "summary": str(raw.get("description") or ""),
        "publisher": owner,
        "category": raw.get("category") or "",
        "categories": raw.get("categories") or [],
        "tags": raw.get("topics") or [],
        "use_cases": raw.get("use_cases") or [],
        "latest_version": None,  # repos have no version; field kept for card parity
        "stars": stars,
        "language": str(raw.get("language") or ""),
        "source_url": str(raw.get("url") or ""),
        "repo_url": str(raw.get("url") or ""),
        "github_url": str(raw.get("url") or ""),
        "created_at": raw.get("created_at") or "",
        "updated_at": raw.get("updated_at") or "",
        "status": "published",
        # IMPORTANT: no install_targets / resource / download_url — discovery only.
        # A repo home page is not an MCP endpoint, skill package, or prompt body.
    }


def fetch_all(boards: list[str], flush: bool, limit: int | None) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    for board in boards:
        repos = _read_board(board, flush)
        if limit:
            # boards are already star-ranked upstream, so top-N is a stable slice.
            repos = sorted(repos, key=lambda r: r.get("stars", 0), reverse=True)[:limit]
        out[board] = repos
        print(f"[{board}] {len(repos)} repos", file=sys.stderr)
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--board",
        choices=list(BOARDS.keys()),
        action="append",
        help="Limit to one or more boards (repeatable). Default: all.",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Top-N per board by stars (boards are pre-ranked upstream).",
    )
    parser.add_argument("--flush", action="store_true", help="Ignore cache TTL, re-fetch.")
    args = parser.parse_args()

    boards = args.board or list(BOARDS.keys())
    os.makedirs(OUT_DIR, exist_ok=True)
    by_board = fetch_all(boards, args.flush, args.limit)

    # Per-board shards (cache + standalone consumption).
    for board, repos in by_board.items():
        with open(_cache_path(board), "w", encoding="utf-8") as f:
            json.dump({"board": board, "fetched_at": int(time.time()), "repos": repos}, f, ensure_ascii=False)

    # One aggregated file for the discovery view to read in a single request.
    aggregate = {
        "schema": "ai-lubricant.leaderboard.v1",
        "source": f"https://github.com/{SOURCE_OWNER}/{SOURCE_REPO}",
        "fetched_at": int(time.time()),
        "boards": {
            board: {"label": BOARDS[board][1], "count": len(repos)}
            for board, repos in by_board.items()
        },
        "repos": [repo for board in boards for repo in by_board[board]],
    }
    agg_path = os.path.join(OUT_DIR, "leaderboard.json")
    with open(agg_path, "w", encoding="utf-8") as f:
        json.dump(aggregate, f, ensure_ascii=False)

    total = len(aggregate["repos"])
    print(f"wrote {agg_path} ({total} repos across {len(boards)} board(s))", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
