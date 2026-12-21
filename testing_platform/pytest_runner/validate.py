"""pytest 脚本的确定性校验门（能力面 ``pytest.validate``）。

规则全部静态（AST），不执行代码：

========  ==============================================================
R1        可编译；至少一个 ``test_*`` 函数
R2        import 白名单（见 ``ALLOWED_IMPORTS``）
R3        每个 test 函数至少一个 ``step()``（with 或装饰器）
R4        禁 ``time.sleep``（等界面用 ``wait_visible/wait_foreground``）
R5        禁危险调用：``open/eval/exec/compile/__import__``
R6        禁危险模块（``subprocess/socket/os.system/...`` —— R2 已挡，双保险）
R7        建议 ``pytestmark = pytest.mark.case(...)``（warning，不阻断）
========  ==============================================================

返回 ``{"valid": bool, "issues": [{"code","severity","message","line"}]}``。
"""
from __future__ import annotations

import ast
from typing import Any

__all__ = ["validate_script", "ALLOWED_IMPORTS", "FORBIDDEN_CALLS"]

ALLOWED_IMPORTS: frozenset[str] = frozenset({
    "pytest", "pytest_runner", "lubricant_testing",
    "json", "re", "datetime", "time", "math", "uuid", "random",
    "string", "base64", "hashlib", "itertools", "functools", "collections",
})

FORBIDDEN_CALLS: frozenset[str] = frozenset({"open", "eval", "exec", "compile", "__import__"})

#: 危险模块前缀（即便绕过 import 白名单，属性调用也挡）
FORBIDDEN_MODULE_PREFIXES: tuple[str, ...] = (
    "subprocess", "socket", "shutil", "ctypes", "multiprocessing", "threading",
    "importlib", "pathlib", "os.system", "os.popen", "os.remove", "os.unlink",
)


def _issue(code: str, severity: str, message: str, line: int = 0) -> dict:
    return {"code": code, "severity": severity, "message": message, "line": line}


def _import_names(node: ast.AST) -> list[str]:
    names: list[str] = []
    if isinstance(node, ast.Import):
        for alias in node.names:
            names.append(alias.name.split(".")[0])
    elif isinstance(node, ast.ImportFrom):
        if node.module:
            names.append(node.module.split(".")[0])
    return names


def _call_name(node: ast.Call) -> str:
    func = node.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        base = ""
        if isinstance(func.value, ast.Name):
            base = func.value.id + "."
        return base + func.attr
    return ""


def _has_step_in(func: ast.AST) -> bool:
    """函数体内是否有 ``with step(...)`` / ``@step(...)`` 装饰。"""
    for deco in getattr(func, "decorator_list", []):
        target = deco.func if isinstance(deco, ast.Call) else deco
        name = target.id if isinstance(target, ast.Name) else (
            target.attr if isinstance(target, ast.Attribute) else ""
        )
        if name == "step":
            return True
    for node in ast.walk(func):
        if isinstance(node, ast.With):
            for item in node.items:
                expr = item.context_expr
                if isinstance(expr, ast.Call):
                    func_expr = expr.func
                    name = func_expr.id if isinstance(func_expr, ast.Name) else (
                        func_expr.attr if isinstance(func_expr, ast.Attribute) else ""
                    )
                    if name == "step":
                        return True
    return False


def validate_script(source: str) -> dict[str, Any]:
    """校验 pytest 脚本源码。"""
    issues: list[dict] = []
    text = source or ""
    if not text.strip():
        return {"valid": False, "issues": [_issue("R1_empty", "error", "脚本为空")]}

    try:
        tree = ast.parse(text)
    except SyntaxError as exc:
        return {"valid": False, "issues": [
            _issue("R1_syntax", "error", f"语法错误：{exc.msg}", int(exc.lineno or 0))
        ]}

    tests = [
        node for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and str(node.name).startswith("test_")
    ]
    if not tests:
        issues.append(_issue("R1_no_test", "error", "至少需要一个 test_* 函数"))

    has_case_marker = False
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == "pytestmark":
                    has_case_marker = True
        if isinstance(node, ast.Call):
            if _call_name(node).endswith("mark.case"):
                has_case_marker = True

    for node in ast.walk(tree):
        # R2 import 白名单
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for name in _import_names(node):
                if name and name not in ALLOWED_IMPORTS:
                    issues.append(_issue(
                        "R2_import", "error",
                        f"不允许 import {name!r}（白名单：见 pytest.validate 文档）",
                        getattr(node, "lineno", 0),
                    ))
        # R4/R5/R6 调用检查
        if isinstance(node, ast.Call):
            name = _call_name(node)
            if name in ("time.sleep", "sleep"):
                issues.append(_issue(
                    "R4_sleep", "error",
                    "禁止 time.sleep——等待界面用 device.wait_visible / wait_foreground",
                    getattr(node, "lineno", 0),
                ))
            if name in FORBIDDEN_CALLS:
                issues.append(_issue(
                    "R5_forbidden_call", "error",
                    f"禁止调用 {name}()（脚本运行在受限环境）",
                    getattr(node, "lineno", 0),
                ))
            for prefix in FORBIDDEN_MODULE_PREFIXES:
                if name == prefix or name.startswith(prefix):
                    issues.append(_issue(
                        "R6_forbidden_module", "error",
                        f"禁止使用 {prefix}（脚本只能经 device/http/ai_judge 通道访问外部）",
                        getattr(node, "lineno", 0),
                    ))

    # R3 每个 test 至少一个 step
    for func in tests:
        if not _has_step_in(func):
            issues.append(_issue(
                "R3_no_step", "error",
                f"test 函数 {func.name} 未使用 step()——步骤边界是报告与截图的基础",
                getattr(func, "lineno", 0),
            ))

    # R7 case 关联建议（不阻断）
    if not has_case_marker:
        issues.append(_issue(
            "R7_no_case_marker", "warning",
            "建议加 pytestmark = pytest.mark.case(\"TC-xxxx\") 关联用例（报告可回链）",
        ))

    valid = not any(i["severity"] == "error" for i in issues)
    return {"valid": valid, "issues": issues}
