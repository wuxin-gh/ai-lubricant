"""agent 本地状态：长期 token + 凭据缓存（加密落盘）。

Windows 用 DPAPI；macOS 用 keychain / 简单文件权限降级。存的是
`agent_id/token` 与 `凭据四元组`，绝不进日志。
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

STATE_DIR = Path(os.environ.get(
    "MARVIS_AGENT_STATE_DIR",
    str(Path.home() / ".marvis-agent"),
))
IDENTITY_FILE = STATE_DIR / "identity.json"
CREDS_FILE = STATE_DIR / "credentials.bin"


def _ensure_dir() -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(STATE_DIR, 0o700)
    except OSError:
        pass


def _protect(data: bytes) -> bytes:
    """Windows: DPAPI 加密；其它平台: 原样（靠目录 0700）。"""
    if sys.platform.startswith("win"):
        try:
            import ctypes
            class DATA_BLOB(ctypes.Structure):
                _fields_ = [("cbData", ctypes.c_uint), ("pbData", ctypes.c_void_p)]
            crypt32 = ctypes.WinDLL("crypt32")
            buf = ctypes.create_string_buffer(data, len(data))
            blob_in = DATA_BLOB(len(data), ctypes.cast(buf, ctypes.c_void_p))
            blob_out = DATA_BLOB()
            if crypt32.CryptProtectData(ctypes.byref(blob_in), None, None, None, None, 0,
                                        ctypes.byref(blob_out)):
                out = ctypes.string_at(blob_out.pbData, blob_out.cbData)
                ctypes.windll.kernel32.LocalFree(blob_out.pbData)
                return out
        except Exception:  # noqa: BLE001
            pass
    return data


def _unprotect(data: bytes) -> bytes:
    if sys.platform.startswith("win") and data:
        try:
            import ctypes
            class DATA_BLOB(ctypes.Structure):
                _fields_ = [("cbData", ctypes.c_uint), ("pbData", ctypes.c_void_p)]
            crypt32 = ctypes.WinDLL("crypt32")
            buf = ctypes.create_string_buffer(data, len(data))
            blob_in = DATA_BLOB(len(data), ctypes.cast(buf, ctypes.c_void_p))
            blob_out = DATA_BLOB()
            if crypt32.CryptUnprotectData(ctypes.byref(blob_in), None, None, None, None, 0,
                                          ctypes.byref(blob_out)):
                out = ctypes.string_at(blob_out.pbData, blob_out.cbData)
                ctypes.windll.kernel32.LocalFree(blob_out.pbData)
                return out
        except Exception:  # noqa: BLE001
            pass
    return data


# ---------------------------------------------------------------- identity

def save_identity(agent_id: str, token: str) -> None:
    _ensure_dir()
    payload = json.dumps({"agent_id": agent_id, "token": token}).encode("utf-8")
    IDENTITY_FILE.write_bytes(_protect(payload))
    try:
        os.chmod(IDENTITY_FILE, 0o600)
    except OSError:
        pass


def load_identity() -> tuple[str, str]:
    try:
        raw = IDENTITY_FILE.read_bytes()
        data = json.loads(_unprotect(raw).decode("utf-8"))
        return str(data.get("agent_id") or ""), str(data.get("token") or "")
    except Exception:  # noqa: BLE001
        return "", ""


# ---------------------------------------------------------------- credentials

def save_credentials(creds: dict) -> None:
    _ensure_dir()
    CREDS_FILE.write_bytes(_protect(json.dumps(creds, ensure_ascii=False).encode("utf-8")))
    try:
        os.chmod(CREDS_FILE, 0o600)
    except OSError:
        pass


def load_credentials() -> dict | None:
    try:
        raw = CREDS_FILE.read_bytes()
        return json.loads(_unprotect(raw).decode("utf-8"))
    except Exception:  # noqa: BLE001
        return None


def clear_credentials() -> None:
    try:
        CREDS_FILE.unlink()
    except OSError:
        pass