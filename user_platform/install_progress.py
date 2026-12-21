"""编辑器（含内置 lubricant）安装进度跟踪。

与节点升级（``node_server.upgrade_progress.UpgradeTracker``）同构，但安装在
**数据服务**这一侧编排：编辑器 CLI 的安装是一条阻塞的节点命令（npm/官方
命令，可能数分钟），内置运行时的部署是「装托管 Python → 传服务文件 → venv
→ pip → 启动 → healthz」多阶段编排——两者都不适合让 HTTP 请求干等（网关
600s 就 504，历史上 claude 安装就是这么"一直无法成功"的）。

所以安装改为「POST 受理 + GET 轮询」：快照挂在数据服务内存里，按
``(node_id, editor)`` 键控；阶段由编排方主动推进（lubricant 的 orchestration
在每个真实步骤上报；普通编辑器至少给出 受理 → 安装中 → 校验版本 的推进）。
进程重启丢快照 = 视为「没装过」，前端轮询 404 时按「暂无进度」静默，与升级
进度同口径。
"""

from __future__ import annotations

import datetime as _dt
import threading
from typing import Any, Optional

# 阶段名与前端展示约定（前端按需映射中文标签）。
STAGE_QUEUED = "queued"
STAGE_PYTHON = "python"
STAGE_UPLOADING = "uploading"
STAGE_VENV = "venv"
STAGE_DEPS = "deps"
STAGE_STARTING = "starting"
STAGE_HEALTH = "health"
STAGE_INSTALLING = "installing"
STAGE_VERIFYING = "verifying"
STAGE_DONE = "done"
STAGE_FAILED = "failed"

# percent 用 -1 表示「无法量化」（npm 安装这类不吐进度的命令）。
INDETERMINATE = -1

_EVENTS_TAIL = 20


def _now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat()


class InstallProgressTracker:
    """线程安全的内存快照表：``(node_id, editor) -> snapshot``。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._snaps: dict[tuple[str, str], dict[str, Any]] = {}

    @staticmethod
    def _key(node_id: str, editor: str) -> tuple[str, str]:
        return (str(node_id or "").strip(), str(editor or "").strip().lower())

    def start(self, node_id: str, editor: str, *, action: str = "install") -> dict[str, Any]:
        """受理一次安装：写入 queued 快照并返回副本。"""
        now = _now()
        snap = {
            "node_id": node_id,
            "editor": editor,
            "action": action,
            "status": "running",  # queued 也算 running，前端只看 stage/percent
            "stage": STAGE_QUEUED,
            "message": "已受理，等待开始",
            "percent": 0,
            "version": "",
            "error": "",
            "started_at": now,
            "updated_at": now,
            "completed_at": "",
            "events": [],
        }
        with self._lock:
            self._snaps[self._key(node_id, editor)] = snap
            return dict(snap)

    def advance(
        self,
        node_id: str,
        editor: str,
        stage: str,
        message: str,
        *,
        percent: int | None = None,
    ) -> None:
        """推进当前阶段。已完成/失败后忽略（终态不可改写）。"""
        with self._lock:
            snap = self._snaps.get(self._key(node_id, editor))
            if snap is None or snap.get("status") in ("completed", "failed"):
                return
            now = _now()
            snap["stage"] = stage
            snap["message"] = message
            if percent is not None:
                snap["percent"] = int(percent)
            snap["status"] = "running"
            snap["updated_at"] = now
            snap["events"].append({"stage": stage, "message": message, "timestamp": now})
            del snap["events"][:-_EVENTS_TAIL]

    def complete(
        self, node_id: str, editor: str, *, version: str = "", message: str = ""
    ) -> None:
        with self._lock:
            snap = self._snaps.get(self._key(node_id, editor))
            if snap is None or snap.get("status") in ("completed", "failed"):
                return
            now = _now()
            snap.update(
                status="completed",
                stage=STAGE_DONE,
                message=message or "安装完成",
                percent=100,
                version=version or "",
                updated_at=now,
                completed_at=now,
            )

    def fail(self, node_id: str, editor: str, error: str) -> None:
        with self._lock:
            snap = self._snaps.get(self._key(node_id, editor))
            if snap is None or snap.get("status") in ("completed", "failed"):
                return
            now = _now()
            snap.update(
                status="failed",
                stage=STAGE_FAILED,
                message=error,
                error=error,
                updated_at=now,
                completed_at=now,
            )

    def get(self, node_id: str, editor: str) -> Optional[dict[str, Any]]:
        with self._lock:
            snap = self._snaps.get(self._key(node_id, editor))
            return dict(snap) if snap else None

    def running(self, node_id: str, editor: str) -> bool:
        snap = self.get(node_id, editor)
        return bool(snap and snap.get("status") == "running")


# 进程级单例（数据服务单事件循环；快照与升级进度同口径：内存态、重启即失）。
install_progress = InstallProgressTracker()
