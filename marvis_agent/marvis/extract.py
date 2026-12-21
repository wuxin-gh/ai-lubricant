"""凭据提取：读本机 Marvis 登录态四元组。

- macOS：解 Electron cookie（钥匙串「Marvis Safe Storage」）+ beacon 日志取 qimei36，
  **不需要 root**（见 macos_import）。
- Windows：扫 MarvisSvr.exe 进程内存取 access_token（需管理员），beacon 库取 guid/qimei36。
"""
from __future__ import annotations

from . import platform_info


def extract_credentials() -> dict:
    """返回 {openid, access_token, access_tokens, device_guid, qimei36, os_version,
    client_version, login_type, extra_accounts}。失败抛 RuntimeError(可读原因)。

    access_tokens 是**全部** mv_ 候选（Windows 登出/重登后旧票残留内存，同长度并发）——
    平台侧必须逐票过 marvis_refresh_token 验活再选用，否则可能存进死票、后续续票 -107。
    """
    if platform_info.MACOS:
        return _extract_macos()

    try:
        from . import probe
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"探头模块加载失败：{exc!r}") from exc

    mdir = platform_info.data_root()
    if not mdir.is_dir():
        raise RuntimeError(f"未找到 Marvis 数据目录：{mdir}")

    openid, others = probe.discover_openid(mdir)
    if not openid:
        raise RuntimeError("未找到登录账号目录（客户端未登录过）")
    guid = probe.discover_guid(mdir)
    qimei = probe.discover_qimei36(mdir)

    tokens = _scan_tokens(probe)
    if not tokens:
        raise RuntimeError("未扫到 mv_ token——请在客户端里发一句话让登录态进内存，再重试")

    return {
        "openid": openid,
        "access_token": tokens[0],
        "access_tokens": tokens,
        "device_guid": guid or "",
        "qimei36": qimei or "",
        "os_version": _os_version(probe),
        "client_version": probe.client_version() or probe.DEFAULT_CLIENT_VERSION,
        "login_type": _read_login_type(mdir) or "WX",
        "extra_accounts": others,
    }


def _extract_macos() -> dict:
    from . import macos_import
    if not macos_import.available():
        raise RuntimeError("没找到 Marvis 客户端（~/Library/Application Support/"
                           "com.tencent.mac.marvis/Cookies）——请先在这台机器装客户端并手动登录")
    try:
        data = macos_import.import_credentials()
    except macos_import.ImportError_ as exc:
        raise RuntimeError(str(exc)) from exc
    return data


def _os_version(probe) -> str:
    try:
        return probe.os_version()
    except Exception:  # noqa: BLE001
        return platform_info.default_os_version()


def _scan_tokens(probe) -> list[str]:
    """扫进程内存取**全部** mv_ 候选（Windows=ReadProcessMemory）。"""
    try:
        toks = probe.scan_tokens(85.0)
        return [str(t) for t in toks if t]
    except Exception:  # noqa: BLE001
        return []


def _read_login_type(mdir) -> str | None:
    """从 cookie / 注册表读登录类型（WX/QC）。读不到返回 None。"""
    try:
        import os
        import shutil
        import sqlite3
        import tempfile
        from pathlib import Path

        src = Path(mdir) / "electron_data" / "Network" / "Cookies"
        if src.is_file():
            tmp = os.path.join(tempfile.gettempdir(), f"_mva_ck_{os.getpid()}.db")
            shutil.copyfile(src, tmp)
            try:
                c = sqlite3.connect(f"file:{tmp}?mode=ro", uri=True)
                row = c.execute(
                    "select value from cookies where name='logintype' and host_key like '%qq.com%'").fetchone()
                c.close()
            finally:
                try:
                    os.remove(tmp)
                except OSError:
                    pass
            if row and row[0]:
                return str(row[0])
    except Exception:  # noqa: BLE001
        pass
    return None
