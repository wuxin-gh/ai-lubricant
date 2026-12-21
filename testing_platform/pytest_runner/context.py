"""pytest 脚本公共 API：``step`` / ``expect`` / ``attach`` + 步骤记录器。

**只依赖标准库**。框架包由 ``pytest_runner.runner`` 物化进 pytest 子进程；脚本
里 ``from lubricant_testing import step, expect`` 拿到的就是这里的符号。

设计约定：

* ``step()`` 是步骤边界——报告里的一行。退出时**自动截图**（当前测试注入了
  ``device`` fixture 时），失败再加 a11y 树。
* ``expect()`` 是软断言——失败不中断，全部收集，test 结束由插件统一定性。
* 步骤记录器是模块级单例，由 ``pytest_runner.plugin`` 在每个 test 前重置。
"""
from __future__ import annotations

import contextlib
import io
import time as _time
import traceback as _traceback
from contextvars import ContextVar
from typing import Any, Callable, Iterator, Optional

__all__ = [
    "step",
    "expect",
    "attach",
    "Step",
    "Check",
    "StepRecorder",
    "current_device",
]

#: 当前测试注册的 DeviceClient（``device`` fixture 设置）。pytest 串行执行，
#: ContextVar 天然安全，脚本零感知。
_current_device: ContextVar[Optional[Any]] = ContextVar(
    "pytest_runner_device", default=None
)

#: 当前 test 的记录器（插件重置）。模块级单例 + 串行执行，语义正确。
_recorder: Optional["StepRecorder"] = None


def current_device() -> Optional[Any]:
    """当前测试注册的 DeviceClient（没有则 None）。"""
    return _current_device.get()


def _recorder_or_raise() -> "StepRecorder":
    if _recorder is None:
        raise RuntimeError(
            "step/expect 必须在 pytest 测试体内使用（框架包由 runner 加载，"
            "插件负责创建记录器）"
        )
    return _recorder


#: 证据落盘根目录（runner 通过 env 注入；未配置时 evidence 退化为内存条目）。
EVIDENCE_ROOT: Optional[str] = None


def set_evidence_root(path: Optional[str]) -> None:
    """设置证据目录（runner 物化时调用）。"""
    global EVIDENCE_ROOT
    EVIDENCE_ROOT = path or None


def _evidence_rel_path(kind_ext: str, step_key: str, seq: int,
                       filename: str = "", scope: str = "") -> str:
    """证据相对路径：``{test_scope}/{step_key}/{seq:02d}-{filename}``。

    三个去重维度缺一不可：
    - ``scope``：同一脚本多个 test 函数时默认 step key 都是 s1/s2（每个 test 独立
      计数），不带 test 段会跨 test 互相覆盖（2026-11-19 审计）。
    - ``seq``：同一步骤内多条证据的顺序。
    - ``filename``：同一步骤内用户 ``attach()`` 的附件与步骤退出自动截图（after.jpg）
      可能同 seq 同扩展名，必须靠文件名区分。
    """
    base = filename or f"{seq:02d}.{kind_ext}"
    rel = f"{step_key}/{seq:02d}-{base}" if not base.startswith(f"{seq:02d}") else f"{step_key}/{base}"
    return f"{scope}/{rel}" if scope else rel


def _write_evidence(data: bytes, filename: str, step_key: str, seq: int,
                    mime: str, scope: str = "") -> Optional[dict]:
    """落盘证据（截图/树/附件）。失败/无目录 → 返回内存条目（b64 截断）。"""
    if EVIDENCE_ROOT:
        ext = filename.rsplit(".", 1)[-1] if "." in filename else "bin"
        rel = _evidence_rel_path(ext, step_key, seq, filename=filename, scope=scope)
        try:
            import pathlib as _p

            full = _p.Path(EVIDENCE_ROOT) / rel
            full.parent.mkdir(parents=True, exist_ok=True)
            full.write_bytes(data)
            return {"kind": "file", "path": rel, "mime": mime, "size": len(data)}
        except OSError:
            pass
    # 内存条目：截断 64KB，防 report.json 膨胀
    return {"kind": "b64", "data": data[:64 * 1024].decode("latin-1"),
            "mime": mime, "size": len(data)}


class Check:
    """一条软断言记录。"""

    def __init__(self, name: str, passed: bool, message: str = "",
                 expected: Any = None, actual: Any = None) -> None:
        self.name = name
        self.passed = passed
        self.message = message
        self.expected = expected
        self.actual = actual

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "passed": self.passed,
            "message": self.message,
            "expected": self.expected,
            "actual": self.actual,
        }


class Step:
    """一个步骤记录。"""

    def __init__(self, name: str, key: str, **meta: Any) -> None:
        self.name = name
        self.key = key
        self.meta = meta
        self.started_at = _time.monotonic()
        self.duration_ms = 0
        self.status = "running"
        self.error: Optional[dict] = None
        self.checks: list[Check] = []
        self.evidence: list[dict] = []
        self._seq = 0

    def to_dict(self) -> dict:
        return {
            "key": self.key,
            "name": self.name,
            "status": self.status,
            "duration_ms": self.duration_ms,
            "error": self.error,
            "checks": [c.to_dict() for c in self.checks],
            "evidence": self.evidence,
            "meta": self.meta,
        }


class StepRecorder:
    """单次 test 的步骤/断言/证据收集器。"""

    def __init__(self) -> None:
        self.steps: list[Step] = []
        self.checks: list[Check] = []
        self.test_scope: str = ""  # 当前 test 的函数名（证据路径去重段，plugin 设置）

    def reset(self) -> None:
        self.steps = []
        self.checks = []
        self.test_scope = ""

    def start(self, name: str, key: Optional[str] = None, **meta: Any) -> Step:
        step = Step(name, key or f"s{len(self.steps) + 1}", **meta)
        step._seq = len(self.steps) + 1
        self.steps.append(step)
        return step

    def finish(self, step: Step, status: str, error: Optional[BaseException]) -> None:
        step.duration_ms = int((_time.monotonic() - step.started_at) * 1000)
        # 软断言失败也是步骤失败（报告里步骤行必须红）
        failed_checks = any(not c.passed for c in step.checks)
        step.status = "fail" if (error is not None or failed_checks) else status
        if error is not None:
            step.error = _error_dict(error)

    def add_check(self, check: Check) -> bool:
        self.checks.append(check)
        current = self.steps[-1] if self.steps else None
        if current is not None:
            current.checks.append(check)
        return check.passed

    @property
    def failed_checks(self) -> list[Check]:
        return [c for c in self.checks if not c.passed]

    def attach(self, data: bytes, filename: str, mime: str = "application/octet-stream",
               step: Optional[Step] = None) -> dict:
        """给当前步骤（或指定步骤）挂证据。"""
        target = step or (self.steps[-1] if self.steps else None)
        entry = _write_evidence(data, filename, target.key if target else "adhoc",
                                target._seq if target else len(self.steps) + 1, mime,
                                scope=self.test_scope)
        if target is not None:
            target.evidence.append(entry)
        return entry


def _error_dict(exc: BaseException) -> dict:
    buf = io.StringIO()
    _traceback.print_exception(exc, file=buf)
    text = buf.getvalue().strip()
    return {
        "type": type(exc).__name__,
        "message": str(exc)[:2000] or type(exc).__name__,
        "traceback": text[:20000],
    }


def _capture_step_evidence(step: Step, recorder: StepRecorder, failed: bool) -> None:
    """步骤退出自动留证：截图（必有）+ a11y 树（仅失败）。设备故障不掩盖真失败。"""
    client = _current_device.get()
    if client is None:
        return
    try:
        shot = client.screenshot()
        recorder.attach(shot, "after.jpg", "image/jpeg", step)
    except Exception:
        pass
    if failed:
        try:
            tree = client.dump_tree().encode("utf-8")
            recorder.attach(tree, "tree.txt", "text/plain", step)
        except Exception:
            pass


@contextlib.contextmanager
def step(name: str, *, key: Optional[str] = None, **meta: Any) -> Iterator[Step]:
    """步骤边界。正常退出记 pass + 自动截图；异常记 fail + 截图 + 树并重抛。"""
    recorder = _recorder_or_raise()
    s = recorder.start(name, key=key, **meta)
    error: Optional[BaseException] = None
    try:
        yield s
    except BaseException as exc:  # 含 pytest.skip 之外的真实异常
        error = exc
    finally:
        failed = error is not None
        if not failed:
            _capture_step_evidence(s, recorder, failed=False)
        else:
            _capture_step_evidence(s, recorder, failed=True)
        recorder.finish(s, "fail" if failed else "pass", error)
    if error is not None:
        raise error


class Expectation:
    """软断言：失败不中断，记录后由插件在 test 结束统一判 fail。"""

    def __init__(self, actual: Any, message: Optional[str] = None) -> None:
        self.actual = actual
        self.message = message or ""
        self._name = "expect"

    def _record(self, name: str, passed: bool, message: str, expected: Any) -> bool:
        check = Check(name=name, passed=passed,
                      message=message or self.message,
                      expected=expected, actual=self.actual)
        return _recorder_or_raise().add_check(check)

    def equal(self, expected: Any, message: Optional[str] = None) -> bool:
        return self._record("equal", self.actual == expected, message or "", expected)

    def not_equal(self, expected: Any, message: Optional[str] = None) -> bool:
        return self._record("not_equal", self.actual != expected, message or "", expected)

    def contains(self, needle: Any, message: Optional[str] = None) -> bool:
        return self._record("contains", needle in (self.actual or ""), message or "", needle)

    def in_(self, seq: Any, message: Optional[str] = None) -> bool:
        return self._record("in", self.actual in seq, message or "", seq)

    def true(self, message: Optional[str] = None) -> bool:
        return self._record("true", bool(self.actual), message or "", True)

    def false(self, message: Optional[str] = None) -> bool:
        return self._record("false", not bool(self.actual), message or "", False)

    def match(self, predicate: Callable[[Any], bool], message: str = "",
              label: Optional[str] = None) -> bool:
        name = label or "match"
        return self._record(name, bool(predicate(self.actual)), message, None)


def expect(actual: Any, message: Optional[str] = None) -> Expectation:
    """软断言入口。"""
    return Expectation(actual, message)


def attach(data: Any, filename: Optional[str] = None,
           mime: str = "application/octet-stream") -> dict:
    """把附件挂到当前步骤。``data`` 为 bytes；str 按 utf-8 编码。"""
    recorder = _recorder_or_raise()
    if isinstance(data, str):
        data = data.encode("utf-8")
    return recorder.attach(data, filename or "attachment.bin", mime)
