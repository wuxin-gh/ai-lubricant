"""节点侧 pytest 执行：把脚本与框架包上传到节点、在节点跑、一次性回传结果。

设计（用户定版）：**运行不放在服务器**——脚本还要对被测系统发接口请求，应在
**自定义服务器节点**上跑；跑完**一次性**上报结果与证据。

复用现有节点通道，**不改 proto、不改 Go**：

* ``NodeClient.host_exec`` —— 节点 shell 跑命令，回传 stdout/stderr/exit code
  （输出上限 16 MiB，超时上限 10 min，见节点 ``host_exec.go`` 常量）。
* ``NodeClient.upload_file`` —— 把文件分块上传到节点（单文件 ≤10 MiB）。

执行模型（一条 ``host_exec`` 收尾，其余都是上传）：

    选节点（host_exec+file_upload 能力、在线、非 Windows）
      → 建工作目录 → 上传 {pytest_runner 框架包, conftest.py, 脚本, node_entry.py, env.json}
      → host_exec: cd 目录 && python3 node_entry.py
      → node_entry 跑 pytest、读 report.json、把证据 tar 打包
      → stdout 以标记包裹的 JSON 一次性回传 {report, evidence_tar_b64}
      → 服务端解码 → report_to_scenario_result → 落证据到本地 evidence 目录

**证据以 base64 内嵌回传**（不做节点侧文件下载——现有协议没有 download RPC）。
单次回传上限 :data:`MAX_PAYLOAD_B64_BYTES`（base64 前 8 MiB，压缩后通常远小于）。
超限时保留 ``report``、跳过证据打包并标记 ``evidence_truncated``，不静默丢步骤。

节点前置条件：已审批且在线、带 ``host_exec`` + ``file_upload`` 能力标签、非
Windows、装有 python3 + pytest（可开 ``TESTING_PYTEST_AUTO_INSTALL`` 自动 pip
安装）。这些由 :func:`preflight_node` 显式检查，失败给可读错误。
"""
from __future__ import annotations

import base64
import io
import json
import logging
import os
import tarfile
import uuid
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

from .runner import report_to_scenario_result

__all__ = [
    "NodeExecError",
    "build_node_bundle",
    "select_execution_node",
    "preflight_node",
    "execute_script_on_node",
    "MAX_PAYLOAD_B64_BYTES",
    "parse_payload",
]

#: 单次结果回传的 base64 上限（节点 host_exec 上限 16 MiB，这里留余量）。
MAX_PAYLOAD_B64_BYTES = 8 * 1024 * 1024

#: 回传标记：stdout 里夹在这两者之间的就是结果负载。
_BEGIN = "##ALB_RESULT_BEGIN##"
_END = "##ALB_RESULT_END##"

#: 框架包目录（本文件所在包 = testing_platform/pytest_runner/）。
_FRAMEWORK_DIR = Path(__file__).resolve().parent

#: 只上传节点跑脚本必需的文件（runner.py 依赖 engine，不上传）。
_FRAMEWORK_FILES: tuple[str, ...] = (
    "__init__.py",
    "context.py",
    "device.py",
    "fixtures.py",
    "plugin.py",
)

#: 节点侧入口：读 env.json → 设环境变量 → 跑 pytest → 读报告+证据 → 回传负载。
_NODE_ENTRY = '''\
"""节点侧 pytest 入口（由 testing_platform.pytest_runner.node_runner 生成）。"""
import base64
import io
import json
import os
import tarfile
import sys


def _load_env():
    path = os.environ.get("ALB_ENV_FILE", "env.json")
    with open(path, "r", encoding="utf-8") as fh:
        raw = json.load(fh)
    for key, value in raw.items():
        if isinstance(value, str):
            os.environ[key] = value
    return raw


def _emit(payload: dict) -> None:
    body = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
    b64 = base64.b64encode(body).decode("ascii")
    sys.stdout.write("##ALB_RESULT_BEGIN##\\n")
    sys.stdout.write(b64)
    sys.stdout.write("\\n##ALB_RESULT_END##\\n")
    sys.stdout.flush()


def main() -> int:
    env = _load_env()
    # PYTHONPATH 在进程启动后才设进 os.environ 不会重建 sys.path；工作目录里
    # 就是 pytest_runner 包，显式插到最前，保证 `-p pytest_runner.plugin` 可导入。
    sys.path.insert(0, os.getcwd())
    import pytest

    args = [".", "-p", "pytest_runner.plugin", "-p", "no:cacheprovider",
            "-q", "--no-header"]
    code = pytest.main(args)

    report_path = os.environ.get("PYTEST_RUNNER_REPORT", "report.json")
    report = {}
    if os.path.exists(report_path):
        with open(report_path, "r", encoding="utf-8") as fh:
            report = json.load(fh)
    report["exit_code"] = int(code)

    evidence = b""
    evidence_dir = os.environ.get("TESTING_EVIDENCE_DIR", "")
    if evidence_dir and os.path.isdir(evidence_dir):
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            for root, _dirs, names in os.walk(evidence_dir):
                for name in sorted(names):
                    full = os.path.join(root, name)
                    rel = os.path.relpath(full, evidence_dir).replace(os.sep, "/")
                    tar.add(full, arcname=rel)
        evidence = base64.b64encode(buf.getvalue()).decode("ascii")

    _emit({"report": report, "evidence_tar_b64": evidence})
    return int(code)


if __name__ == "__main__":
    raise SystemExit(main())
'''


class NodeExecError(RuntimeError):
    """节点执行失败（选不到节点 / 上传失败 / 执行失败 / 结果不可解析）。"""


def _load_framework_files() -> dict[str, bytes]:
    files: dict[str, bytes] = {}
    for name in _FRAMEWORK_FILES:
        path = _FRAMEWORK_DIR / name
        if not path.exists():
            raise NodeExecError(f"框架文件缺失：{name}")
        files[f"pytest_runner/{name}"] = path.read_bytes()
    return files


def _safe_filename(code: str) -> str:
    safe = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in str(code))
    return f"test_{safe or 'script'}.py"


def build_node_bundle(
    *,
    code: str,
    source: str,
    conftest: str,
    env_payload: Mapping[str, str],
) -> dict[str, bytes]:
    """组装要上传到节点的文件树：框架包 + conftest + 脚本 + 入口 + 环境。"""
    files = _load_framework_files()
    files["conftest.py"] = conftest.encode("utf-8")
    files[_safe_filename(code)] = (source or "").encode("utf-8")
    files["node_entry.py"] = _NODE_ENTRY.encode("utf-8")
    files["env.json"] = json.dumps(
        {str(k): str(v) for k, v in (env_payload or {}).items()}, ensure_ascii=False
    ).encode("utf-8")
    return files


# ── 节点选择 ────────────────────────────────────────────────────
def _is_executable_node(node: Mapping[str, Any]) -> bool:
    caps = node.get("capabilities") or {}
    os_name = str(caps.get("os") or "").strip().lower()
    if os_name == "windows":
        return False
    return (
        str(caps.get("host_exec") or "").lower() == "true"
        and str(caps.get("file_upload") or "").lower() == "true"
    )


def select_execution_node(
    nodes: Sequence[Mapping[str, Any]], *, node_id: str = "",
    require_role: str = "execution",
) -> dict[str, Any]:
    """从节点列表里挑一个可用的执行节点。

    要求：在线、已审批、角色匹配、带 host_exec + file_upload 能力。给了
    ``node_id`` 就定向，未命中给可读错误。
    """
    eligible = [
        n for n in nodes
        if n.get("online") and n.get("status") == "approved"
        and n.get("role") == require_role and _is_executable_node(n)
    ]
    target = str(node_id or "").strip()
    if target:
        for n in eligible:
            if str(n.get("node_id") or "") == target:
                return n
        raise NodeExecError(
            f"指定的节点 {target!r} 不可用作 pytest 执行：需在线、已审批、"
            "role=execution，且带 host_exec + file_upload 能力"
        )
    if not eligible:
        raise NodeExecError(
            "没有可用的 pytest 执行节点：需存在在线、已审批的 execution 节点，"
            "且带 host_exec + file_upload 能力标签"
        )
    # 选在线节点中最近心跳的，减少抢占
    eligible.sort(key=lambda n: str(n.get("last_heartbeat_at") or ""), reverse=True)
    return eligible[0]


def _check_node_ready(node: Mapping[str, Any]) -> None:
    caps = node.get("capabilities") or {}
    os_name = str(caps.get("os") or "").strip().lower()
    if os_name == "windows":
        raise NodeExecError("Windows 节点暂不支持 pytest 执行（仅支持 POSIX 节点）")
    if str(caps.get("host_exec") or "").lower() != "true":
        raise NodeExecError("节点缺少 host_exec 能力，无法在节点执行 pytest")
    if str(caps.get("file_upload") or "").lower() != "true":
        raise NodeExecError("节点缺少 file_upload 能力，无法上传脚本与框架包")


async def preflight_node(
    client: Any, node: Mapping[str, Any], *, auto_install: bool = False,
) -> str:
    """确认节点具备 python3 + pytest（可选自动安装）。

    返回节点 shell 可用的解释器命令名（``python3``）。失败抛 :class:`NodeExecError`。
    """
    node_id = str(node.get("node_id") or "")
    _check_node_ready(node)

    probe = "python3 -c 'import sys;print(sys.version)' 2>&1"
    res = await client.host_exec(node_id, probe, timeout_ms=30_000, max_output_bytes=4096)
    if int(res.get("exit_code") or 0) != 0:
        raise NodeExecError(
            f"节点 {node_id} 没有 python3：{(res.get('stdout') or res.get('stderr') or '').strip()[-500:]}"
        )

    check = "python3 -c 'import pytest;print(pytest.__version__)' 2>&1"
    res = await client.host_exec(node_id, check, timeout_ms=30_000, max_output_bytes=4096)
    if int(res.get("exit_code") or 0) != 0:
        if not auto_install:
            raise NodeExecError(
                f"节点 {node_id} 未安装 pytest；请先安装或开启 "
                "TESTING_PYTEST_AUTO_INSTALL"
            )
        pip = "python3 -m pip install -q pytest 2>&1"
        res = await client.host_exec(
            node_id, pip, timeout_ms=600_000, max_output_bytes=8192
        )
        if int(res.get("exit_code") or 0) != 0:
            raise NodeExecError(f"节点 pytest 自动安装失败：{(res.get('stdout') or res.get('stderr') or '').strip()[-500:]}")

    return "python3"


# ── 上传 ────────────────────────────────────────────────────────
async def _upload_files(
    client: Any, node_id: str, workdir: str, files: Mapping[str, bytes],
) -> None:
    # 建工作目录（POSIX 节点）
    mkdir = f"mkdir -p {workdir}"
    res = await client.host_exec(node_id, mkdir, timeout_ms=30_000)
    if int(res.get("exit_code") or 0) != 0:
        raise NodeExecError(f"节点创建工作目录失败：{(res.get('stderr') or res.get('stdout') or '').strip()[-300:]}")
    for rel, data in files.items():
        target = f"{workdir}/{rel}"
        up = await client.upload_file(node_id, target, data, overwrite=True)
        if not up.get("ok"):
            raise NodeExecError(f"上传 {rel} 失败：{up.get('error') or '未知错误'}")


# ── 结果解析 ────────────────────────────────────────────────────
def parse_payload(stdout: str) -> dict[str, Any]:
    start = stdout.find(_BEGIN)
    end = stdout.rfind(_END)
    if start == -1 or end == -1 or end <= start:
        raise NodeExecError(
            "节点未返回结果负载（缺少标记段）；通常是脚本收集失败或 python/pytest 异常"
        )
    b64 = stdout[start + len(_BEGIN):end].strip()
    if not b64:
        raise NodeExecError("节点结果负载为空")
    try:
        return json.loads(base64.b64decode(b64.encode("ascii")).decode("utf-8"))
    except (ValueError, TypeError, UnicodeDecodeError) as exc:
        raise NodeExecError(f"节点结果负载解析失败：{exc}") from exc


def _write_evidence(
    evidence_root: str, run_id: str, script_code: str,
    evidence_tar_b64: str,
) -> tuple[str, bool]:
    """把节点回传的证据 tar 解到本地 evidence 目录，返回 (root, 是否截断)。

    落点与本地 runner 完全一致：``{evidence_root}/{run_id}/{code}/...``——节点
    侧的工作目录是 ``{workdir}/evidence/{test}/{step}/NN.jpg``，tar 内路径已去掉
    ``evidence/`` 段，因此解到 ``{evidence_root}/{run_id}/{code}`` 即对齐。
    """
    dest = os.path.join(evidence_root, str(run_id or "adhoc"), script_code)
    os.makedirs(dest, exist_ok=True)
    if not evidence_tar_b64:
        return dest, False
    if len(evidence_tar_b64) > MAX_PAYLOAD_B64_BYTES:
        return dest, True
    raw = base64.b64decode(evidence_tar_b64.encode("ascii"))
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as tar:
        # 防路径穿越：只接受落在 dest 之内的普通成员。
        base = Path(dest).resolve()
        for member in tar.getmembers():
            target = (base / member.name).resolve()
            if base not in target.parents and target != base:
                raise NodeExecError(f"证据包含越界路径：{member.name!r}")
            if not member.isfile():
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            source = tar.extractfile(member)
            if source is not None:
                target.write_bytes(source.read())
    return dest, False


# ── 主入口 ──────────────────────────────────────────────────────
async def execute_script_on_node(
    *,
    script: Any,
    client: Any,
    node: Mapping[str, Any],
    base_url: str,
    api_key: str = "",
    device_id: Optional[str] = None,
    run_id: Optional[str] = None,
    env_vars: Optional[Mapping[str, Any]] = None,
    evidence_root: str,
    timeout_s: float = 600,
    api_key_id: Optional[str] = None,
    target_base_url: Optional[str] = None,
    auto_install: bool = False,
) -> tuple[Any, dict, bool]:
    """在节点上跑一个脚本。返回 ``(ScenarioResult, report, evidence_truncated)``。"""
    from .runner import _CONFTEST, _build_env

    code = getattr(script, "code", "TEST")
    source = getattr(script, "source", "") or ""
    node_id = str(node.get("node_id") or "")

    interpreter = await preflight_node(client, node, auto_install=auto_install)

    # 超时上限：节点 host_exec 硬顶 10 min。
    timeout_ms = int(min(max(float(timeout_s or 600), 1.0), 600.0) * 1000)

    workdir = f"/tmp/lubricant-pytest/{uuid.uuid4().hex}"
    env_payload = _build_env(
        base_url=base_url,
        api_key=api_key,
        device_id=device_id,
        run_id=str(run_id) if run_id else None,
        project_id=str(getattr(script, "project_id", "") or ""),
        env_vars=env_vars,
        evidence_dir=f"{workdir}/evidence",
        report_path=f"{workdir}/report.json",
        in_process=False,
        api_key_id=api_key_id,
        extra={"target_base_url": target_base_url} if target_base_url else None,
    )
    # 节点上框架包在 workdir/pytest_runner：覆盖服务器绝对路径，否则 conftest 会
    # 把服务器路径塞进 sys.path（节点上不存在，纯噪音）。
    env_payload["TESTING_FRAMEWORK_PATH"] = workdir
    env_payload["PYTHONPATH"] = workdir
    files = build_node_bundle(
        code=code, source=source, conftest=_CONFTEST, env_payload=env_payload,
    )
    await _upload_files(client, node_id, workdir, files)

    cmd = f"cd {workdir} && ALB_ENV_FILE=env.json {interpreter} node_entry.py"
    res = await client.host_exec(
        node_id, cmd, cwd=workdir, timeout_ms=timeout_ms, max_output_bytes=16 * 1024 * 1024,
    )
    exit_code = int(res.get("exit_code") or 0)
    out = str(res.get("stdout") or "")
    stderr = str(res.get("stderr") or "")

    # 清理节点工作目录（尽力而为：结果已在 stdout 里，清不掉不影响本次结果）。
    try:
        await client.host_exec(node_id, f"rm -rf {workdir}", timeout_ms=30_000)
    except Exception:  # noqa: BLE001 - 清理失败不改变执行结论
        logging.getLogger(__name__).debug("节点工作目录清理失败：%s", workdir)

    if not out or _BEGIN not in out:
        raise NodeExecError(
            f"节点 pytest 未产出结果（exit={exit_code}）："
            f"{(out or stderr)[-4000:]}"
        )

    payload = parse_payload(out)
    report = dict(payload.get("report") or {})
    if not report:
        raise NodeExecError(f"节点结果负载里没有 report：{out[-2000:]}")
    report.setdefault("exit_code", exit_code)
    report["stdout_tail"] = out[-8000:]
    report["stderr_tail"] = stderr[-2000:]

    prefix = f"{run_id or 'adhoc'}/{code}/"
    dest, evidence_truncated = _write_evidence(
        evidence_root, str(run_id or "adhoc"), str(code),
        str(payload.get("evidence_tar_b64") or ""),
    )
    if evidence_truncated:
        logging.getLogger(__name__).warning("节点回传证据超过上限，已截断保留报告")

    result = report_to_scenario_result(
        report,
        script_id=getattr(script, "id", ""),
        script_code=str(code),
        evidence_prefix=prefix,
    )
    return result, report, evidence_truncated
