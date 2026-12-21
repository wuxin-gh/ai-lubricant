"""pytest_runner —— 场景脚本执行框架（pytest 形态）。

模块布局见包 docstring；脚本只用 ``from pytest_runner import step, expect, attach``。

**包名双注册**：平台内部 import 路径是 ``testing_platform.pytest_runner``；pytest
子进程里的脚本用 ``import pytest_runner``——runner 物化 conftest 时把
``testing_platform/`` 的父目录加进 sys.path 并做一次别名重导（见 runner.py）。
"""
from .context import attach, expect, step  # noqa: F401
