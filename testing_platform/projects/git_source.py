"""Code-source init/sync — clone & fetch snapshots from configured repos.

The test project **owns no code**: it holds only ``mc_test_project_git`` rows.
This layer materializes a **working snapshot** on disk (a bare-ish clone under a
platform snapshot root) so the knowledge pipeline (Graphify) can run against
real source. Snapshots are disposable caches — the DB is the project's only
truth; a snapshot directory can be deleted and re-cloned at any time.

Credential model: ``credential_ref`` is a **reference**, never a plaintext. It
names an env var (``{"kind": "env", "name": "GIT_TOKEN"}``) or a platform git
identity id (``{"kind": "identity", "id": ...}``). Resolution here injects the
token into the clone URL's userinfo *in-process* and never persists it.

Deterministic only — no LLM anywhere on this path (design 确定性的归确定性).
"""
from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any, Mapping, Optional

from .service import get_git, get_project

# Snapshot root: ``$TESTING_SNAPSHOT_ROOT``, else ``<project>/.claude/testing-snapshots``.
_DEFAULT_ROOT = Path(__file__).resolve().parents[2] / ".claude" / "testing-snapshots"


def _snapshot_root() -> Path:
    env = os.environ.get("TESTING_SNAPSHOT_ROOT")
    return Path(env).resolve() if env else _DEFAULT_ROOT


def _snapshot_path(project_id: str, git_id: str) -> Path:
    return _snapshot_root() / str(project_id) / str(git_id)


class GitSourceError(RuntimeError):
    """克隆/拉取失败（带退出码 + 输出）。"""

    def __init__(self, message: str, *, returncode: Optional[int] = None, output: str = "") -> None:
        super().__init__(message)
        self.returncode = returncode
        self.output = output


def _resolve_credential(credential_ref: Optional[Mapping[str, Any]]) -> Optional[str]:
    """把 credential_ref 解析成 git 可用的 token（不落盘、不持久化）。

    ``{"kind": "env", "name": "GIT_TOKEN"}`` → ``os.environ["GIT_TOKEN"]``。
    其余 kind（identity / signed-url）在此阶段返回 None——克隆退化为匿名
    （私有仓库会失败并显式报错，绝不静默）。凭据按需扩展，不在此硬编码。
    """
    if not credential_ref:
        return None
    kind = credential_ref.get("kind")
    if kind == "env":
        name = credential_ref.get("name")
        if name:
            return os.environ.get(str(name))
    return None


def _auth_url(repo_url: str, token: Optional[str]) -> str:
    """有 token 时注入 https userinfo（``https://<token>@host/...``）。"""
    if not token:
        return repo_url
    if repo_url.startswith("https://"):
        return repo_url[:8] + f"{token}@" + repo_url[8:]
    return repo_url


async def _run_git(*args: str, cwd: Optional[Path] = None, timeout: float = 600.0) -> str:
    """Run ``git`` synchronously in a thread (git is CPU/IO, not async)."""
    def _exec() -> str:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(cwd) if cwd else None,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=timeout,
        )
        out = proc.stdout.decode("utf-8", errors="replace")
        if proc.returncode != 0:
            raise GitSourceError(
                f"git {' '.join(args)} failed (exit {proc.returncode}): {out}",
                returncode=proc.returncode,
                output=out,
            )
        return out.strip()

    return await asyncio.to_thread(_exec)


async def init_snapshot(git_id: Any) -> dict[str, Any]:
    """克隆或拉取一个 git 配置对应的代码快照（幂等：目录已存在则 fetch+reset）。

    Returns ``{"project_id", "git_id", "path", "ref", "commit", "fresh_clone"}``.
    """
    git = await get_git(git_id)
    project = await get_project(git.project_id)

    dest = _snapshot_path(str(project.id), str(git.id))
    token = _resolve_credential(git.credential_ref)
    url = _auth_url(git.repo_url, token)
    ref = git.ref_value or "main"

    fresh_clone = not (dest / ".git").is_dir()
    if fresh_clone:
        dest.parent.mkdir(parents=True, exist_ok=True)
        # clone to a temp dir then move, so a failed clone never leaves a half-dir.
        # Clone the default branch first, then fetch the *configured* ref —
        # ``clone --branch`` rejects commits and bare/local repos alike; the
        # fetch+checkout path below handles branch/tag/commit uniformly.
        tmp = dest.with_name(dest.name + ".tmp")
        if tmp.exists():
            shutil.rmtree(tmp, ignore_errors=True)
        try:
            await _run_git("clone", "--depth", "1", url, str(tmp))
            await _run_git("fetch", "--depth", "1", "origin", ref, cwd=tmp)
            await _run_git("checkout", "-f", ref, cwd=tmp)
            await _run_git("reset", "--hard", "FETCH_HEAD", cwd=tmp)
            tmp.replace(dest)
        except Exception:
            shutil.rmtree(tmp, ignore_errors=True)
            raise
    else:
        # existing snapshot → fetch the ref and hard-reset (snapshot is disposable)
        await _run_git("fetch", "--depth", "1", "origin", ref, cwd=dest)
        await _run_git("checkout", "-f", ref, cwd=dest)
        await _run_git("reset", "--hard", "FETCH_HEAD", cwd=dest)

    commit = await _run_git("rev-parse", "HEAD", cwd=dest)
    return {
        "project_id": str(project.id),
        "git_id": str(git.id),
        "path": str(dest),
        "ref": ref,
        "commit": commit,
        "fresh_clone": fresh_clone,
    }


async def sync_all(project_id: Any) -> dict[str, Any]:
    """同步一个测试项目下所有 active git 配置的快照。"""
    from .service import list_gits

    gits = await list_gits(project_id, status="active")
    results: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    for git in gits:
        try:
            results.append(await init_snapshot(git.id))
        except (GitSourceError, LookupError) as exc:
            errors.append({"git_id": str(git.id), "name": git.name, "error": str(exc)})
    return {"synced": len(results), "failed": len(errors), "results": results, "errors": errors}


def snapshot_path(project_id: Any, git_id: Any) -> Path:
    """静态查快照路径（不落库、不克隆），供 Graphify 定位。"""
    return _snapshot_path(str(project_id), str(git_id))


__all__ = [
    "GitSourceError",
    "init_snapshot",
    "snapshot_path",
    "sync_all",
]
