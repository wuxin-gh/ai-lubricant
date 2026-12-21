"""Windows 子进程「不弹黑框」的统一 flags。

拆分后各服务是 pythonw/DETACHED 的**无控制台**子进程——它们再 spawn 的
孙进程（git / node / npx / 渠道 CLI…）如果没有 CREATE_NO_WINDOW，Windows
会为每个控制台程序新建一个控制台窗口：渠道每打一次 CLI 就弹一个黑框，
隧道每次启停弹一个，git 每次跑弹一个。

所有 spawn 点统一用本模块：

    from proc_window import no_window_flags
    await asyncio.create_subprocess_exec(..., creationflags=no_window_flags())
    subprocess.run(..., creationflags=no_window_flags())

非 Windows 返回 0，一处 import 两边通用。
"""
from __future__ import annotations

import os
import subprocess


def no_window_flags() -> int:
    """Windows 上隐藏子进程控制台窗口的 creationflags；其他平台 0。"""
    if os.name != "nt":
        return 0
    # CREATE_NO_WINDOW：不建控制台窗口。CREATE_NEW_PROCESS_GROUP：独立进程组，
    # 主进程 Ctrl+C 不广播到它（长命孙进程不被误杀）。
    # 不用 DETACHED_PROCESS：它会让子进程完全没有控制台句柄，部分 CLI
    # （git/npm 交互式探测）在无句柄时的行为反而怪异；NO_WINDOW 已足够。
    return (
        subprocess.CREATE_NO_WINDOW  # type: ignore[attr-defined]
        | subprocess.CREATE_NEW_PROCESS_GROUP  # type: ignore[attr-defined]
    )
