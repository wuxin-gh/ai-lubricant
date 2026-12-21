"""节点侧 system prompt 的 ``[Runtime Environment]`` 段。

锁三件事：
1. 段名与 tools.py 里 code_run 描述引用的名字一致（模型按这个名字去读）；
2. 事实来自节点自身（platform），包含 OS/架构/Python/默认 shell；
3. 真的拼进了本轮 system prompt（不只是定义了一个没人用的函数）。
"""
import os
import platform as _platform
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))
sys.path.insert(0, str(_ROOT / "server"))

os.environ.setdefault("AI_LUBRICANT_COMPAT_ENABLED", "true")

from agent_service_v2 import lubricant_service as ls


def test_segment_header_matches_code_run_contract():
    seg = ls._runtime_environment_segment()
    assert seg.startswith("[Runtime Environment]\n")


def test_segment_carries_host_facts_including_python():
    seg = ls._runtime_environment_segment()
    label = {"Windows": "Windows", "Linux": "Linux", "Darwin": "macOS"}.get(
        _platform.system(), _platform.system()
    )
    assert f"- OS: {label}" in seg
    machine = _platform.machine()
    if machine:
        assert machine in seg
    # OS 版本行：按平台取（macOS 版本号 / Windows build / Linux 发行版名）
    version = ls._os_version_label(_platform.system())
    if version:
        assert f"- OS version: {version}" in seg
    # Python 版本：节点 venv 的真实解释器版本
    assert f"- Python: {_platform.python_version()}" in seg
    assert (
        "- code_run default shell: cmd.exe" in seg
        or "- code_run default shell: /bin/sh" in seg
    )


def test_drive_stream_appends_segment_to_system_prompt():
    src = Path(ls.__file__).read_text(encoding="utf-8")
    # 定义 + 在 _drive_stream 里拼进 system_prompt（只定义不拼 = 模型看不到）
    assert "def _runtime_environment_segment(" in src
    assert "runtime_env = _runtime_environment_segment()" in src
    assert "system_prompt = f\"{system_prompt}\\n\\n{runtime_env}\".strip()" in src
