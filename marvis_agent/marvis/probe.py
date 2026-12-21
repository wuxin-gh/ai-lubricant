#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Marvis 账号四元组一键提取（Windows）。

用法（普通权限即可，脚本自己请求提权）：
    python specs/probes/get_marvis_credentials.py
    python specs/probes/get_marvis_credentials.py --json creds.json   # 另存 JSON
    python specs/probes/get_marvis_credentials.py --copy              # 复制到剪贴板

做的事（全只读，不联网、不写客户端）：
    1) 定位 %APPDATA%\\Tencent\\Marvis：openid=User 目录名，
       device_guid/qimei36=db\\bc_*.db → beacon_events 表 A3/A153 字段
    2) 识别本机 os_version / client_version（表单里这两项可留空用默认）
    3) 提权扫描 MarvisSvr.exe 进程内存取 access_token（mv_ 开头）
       —— 会弹 UAC，点「是」即可；token 只在内存里，不落盘

扫不到 token 时：先在 Marvis 客户端里发一句话（让登录态进内存），再重跑。
"""
from __future__ import annotations

import argparse
import ctypes
import json
import os
import platform
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

# ---------------------------------------------------------------- 常量
MARVIS_REL = Path("Tencent") / "Marvis"
MAC_DATA_REL = Path("Library") / "Application Support" / "com.tencent.mac.marvis"
SCAN_BUDGET_SECONDS = 120.0
DEFAULT_CLIENT_VERSION = "1.60.3300.408"  # spec 内置默认；识别到安装路径时以实测为准

# 平台分层的硬边界：Windows 的进程内存扫描全靠 win32 API（模块级 ctypes），
# 非 Windows 平台导入本模块必须不炸（mac agent 的 status/extract 依赖本模块）。
_WINDOWS = sys.platform.startswith("win")
_MACOS = sys.platform == "darwin"

if _WINDOWS:
    import ctypes.wintypes as w

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    PROCESS_QUERY_INFORMATION = 0x0400
    PROCESS_VM_READ = 0x0010
    MEM_COMMIT = 0x1000
    PAGE_GUARD = 0x100
    READABLE = {0x02, 0x04, 0x08, 0x20, 0x40, 0x80}
    MEM_PRIVATE = 0x20000
    MAX_ADDR = 0x7FFFFFFEFFFF
    CHUNK = 4 * 1024 * 1024
    TOKEN_RE = re.compile(rb"mv_[A-Za-z0-9_\-\.]{18,80}")
    TOKEN_RE16 = re.compile(rb"(?:m\x00v\x00_\x00)(?:[A-Za-z0-9_\-\.]\x00){18,80}")

    class _MBI64(ctypes.Structure):
        _fields_ = [
            ("BaseAddress", ctypes.c_ulonglong),
            ("AllocationBase", ctypes.c_ulonglong),
            ("AllocationProtect", w.DWORD),
            ("__a1", w.DWORD),
            ("RegionSize", ctypes.c_ulonglong),
            ("State", w.DWORD),
            ("Protect", w.DWORD),
            ("Type", w.DWORD),
            ("__a2", w.DWORD),
        ]

    k32.OpenProcess.restype = w.HANDLE
    k32.OpenProcess.argtypes = [w.DWORD, w.BOOL, w.DWORD]
    k32.CloseHandle.argtypes = [w.HANDLE]
    k32.VirtualQueryEx.restype = ctypes.c_size_t
    k32.VirtualQueryEx.argtypes = [w.HANDLE, ctypes.c_ulonglong, ctypes.POINTER(_MBI64), ctypes.c_size_t]
    k32.ReadProcessMemory.restype = w.BOOL
    k32.ReadProcessMemory.argtypes = [w.HANDLE, ctypes.c_ulonglong, ctypes.c_void_p,
                                      ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t)]
else:
    k32 = None
    TOKEN_RE = re.compile(rb"mv_[A-Za-z0-9_\-\.]{18,80}")
    TOKEN_RE16 = re.compile(rb"(?:m\x00v\x00_\x00)(?:[A-Za-z0-9_\-\.]\x00){18,80}")


# ---------------------------------------------------------------- 提权
def is_elevated() -> bool:
    if not _WINDOWS:
        # 非 Windows 无 Win32 令牌概念；agent 读登录态文件不需要 root，
        # 只有内存扫描才需要（见 scan_tokens），因此视为「已具备权限」。
        try:
            return os.geteuid() == 0
        except AttributeError:
            return True
    advapi = ctypes.WinDLL("advapi32", use_last_error=True)

    class TOKEN_ELEVATION(ctypes.Structure):
        _fields_ = [("TokenIsElevated", w.DWORD)]

    k32.GetCurrentProcess.restype = w.HANDLE
    advapi.OpenProcessToken.restype = w.BOOL
    advapi.OpenProcessToken.argtypes = [w.HANDLE, w.DWORD, ctypes.POINTER(w.HANDLE)]
    advapi.GetTokenInformation.restype = w.BOOL
    advapi.GetTokenInformation.argtypes = [w.HANDLE, ctypes.c_int, ctypes.c_void_p,
                                           w.DWORD, ctypes.POINTER(w.DWORD)]
    tok = w.HANDLE()
    if not advapi.OpenProcessToken(k32.GetCurrentProcess(), 0x0008, ctypes.byref(tok)):
        return False
    try:
        elev = TOKEN_ELEVATION()
        ret = w.DWORD()
        ok = advapi.GetTokenInformation(tok, 20, ctypes.byref(elev),
                                        ctypes.sizeof(elev), ctypes.byref(ret))
        return bool(ok and elev.TokenIsElevated)
    finally:
        k32.CloseHandle(tok)


def enable_debug_privilege() -> bool:
    """管理员终端默认未启用 SeDebugPrivilege；不启用打不开 SYSTEM 进程。

    非 Windows 无需此特权；macOS 的内存读取靠 task_for_pid（需 root），返回 True。
    """
    if not _WINDOWS:
        return True
    advapi = ctypes.WinDLL("advapi32", use_last_error=True)

    class LUID(ctypes.Structure):
        _fields_ = [("LowPart", w.DWORD), ("HighPart", w.LONG)]

    class LUID_AND_ATTRIBUTES(ctypes.Structure):
        _fields_ = [("Luid", LUID), ("Attributes", w.DWORD)]

    class TOKEN_PRIVILEGES(ctypes.Structure):
        _fields_ = [("PrivilegeCount", w.DWORD), ("Privileges", LUID_AND_ATTRIBUTES * 1)]

    advapi.OpenProcessToken.restype = w.BOOL
    advapi.OpenProcessToken.argtypes = [w.HANDLE, w.DWORD, ctypes.POINTER(w.HANDLE)]
    advapi.LookupPrivilegeValueW.restype = w.BOOL
    advapi.LookupPrivilegeValueW.argtypes = [w.LPCWSTR, w.LPCWSTR, ctypes.POINTER(LUID)]
    advapi.AdjustTokenPrivileges.restype = w.BOOL
    advapi.AdjustTokenPrivileges.argtypes = [w.HANDLE, w.BOOL, ctypes.c_void_p,
                                             w.DWORD, ctypes.c_void_p, ctypes.c_void_p]
    tok = w.HANDLE()
    if not advapi.OpenProcessToken(k32.GetCurrentProcess(),
                                   0x0020 | 0x0008, ctypes.byref(tok)):
        return False
    try:
        luid = LUID()
        if not advapi.LookupPrivilegeValueW(None, "SeDebugPrivilege", ctypes.byref(luid)):
            return False
        tp = TOKEN_PRIVILEGES()
        tp.PrivilegeCount = 1
        tp.Privileges[0].Luid = luid
        tp.Privileges[0].Attributes = 0x0002
        if not advapi.AdjustTokenPrivileges(tok, False, ctypes.byref(tp), 0, None, None):
            return False
        return ctypes.get_last_error() == 0
    finally:
        k32.CloseHandle(tok)


# ---------------------------------------------------------------- 落盘部分（免提权）
def marvis_dir(arg: str | None) -> Path:
    if arg:
        return Path(arg)
    env = os.environ.get("MARVIS_DATA_DIR")
    if env:
        return Path(env)
    if _MACOS:
        # macOS 客户端数据目录（Electron 应用沙箱外的 Application Support）。
        return Path.home() / MAC_DATA_REL
    return Path(os.environ.get("APPDATA", "")) / MARVIS_REL


def _cache_file() -> Path:
    """缓存路径：优先 MARVIS_IDENTITY_CACHE，否则临时目录。

    不能用 __file__——probe 会以内联源码被 exec 进 spec（无 __file__），这里会 NameError。
    临时目录是 CLI 与内联两条路径的稳定共用点，设备身份是设备级稳定值，放临时目录也无妨。
    """
    env = os.environ.get("MARVIS_IDENTITY_CACHE")
    if env:
        return Path(env)
    return Path(tempfile.gettempdir()) / "marvis_identity_cache.json"


_CACHE_FILE = _cache_file()


def _cache_get(key: str):
    """设备身份缓存：guid/qimei36 是设备级稳定值，beacon 库被客户端清空时兜底。"""
    try:
        return json.loads(_CACHE_FILE.read_text(encoding="utf-8")).get(key)
    except Exception:
        return None


def _cache_set(key: str, value: str):
    try:
        data = {}
        if _CACHE_FILE.exists():
            data = json.loads(_CACHE_FILE.read_text(encoding="utf-8"))
        data[key] = value
        data[f"{key}_ts"] = int(time.time())
        _CACHE_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


_HEX32_RE = re.compile(r"[0-9A-Fa-f]{32}")


def _openid_from_cookies(mdir: Path) -> str | None:
    """从 Electron 的 Chromium cookie 库取权威 openid（新版客户端目录名已不是 openid）。

    Cookes 是明文 sqlite（value 列不加密）；被运行中的 Electron 独占时退到
    `<db>-journal` 旁路不必要——直接只读打开 file:...?mode=ro 通常可行。
    """
    import sqlite3
    for cand in (mdir / "electron_data" / "Network" / "Cookies",
                 mdir / "electron_data" / "Network" / "Cookies-journal"):
        if not cand.is_file():
            continue
        try:
            c = sqlite3.connect(f"file:{cand}?mode=ro", uri=True)
            row = c.execute(
                "select value from cookies where name='openid' "
                "and host_key like '%qq.com%' order by last_access_utc desc limit 1").fetchone()
            c.close()
            if row and row[0]:
                return str(row[0])
        except sqlite3.Error:
            continue
    return None


def discover_openid(mdir: Path) -> tuple[str | None, list[str]]:
    """定位本机登录账号。

    两种目录格式都要认（2026-11-20，客户端 1.60.3500 起）：
      * 老格式：`User/oAN1i2Zj-GLHI6T3LwVX44-6ZoI0`（目录名 = openid）
      * 新格式：`User/E64124F0B6A1D5BE1CF8AE653E12104F`（目录名 = 32 位 hex user_id，
        不再是 openid；openid 只能从 cookie 里取）
    另外 `.pre-switch-* / .login-cleared-* / .cache-cleared-*` 是历史备份，一律不算。
    """
    userdir = mdir / "User"
    if not userdir.is_dir():
        return None, []
    cands = []
    for p in userdir.iterdir():
        if not p.is_dir() or p.name == "default_user":
            continue
        if any(tag in p.name for tag in (".pre-switch-", ".login-cleared-", ".cache-cleared-")):
            continue
        if re.fullmatch(r"o[A-Za-z0-9_\-]{10,}", p.name) or _HEX32_RE.fullmatch(p.name):
            cands.append(p)
    if not cands:
        return None, []
    cands.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    latest = cands[0]
    # 新版客户端（1.60.3500 起）目录名是 32 位 hex user_id，它就是 openid——
    # 服务端接受 hex 作为 Ual-Access-Openid（agent 日志实锤：user.login 成功 + LLM 请求 200）。
    # 老版目录名 oAN1i2Zj-... 本身即 openid。两种都直接用目录名。
    return latest.name, [p.name for p in cands[1:]]


def _beacon_field(mdir: Path, field: str, pat: str) -> str | None:
    dbdir = mdir / "db"
    if not dbdir.is_dir():
        return None
    rx = re.compile(('"%s"\\s*:\\s*"(%s)"' % (field, pat)).encode())
    for db in sorted(dbdir.glob("bc_*.db")):
        try:
            c = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            row = c.execute(
                "select event_content from beacon_events "
                "where event_content like ? order by id desc limit 1",
                ('%%"%s"%%' % field,)).fetchone()
            c.close()
        except sqlite3.Error:
            continue
        if row:
            m = rx.search(row[0] if isinstance(row[0], bytes) else str(row[0]).encode())
            if m:
                return m.group(1).decode()
    return None


def discover_guid(mdir: Path) -> str | None:
    """guid：beacon 库 A3 字段，回落 A50（同值）；库被清空时用本地缓存。"""
    v = _beacon_field(mdir, "A3", r"[0-9a-f]{16,64}") or _beacon_field(mdir, "A50", r"[0-9a-f]{16,64}")
    if v:
        _cache_set("device_guid", v)
        return v
    return _cache_get("device_guid")


def _qimei_via_beacon_sdk() -> str | None:
    """直调客户端自带的 Beacon SDK（N-API）取 qimei36——beacon 库被清空时的兜底。

    需要本机装了 Node 且能定位客户端安装目录（Marvis.exe 同盘 Program Files 常规位置）。
    macOS 分支定位 /Applications/Marvis.app 内的 beacon_napi.node。
    """
    import subprocess
    node = os.environ.get("NODE_EXE", "node")
    cands = []
    if _MACOS:
        import glob as _g
        cands += _g.glob("/Applications/Marvis.app/Contents/Resources/MarvisAgent/*/darwin*/")
        cands += _g.glob("/Applications/Marvis.app/Contents/Resources/**/beacon_napi.node", recursive=True)
    else:
        import glob as _g
        for drive in ("C", "D", "E", "F"):
            cands += _g.glob(
                rf"{drive}:/Program Files*/Tencent/Marvis/Application/*/win32-native")
    for d in cands:
        p = Path(d)
        if p.name == "beacon_napi.node":
            addon = p
            d = str(p.parent)
        else:
            addon = p / "beacon_napi.node"
        if not addon.is_file():
            continue
        appver = Path(d).parent.name
        js = (f'const b=require({json.dumps(str(addon))});'
              f'b.init({{appKey:"0WIN06Y06DKV1IUQ",appVersion:{json.dumps(appver)}}});'
              f'process.chdir({json.dumps(d)});'
              f'console.log(b.getQimei())')
        try:
            r = subprocess.run([node, "-e", js], capture_output=True, text=True,
                               timeout=20, cwd=d)
            out = (r.stdout or "").strip()
            if re.fullmatch(r"[0-9a-fA-F]{32,48}", out):
                return out.lower()
        except Exception:
            continue
    return None


def discover_qimei36(mdir: Path) -> str | None:
    """qimei36：beacon 库 A153 字段 → 本地缓存 → 直调 Beacon SDK。"""
    v = _beacon_field(mdir, "A153", r"[0-9a-fA-F]{32,48}")
    if v:
        _cache_set("qimei36", v)
        return v
    cached = _cache_get("qimei36")
    if cached:
        return cached
    v = _qimei_via_beacon_sdk()
    if v:
        _cache_set("qimei36", v)
    return v


def os_version() -> str:
    """实测格式：Windows-10-<build>（Win11 26200 也报 Windows-10 前缀）。

    macOS 用 Darwin-<release>（上游对 osVersion 仅作信息透传，不严格校验）。
    """
    if _MACOS:
        return "Darwin-" + platform.mac_ver()[0]
    return "Windows-10-" + platform.version().split(" ", 1)[0]


def client_version() -> str | None:
    """从客户端安装路径读版本号。

    Windows：Get-Process MarvisSvr 的可执行路径里取 Application\\<版本>。
    macOS：读 /Applications/Marvis.app 的 Info.plist 版本（当前运行实例优先）。
    """
    if _MACOS:
        try:
            import plistlib
            for app in ("/Applications/Marvis.app", str(Path.home() / "Applications/Marvis.app")):
                plist = Path(app) / "Contents" / "Info.plist"
                if not plist.is_file():
                    continue
                with open(plist, "rb") as fh:
                    info = plistlib.load(fh)
                for key in ("CFBundleShortVersionString", "CFBundleVersion"):
                    v = str(info.get(key) or "").strip()
                    if re.fullmatch(r"\d+(\.\d+){1,3}", v):
                        return v
        except Exception:
            return None
        return None
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "(Get-Process MarvisSvr -ErrorAction SilentlyContinue | Select-Object -First 1).Path"],
            capture_output=True, text=True, timeout=15).stdout.strip()
        m = re.search(r"Application[\\/]([0-9]+\.[0-9]+\.[0-9]+\.[0-9]+)", out)
        return m.group(1) if m else None
    except Exception:
        return None


# ---------------------------------------------------------------- 内存扫描（提权部分）
def find_pids(name: str) -> list[int]:
    if not _WINDOWS:
        try:
            out = subprocess.run(["pgrep", "-x", name], capture_output=True,
                                 text=True, timeout=15).stdout
            return [int(x) for x in out.split() if x.strip().isdigit()]
        except Exception:
            return []
    try:
        out = subprocess.run(["tasklist", "/fo", "csv", "/nh"], capture_output=True,
                             text=True, encoding="utf-8", errors="replace").stdout
    except Exception:
        return []
    pids = []
    for line in out.splitlines():
        parts = [p.strip('"') for p in line.split('","')]
        if len(parts) >= 2 and parts[0].lower() == name.lower():
            try:
                pids.append(int(parts[1]))
            except ValueError:
                pass
    return pids


def scan_token_in_pid(pid: int, deadline: float) -> list[bytes]:
    if not _WINDOWS:
        return _scan_token_in_pid_mac(pid, deadline)
    h = k32.OpenProcess(PROCESS_QUERY_INFORMATION | PROCESS_VM_READ, False, pid)
    if not h:
        return []
    found: list[bytes] = []
    mbi = _MBI64()
    addr = 0
    buf = ctypes.create_string_buffer(CHUNK)
    read = ctypes.c_size_t(0)
    try:
        while addr < MAX_ADDR:
            if time.time() > deadline:
                break
            if not k32.VirtualQueryEx(h, addr, ctypes.byref(mbi), ctypes.sizeof(mbi)):
                break
            size = mbi.RegionSize or 0x1000
            if (mbi.State == MEM_COMMIT and not (mbi.Protect & PAGE_GUARD)
                    and (mbi.Protect & 0xFF) in READABLE and mbi.Type == MEM_PRIVATE):
                off = 0
                while off < size and time.time() <= deadline:
                    n = min(CHUNK, size - off)
                    if k32.ReadProcessMemory(h, addr + off, buf, n, ctypes.byref(read)) and read.value:
                        data = buf.raw[:read.value]
                        for m in TOKEN_RE.finditer(data):
                            found.append(m.group(0))
                        for m in TOKEN_RE16.finditer(data):
                            s = m.group(0).decode("utf-16-le", "ignore")
                            if s.startswith("mv_"):
                                found.append(s.encode())
                    off += n
            addr += size
    finally:
        k32.CloseHandle(h)
    return found


# ---- macOS 内存扫描（实验性，需 root）----------------------------------------
def _mac_find_token_via_lldb(pid: int, deadline: float) -> list[bytes]:
    """用 lldb 挂进目标进程读可写内存找 mv_ 票。

    macOS 没有 ReadProcessMemory；官方可行的第三方进程读是 task_for_pid（需 root +
    目标无 hardened runtime 限制）或 lldb 调试器（需 Developer Tools）。这里用 lldb
    的 python 脚本接口遍历 region 搜索，兼容性最好（Xcode CLT 自带）。
    失败（无 root / 无 CLT / SIP 限制）一律返回空，由上层报可读原因。
    """
    script = r'''
import lldb, sys, re
pid = int(sys.argv[1])
deadline = float(sys.argv[2])
import time
err = lldb.SBError()
target = lldb.debugger.CreateTarget(None) if False else None
# 通过 attach 建立 target
target = lldb.debugger.GetSelectedTarget()
rx = re.compile(rb"mv_[A-Za-z0-9_\-\.]{18,80}")
import struct
def scan():
    found = set()
    proc = target.GetProcess()
    regions = proc.GetMemoryRegions()
    for i in range(regions.GetSize()):
        info = lldb.SBMemoryRegionInfo()
        if not regions.GetMemoryRegionAtIndex(i, info):
            continue
        if not info.IsReadable():
            continue
        start = info.GetRegionBase(); end = info.GetRegionEnd()
        size = end - start
        if size <= 0 or size > (512 << 20):
            continue
        data = proc.ReadMemory(start, size, err)
        if not err.Success() or not data:
            continue
        for m in rx.finditer(data):
            found.add(m.group(0))
        if time.time() > deadline:
            break
    sys.stdout.write("\n".join(x.decode("latin-1") for x in found))
if __import__("os").geteuid() != 0:
    sys.stderr.write("NOT_ROOT")
    sys.exit(2)
lldb.debugger.HandleCommand("platform select remote-macosx 2>/dev/null")
if lldb.debugger.GetSelectedTarget() is None:
    lldb.debugger.HandleCommand(f"process attach --pid {pid}")
else:
    lldb.debugger.HandleCommand(f"process attach --pid {pid}")
scan()
lldb.debugger.HandleCommand("process detach")
'''
    try:
        r = subprocess.run(["lldb", "--batch", "-o", "script " + script],
                           capture_output=True, text=True, timeout=max(30.0, deadline - time.time()))
        if r.returncode != 0:
            return []
        return [ln.encode("latin-1") for ln in (r.stdout or "").splitlines()
                if re.fullmatch(r"mv_[A-Za-z0-9_\-\.]{18,80}", ln.strip())]
    except Exception:
        return []


def _scan_token_in_pid_mac(pid: int, deadline: float) -> list[bytes]:
    """macOS：优先用独立 mach 扫描模块，失败再退 lldb。"""
    try:
        from . import macscan
        out = macscan.scan_pid_for_tokens(pid, deadline)
        if out:
            return out
    except Exception:
        pass
    return _mac_find_token_via_lldb(pid, deadline)


def scan_tokens(max_seconds: float) -> list[str]:
    """按进程优先级收集**全部** mv_ 票候选：MarvisSvr → 其它 Marvis*（排除 CEF 的 Marvis.exe）。

    2026-11-09 坑：登出/重登后旧会话票会残留在进程堆内存里（释放不擦除），新旧票并存；
    调用方必须逐票到续票接口验证再选用，不能依赖任何「挑一张」的启发式（同长度随机）。
    """
    enable_debug_privilege()
    names: list[str] = []
    if _WINDOWS:
        if find_pids("MarvisSvr.exe"):
            names.append("MarvisSvr.exe")
        out = subprocess.run(["tasklist", "/fo", "csv", "/nh"], capture_output=True,
                             text=True, encoding="utf-8", errors="replace").stdout
        for line in out.splitlines():
            parts = [p.strip('"') for p in line.split('","')]
            if len(parts) >= 2 and parts[0].lower().startswith("marvis") \
                    and parts[0].lower() != "marvis.exe" and parts[0] not in names:
                names.append(parts[0])
    else:
        # macOS：客户端主进程名 "Marvis"（无 .exe）。先主进程，再扫其它 marvis 相关。
        if find_pids("Marvis"):
            names.append("Marvis")
        try:
            out = subprocess.run(["pgrep", "-l", "-i", "marvis"], capture_output=True,
                                 text=True, timeout=15).stdout
            for line in out.splitlines():
                parts = line.split(None, 1)
                if len(parts) == 2 and parts[1] not in names and parts[1] != "Marvis":
                    names.append(parts[1])
        except Exception:
            pass
    cands: set[str] = set()
    deadline = time.time() + max_seconds
    for name in names:
        for pid in find_pids(name):
            for b in scan_token_in_pid(pid, deadline):
                s = b.decode("utf-8", "replace").rstrip("\x00")
                if re.fullmatch(r"mv_[A-Za-z0-9_\-\.]{18,80}", s):
                    cands.add(s)
        if cands or time.time() > deadline:
            break
    return sorted(cands, key=len, reverse=True)


def scan_token(max_seconds: float) -> str | None:
    """兼容旧口径：取最长候选。⚠️ 只作展示用途——落库前必须逐票验证（见 scan_tokens）。"""
    cands = scan_tokens(max_seconds)
    return cands[0] if cands else None


# ---------------------------------------------------------------- 切号：保留服务端会话的本机登录态摘除
def _svc_control(action: str) -> bool:
    """启/停 MarvisSvr 服务。返回是否成功。sc 命令需管理员（网关进程本部署即管理员）。"""
    args = ["sc", action, "MarvisSvr"]
    try:
        r = subprocess.run(args, capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=90)
    except Exception:
        return False
    ok = r.returncode == 0
    if action == "stop":
        # stop 只是"发停止请求"，等服务真正停下（最长 ~30s），否则文件还可能被占用。
        for _ in range(60):
            q = subprocess.run(["sc", "query", "MarvisSvr"], capture_output=True,
                               text=True, encoding="utf-8", errors="replace", timeout=15)
            if q.returncode == 1060 or "STOPPED" in (q.stdout or ""):
                return True
            time.sleep(0.5)
        return ok and "STOPPED" in (q.stdout or "")
    return ok


def _taskkill(image: str) -> None:
    subprocess.run(["taskkill", "/IM", image, "/F"], capture_output=True,
                   text=True, encoding="utf-8", errors="replace", timeout=30)


def reset_login_state() -> dict:
    """摘除本机登录态（**不用客户端登出**——logout 会调服务端接口杀掉会话）。

    做法：停 MarvisSvr（sc stop 超时则强杀）→ 关 Marvis.exe 前端 → 登录态文件/目录
    原地改名备份（带时间戳，可回滚）→ 起服务。客户端下次启动回到未登录页，你再登新号；
    旧号的服务端会话原样保留，续票接口按旧票继续可续（由平台每小时续票养着）。

    摘除对象（2026-11-09 实测本机布局）：
      * User/<openid>*/                        登录账号数据目录（default_user 不动）
      * marvis_agent.mskv（+ .lock）           服务端登录态加密库（真身，400B）
      * marvis_seckv                           旧版登录库占位（0B）
      * electron_data/Local Storage + Session Storage + Network
                                               electron 前端登录痕迹（缺这些可能直接恢复会话）

    返回 {ok, moved: [...], errors: [...]}。恢复 = 把 .pre-switch-<ts> 后缀改回原名。
    """
    mdir = marvis_dir(None)
    moved: list[str] = []
    errors: list[str] = []
    ts = time.strftime("%Y%m%d-%H%M%S")
    if not mdir.is_dir():
        return {"ok": False, "moved": moved, "errors": [f"未找到 Marvis 数据目录：{mdir}"]}
    if not is_elevated():
        return {"ok": False, "moved": moved, "errors": ["需要管理员权限（启停 MarvisSvr 服务）"]}
    if not _svc_control("stop"):
        _taskkill("MarvisSvr.exe")  # 服务声明 IGNORES_SHUTDOWN，兜底强杀（强杀不走任何退出钩子）
    _taskkill("Marvis.exe")  # 前端运行时也占着 User/ 与 electron_data，改名前必须关掉

    def _mv(path: Path) -> None:
        if not path.exists():
            return
        target = path.with_name(path.name + f".pre-switch-{ts}")
        try:
            path.rename(target)
            moved.append(f"{path.name} -> {target.name}")
        except OSError as exc:
            errors.append(f"{path.name}: {exc}")

    # 账号目录（o 开头，default_user 除外）
    try:
        userdir = mdir / "User"
        for p in userdir.iterdir():
            if p.is_dir() and p.name != "default_user" \
                    and re.fullmatch(r"o[A-Za-z0-9_\-]{10,}", p.name):
                _mv(p)
    except OSError as exc:
        errors.append(f"User 目录遍历失败：{exc}")
    # 登录态加密库（真身 + 旧占位）+ electron 前端登录痕迹
    _mv(mdir / "marvis_agent.mskv")
    _mv(mdir / "marvis_agent.mskv.lock")
    _mv(mdir / "marvis_seckv")
    for sub in ("Local Storage", "Session Storage", "Network"):
        _mv(mdir / "electron_data" / sub)

    _svc_control("start")
    return {"ok": not errors, "moved": moved, "errors": errors}


def restore_login_state(ts: str) -> dict:
    """回滚一次摘除：把 .pre-switch-<ts> 后缀的备份改回原名。"""
    mdir = marvis_dir(None)
    restored: list[str] = []
    errors: list[str] = []
    if not mdir.is_dir():
        return {"ok": False, "restored": restored, "errors": [f"未找到 Marvis 数据目录：{mdir}"]}
    suffix = f".pre-switch-{ts}"
    if not _svc_control("stop"):
        errors.append("MarvisSvr 服务停止失败（需管理员）")
    for p in sorted(mdir.rglob(f"*{suffix}")):
        orig = Path(str(p)[: -len(suffix)])
        try:
            if orig.exists():
                errors.append(f"{orig.name} 已存在同名文件，跳过（不覆盖）")
                continue
            p.rename(orig)
            restored.append(orig.name)
        except OSError as exc:
            errors.append(f"{p.name}: {exc}")
    _svc_control("start")
    return {"ok": not errors, "restored": restored, "errors": errors}


# ---------------------------------------------------------------- 主流程
def child_scan(out_path: Path, max_seconds: float) -> int:
    token = scan_token(max_seconds)
    out_path.write_text(json.dumps({"access_token": token}, ensure_ascii=False), encoding="utf-8")
    return 0 if token else 3


def elevate_token_scan(max_seconds: float) -> str | None:
    """非管理员时自我提权重跑（弹 UAC），子进程把 token 写临时文件。"""
    out_path = Path(tempfile.gettempdir()) / "marvis_credentials_token.json"
    out_path.unlink(missing_ok=True)
    params = subprocess.list2cmdline(
        [sys.executable, str(Path(__file__).resolve()), "--_child", str(out_path),
         "--max-seconds", str(max_seconds)])
    rc = ctypes.windll.shell32.ShellExecuteW(None, "runas", sys.executable, params, None, 1)
    if int(rc) <= 32:
        print("[!] 提权被取消——token 需要管理员权限扫描进程内存。", file=sys.stderr)
        print("    也可右键「以管理员身份运行」PowerShell 后重跑本脚本。", file=sys.stderr)
        return None
    deadline = time.time() + max_seconds + 180
    while time.time() < deadline:
        if out_path.exists():
            try:
                return json.loads(out_path.read_text(encoding="utf-8")).get("access_token")
            except Exception:
                pass
        time.sleep(0.5)
    print("[!] 提权扫描超时（UAC 未确认或扫描过慢）。", file=sys.stderr)
    return None


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    ap = argparse.ArgumentParser(description="Marvis 账号四元组一键提取")
    ap.add_argument("--marvis-dir", default=None, help="客户端数据目录（默认 %%APPDATA%%\\Tencent\\Marvis）")
    ap.add_argument("--json", default=None, metavar="FILE", help="另存 JSON")
    ap.add_argument("--copy", action="store_true", help="复制四元组到剪贴板")
    ap.add_argument("--max-seconds", type=float, default=SCAN_BUDGET_SECONDS, help="内存扫描预算（默认120秒）")
    ap.add_argument("--_child", default=None, help=argparse.SUPPRESS)
    ap.add_argument("--_out", default=None, help=argparse.SUPPRESS)
    args = ap.parse_args()

    if args._child:  # 提权子进程：只做内存扫描
        return child_scan(Path(args._child), args.max_seconds)

    mdir = marvis_dir(args.marvis_dir)
    if not (mdir / "User").is_dir():
        print(f"[!] 未找到 Marvis 数据目录：{mdir}", file=sys.stderr)
        print("    请确认客户端已安装并登录过；或用 --marvis-dir 指定数据目录。", file=sys.stderr)
        return 2

    openid, others = discover_openid(mdir)
    guid = discover_guid(mdir)
    q36 = discover_qimei36(mdir)
    if not openid:
        print("[!] 未找到登录账号目录（%APPDATA%\\Tencent\\Marvis\\User\\ 下无 o 开头的目录）。", file=sys.stderr)
        return 2
    if others:
        print(f"[i] 发现多个登录账号，取最近登录的 {openid}（其它：{', '.join(others)}）")

    token = scan_token(args.max_seconds) if is_elevated() else elevate_token_scan(args.max_seconds)
    cli_ver = client_version() or DEFAULT_CLIENT_VERSION
    os_ver = os_version()

    print()
    print("=" * 62)
    print("  Marvis 账号四元组" + ("" if token else "（token 未取得）"))
    print("=" * 62)
    print(f"  openid        {openid}")
    print(f"  access_token  {token or '(未取得——见下方提示)'}")
    print(f"  device_guid   {guid or '(未找到 A3 字段)'}")
    print(f"  qimei36       {q36 or '(未找到 A153 字段)'}")
    print(f"  os_version    {os_ver}      （表单可留空）")
    print(f"  client_version {cli_ver}      （表单可留空）")
    print("-" * 62)
    print("  直接填入管理端「添加账号」表单即可。")
    if not token:
        print("  token 未取得：先在 Marvis 客户端里发一句话，再重跑本脚本。")
    print()

    data = {"openid": openid, "access_token": token, "device_guid": guid,
            "qimei36": q36, "os_version": os_ver, "client_version": cli_ver}
    if args.json:
        Path(args.json).write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"[i] 已写入 {args.json}")
    if args.copy:
        clip = "\n".join(f"{k}={v if v is not None else ''}" for k, v in data.items())
        try:
            subprocess.run(["powershell", "-NoProfile", "-Command", "Set-Clipboard"],
                           input=clip, text=True, timeout=15, check=True)
            print("[i] 已复制到剪贴板")
        except Exception:
            print("[!] 复制失败（Set-Clipboard 不可用），请手工复制上方输出。", file=sys.stderr)
    return 0 if token else 3


if __name__ == "__main__":
    raise SystemExit(main())