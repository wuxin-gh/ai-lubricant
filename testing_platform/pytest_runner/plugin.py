"""pytest 插件：步骤收集 → report.json。

加载方式：runner 子进程 ``-p pytest_runner.plugin``；输出路径来自
``PYTEST_RUNNER_REPORT`` 环境变量。

每个 test 产出一份记录::

    {"nodeid", "case", "status", "duration_ms", "steps": [...],
     "checks_failed", "checks": [...], "error": {...}|None}

test 级异常分两类：步骤内的（已记在 ``step.error``）；步骤外的（未包任何 step 的
assert 失败）补一个虚拟步骤 ``__test__``，保证「测试挂了」在报告里永远有落点。
"""
from __future__ import annotations

import json as _json
import os as _os
import time as _time
from typing import Any, Optional

import pytest

from . import context as _ctx
from .context import StepRecorder

__all__ = ["pytest_configure", "pytest_sessionfinish"]

_REPORT_PATH_ENV = "PYTEST_RUNNER_REPORT"
_REPORT: dict[str, Any] = {"tests": [], "framework": "pytest_runner/1"}


def pytest_configure(config: Any) -> None:
    config.addinivalue_line("markers", "case(code): 关联用例编码（TC-xxxx）")
    _REPORT["started_at"] = _time.strftime("%Y-%m-%dT%H:%M:%S")
    evidence_root = _os.environ.get("TESTING_EVIDENCE_DIR", "").strip()
    if evidence_root:
        _ctx.set_evidence_root(evidence_root)


def pytest_sessionfinish(session: Any, exitstatus: Any) -> None:
    _REPORT["finished_at"] = _time.strftime("%Y-%m-%dT%H:%M:%S")
    _REPORT["exitstatus"] = int(exitstatus)
    path = _os.environ.get(_REPORT_PATH_ENV, "")
    if not path:
        return
    try:
        _os.makedirs(_os.path.dirname(path) or ".", exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            _json.dump(_REPORT, fh, ensure_ascii=False, default=str)
    except OSError:
        pass


def _case_marker(item: pytest.Item) -> Optional[str]:
    marker = item.get_closest_marker("case")
    if marker and marker.args:
        return str(marker.args[0])
    return None


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item: pytest.Item, call: Any):
    """暂存三份 phase report；call 阶段做软断言定性。"""
    outcome = yield
    report = outcome.get_result()
    bucket = getattr(item, "_pytest_runner_reports", None)
    if bucket is None:
        bucket = {}
        item._pytest_runner_reports = bucket
    bucket[report.when] = report

    if report.when == "call" and report.passed:
        recorder = _ctx._recorder
        if recorder is not None and recorder.failed_checks:
            failed = recorder.failed_checks
            item._pytest_runner_checks_failed = len(failed)
            report.outcome = "failed"
            report.longrepr = (
                f"ExpectationFailed: {len(failed)} 条软断言未通过："
                + "; ".join(c.message or c.name for c in failed[:5])
            )


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_protocol(item: pytest.Item, nextitem: Optional[pytest.Item]):
    """每个 test：重置记录器 → 跑 → 组装记录 → 追加报告。"""
    recorder = StepRecorder()
    _ctx._recorder = recorder
    from .context import _current_device

    _current_device.set(None)  # 兜底清残留（fixture teardown 正常时本就为 None）
    # 证据路径去重段：同一脚本多个 test 的默认 step key 都是 s1/s2，必须按 test 分目录
    recorder.test_scope = str(item.name or "test")
    t0 = _time.monotonic()
    outcome = yield
    _ctx._recorder = None
    duration_ms = int((_time.monotonic() - t0) * 1000)

    reports = getattr(item, "_pytest_runner_reports", None) or {}
    status, error = _derive_status(item, reports)
    steps = [s.to_dict() for s in recorder.steps]

    # 步骤外的失败（没有任何 step 包住）→ 虚拟步骤兜底
    if status in ("fail", "error") and error and not any(s.get("error") for s in steps):
        steps.append({
            "key": "__test__",
            "name": "test 体外异常（未包 step）",
            "status": "fail",
            "duration_ms": duration_ms,
            "error": error,
            "checks": [],
            "evidence": [],
            "meta": {},
        })

    _REPORT["tests"].append({
        "nodeid": item.nodeid,
        "case": _case_marker(item),
        "status": status,
        "duration_ms": duration_ms,
        "steps": steps,
        "checks_failed": len(recorder.failed_checks),
        "checks": [c.to_dict() for c in recorder.failed_checks],
        "error": error,
    })
    return outcome


def _derive_status(item: pytest.Item, reports: dict) -> tuple[str, Optional[dict]]:
    setup = reports.get("setup")
    call = reports.get("call")
    teardown = reports.get("teardown")

    if setup is not None and setup.skipped:
        return "skip", None
    if setup is not None and setup.failed:
        return "error", _longrepr_dict(setup.longrepr)
    if call is not None:
        if call.passed:
            if teardown is not None and teardown.failed:
                return "error", _longrepr_dict(teardown.longrepr)
            return "pass", None
        if call.skipped:
            return "skip", None
        if call.failed:
            return "fail", _longrepr_dict(call.longrepr)
    if teardown is not None and teardown.failed:
        return "error", _longrepr_dict(teardown.longrepr)
    return "error", None


def _longrepr_dict(longrepr: Any) -> Optional[dict]:
    if longrepr is None:
        return None
    text = str(longrepr)
    message = text
    for line in reversed(text.splitlines()):
        if line.startswith("E ") and ":" in line:
            message = line[2:].strip()
            break
    return {
        "type": "AssertionError" if "AssertionError" in text else "TestError",
        "message": message[:2000],
        "traceback": text[:20000],
    }
