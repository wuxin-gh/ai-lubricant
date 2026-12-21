"""pytest 节点执行测试（testing_platform/pytest_runner/node_runner.py）。

运行：``python -m pytest tests/test_pytest_node_runner.py -q``（不需要真机/真节点）。

覆盖：
- ``build_node_bundle`` 打包齐全（框架包 + conftest + 脚本 + 入口 + 环境）
- ``select_execution_node`` 的能力/状态筛选与定向选择
- ``preflight_node`` 的 python/pytest 校验与可选自动安装
- ``execute_script_on_node`` 端到端（假节点客户端：上传→执行→回传→落证据→映射）
"""
from __future__ import annotations

import base64
import io
import json
import sys
import tarfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from testing_platform.pytest_runner.node_runner import (  # noqa: E402
    build_node_bundle,
    execute_script_on_node,
    parse_payload,
    select_execution_node,
    preflight_node,
    NodeExecError,
    _NODE_ENTRY,
)


def _node(**kw):
    base = {
        "node_id": "n1", "status": "approved", "role": "execution", "online": True,
        "capabilities": {"host_exec": "true", "file_upload": "true", "os": "linux"},
        "last_heartbeat_at": "2026-11-28T00:00:00",
    }
    base.update(kw)
    return base


# ── build_node_bundle ───────────────────────────────────────────
def test_build_node_bundle_complete():
    files = build_node_bundle(
        code="TEST-0001", source="def test_a(): pass", conftest="CF", env_payload={"K": "V"},
    )
    assert "conftest.py" in files and files["conftest.py"] == b"CF"
    assert "test_TEST-0001.py" in files
    assert "node_entry.py" in files and "pytest.main" in files["node_entry.py"].decode()
    assert json.loads(files["env.json"]) == {"K": "V"}
    # 框架包五个模块齐全，且不上传依赖 engine 的 runner.py
    for name in ("__init__.py", "context.py", "device.py", "fixtures.py", "plugin.py"):
        assert f"pytest_runner/{name}" in files
    assert "pytest_runner/runner.py" not in files


# ── select_execution_node ──────────────────────────────────────
def test_select_picks_capable_node():
    nodes = [_node(node_id="a"), _node(node_id="b", online=False),
             _node(node_id="c", capabilities={"host_exec": "true", "os": "linux"}),
             _node(node_id="d", capabilities={"host_exec": "true", "file_upload": "true", "os": "windows"})]
    chosen = select_execution_node(nodes)
    assert chosen["node_id"] == "a"


def test_select_direct_node():
    nodes = [_node(node_id="a"), _node(node_id="b")]
    assert select_execution_node(nodes, node_id="b")["node_id"] == "b"
    with pytest.raises(NodeExecError):
        select_execution_node(nodes, node_id="nope")


def test_select_no_eligible():
    nodes = [_node(node_id="a", online=False)]
    with pytest.raises(NodeExecError):
        select_execution_node(nodes)


# ── preflight_node ──────────────────────────────────────────────
class _FakeClient:
    def __init__(self, *, python_ok=True, pytest_ok=True, pip_ok=True):
        self.python_ok = python_ok
        self.pytest_ok = pytest_ok
        self.pip_ok = pip_ok
        self.calls: list[str] = []

    async def host_exec(self, node_id, command, *, cwd="", timeout_ms=0, max_output_bytes=0):
        self.calls.append(command)
        if "sys.version" in command:
            return {"exit_code": 0 if self.python_ok else 127, "stdout": "3.12", "stderr": ""}
        if "import pytest" in command:
            return {"exit_code": 0 if self.pytest_ok else 1, "stdout": "8.3", "stderr": ""}
        if "pip install" in command:
            return {"exit_code": 0 if self.pip_ok else 1, "stdout": "", "stderr": ""}
        return {"exit_code": 0, "stdout": "", "stderr": ""}


@pytest.mark.asyncio
async def test_preflight_ok():
    c = _FakeClient()
    assert await preflight_node(c, _node()) == "python3"


@pytest.mark.asyncio
async def test_preflight_missing_python():
    with pytest.raises(NodeExecError):
        await preflight_node(_FakeClient(python_ok=False), _node())


@pytest.mark.asyncio
async def test_preflight_missing_pytest_and_auto_install():
    with pytest.raises(NodeExecError):
        await preflight_node(_FakeClient(pytest_ok=False), _node(), auto_install=False)
    c = _FakeClient(pytest_ok=False)
    assert await preflight_node(c, _node(), auto_install=True) == "python3"
    assert any("pip install" in cmd for cmd in c.calls)


# ── parse_payload / _write_evidence ─────────────────────────────
def test_parse_payload_roundtrip():
    payload = {"report": {"x": 1}, "evidence_tar_b64": "aGk="}
    body = base64.b64encode(json.dumps(payload).encode()).decode()
    text = f"noise\n##ALB_RESULT_BEGIN##\n{body}\n##ALB_RESULT_END##\ntrailing"
    assert parse_payload(text) == payload


def test_parse_payload_missing_markers():
    with pytest.raises(NodeExecError):
        parse_payload("no result here")


# ── execute_script_on_node（端到端，假节点）─────────────────────
def _build_result_stdout(run_id: str) -> str:
    """构造节点回传：report + 证据 tar（含一个截图文件）。"""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        data = b"fake-jpeg-bytes"
        member = tarfile.TarInfo("test_a/s1/01-after.jpg")
        member.size = len(data)
        tar.addfile(member, io.BytesIO(data))
    ev = base64.b64encode(buf.getvalue()).decode()
    report = {
        "tests": [{
            "nodeid": "test_a.py::test_a", "case": "TC-1", "status": "pass",
            "duration_ms": 5, "steps": [{
                "key": "s1", "name": "打开", "status": "pass", "duration_ms": 5,
                "checks": [], "error": None,
                "evidence": [{"kind": "file", "path": "test_a/s1/01-after.jpg",
                              "mime": "image/jpeg", "size": len(data)}],
            }],
            "checks_failed": 0, "checks": [], "error": None,
        }],
        "framework": "pytest_runner/1",
    }
    payload = {"report": report, "evidence_tar_b64": ev}
    body = base64.b64encode(json.dumps(payload).encode()).decode()
    return f"##ALB_RESULT_BEGIN##\n{body}\n##ALB_RESULT_END##\n"


class _E2EClient(_FakeClient):
    def __init__(self):
        super().__init__()
        self.uploads: list[tuple[str, bytes]] = []
        self.commands: list[str] = []

    async def host_exec(self, node_id, command, *, cwd="", timeout_ms=0, max_output_bytes=0):
        self.commands.append(command)
        if "sys.version" in command:
            return {"exit_code": 0, "stdout": "3.12", "stderr": ""}
        if "import pytest" in command:
            return {"exit_code": 0, "stdout": "8.3", "stderr": ""}
        if "mkdir" in command:
            return {"exit_code": 0, "stdout": "", "stderr": ""}
        if "node_entry.py" in command:
            return {"exit_code": 0, "stdout": _build_result_stdout("run-1"), "stderr": ""}
        return {"exit_code": 0, "stdout": "", "stderr": ""}

    async def upload_file(self, node_id, path, data, *, overwrite=False):
        self.uploads.append((path, data))
        return {"ok": True, "bytes_written": len(data), "path": path, "error": ""}


class _Script:
    id = "11111111-1111-1111-1111-111111111111"
    code = "TEST-0001"
    source = "def test_a(): pass"
    project_id = "22222222-2222-2222-2222-222222222222"


@pytest.mark.asyncio
async def test_execute_script_on_node_e2e(tmp_path):
    client = _E2EClient()
    node = _node()
    result, report, truncated = await execute_script_on_node(
        script=_Script(), client=client, node=node,
        base_url="http://platform.example", api_key="k", run_id="run-1",
        env_vars={}, evidence_root=str(tmp_path), timeout_s=300,
    )
    assert truncated is False
    assert result.status == "pass"
    assert result.scenario_code == "TEST-0001"

    # 上传了脚本、框架包、入口、环境
    paths = [p for p, _ in client.uploads]
    assert any(p.endswith("test_TEST-0001.py") for p in paths)
    assert any("pytest_runner/context.py" in p for p in paths)
    assert any(p.endswith("node_entry.py") for p in paths)
    assert any(p.endswith("env.json") for p in paths)

    # 证据落盘 + 路径映射
    step = result.steps[0]
    assert step.evidence[0]["path"] == "run-1/TEST-0001/test_a/s1/01-after.jpg"
    local = tmp_path / "run-1" / "TEST-0001" / "test_a" / "s1" / "01-after.jpg"
    assert local.exists() and local.read_bytes() == b"fake-jpeg-bytes"

    # 执行命令在同一工作目录调节点入口
    cmd = [c for c in client.commands if "node_entry.py" in c][0]
    assert "node_entry.py" in cmd and "cd " in cmd
