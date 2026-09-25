"""编辑器项目记录扫描：各编辑器自己的记录 → 真实项目路径列表。

扫描命令在节点上通过 host_exec 跑；这里锁定的是「命令 → 路径列表」这段契约，
以及几个关键取舍：

* 只有编辑器自己的记录是权威的——扫通用 ``~/projects`` 会列出没人打开过的目录，
  也分不清是哪个编辑器的。
* 路径取记录里的真实 cwd，不反解转义目录名（``d--code-ai-lubricant`` 有歧义）。
* 没有已知记录格式的编辑器返回空，而不是拿目录名冒充路径。
"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys

import pytest

_proj = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _proj not in sys.path:
    sys.path.insert(0, _proj)

from user_platform.routes_nodes_files import (  # noqa: E402
    _dedupe_nested,
    _editor_project_command,
    _parse_posix_scan,
    _posix_git_repo_scan_command,
)

BASH = ["bash", "-c"]


def _run_posix(provider: str, home: str) -> list[str]:
    """把某编辑器的命令在假 HOME 下真跑一遍，返回逐行输出。"""
    command = _editor_project_command(provider, is_windows=False, home=home)
    assert command is not None
    env = {**os.environ, "HOME": home}
    result = subprocess.run(BASH + [command], capture_output=True, text=True, env=env)
    return [line for line in result.stdout.splitlines() if line.strip()]


# ── find 输出 → 工作树路径 ──────────────────────────────────────────────────

def test_parse_posix_scan_strips_git_suffix():
    out = (
        "/home/op/proj-a/.git\n"
        "/home/op/code/proj-b/.git\n"
        "\n"  # a stray blank line must not become a bogus entry
        "/home/op/proj-a/sub/.git\n"  # nested under an already-listed tree
    )
    repos = _parse_posix_scan(out)
    assert repos == ["/home/op/proj-a", "/home/op/code/proj-b", "/home/op/proj-a/sub"]


def test_parse_posix_scan_ignores_non_git_lines():
    # A permission-denied line from find (stderr is redirected, but a line that
    # does not end in /.git must never be treated as a repo).
    out = "find: '/root/secret': Permission denied\n/home/op/repo/.git\n"
    assert _parse_posix_scan(out) == ["/home/op/repo"]


def test_parse_posix_scan_empty():
    assert _parse_posix_scan("") == []
    assert _parse_posix_scan(None) == []  # type: ignore[arg-type]


def test_dedupe_nested_keeps_shallowest():
    """嵌套在另一条里的重复项要丢掉，留最浅的那个（那才值得采用）。"""
    assert _dedupe_nested(["/a/repo", "/a/repo/sub"]) == ["/a/repo"]
    assert _dedupe_nested(["/b", "/a", "/a/sub"]) == ["/a", "/b"]


# ── 目录浏览：指定目录时扫该目录 ────────────────────────────────────────────

def test_directory_scan_finds_repos_and_skips_noise(tmp_path):
    """给了具体 root 时扫该目录下的 git 工作树，依赖目录里的 .git 要剪掉。"""
    root = tmp_path / "work"
    for rel in ("alpha", "nested/beta"):
        (root / rel / ".git").mkdir(parents=True)
    (root / "alpha/node_modules/dep/.git").mkdir(parents=True)

    command = _posix_git_repo_scan_command([str(root)], 4)
    stdout = subprocess.run(BASH + [command], capture_output=True, text=True).stdout
    found = {os.path.relpath(p, root).replace(os.sep, "/") for p in _parse_posix_scan(stdout)}

    assert "alpha" in found
    assert "nested/beta" in found
    assert not any("node_modules" in name for name in found)


# ── claude：读 ~/.claude.json 的 projects 键 ────────────────────────────────

def test_claude_reads_projects_keys(tmp_path):
    """claude 的真实路径就在 .claude.json 的 projects 键里，不需要反解 slug。"""
    home = tmp_path / "home"
    home.mkdir()
    (home / ".claude.json").write_text(json.dumps({
        "projects": {
            "D:/code/ai-lubricant": {"history": []},
            "C:/Users/op/Downloads": {"history": []},
        },
        "other": {"notaproject": "x"},
    }), encoding="utf-8")

    lines = _run_posix("claude", str(home))
    joined = "\n".join(lines)
    assert "D:/code/ai-lubricant" in joined
    assert "C:/Users/op/Downloads" in joined


def test_claude_missing_config_is_empty(tmp_path):
    """没跑过 claude 的节点没有 .claude.json——空列表，不是报错。"""
    home = tmp_path / "home"
    home.mkdir()
    assert _run_posix("claude", str(home)) == []


# ── codex：读 sessions 里的 cwd，滤掉临时目录 ───────────────────────────────

def test_codex_reads_session_cwd_and_drops_temp(tmp_path):
    """codex 的 session 记录带真实 cwd；临时目录是噪音，要滤掉。"""
    home = tmp_path / "home"
    day = home / ".codex" / "sessions" / "2026" / "05" / "21"
    day.mkdir(parents=True)
    (day / "rollout-1.jsonl").write_text(
        '{"type":"session_meta","payload":{"cwd":"D:\\\\code\\\\model-api"}}\n',
        encoding="utf-8",
    )
    (day / "rollout-2.jsonl").write_text(
        '{"type":"session_meta","payload":{"cwd":"C:\\\\Users\\\\op\\\\AppData\\\\Local\\\\Temp\\\\tmp.x"}}\n',
        encoding="utf-8",
    )

    lines = _run_posix("codex", str(home))
    joined = "\n".join(lines)
    assert "model-api" in joined
    assert "tmp.x" not in joined


# ── opencode：读 sqlite 的 project.worktree ─────────────────────────────────

@pytest.mark.skipif(
    subprocess.run(["bash", "-c", "command -v node"], capture_output=True).returncode != 0,
    reason="需要 node 运行 node:sqlite",
)
def test_opencode_reads_worktree_from_sqlite(tmp_path):
    """opencode 的项目在 sqlite 里；节点上通常没有 sqlite3 命令，故走 node:sqlite。"""
    home = tmp_path / "home"
    db_dir = home / ".local" / "share" / "opencode"
    db_dir.mkdir(parents=True)
    db = db_dir / "opencode.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE project (id TEXT, worktree TEXT)")
    conn.executemany(
        "INSERT INTO project VALUES (?, ?)",
        [("a", "D:/code/notice"), ("global", "/"), ("b", "D:/code/model-api")],
    )
    conn.commit()
    conn.close()

    lines = _run_posix("opencode", str(home))
    assert "D:/code/notice" in lines
    assert "D:/code/model-api" in lines
    # 根目录不是项目。
    assert "/" not in lines


# ── 没有已知记录格式的编辑器：返回 None（前端引导去浏览目录） ──────────────

@pytest.mark.parametrize("provider", ["cursor", "gemini", "dsh", "nonexistent", ""])
def test_editors_without_a_record_have_no_command(provider):
    """cursor/gemini/dsh 目前没有可用的项目记录格式。

    返回 None 是刻意的：宁可空列表 + 引导浏览目录，也不拿转义目录名冒充路径
    （那会存进环境，派发时才发现跑不了）。
    """
    assert _editor_project_command(provider, is_windows=False, home="/home/op") is None
    assert _editor_project_command(provider, is_windows=True, home="C:\\op") is None


def test_known_editors_have_commands_on_both_platforms():
    for provider in ("claude", "codex", "opencode"):
        assert _editor_project_command(provider, is_windows=False, home="/home/op")
        assert _editor_project_command(provider, is_windows=True, home="C:\\op")
