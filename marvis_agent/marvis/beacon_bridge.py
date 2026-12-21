"""beacon_bridge：纯 ctypes 直调 ``beacon_wrapper.dll`` 生成 uskey / qimei36。

**不 import 任何腾讯客户端包、不依赖客户端 python**——只加载随我们分发的一撮
native dll（见 NATIVE_MIN_FILES）。这解耦了「uskey 生成」与「装腾讯客户端」：
beacon SDK 自包含，设备身份（qimei36）跨进程稳定、写在 dll 所在工作目录。

实测闭环（2026-11-23 真机）：
  * 7 个 dll 的最小集即可：beacon_wrapper / beacon_sdk / qimei / msvcp140 /
    vcruntime140 / vcruntime140_1 / concrt140
  * ``beacon_init(None)`` rc=0；``beacon_get_uskey`` rc=504（=写入缓冲的字符数），
    产出 504 字符、前缀 ``CsDVDCER`` 的合法 uskey
  * 自带 dll 出的 uskey + 假 token 打上游 → 401 {4100403 登录态失效}，
    **不是** 403 {4100404 风控}——证明 uskey 被上游接受，只差真 token

平台差异见 :mod:`platform_info`；Windows 用 beacon_wrapper.dll，macOS 需等价
dylib（暂未取，标注为后续）。

C ABI（从客户端 marvis_sdk backend 的 ctypes 签名读出）::

    long beacon_init(const char* config)                 # config 可为 None
    long beacon_get_uskey(const char* busiid, const char* bus_info,
                          char* out_buf, long buf_size)   # 返回写出的字符数
    long beacon_get_qimei(char* out_buf, long buf_size)
"""
from __future__ import annotations

import ctypes
import os
import sys
import threading
from pathlib import Path

from . import platform_info

# 最小可用 dll 集（实测能生成合法 uskey）；分发时按平台打包。
NATIVE_MIN_FILES = (
    "beacon_wrapper.dll", "beacon_sdk.dll", "qimei.dll",
    "msvcp140.dll", "vcruntime140.dll", "vcruntime140_1.dll", "concrt140.dll",
)

_BUSIID = b"7800255"
_USKEY_BUF = 4096
_QIMEI_BUF = 256

_lock = threading.Lock()
_lib = None
_native_dir: str | None = None
_inited = False


class BeaconError(RuntimeError):
    """beacon dll 加载/初始化/取值失败。"""


def native_dir() -> Path | None:
    """定位 native dll 目录。

    优先级：环境变量 MARVIS_NATIVE_DIR → platform_info.native_lib_dir()。
    """
    env = os.environ.get("MARVIS_NATIVE_DIR")
    if env and Path(env).is_dir():
        return Path(env)
    try:
        d = platform_info.native_lib_dir()
        return d if d and Path(d).is_dir() else None
    except Exception:  # noqa: BLE001
        return None


def _load():
    """加载 dll + 注册依赖目录 + 单次 init（进程级，加锁）。"""
    global _lib, _native_dir, _inited
    if _lib is not None and _inited:
        return _lib
    with _lock:
        if _lib is not None and _inited:
            return _lib
        d = native_dir()
        if d is None:
            raise BeaconError(
                "未找到 beacon native dll 目录（设 MARVIS_NATIVE_DIR 或由平台分发）")
        dll_path = Path(d) / "beacon_wrapper.dll"
        if not dll_path.is_file():
            raise BeaconError(f"缺少 {dll_path}")
        # ⚠️ 关键：先注册依赖搜索目录，否则 beacon_wrapper 的伴随 dll（beacon_sdk/
        # qimei/vc runtime）解析不到，uskey 会降级或加载失败——这是「系统 python 调
        # 不出」的历史真凶。
        try:
            os.add_dll_directory(str(d))
        except (OSError, AttributeError):
            # 非 Windows / 旧 python 无此 API：退回 PATH 注入
            os.environ["PATH"] = str(d) + os.pathsep + os.environ.get("PATH", "")
        try:
            lib = ctypes.CDLL(str(dll_path))
        except OSError as exc:
            raise BeaconError(f"加载 beacon_wrapper.dll 失败：{exc}") from exc
        lib.beacon_init.argtypes = [ctypes.c_char_p]
        lib.beacon_init.restype = ctypes.c_long
        lib.beacon_get_uskey.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_char_p, ctypes.c_long]
        lib.beacon_get_uskey.restype = ctypes.c_long
        lib.beacon_get_qimei.argtypes = [ctypes.c_char_p, ctypes.c_long]
        lib.beacon_get_qimei.restype = ctypes.c_long
        rc = lib.beacon_init(None)
        if rc != 0:
            raise BeaconError(f"beacon_init 失败 rc={rc}")
        _lib, _native_dir, _inited = lib, str(d), True
        return lib


def _read(fn_name: str, args: tuple, buf_size: int) -> str:
    lib = _load()
    buf = ctypes.create_string_buffer(buf_size)
    fn = getattr(lib, fn_name)
    rc = fn(*args, buf, buf_size)
    if rc is None or rc < 0:
        raise BeaconError(f"{fn_name} 失败 rc={rc}")
    return buf.value.decode("utf-8", "replace")


def get_uskey(bus_info: str) -> str:
    """生成 uskey。bus_info 形如 ``marvisAgentTag=main&...&originOpenID=..&nonce=..``。"""
    return _read("beacon_get_uskey", (_BUSIID, bus_info.encode("utf-8")), _USKEY_BUF)


def get_qimei36() -> str:
    """读设备 qimei36（设备级稳定值，跨进程一致）。"""
    return _read("beacon_get_qimei", (), _QIMEI_BUF)


def set_login_identity(openid: str, login_type: str = "WX") -> bool:
    """把登录身份告诉 beacon（``login_openid`` / ``login_type`` 落进 common_params）。

    风控相关性（2026-11-23 实测）：不设身份时 uskey 只证明「本机」，带着真 token
    打 ``/v1/chat/completions`` 会被 403 {4100404 风控}；客户端在出站前会先
    ``setBeaconLoginIdentity``，uskey 才与 token 的登录身份绑定。

    C ABI: ``long beacon_set_login_identity(const char* openid, const char* login_type)``
    （第二参必须给，单参调用会踩野指针）。
    """
    if not openid:
        return False
    lib = _load()
    with _lock:
        try:
            fn = lib.beacon_set_login_identity
            fn.argtypes = [ctypes.c_char_p, ctypes.c_char_p]
            fn.restype = ctypes.c_long
            rc = fn(str(openid).encode("utf-8"), str(login_type or "WX").encode("utf-8"))
            return rc == 0
        except Exception:  # noqa: BLE001 - 老版本 dll 可能没有该导出
            return False


def is_available() -> bool:
    try:
        _load()
        return True
    except Exception:  # noqa: BLE001
        return False


def selfcheck() -> dict:
    """探针：加载 dll、init、生成一次 uskey + qimei，返回诊断。"""
    try:
        uskey = get_uskey("marvisAgentTag=main&originOpenID=probe&nonce=probe")
        qimei = get_qimei36()
        return {
            "ok": bool(uskey) and len(uskey) > 100,
            "native_dir": _native_dir,
            "uskey_len": len(uskey),
            "uskey_prefix": uskey[:10],
            "qimei36_len": len(qimei),
        }
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": repr(exc), "native_dir": _native_dir}


if __name__ == "__main__":  # 手动探针：python -m marvis_agent.marvis.beacon_bridge
    import json
    print(json.dumps(selfcheck(), ensure_ascii=False, indent=2))