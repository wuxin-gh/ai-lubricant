"""在节点上安装 / 升级 / 守护 marvis-agent（Marvis 执行器）。

复用节点既有能力编排（**不改 node_server / proto**）：
  * HostFileUpload（分块上传，白名单绝对路径 + sha256 校验）
  * HostExec（管理员执行：解压 native dll、建目录、写配置、后台拉起常驻进程）
  * 探活：agent 连上 llm WS（hub.has_agent）即视为装好

编排范式照抄 ``user_platform/lubricant_runtime_deploy.py``（upload_file + host_exec +
Windows WMI 后台启动 + 健康确认），差异只在「装什么、起什么命令」。

产物目录（节点 work_root 下）：``services/marvis-agent/``
  - ``pkg/marvis_agent/...``  我们的 agent 包（纯 python，系统/托管 python 即可）
  - ``native/<ver>/*.dll``    beacon dll 子集（生成 uskey，**不装腾讯客户端**）
  - ``agent.json``            启动配置（server_url / register_code / native_dir）
  - ``marvis-agent-out.log``  常驻进程日志

一个执行器=一台机器=一个账号（uskey 绑本机硬件指纹）。
"""
from __future__ import annotations

import base64
import hashlib
import os
import re
import zipfile
from pathlib import Path
from typing import Any, Callable

from loguru import logger

from .install_progress import (
    STAGE_DEPS, STAGE_HEALTH, STAGE_QUEUED, STAGE_STARTING, STAGE_UPLOADING,
)
from .node_client import RPCError, get_local_node_client
from .nodes_service import NodesServiceError, nodes_service

# 节点上 marvis-agent 的固定子目录。
_SERVICE_DIR_PARTS = ("services", "marvis-agent")
_TIMEOUT_PROBE_MS = 60_000
_TIMEOUT_UPLOAD_MS = 300_000
_TIMEOUT_START_MS = 120_000

# agent 包源码根（本进程所在仓库里的 marvis_agent/）。
def _package_root() -> Path:
    return Path(__file__).resolve().parent.parent / "marvis_agent"


def _iter_pkg_files() -> list[tuple[str, bytes]]:
    """marvis_agent 包里要上传的文件：[(相对路径, 内容)]。"""
    root = _package_root()
    out: list[tuple[str, bytes]] = []
    for p in root.rglob("*.py"):
        rel = p.relative_to(root.parent).as_posix()  # marvis_agent/...
        if "__pycache__" in rel:
            continue
        out.append((rel, p.read_bytes()))
    return out


# ---------------------------------------------------------------- 命令拼装

def _ps_quote(v: str) -> str:
    return "'" + str(v).replace("'", "''") + "'"


def _sh_quote(v: str) -> str:
    return "'" + str(v).replace("'", "'\"'\"'") + "'"


def _join(base: str, *parts: str, is_windows: bool) -> str:
    sep = "\\" if is_windows else "/"
    return sep.join([base.rstrip("\\/"), *parts])


def _powershell_wrap(body: str) -> str:
    return ("powershell -NoProfile -NonInteractive -ExecutionPolicy Bypass "
            "-Encoding UTF8 -Command " + _ps_quote(body))


async def _exec_host(client, node_id: str, command: str, *, timeout_ms: int,
                     max_output_bytes: int = 262_144) -> dict[str, Any]:
    return await client.host_exec(node_id, command, cwd="",
                                  timeout_ms=timeout_ms, max_output_bytes=max_output_bytes)


def _stdout(result: dict[str, Any]) -> str:
    return str(result.get("stdout") or "")


async def _mkdirs(client, node_id: str, dirs: list[str], *, is_windows: bool) -> None:
    if is_windows:
        paths = ",".join(_ps_quote(d) for d in dirs)
        body = f"New-Item -ItemType Directory -Force -Path {paths} | Out-Null; Write-Output MKDIR_OK"
        r = await _exec_host(client, node_id, _powershell_wrap(body), timeout_ms=_TIMEOUT_PROBE_MS)
    else:
        quoted = " ".join(_sh_quote(d) for d in dirs)
        r = await _exec_host(client, node_id, f"mkdir -p {quoted} && echo MKDIR_OK",
                             timeout_ms=_TIMEOUT_PROBE_MS)
    if "MKDIR_OK" not in _stdout(r):
        raise NodesServiceError("internal", f"节点建目录失败：{_stdout(r)[:200]}")


def _start_command(service_dir: str, python_path: str, *, is_windows: bool,
                   server_url: str, register_code: str,
                   client_root: str = "", native_dir: str | None = None,
                   node_bin: str = "") -> str:
    """后台拉起 marvis-agent（常驻，连 WS）。Windows 用 WMI Create 不继承管道句柄。

    ``python -m marvis_agent --server-url <ws> [--register-code <code>]``。
    配置（server_url/register_code）走命令行参数；token 由 agent 首次注册后落
    ``~/.marvis-agent/identity.json``，后续重启自动复用。
    出站聊天要求节点装了腾讯客户端，MARVIS_CLIENT_ROOT 指向它：
      * Windows：worker 用客户端自带 python311 + ai_agent SDK 出 uskey
      * macOS：worker 用节点上的 node + 客户端 beacon_napi.node 出 uskey
    """
    pkg_parent = service_dir  # 含 marvis_agent/ 的父目录
    out_log = _join(service_dir, "marvis-agent-out.log", is_windows=is_windows)
    err_log = _join(service_dir, "marvis-agent-err.log", is_windows=is_windows)
    args = f"-m marvis_agent --server-url {server_url}"
    if register_code:
        args += f" --register-code {register_code}"
    env = f"set \"PYTHONPATH={pkg_parent}\"" + (
        (f" & set \"MARVIS_NATIVE_DIR={native_dir}\"") if native_dir else "")
    if client_root:
        env += f" & set \"MARVIS_CLIENT_ROOT={client_root}\""
    if node_bin:
        env += f" & set \"MARVIS_NODE={node_bin}\""
    if is_windows:
        inner = (
            "cd /d " + _cmd_quote(service_dir)
            + " & " + env
            + " & start \"\" /b " + _cmd_quote(python_path) + " " + args
            + " > " + _cmd_quote(out_log) + " 2> " + _cmd_quote(err_log)
        )
        return _powershell_wrap(
            "$inner=" + _ps_quote(inner) + ";"
            "$cmdline='cmd.exe /D /S /C \"' + $inner + '\"';"
            "$r=Invoke-CimMethod -ClassName Win32_Process -MethodName Create "
            "-Arguments @{CommandLine=$cmdline};"
            "if ($r.ReturnValue -ne 0) { Write-Output ('MVAPID_ERR ' + $r.ReturnValue) } "
            "else { Write-Output ('MVAPID ' + $r.ProcessId) }"
        )
    log = _join(service_dir, "marvis-agent.log", is_windows=False)
    env_u = f"PYTHONPATH={_sh_quote(pkg_parent)}"
    if native_dir:
        env_u += f" MARVIS_NATIVE_DIR={_sh_quote(native_dir)}"
    if client_root:
        env_u += f" MARVIS_CLIENT_ROOT={_sh_quote(client_root)}"
    if node_bin:
        env_u += f" MARVIS_NODE={_sh_quote(node_bin)}"
    return (
        f"(cd {_sh_quote(service_dir)} && exec nohup env {env_u} "
        f"{_sh_quote(python_path)} {args} >> {_sh_quote(log)} 2>&1) & echo \"MVAPID $!\""
    )


# ---------------------------------------------------------------- 客户端探测

async def _probe_client_root(client, node_id: str, *, is_windows: bool) -> str:
    """探测节点上腾讯 Marvis 客户端的安装根目录（聊天出站硬要求）。

    Windows：注册表 InstallPath → 常见安装路径（要能读到 MarvisAgent/）
    macOS：/Applications/Marvis.app（以及 ~/Applications）；出票用包内 beacon_napi.node，
           导入用包内 Cookies，所以要的是 .app 本身。
    找不到返回空串。
    """
    if not is_windows:
        probe = ("for p in /Applications/Marvis.app \"$HOME/Applications/Marvis.app\"; do "
                 "if [ -d \"$p\" ]; then echo \"MARVIS_ROOT $p\"; exit 0; fi; done; "
                 "echo MARVIS_ROOT ")
        r = await _exec_host(client, node_id, probe, timeout_ms=_TIMEOUT_PROBE_MS)
        m = re.search(r"MARVIS_ROOT (.+)$", _stdout(r).strip(), re.MULTILINE)
        root = m.group(1).strip() if m else ""
        return root if root else ""
    probe = (
        "$p='';"
        "foreach($k in @('HKLM:\\SOFTWARE\\Tencent\\Marvis','HKLM:\\SOFTWARE\\WOW6432Node\\Tencent\\Marvis')){"
        "try{$v=(Get-ItemProperty $k -ErrorAction Stop).InstallPath; if($v -and (Test-Path (Join-Path $v 'MarvisAgent'))){$p=$v;break}}catch{}};"
        "if(-not $p){foreach($c in @('C:\\Program Files\\Tencent\\Marvis','C:\\Program Files (x86)\\Tencent\\Marvis','D:\\Program Files\\Tencent\\Marvis')){"
        "if(Test-Path (Join-Path $c 'MarvisAgent')){$p=$c;break}}};"
        "Write-Output ('MARVIS_ROOT ' + $p)")
    r = await _exec_host(client, node_id, _powershell_wrap(probe), timeout_ms=_TIMEOUT_PROBE_MS)
    m = re.search(r"MARVIS_ROOT (.+)$", _stdout(r).strip(), re.MULTILINE)
    if not m:
        return ""
    root = m.group(1).strip()
    return root if root else ""


def _cmd_quote(v: str) -> str:
    return '"' + str(v).replace('"', '""') + '"'


# ---------------------------------------------------------------- native dll

def _native_zip() -> tuple[str, bytes] | None:
    """打包要分发的 native dll 子集（7 个），返回 (版本标签, zip bytes)。

    来源优先级：环境变量 MARVIS_NATIVE_PKG（zip 路径）→ 本机客户端 win32-native。
    版本标签用 _meta，便于节点上多版本共存/升级。
    """
    env_zip = os.environ.get("MARVIS_NATIVE_PKG")
    if env_zip and Path(env_zip).is_file():
        data = Path(env_zip).read_bytes()
        return ("pkg", data)
    try:
        from marvis_agent.marvis import platform_info
        d = platform_info.native_lib_dir()
    except Exception:  # noqa: BLE001
        d = None
    if not d:
        return None
    import io
    buf = io.BytesIO()
    ver = "unknown"
    m = re.search(r"(\d+\.\d+\.\d+\.\d+)", str(d))
    if m:
        ver = m.group(1)
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name in (
            "beacon_wrapper.dll", "beacon_sdk.dll", "qimei.dll",
            "msvcp140.dll", "vcruntime140.dll", "vcruntime140_1.dll", "concrt140.dll",
        ):
            p = d / name
            if p.is_file():
                zf.write(p, name)
    data = buf.getvalue()
    # 至少要有核心 3 个
    if len(data) < 100_000:
        return None
    return (ver, data)


# ---------------------------------------------------------------- macOS 前置检查

async def _ensure_macos_prereqs(client, node_id: str, client_root: str) -> None:
    """macOS 节点前置检查：Node 18+、客户端登录态、beacon 原生库、钥匙串条目。

    这四样缺一不可，而且**都不是部署阶段能修的**（要人上机装 Node / 登录客户端 /
    点一次钥匙串允许）。在这里快速失败并给出可执行指引，比「装好了第一次聊天 403」
    或者「extract 报 NOT_LOGGED_IN」再回头排查便宜得多。
    """
    mac_dir = "\"$HOME/Library/Application Support/com.tencent.mac.marvis\""
    script = (
        "echo NODE=$(command -v node 2>/dev/null || true); "
        "echo NODE_VER=$(node -v 2>/dev/null || true); "
        f"echo COOKIES=$([ -f {mac_dir}/Cookies ] && echo 1 || echo 0); "
        "echo BEACON=$([ -f " + _sh_quote(client_root + "/Contents/Resources/native/beacon/beacon_napi.node")
        + " ] && echo 1 || echo 0); "
        f"echo FRAMEWORK=$([ -d {mac_dir}/services/BeaconAPI_Base.framework ] && echo 1 || echo 0); "
        "echo KEYCHAIN=$(security find-generic-password -s 'Marvis Safe Storage' >/dev/null 2>&1 "
        "&& echo 1 || echo 0); "
        "echo GUI=$(launchctl print gui/$(id -u) >/dev/null 2>&1 && echo 1 || echo 0); "
        "echo MVPREREQ_OK"
    )
    r = await _exec_host(client, node_id, script, timeout_ms=_TIMEOUT_PROBE_MS)
    out = _stdout(r)
    if "MVPREREQ_OK" not in out:
        raise NodesServiceError("internal", f"macOS 前置检查执行失败：{out[:200]}")
    kv = dict(re.findall(r"^(NODE|NODE_VER|COOKIES|BEACON|FRAMEWORK|KEYCHAIN|GUI)=(.*)$", out, re.MULTILINE))
    problems: list[str] = []
    ver = str(kv.get("NODE_VER") or "").strip()
    m = re.match(r"v?(\d+)", ver)
    if not kv.get("NODE") or not m or int(m.group(1)) < 18:
        problems.append("没有可用的 Node.js 18+（出票/出站都要它）：装 Node 后确认 node -v 是 v18 以上"
                        "（Homebrew: brew install node）")
    if kv.get("COOKIES") != "1":
        problems.append("读不到客户端 Cookies：这台 Mac 上还没装/没登录 Marvis 客户端"
                        "（~/Library/Application Support/com.tencent.mac.marvis/Cookies）")
    if kv.get("BEACON") != "1":
        problems.append("客户端里没有 beacon_napi.node（客户端版本过旧或安装不完整）："
                        "升级 Marvis 客户端后重试")
    if kv.get("FRAMEWORK") != "1":
        problems.append("客户端里没有 BeaconAPI_Base.framework：先启动一次客户端让它生成 services/")
    if kv.get("KEYCHAIN") != "1":
        problems.append("钥匙串里没有「Marvis Safe Storage」：先在客户端登录一次")
    if kv.get("GUI") != "1":
        problems.append("这台 Mac 当前没有图形登录会话：钥匙串授权弹窗没人能点，"
                        "请在已登录桌面的机器上部署（或先在该机手动跑一次 agent extract 完成授权）")
    if problems:
        raise NodesServiceError(
            "failed_precondition",
            "macOS 节点前置条件不满足：\n- " + "\n- ".join(problems))
    # 返回 node 绝对路径：nohup 起的进程 PATH 里未必有 Homebrew，启动命令要显式注入
    return str(kv.get("NODE") or "").strip()


# ---------------------------------------------------------------- 编排入口

async def deploy_marvis_agent(
    node_id: str,
    *,
    server_url: str,
    register_code: str = "",
    agent_id: str = "",
    on_stage: "Callable[[str, str, int], None] | None" = None,
) -> dict:
    """在节点上安装并拉起 marvis-agent（幂等：hub 已见该 agent 在线直接返回）。

    编排：探节点能力 → 建目录 → 传 agent 包 → 传 native dll 子集并解压 →
    后台拉起（--server-url [--register-code]）→ 等 agent 连上 WS（hub.has_agent）。
    """

    def stage(name: str, msg: str, pct: int) -> None:
        if on_stage is not None:
            try:
                on_stage(name, msg, pct)
            except Exception:  # noqa: BLE001
                logger.debug("[marvis-deploy] on_stage failed", exc_info=True)

    stage(STAGE_QUEUED, "开始部署 Marvis 执行器", 0)
    node = await nodes_service.get_node_if_exists(node_id)
    if node is None:
        raise NodesServiceError("not_found", f"节点 {node_id} 不存在")
    caps = node.get("capabilities") or {}
    os_name = str(caps.get("os") or "").strip()
    work_root = str(caps.get("work_root") or "").strip()
    if not os_name or not work_root:
        raise NodesServiceError("failed_precondition", "节点未上报 os/work_root，无法部署")
    os_l = os_name.lower()
    is_windows = os_l == "windows"
    is_macos = os_l in ("macos", "mac", "darwin")
    if not is_windows and not is_macos:
        raise NodesServiceError(
            "failed_precondition",
            f"不支持的节点系统：{os_name}（marvis-agent 只支持 windows / macos）")
    python_path = str(caps.get("managed_python_path") or "").strip()
    if not python_path:
        raise NodesServiceError(
            "failed_precondition", "节点没有托管 Python；请先在节点安装 Python 运行时再部署")

    client = get_local_node_client()
    service_dir = _join(work_root, *_SERVICE_DIR_PARTS, is_windows=is_windows)
    pkg_dir = _join(service_dir, "marvis_agent", is_windows=is_windows)  # 注意父目录

    # ── 1) 收包 + 建目录
    files = _iter_pkg_files()
    if not files:
        raise NodesServiceError("internal", "未找到 marvis_agent 包源码")
    dirs = [service_dir, _join(service_dir, "native", is_windows=is_windows)]
    pkg_parents = sorted({str(Path(rel).parent) for rel, _ in files})
    for parent in pkg_parents:
        dirs.append(_join(service_dir, Path(parent).as_posix().replace("/", "\\" if is_windows else "/"),
                          is_windows=is_windows))
    stage(STAGE_DEPS, "节点建目录", 10)
    await _mkdirs(client, node_id, list(dict.fromkeys(dirs)), is_windows=is_windows)

    # ── 2) 传 agent 包源码
    stage(STAGE_UPLOADING, f"上传执行器包（{len(files)} 个文件）", 20)
    for i, (rel, data) in enumerate(files):
        remote = _join(service_dir, rel.replace("/", "\\" if is_windows else "/"),
                       is_windows=is_windows)
        up = await client.upload_file(node_id, remote, data, overwrite=True)
        if not up.get("ok"):
            raise NodesServiceError("internal", f"上传 {rel} 失败：{up.get('error') or '未知'}")
        stage(STAGE_UPLOADING, f"上传 {rel}", 20 + int(50 * (i + 1) / max(len(files), 1)))

    # ── 3) 探测节点上的腾讯客户端（聊天出站硬要求：uskey 必须在客户端进程内生成）
    stage(STAGE_DEPS, "探测节点腾讯客户端", 60)
    client_root = await _probe_client_root(client, node_id, is_windows=is_windows)
    if not client_root:
        hint = ("Windows 节点未安装腾讯 Marvis 客户端。聊天出站必须借客户端自带 python311 + "
                "beacon dll 生成 uskey（系统 python 自己调 dll 会被风控拒）。"
                if is_windows else
                "macOS 节点未找到 Marvis.app。聊天出站必须用客户端自带的 beacon_napi.node "
                "出票、导入也要读客户端的 Cookies。请先在该 Mac 上安装并登录 Marvis 客户端，再部署执行器。")
        raise NodesServiceError("failed_precondition", hint)

    # native dll 只在 Windows 用（客户端只带 beacon_wrapper.dll）。macOS 客户端自带
    # beacon_napi.node，靠 node 的 require 出票，不需要分发 dll。
    native_dir = None
    node_bin = ""
    if is_macos:
        node_bin = await _ensure_macos_prereqs(client, node_id, client_root)
    nz = _native_zip() if is_windows else None
    ver = "client"
    if nz is not None:
        ver, zip_bytes = nz
        stage(STAGE_UPLOADING, f"上传 native dll（{len(zip_bytes)//1024}KB）", 72)
        zip_remote = _join(service_dir, "native.zip", is_windows=is_windows)
        up = await client.upload_file(node_id, zip_remote, zip_bytes, overwrite=True)
        if not up.get("ok"):
            raise NodesServiceError("internal", f"上传 native dll 失败：{up.get('error') or '未知'}")
        native_ver_dir = _join(service_dir, "native", ver, is_windows=is_windows)
        unpack = (
            f"Expand-Archive -Path {_ps_quote(zip_remote)} -DestinationPath {_ps_quote(native_ver_dir)} "
            f"-Force; Write-Output EXTRACT_OK"
        )
        r = await _exec_host(client, node_id, _powershell_wrap(unpack), timeout_ms=_TIMEOUT_PROBE_MS)
        if "EXTRACT_OK" not in _stdout(r):
            raise NodesServiceError("internal", f"解压 native dll 失败：{_stdout(r)[:200]}")
        native_dir = native_ver_dir

    # ── 4) 后台拉起（MARVIS_CLIENT_ROOT 指向节点客户端）
    stage(STAGE_STARTING, "启动执行器", 85)
    start_cmd = _start_command(service_dir, python_path, is_windows=is_windows,
                               server_url=server_url, register_code=register_code,
                               client_root=client_root, native_dir=native_dir,
                               node_bin=node_bin)
    r = await _exec_host(client, node_id, start_cmd, timeout_ms=_TIMEOUT_START_MS)
    so = _stdout(r)
    if "MVAPID " not in so and "MVAPID" not in so:
        raise NodesServiceError("internal", f"启动执行器失败：{so[:200]}")

    # ── 5) 等 agent 连上 WS（探活）
    stage(STAGE_HEALTH, "等待执行器连接", 92)
    import asyncio
    from .marvis_agent_hub import get_hub
    hub = get_hub()
    ok = False
    for _ in range(40):  # 最长 ~20s
        await asyncio.sleep(0.5)
        if agent_id and hub.has_agent(agent_id):
            ok = True
            break
        if not agent_id and hub.online_agent_ids():
            # 未指定 id（首次注册）：只要有一个新 agent 连上即可，交给管理台认领
            ok = True
            break
    if not ok:
        # 没连上：读日志尾供排障（agent 可能首次注册用了注册码，需较长握手）
        tail = await _read_log_tail(client, node_id, service_dir, is_windows=is_windows)
        raise NodesServiceError(
            "internal",
            f"执行器已启动但未在 20s 内连上 WS。日志尾：{tail[:400]}")

    stage("done", "执行器已连接", 100)
    try:
        from marvis_agent import __version__ as agent_version
    except Exception:  # noqa: BLE001
        agent_version = ""
    return {
        "node_id": node_id, "action": "install", "agent": "marvis-agent",
        "version": ver, "agent_version": agent_version, "service_dir": service_dir,
        "connected": ok, "platform": "windows" if is_windows else "macos",
    }


async def _read_log_tail(client, node_id: str, service_dir: str, *, is_windows: bool) -> str:
    log = _join(service_dir, "marvis-agent-err.log", is_windows=is_windows)
    cmd = (f"Get-Content -LiteralPath {_ps_quote(log)} -Tail 30 -ErrorAction SilentlyContinue"
           if is_windows else f"tail -n 30 {_sh_quote(log)} 2>/dev/null")
    try:
        r = await _exec_host(client, node_id,
                             cmd if is_windows else cmd, timeout_ms=_TIMEOUT_PROBE_MS)
        return _stdout(r)
    except Exception:  # noqa: BLE001
        return ""


async def uninstall_marvis_agent(node_id: str) -> dict:
    """卸载：停 agent 进程 + 删服务目录。"""
    node = await nodes_service.get_node_if_exists(node_id)
    if node is None:
        raise NodesServiceError("not_found", f"节点 {node_id} 不存在")
    caps = node.get("capabilities") or {}
    work_root = str(caps.get("work_root") or "").strip()
    is_windows = str(caps.get("os") or "").lower() == "windows"
    if not work_root:
        raise NodesServiceError("failed_precondition", "节点未上报 work_root")
    client = get_local_node_client()
    service_dir = _join(work_root, *_SERVICE_DIR_PARTS, is_windows=is_windows)
    # 停 agent（按模块名 pkill / taskkill python 跑 marvis_agent 的进程——保守起见只杀命令含 marvis_agent 的）
    if is_windows:
        stop = ("Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -match 'marvis_agent' } "
                "| ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }; "
                "Remove-Item -LiteralPath " + _ps_quote(service_dir) + " -Recurse -Force -ErrorAction SilentlyContinue; "
                "Write-Output UNINSTALL_OK")
        r = await _exec_host(client, node_id, _powershell_wrap(stop), timeout_ms=_TIMEOUT_START_MS)
        so = _stdout(r)
    else:
        cmd = (f"pkill -f marvis_agent; rm -rf {_sh_quote(service_dir)}; echo UNINSTALL_OK")
        r = await _exec_host(client, node_id, cmd, timeout_ms=_TIMEOUT_START_MS)
        so = _stdout(r)
    return {"node_id": node_id, "action": "uninstall", "ok": "UNINSTALL_OK" in so}