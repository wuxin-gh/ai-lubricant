"""macOS 进程内存扫描（实验性）：task_for_pid + mach_vm_region + mach_vm_read。

跟 Windows 的 ReadProcessMemory 等价物，用于取 Marvis 客户端的 mv_ access_token。
⚠️ 未在真机验证：本模块只在 macOS 下被动态 import（probe._scan_token_in_pid_mac 引入），
Windows 上永不加载。真机联调时若结构体布局/权限不符，会静默返回空——上层按「未取得
token」处理，不影响进程其它功能。运行前提：agent 以 root 运行（task_for_pid 需要），
且目标进程非 hardened-runtime 锁定（普通 App 通常满足）。
"""
from __future__ import annotations

import ctypes
import ctypes.util
import re
import sys
import time

# 只在 darwin 上编译本模块的 Mach ABI；其它平台 import 也安全（函数直接返回 []）。
_IS_MAC = sys.platform == "darwin"

_TOKEN_RE = re.compile(rb"mv_[A-Za-z0-9_\-\.]{18,80}")

if _IS_MAC:
    _libc = ctypes.CDLL(ctypes.util.find_library("System") or "/usr/lib/libSystem.B.dylib",
                        use_errno=True)

    _mach_port_t = ctypes.c_uint32
    _kern_return_t = ctypes.c_int
    _mach_vm_address_t = ctypes.c_uint64
    _mach_vm_size_t = ctypes.c_uint64
    _natural_t = ctypes.c_uint32
    _vm_region_flavor_t = ctypes.c_int
    _mach_msg_type_number_t = ctypes.c_uint32

    class _vm_region_basic_info_data_64(ctypes.Structure):
        # protection, max_protection, inheritance, shared, reserved (5 x int32)
        _fields_ = [
            ("protection", ctypes.c_int32),
            ("max_protection", ctypes.c_int32),
            ("inheritance", ctypes.c_int32),
            ("shared", ctypes.c_int32),
            ("reserved", ctypes.c_int32),
            ("offset", ctypes.c_uint64),
            ("behavior", ctypes.c_int32),
            ("user_wired_count", ctypes.c_uint16),
        ]

    _VM_REGION_BASIC_INFO_64 = 9
    _VM_REGION_BASIC_INFO_COUNT_64 = int(ctypes.sizeof(_vm_region_basic_info_data_64) // 4)
    _VM_PROT_READ = 0x1

    _libc.task_for_pid.restype = _kern_return_t
    _libc.task_for_pid.argtypes = [_mach_port_t, ctypes.c_int, ctypes.POINTER(_mach_port_t)]
    _libc.mach_vm_region.restype = _kern_return_t
    _libc.mach_vm_region.argtypes = [
        _mach_port_t,
        ctypes.POINTER(_mach_vm_address_t),
        ctypes.POINTER(_mach_vm_size_t),
        _vm_region_flavor_t,
        ctypes.POINTER(_vm_region_basic_info_data_64),
        ctypes.POINTER(_mach_msg_type_number_t),
        ctypes.POINTER(_mach_port_t),
    ]
    _libc.mach_vm_read_overwrite.restype = _kern_return_t
    _libc.mach_vm_read_overwrite.argtypes = [
        _mach_port_t,
        _mach_vm_address_t,
        _mach_vm_size_t,
        _mach_vm_address_t,
        ctypes.POINTER(_mach_vm_size_t),
    ]

    try:
        _MACH_TASK_SELF = ctypes.c_uint32.in_dll(_libc, "mach_task_self_").value
    except Exception:  # noqa: BLE001
        _MACH_TASK_SELF = 0


def scan_pid_for_tokens(pid: int, deadline: float) -> list[bytes]:
    """返回 pid 进程内存里所有 mv_ 候选（bytes）。失败返回 []。"""
    if not _IS_MAC:
        return []
    try:
        task = _mach_port_t()
        kr = _libc.task_for_pid(_mach_port_t(_MACH_TASK_SELF), int(pid), ctypes.byref(task))
        if kr != 0:
            return []
        return _scan_task(task.value, deadline)
    except Exception:  # noqa: BLE001
        return []


def _scan_task(task: int, deadline: float) -> list[bytes]:
    found: set[bytes] = set()
    addr = _mach_vm_address_t(0)
    size = _mach_vm_size_t(0)
    obj = _mach_port_t(0)
    while time.time() <= deadline:
        info = _vm_region_basic_info_data_64()
        cnt = _mach_msg_type_number_t(_VM_REGION_BASIC_INFO_COUNT_64)
        a = _mach_vm_address_t(addr.value)
        s = _mach_vm_size_t(0)
        kr = _libc.mach_vm_region(_mach_port_t(task), ctypes.byref(a), ctypes.byref(s),
                                  _vm_region_flavor_t(_VM_REGION_BASIC_INFO_64),
                                  ctypes.byref(info), ctypes.byref(cnt), ctypes.byref(obj))
        if kr != 0:
            break
        region_start = a.value
        region_size = s.value
        if (info.protection & _VM_PROT_READ) and region_size > 0:
            # 只扫 ≤512MB 的可读区域，避免整个 heap 反复拷贝拖垮 agent。
            if region_size <= (512 << 20):
                found |= _read_region(task, region_start, region_size, deadline)
        if region_start + region_size <= region_start:  # 溢出/自然结束
            break
        addr.value = region_start + region_size
    return sorted(found, key=len, reverse=True)


def _read_region(task: int, start: int, size: int, deadline: float) -> set[bytes]:
    found: set[bytes] = set()
    step = 8 << 20  # 8MB 一块
    buf = ctypes.create_string_buffer(step)
    pos = start
    end = start + size
    while pos < end and time.time() <= deadline:
        n = min(step, end - pos)
        out_size = _mach_vm_size_t(0)
        kr = _libc.mach_vm_read_overwrite(_mach_port_t(task), _mach_vm_address_t(pos),
                                          _mach_vm_size_t(n), _mach_vm_address_t(ctypes.addressof(buf)),
                                          ctypes.byref(out_size))
        if kr == 0 and out_size.value > 0:
            data = buf.raw[:out_size.value]
            for m in _TOKEN_RE.finditer(data):
                found.add(m.group(0))
        pos += n
    return found