"""agent 动作实现：status / launch_for_login / qr / extract / stop_client / chat。

每个动作独立、幂等、失败抛 ActionError（转成契约里的 code）。
不含任何业务路由知识——只做「本机执行」。
"""
from __future__ import annotations

import asyncio
import base64
import json
import subprocess
import time
from pathlib import Path

from loguru import logger

from . import extract as extract_mod
from . import platform_info
from . import worker


class ActionError(RuntimeError):
    def __init__(self, code: str, message: str, http_status: int | None = None):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        self.http_status = http_status


# ---------------------------------------------------------------- RPC 分发

async def run_rpc(action: str, payload: dict, timeout: float) -> dict:
    if action == "status":
        return await asyncio.get_running_loop().run_in_executor(None, _status)
    if action == "launch_for_login":
        return await asyncio.get_running_loop().run_in_executor(None, _launch_for_login, payload)
    if action == "login_state":
        return await asyncio.get_running_loop().run_in_executor(None, _login_state)
    if action == "qr":
        # 网页/客户端扫码已废弃：登录在节点手动完成（网页票会被上游风控标死，
        # 只有客户端原生会话的票能聊天）。保留入口只为给老调用方一个可读错误。
        raise ActionError("MANUAL_LOGIN_REQUIRED",
                          "已改为节点手动登录：请在该机器上打开 Marvis 客户端手动登录，"
                          "然后用 login_state 轮询 / extract 导入")
    if action == "extract":
        try:
            return await asyncio.wait_for(
                asyncio.get_running_loop().run_in_executor(None, extract_mod.extract_credentials),
                timeout=timeout)
        except asyncio.TimeoutError:
            raise ActionError("TIMEOUT", "提取超时")
        except RuntimeError as exc:
            raise ActionError("NOT_LOGGED_IN", str(exc))
    if action == "stop_client":
        return await asyncio.get_running_loop().run_in_executor(None, _stop_client)
    raise ActionError("UNKNOWN_ACTION", f"未支持的动作 {action}")


# ---------------------------------------------------------------- status

def _status() -> dict:
    installed = platform_info.agent_bundle_root().is_dir()
    running = platform_info.is_client_running()
    logged_in = False
    openid = ""
    try:
        if platform_info.MACOS:
            # 只读 User/ 目录名（32 位 hex user_id），不碰钥匙串：status 要无副作用
            from . import macos_import
            openid = macos_import.logged_in_openid()
            logged_in = bool(openid)
        else:
            from . import probe
            mdir = platform_info.data_root()
            if mdir.is_dir():
                oid, _ = probe.discover_openid(mdir)
                openid = oid or ""
                logged_in = bool(openid)
    except Exception:  # noqa: BLE001
        pass
    return {
        "installed": installed,
        "version": _client_version(),
        "running": running,
        "logged_in": logged_in,
        "openid": openid,
        "platform": platform_info.platform_name(),
    }


def _client_version() -> str:
    try:
        from . import probe
        return probe.client_version() or ""
    except Exception:  # noqa: BLE001
        return ""


# ---------------------------------------------------------------- lifecycle

def _launch_for_login(payload: dict) -> dict:
    force = bool(payload.get("force_restart"))
    installed = platform_info.agent_bundle_root().is_dir()
    if not installed:
        raise ActionError("CLIENT_FILES_MISSING", "Marvis 客户端未安装")
    if force:
        _stop_client()
        time.sleep(1)
    if platform_info.is_client_running():
        return {"running": True}
    try:
        if platform_info.WINDOWS:
            exe = _find_client_exe()
            if exe is None:
                raise ActionError("CLIENT_FILES_MISSING", "未找到 Marvis.exe")
            subprocess.Popen([str(exe)], close_fds=True)
        else:
            subprocess.Popen(["open", "-a", "Marvis"], close_fds=True)
    except ActionError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise ActionError("INTERNAL", f"启动客户端失败：{exc!r}")
    time.sleep(3)
    return {"running": platform_info.is_client_running()}


def _find_client_exe() -> Path | None:
    root = platform_info.client_root()
    # Application/<ver>/Marvis.exe（取最高版本）
    app_dir = root / "Application"
    if not app_dir.is_dir():
        return None
    cands = []
    for d in app_dir.iterdir():
        exe = d / "Marvis.exe"
        if exe.is_file():
            try:
                cands.append((tuple(int(x) for x in d.name.split(".")), exe))
            except ValueError:
                continue
    if not cands:
        return None
    cands.sort(key=lambda kv: kv[0], reverse=True)
    return cands[0][1]


def _stop_client() -> dict:
    for name in platform_info.client_process_names():
        try:
            if platform_info.WINDOWS:
                subprocess.run(["taskkill", "/IM", name, "/F"], capture_output=True, timeout=30)
            else:
                subprocess.run(["pkill", "-f", name], capture_output=True, timeout=30)
        except Exception:  # noqa: BLE001
            pass
    return {"running": platform_info.is_client_running()}


# ---------------------------------------------------------------- QR

def _login_state() -> dict:
    """节点登录态探活（无副作用）：是否已登录、账号、客户端是否在跑。

    只读目录/文件，不碰进程内存、不碰钥匙串 —— 步骤轮询会高频调用它。
    """
    st = _status()
    return {
        "logged_in": bool(st.get("logged_in")),
        "openid": st.get("openid", ""),
        "running": bool(st.get("running")),
        "installed": bool(st.get("installed")),
        "platform": st.get("platform", ""),
        "manual_login_required": True,
    }


def _screenshot_png() -> bytes | None:
    try:
        if platform_info.WINDOWS:
            # PowerShell 截全屏
            ps = (
                "Add-Type -AssemblyName System.Windows.Forms,System.Drawing;"
                "$b=[System.Windows.Forms.Screen]::PrimaryScreen.Bounds;"
                "$bmp=New-Object System.Drawing.Bitmap $b.Width,$b.Height;"
                "$g=[System.Drawing.Graphics]::FromImage($bmp);"
                "$g.CopyFromScreen($b.Location,[System.Drawing.Point]::Empty,$b.Size);"
                "$ms=New-Object System.IO.MemoryStream;"
                "$bmp.Save($ms,[System.Drawing.Imaging.ImageFormat]::Png);"
                "[Convert]::ToBase64String($ms.ToArray())"
            )
            out = subprocess.run(["powershell", "-NoProfile", "-Command", ps],
                                 capture_output=True, text=True, timeout=30).stdout.strip()
            return base64.b64decode(out) if out else None
        out = subprocess.run(["screencapture", "-x", "-t", "png", "-"],
                             capture_output=True, timeout=30).stdout
        return out or None
    except Exception:  # noqa: BLE001
        return None


# ---------------------------------------------------------------- chat

async def chat(payload: dict, timeout: float):
    """yield 上游 SSE 原文块；错误抛 ActionError（带 http_status）。

    凭据来自 **平台下发**（payload.creds，平台每小时续票，最鲜）或 **本机导入缓存**
    （state；节点手动登录后由 extract 写入）。出站在客户端自己的运行时里现签 uskey：
    macOS 走 node + beacon_napi.node，Windows 走客户端 python311 + ai_agent SDK。
    票失效（上游 401/403）时清本地缓存并上抛 UPSTREAM_xxx，由平台侧重推新票。
    """
    body = payload.get("body") or {}
    url = payload.get("upstream_url") or "https://yybadaccess.3g.qq.com/v1/chat/completions"

    def _fail(msg: str) -> ActionError:
        if "python" in msg.lower() or "runtime" in msg.lower():
            return ActionError("CLIENT_FILES_MISSING", msg)
        return ActionError("INTERNAL", msg)

    # 1) 平台下发的凭据优先（最新鲜）
    pushed = payload.get("creds")
    if isinstance(pushed, dict) and pushed.get("access_token"):
        try:
            async for chunk in worker.stream_chat(body, url, pushed, timeout):
                yield chunk
            return
        except worker.UpstreamError as exc:
            # 平台票也失效（罕见：续票中断）→ 上抛，平台下次续票后会重推
            raise ActionError(f"UPSTREAM_{exc.status}", exc.body, exc.status)
        except RuntimeError as exc:
            raise _fail(str(exc))

    # 2) 本地缓存（网页登录存下的四元组）
    creds = await asyncio.get_running_loop().run_in_executor(None, _load_creds)
    if not creds or not creds.get("access_token"):
        raise ActionError("NOT_LOGGED_IN", "本机无可用凭据：请在管理台重新网页扫码登录")
    try:
        async for chunk in worker.stream_chat(body, url, creds, timeout):
            yield chunk
        return
    except worker.UpstreamError as exc:
        if exc.status in (401, 403):
            # 本地缓存失效：清掉，平台续票或重新扫码后再来
            try:
                from . import state
                state.clear_credentials()
            except Exception:  # noqa: BLE001
                pass
        raise ActionError(f"UPSTREAM_{exc.status}", exc.body, exc.status)
    except RuntimeError as exc:
        raise _fail(str(exc))


def _load_creds() -> dict:
    """本地缓存凭据（网页登录时存下的四元组）；没有返回空 dict。"""
    try:
        from . import state
        cached = state.load_credentials()
        if cached and cached.get("access_token"):
            return cached
    except Exception:  # noqa: BLE001
        pass
    return {}