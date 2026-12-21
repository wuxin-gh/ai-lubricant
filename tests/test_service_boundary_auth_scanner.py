"""服务边界：授权扫描器必须跟「发起授权」在同一进程（main）。

一次授权 = 页面点「授权」（main 收 HTTP）+ 后台轮询直到拿到 token，是同一个操作。
拆到 scheduler 会变成「main 发起、scheduler 轮询」，scheduler 没起/重启时授权卡在
pending。这里用源码断言把归属钉住，防止后续拆分再次把它挪回定时面。
"""
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]


def test_auth_scanner_started_by_main():
    src = (_ROOT / "main.py").read_text(encoding="utf-8")
    assert "await start_auth_scanner()" in src
    # 必须在 scheduler 分支之前无条件启动（不是只在 embedded 时启动）
    assert "    await start_auth_scanner()\n    if _llm_scheduler_embedded():" in src


def test_auth_scanner_not_started_by_scheduler():
    src = (_ROOT / "llm/scheduler/loops.py").read_text(encoding="utf-8")
    assert "start_auth_scanner" not in src
    assert "stop_auth_scanner" not in src
