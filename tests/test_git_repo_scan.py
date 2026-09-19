"""Git-repo scan: the find output is parsed into working-tree paths.

The scan command itself runs on the node via host_exec (covered manually); what
this locks down is the contract between that command's output and the list the
wizard adopts — the parent of any ``.git`` entry is a working tree, and nothing
else.
"""
from __future__ import annotations

import os
import sys

_proj = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _proj not in sys.path:
    sys.path.insert(0, _proj)

from user_platform.routes_nodes_files import _parse_posix_scan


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
