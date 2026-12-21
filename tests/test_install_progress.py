"""install_progress：编辑器/内置运行时安装进度快照的状态机语义。

后台安装任务靠这个快照对外表达进度；终态不可改写、失败必须带原因（前端
直接展示 error）、404 语义（从未受理）由 service 层映射为 not_found。
"""
from __future__ import annotations

import sys

sys.path.insert(0, "user_platform")
sys.path.insert(0, ".")

from user_platform.install_progress import (  # noqa: E402
    INDETERMINATE,
    InstallProgressTracker,
)


def test_start_creates_running_snapshot():
    tracker = InstallProgressTracker()
    snap = tracker.start("node-1", "claude")
    assert snap["status"] == "running"
    assert snap["stage"] == "queued"
    assert snap["percent"] == 0
    assert tracker.running("node-1", "claude")
    # 键大小写不敏感（editor 统一 lower）。
    assert tracker.running("node-1", "Claude")


def test_advance_updates_stage_and_percent():
    tracker = InstallProgressTracker()
    tracker.start("node-1", "lubricant")
    tracker.advance("node-1", "lubricant", "python", "安装托管 Python", percent=5)
    tracker.advance("node-1", "lubricant", "uploading", "上传 3/12", percent=20)
    snap = tracker.get("node-1", "lubricant")
    assert snap["stage"] == "uploading"
    assert snap["percent"] == 20
    assert snap["message"] == "上传 3/12"
    assert [e["stage"] for e in snap["events"]] == ["python", "uploading"]


def test_indeterminate_percent_kept():
    tracker = InstallProgressTracker()
    tracker.start("node-1", "claude")
    tracker.advance("node-1", "claude", "installing", "npm 安装中", percent=INDETERMINATE)
    assert tracker.get("node-1", "claude")["percent"] == -1


def test_terminal_states_are_sticky():
    tracker = InstallProgressTracker()
    tracker.start("node-1", "claude")
    tracker.complete("node-1", "claude", version="2.1.319")
    # 迟到的 advance / fail 不得改写终态。
    tracker.advance("node-1", "claude", "installing", "late event", percent=50)
    tracker.fail("node-1", "claude", "late failure")
    snap = tracker.get("node-1", "claude")
    assert snap["status"] == "completed"
    assert snap["version"] == "2.1.319"
    assert snap["percent"] == 100


def test_fail_records_error_and_is_terminal():
    tracker = InstallProgressTracker()
    tracker.start("node-1", "lubricant")
    tracker.fail("node-1", "lubricant", "端口 8877 被占用")
    snap = tracker.get("node-1", "lubricant")
    assert snap["status"] == "failed"
    assert snap["error"] == "端口 8877 被占用"
    assert not tracker.running("node-1", "lubricant")
    tracker.complete("node-1", "lubricant", version="3.12")
    assert tracker.get("node-1", "lubricant")["status"] == "failed"


def test_unknown_key_returns_none():
    tracker = InstallProgressTracker()
    assert tracker.get("node-x", "claude") is None
    assert not tracker.running("node-x", "claude")


def test_events_tail_is_bounded():
    tracker = InstallProgressTracker()
    tracker.start("node-1", "lubricant")
    for i in range(40):
        tracker.advance("node-1", "lubricant", "uploading", f"f{i}", percent=i)
    assert len(tracker.get("node-1", "lubricant")["events"]) <= 20


def test_restart_overwrites_previous_snapshot():
    tracker = InstallProgressTracker()
    tracker.start("node-1", "claude")
    tracker.complete("node-1", "claude", version="1")
    tracker.start("node-1", "claude")  # 重新安装：新快照覆盖旧终态
    assert tracker.get("node-1", "claude")["status"] == "running"
