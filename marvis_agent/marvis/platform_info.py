"""marvis-agent 平台差异层：把 Windows / macOS 的路径、进程名、提取方式收口。

上层（extract / worker / lifecycle）只调用这里的统一接口，不出现平台分支。
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

WINDOWS = sys.platform.startswith("win")
MACOS = sys.platform == "darwin"


def platform_name() -> str:
    if WINDOWS:
        return "windows"
    if MACOS:
        return "macos"
    return sys.platform


def default_os_version() -> str:
    """拼 Ual-Access-MarvisExt.osVersion 的兜底值（账号没填 os_version 时）。

    上游仅信息透传、不严格校验；Windows 实测 "Windows-10-<build>"，
    macOS 用 "Darwin-<release>"。
    """
    if WINDOWS:
        import platform as _p
        return "Windows-10-" + _p.version().split(" ", 1)[0]
    if MACOS:
        # 上游口径：Mac 上报 "Mac OS X <ver>"（填 Darwin-* 或冒充 Windows 都更容易被关联）
        import platform as _p
        return "Mac OS X " + (_p.mac_ver()[0] or "15.5")
    return "Linux"


# MarvisExt.clientVersion 用的是 **Marvis agent 版本**（不是客户端 app 版本）。
# 2026-12-06 对齐上游 magpie-marvis 0.3.2 的实测值。
DEFAULT_CLIENT_VERSION = "1.60.3400.795"
# MarvisExt.clientPlatformVersion（同上游口径）。
DEFAULT_PLATFORM_VERSION = "1.60.3400.35"


def default_client_version() -> str:
    return DEFAULT_CLIENT_VERSION


def default_platform_version() -> str:
    return DEFAULT_PLATFORM_VERSION


# ---------------------------------------------------------------- Marvis 安装

def client_root() -> Path:
    """Marvis 安装根目录（客户端的 Application/ 的父目录）。"""
    if WINDOWS:
        return Path(os.environ.get("MARVIS_CLIENT_ROOT", r"F:\Program Files\Tencent\Marvis"))
    # macOS：/Applications/Marvis.app
    return Path(os.environ.get("MARVIS_CLIENT_ROOT", "/Applications/Marvis.app"))


def agent_bundle_root() -> Path:
    """MarvisAgent（带 python311 运行时 + ai_agent 包的目录）的父目录。

    Windows：<install>/MarvisAgent/*/
    macOS：Marvis.app/Contents/Resources/MarvisAgent/*/（真机布局未验证，允许
    MARVIS_AGENT_BUNDLE 环境变量显式指定父目录）。
    """
    if WINDOWS:
        return Path(os.environ.get("MARVIS_AGENT_BUNDLE", str(client_root() / "MarvisAgent")))
    env = os.environ.get("MARVIS_AGENT_BUNDLE")
    if env:
        return Path(env)
    # macOS 客户端把组件装在数据目录下（不是 .app 包内）：components/MarvisAgent/Versions
    cand = Path.home() / "Library" / "Application Support" / "com.tencent.mac.marvis" \
        / "components" / "MarvisAgent" / "Versions"
    if cand.is_dir():
        return cand
    return client_root() / "Contents" / "Resources" / "MarvisAgent"


def data_root() -> Path:
    """用户数据目录（User/、db/bc_*.db、marskv 所在）。"""
    if WINDOWS:
        return Path(os.environ.get("APPDATA", "")) / "Tencent" / "Marvis"
    return Path.home() / "Library" / "Application Support" / "com.tencent.mac.marvis"


def agent_version_dir() -> Path | None:
    """客户端 MarvisAgent 的**版本目录**（含 runtime/python311 与 _internal）。

    ```<install>/MarvisAgent/<ver>/```
    客户端会自动升级，版本目录名会变，按数字元组取最新；找不到返回 None。
    出站聊天**必须**用这个目录下的 python + SDK 生成 uskey（客户端进程内签名才被
    上游风控接受，见 spec 注释）。
    """
    base = agent_bundle_root()
    try:
        if not base.is_dir():
            return None
        cands = []
        for d in base.iterdir():
            if not d.is_dir():
                continue
            if not all(p.isdigit() for p in d.name.split(".") if p):
                continue
            if not (d / "runtime" / "python311" / "python.exe").is_file() and not (
                    d / "runtime" / "python311" / "bin" / "python3").is_file():
                continue
            try:
                key = tuple(int(p) for p in d.name.split("."))
            except ValueError:
                continue
            cands.append((key, d))
        if not cands:
            return None
        cands.sort(key=lambda kv: kv[0], reverse=True)
        return cands[0][1]
    except Exception:  # noqa: BLE001
        return None


def client_python_exe() -> Path | None:
    """客户端自带的 python 运行时（出站聊天 worker 必须用它）。"""
    vd = agent_version_dir()
    if vd is None:
        return None
    cands = [vd / "runtime" / "python311" / "python.exe",
             vd / "runtime" / "python311" / "bin" / "python3"]
    for p in cands:
        if p.is_file():
            return p
    return None


# ---------------------------------------------------------------- native dll（uskey）

def native_lib_dir() -> Path | None:
    """beacon native dll 目录（生成 uskey 用，**不需要装腾讯客户端**）。

    优先级：
      1. 平台分发的 native 目录（``~/.marvis-agent/native/<ver>/``，取最高版本）；
      2. 本机若装了腾讯客户端，回落其 ``win32-native``。
    返回 None 表示两处都没有（需由节点部署分发 dll）。
    """
    state_native = Path(os.environ.get(
        "MARVIS_AGENT_STATE_DIR", str(Path.home() / ".marvis-agent"))) / "native"
    if state_native.is_dir():
        cands = []
        for d in state_native.iterdir():
            if not d.is_dir():
                continue
            if (d / "beacon_wrapper.dll").is_file():
                try:
                    cands.append((tuple(int(x) for x in d.name.split(".")), d))
                except ValueError:
                    cands.append(((), d))  # 非版本名目录也接受
        if cands:
            cands.sort(key=lambda kv: kv[0], reverse=True)
            return cands[0][1]
    if WINDOWS:
        app = client_root() / "Application"
        if app.is_dir():
            vers = []
            for d in app.iterdir():
                if (d / "win32-native" / "beacon_wrapper.dll").is_file():
                    try:
                        vers.append((tuple(int(x) for x in d.name.split(".")), d / "win32-native"))
                    except ValueError:
                        continue
            if vers:
                vers.sort(key=lambda kv: kv[0], reverse=True)
                return vers[0][1]
    return None


# ---------------------------------------------------------------- 进程

CLIENT_PROCESS_NAMES = {
    "windows": ["Marvis.exe", "MarvisSvr.exe", "MarvisAgent.exe", "MarvisHost.exe", "MarvisMCP.exe"],
    "macos": ["Marvis"],
}


def client_process_names() -> list[str]:
    return CLIENT_PROCESS_NAMES.get(platform_name(), [])


def is_client_running() -> bool:
    """粗略判断客户端是否在跑（用于 status/stop_client）。"""
    import subprocess
    try:
        if WINDOWS:
            out = subprocess.run(
                ["tasklist", "/FI", "IMAGENAME eq Marvis.exe", "/NH"],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15,
            ).stdout
            return "Marvis.exe" in out
        out = subprocess.run(["pgrep", "-x", "Marvis"], capture_output=True, text=True, timeout=15).stdout
        return bool(out.strip())
    except Exception:  # noqa: BLE001
        return False


# ---------------------------------------------------------------- token 提取

# ---------------------------------------------------------------- beacon 原生库（出票）

def node_bin() -> str | None:
    """出票/出站用的 node（macOS 通道）。MARVIS_NODE 可显式指定。"""
    import shutil
    env = os.environ.get("MARVIS_NODE")
    if env and Path(env).is_file():
        return env
    return shutil.which("node")


def beacon_native_node() -> Path | None:
    """客户端自带的 beacon_napi.node（macOS；Windows 客户端只有 dll）。"""
    env = os.environ.get("MARVIS_BEACON_NODE")
    if env and Path(env).is_file():
        return Path(env)
    cands = [client_root() / "Contents" / "Resources" / "native" / "beacon" / "beacon_napi.node"]
    if WINDOWS:
        app = client_root() / "Application"
        if app.is_dir():
            cands += sorted(app.glob("*/win32-native/beacon_napi.node"), reverse=True)
    for c in cands:
        if c.is_file():
            return c
    return None


def beacon_framework() -> Path | None:
    """BeaconAPI_Base.framework：.node 的 @loader_path 要靠它同目录解析。"""
    env = os.environ.get("MARVIS_BEACON_FRAMEWORK")
    if env and Path(env).is_dir():
        return Path(env)
    cands = [
        Path.home() / "Library" / "Application Support" / "com.tencent.mac.marvis"
        / "services" / "BeaconAPI_Base.framework",
        client_root() / "Contents" / "Frameworks" / "BeaconAPI_Base.framework",
    ]
    for c in cands:
        if c.is_dir():
            return c
    return None


def native_dir() -> Path:
    env = os.environ.get("MARVIS_NATIVE_DIR")
    if env:
        return Path(env)
    return Path(os.environ.get("MARVIS_AGENT_STATE_DIR", str(Path.home() / ".marvis-agent"))) \
        / "native"


def ensure_beacon_native() -> tuple[str | None, str | None]:
    """把 .node + framework 复制到同一目录；返回 (node 可执行文件, .node 路径)。

    必须复制：.node 的 LC_RPATH 是 @loader_path，framework 得躺在它旁边，而
    DYLD_FRAMEWORK_PATH 只能在进程启动前设置（agent 进程设不了）。
    """
    node = node_bin()
    src = beacon_native_node()
    if not node or src is None:
        return None, None
    import shutil
    import tempfile
    # 状态目录可能不可写（只读 home / 沙箱）→ 退系统临时目录（进程级缓存，重启可重建）
    for base in (native_dir() / "beacon", Path(tempfile.gettempdir()) / "marvis_beacon_native"):
        dst_node = base / "beacon_napi.node"
        dst_fw = base / "BeaconAPI_Base.framework"
        try:
            base.mkdir(parents=True, exist_ok=True)
            if not dst_node.exists() or src.stat().st_mtime > dst_node.stat().st_mtime:
                shutil.copy2(src, dst_node)
            fw = beacon_framework()
            if fw is not None and not dst_fw.exists():
                shutil.copytree(fw, dst_fw, symlinks=True)
            return node, str(dst_node)
        except Exception:  # noqa: BLE001
            continue
    return None, None


def scan_client_token() -> str | None:
    """扫 MarvisSvr（Win）/ Marvis（mac）进程内存取 mv_ token。

    复用现有 probe 的实现：直接 import 探头模块（随 agent 一起分发）。
    """
    try:
        from . import probe as _probe
    except Exception:  # noqa: BLE001
        return None
    try:
        return _probe.scan_token(60.0)
    except Exception:  # noqa: BLE001
        return None