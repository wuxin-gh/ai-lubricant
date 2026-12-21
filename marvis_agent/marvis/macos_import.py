"""macOS 登录态导入（**不需要 root**）。

客户端把凭据放在 Electron 的 Chromium cookie 库里，值是 v10（AES-128-CBC），
密钥来自钥匙串条目「Marvis Safe Storage」。所以取票链是：

    security find-generic-password -s "Marvis Safe Storage" -w
      → PBKDF2-HMAC-SHA1(password, "saltysalt", 1003, 16)  = AES-128 key
      → 解开 Cookies 里 accesstoken/openid/refreshtoken/logintype
    qimei36 从 ~/Library/Logs/com.tencent.mac.marvis/*beacon*.log 取 36 位全值

为什么不再扫内存：macOS 的 task_for_pid 对签名过的客户端返回 KERN_FAILURE（SIP），
root 也未必拿得到；而 cookie 这条路真实可用（上游 magpie 插件 0.3.x 同款）。

⚠ 首次调用会弹一次钥匙串授权框，用户点「始终允许」后长期免弹。agent 侧不要代点、
不要循环重试——授权失败就返回可读原因，让人去机器上点一次。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
from pathlib import Path

DATA_DIR = Path.home() / "Library" / "Application Support" / "com.tencent.mac.marvis"
LOG_DIR = Path.home() / "Library" / "Logs" / "com.tencent.mac.marvis"
KEYCHAIN_SERVICE = "Marvis Safe Storage"
COOKIE_NAMES = ("accesstoken", "openid", "refreshtoken", "logintype", "access_token_expire_time")
IV_HEX = "20" * 16  # 16 个空格（Chromium macOS 固定 IV）


class ImportError_(RuntimeError):
    """导入失败（带人可读原因）。"""


def available() -> bool:
    return (DATA_DIR / "Cookies").is_file()


def _key_hex() -> str:
    try:
        pw = subprocess.run(["security", "find-generic-password", "-s", KEYCHAIN_SERVICE, "-w"],
                            capture_output=True, text=True, timeout=40)
    except Exception as exc:  # noqa: BLE001
        raise ImportError_(f"读取钥匙串失败：{exc!r}") from exc
    if pw.returncode != 0 or not pw.stdout.strip():
        raise ImportError_("钥匙串里没有「Marvis Safe Storage」密钥（或授权被拒）——"
                           "请在该机器上点一次「始终允许」后重试")
    return hashlib.pbkdf2_hmac("sha1", pw.stdout.strip().encode(), b"saltysalt", 1003, 16).hex()


def _decrypt_v10(blob: bytes, key_hex: str) -> str:
    if not blob or len(blob) < 4 or blob[:3] != b"v10":
        return ""
    body = blob[3:]
    if len(body) % 16:
        return ""
    try:
        r = subprocess.run(["openssl", "enc", "-aes-128-cbc", "-d", "-nopad",
                            "-K", key_hex, "-iv", IV_HEX],
                           input=body, capture_output=True, timeout=20)
    except Exception:  # noqa: BLE001
        return ""
    out = r.stdout or b""
    if not out:
        return ""
    pad = out[-1]
    if 1 <= pad <= 16 and out[-pad:] == bytes([pad]) * pad:
        out = out[:-pad]
    if len(out) > 32:  # 新版 Chromium 在明文前加 32 字节 domain hash
        try:
            if "\ufffd" in out.decode("utf-8", "replace"):
                out = out[32:]
        except Exception:  # noqa: BLE001
            pass
    return out.decode("utf-8", "replace")


def read_cookies() -> dict:
    """读 cookie 表并解密（客户端在跑也能读：拷一份再读）。"""
    src = DATA_DIR / "Cookies"
    if not src.is_file():
        raise ImportError_("没找到 Marvis 客户端的 Cookies（客户端未安装？）")
    tmp = Path(tempfile.mkdtemp(prefix="mv-ck-")) / "Cookies"
    try:
        shutil.copy2(src, tmp)
        for suf in ("-wal", "-shm"):
            p = Path(str(src) + suf)
            if p.exists():
                shutil.copy2(p, Path(str(tmp) + suf))
        con = sqlite3.connect(f"file:{tmp}?mode=ro", uri=True)
        rows = con.execute(
            "select name, value, encrypted_value from cookies where name in (%s)"
            % ",".join("?" * len(COOKIE_NAMES)), COOKIE_NAMES).fetchall()
        con.close()
    except sqlite3.Error as exc:
        raise ImportError_(f"读 Cookies 失败：{exc}") from exc
    finally:
        try:
            shutil.rmtree(tmp.parent, ignore_errors=True)
        except Exception:  # noqa: BLE001
            pass
    key_hex = ""
    out: dict = {}
    for name, value, enc in rows:
        v = value or ""
        if not v and enc:
            if not key_hex:
                key_hex = _key_hex()
            v = _decrypt_v10(bytes(enc), key_hex)
        if v:
            out[name] = v
    return out


def read_qimei36() -> str:
    """客户端 beacon 日志里出现次数最多的 36 位 hex（设备常量）。"""
    if not LOG_DIR.is_dir():
        return ""
    rx = re.compile(r"qimei36\W{0,4}([0-9a-f]{36})\b", re.I)
    hits: dict[str, int] = {}
    try:
        files = [f for f in LOG_DIR.iterdir() if f.suffix == ".log" and "beacon" in f.name.lower()]
    except Exception:  # noqa: BLE001
        return ""
    for f in files:
        try:
            if f.stat().st_size > 40 * 1024 * 1024:
                continue
            text = f.read_text(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            continue
        tail = text[-2_000_000:]
        for m in rx.finditer(tail):
            v = m.group(1).lower()
            hits[v] = hits.get(v, 0) + 1
    if not hits:
        return ""
    return sorted(hits.items(), key=lambda kv: kv[1], reverse=True)[0][0]


def logged_in_openid() -> str:
    """客户端当前登录的账号（User/ 下的 32 位 hex user_id，服务端接受它当 openid）。

    只读目录名，不需要钥匙串——用于 status 这类高频、无副作用的探活。
    """
    userdir = DATA_DIR / "MarvisData" / "User"
    if not userdir.is_dir():
        return ""
    cands = [p for p in userdir.iterdir()
             if p.is_dir() and p.name != "default_user" and re.fullmatch(r"[0-9A-Fa-f]{32}", p.name)]
    if not cands:
        return ""
    cands.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return cands[0].name.upper()


def import_credentials() -> dict:
    """导出平台要的四元组（失败抛 ImportError_）。"""
    ck = read_cookies()
    openid = ck.get("openid", "")
    token = ck.get("accesstoken", "")
    if not openid or not token:
        raise ImportError_("Cookies 里没有 openid/accesstoken——请先在客户端里手动登录")
    q36 = read_qimei36()
    if not q36:
        raise ImportError_("取不到 36 位 qimei36（客户端 beacon 日志缺失）——"
                           "在客户端里发一句话后重试")
    lt = (ck.get("logintype") or "").upper()
    try:
        exp = int(ck.get("access_token_expire_time") or 0)
    except ValueError:
        exp = 0
    return {
        "openid": openid,
        "access_token": token,
        "access_tokens": [token],
        "refresh_token": ck.get("refreshtoken", ""),
        "device_guid": q36,          # macOS：guid 就是 36 位 qimei36 全值（32 位会 401）
        "qimei36": q36,
        "login_type": "WX" if lt == "WX" else ("QC" if lt else "QC"),
        "os_version": _os_version(),
        "client_version": _client_version(),
        "expires_at": exp,
        "extra_accounts": [],
    }


def _os_version() -> str:
    import platform as _p
    return "Mac OS X " + (_p.mac_ver()[0] or "15.5")


def _client_version() -> str:
    """MarvisExt.clientVersion 用的是 agent 版本，不是 app 版本。"""
    from . import platform_info
    return platform_info.default_client_version()


def dump_json() -> str:
    return json.dumps(import_credentials(), ensure_ascii=False)


if __name__ == "__main__":  # 手动排查：python -m marvis_agent.marvis.macos_import
    try:
        print(dump_json())
    except ImportError_ as exc:
        print(f"[!] {exc}")
        raise SystemExit(2)
