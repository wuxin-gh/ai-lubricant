"""Git-repo scan: the find output is parsed into working-tree paths.

The scan command itself runs on the node via host_exec (covered manually); what
this locks down is the contract between that command's output and the list the
wizard adopts — the parent of any ``.git`` entry is a working tree, and nothing
else.
"""
from __future__ import annotations

import os
import subprocess
import sys

_proj = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _proj not in sys.path:
    sys.path.insert(0, _proj)

from user_platform.routes_nodes_files import (  # noqa: E402
    _parse_posix_scan,
    _posix_git_repo_scan_command,
    _standard_scan_roots,
)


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
    repos = _parse_posix_scan(out)
    assert repos == ["/home/op/repo"]


def test_parse_posix_scan_empty():
    assert _parse_posix_scan("") == []
    assert _parse_posix_scan(None) == []  # type: ignore[arg-type]


# ── 自动扫描的标准位置 ──────────────────────────────────────────────────────

def test_standard_roots_cover_home_and_conventional_dirs():
    """不给 root 时扫的是 HOME + 约定俗成的代码目录。

    用户不该被要求填任何路径：进来自动扫一次，结果直接挑。所以标准位置必须包含
    HOME 本身（checkout 可能就在顶层）和几个最常见放项目的目录。
    """
    roots = _standard_scan_roots("/home/op")
    assert roots[0] == "/home/op"
    assert "/home/op/projects" in roots
    assert "/home/op/code" in roots
    # 每个衍生路径都以 HOME 为前缀，不会跑到别处去。
    assert all(r.startswith("/home/op") for r in roots)


def test_scan_command_finds_standard_and_skips_noise(tmp_path):
    """真跑一次 find：HOME 深度内的都命中，标准位置够到更深的，噪音不误报。

    HOME 本身是扫描根，所以 HOME 下 maxdepth 内的仓库——包括不在标准子目录里的
    ——都应该出现（宁可多给可选项，不能漏）。标准子目录的价值是够到**更深**的
    checkout：从 HOME 起算超深度、但从该子目录起算在深度内的那种。
    """
    home = tmp_path / "home"
    for rel in ("projects/alpha", "shallow/loose", "unrelated/gamma"):
        (home / rel / ".git").mkdir(parents=True)
    # 从 HOME 起算 .git 在深度 5（超出 maxdepth 4），但从 projects 起算只有深度 4。
    (home / "projects/team/sub/deeprepo/.git").mkdir(parents=True)
    (home / "projects/alpha/node_modules/nested/.git").mkdir(parents=True)

    command = _posix_git_repo_scan_command(_standard_scan_roots(str(home)), 4)
    stdout = subprocess.run(
        ["bash", "-c", command], capture_output=True, text=True
    ).stdout
    # Windows 上跑 Git Bash 时 relpath 用反斜杠，断言前归一成分隔符无关的形态。
    found = {os.path.relpath(p, home).replace(os.sep, "/") for p in _parse_posix_scan(stdout)}

    # HOME 根下深度内的都命中。
    assert "projects/alpha" in found
    assert "shallow/loose" in found
    assert "unrelated/gamma" in found
    # 深层 checkout 靠标准子目录够到——这正是 _STANDARD_SCAN_SUBDIRS 存在的意义。
    assert "projects/team/sub/deeprepo" in found
    # node_modules 里的 .git 必须被剪掉。
    assert not any("node_modules" in name for name in found)


def test_scan_command_tolerates_missing_roots(tmp_path):
    """标准位置里大多数目录并不存在；find 对不存在的起点报错，但不能影响结果。

    实际 HOME 下通常只有一两个候选目录存在，缺的那些必须静默跳过（stderr 已重
    定向），否则一次正常扫描会变成一次失败。
    """
    home = tmp_path / "home"
    (home / "projects/only/.git").mkdir(parents=True)
    command = _posix_git_repo_scan_command(_standard_scan_roots(str(home)), 4)
    result = subprocess.run(["bash", "-c", command], capture_output=True, text=True)
    found = {os.path.relpath(p, home).replace(os.sep, "/") for p in _parse_posix_scan(result.stdout)}
    assert found == {"projects/only"}
