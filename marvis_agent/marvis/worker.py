"""聊天出站：在**客户端自己的运行时栈里**现签 uskey，再直连上游。

为什么不能自己挑栈：/v1/chat/completions 的风控校验两件事——
  1) uskey 必须按**本次请求的 bus_info** 由客户端 Beacon SDK 现签（随机串必 4100404）；
  2) 出站要落在客户端认可的网络栈上（系统 python 同 uskey 同栈实测 403）。

两条真机验证过的通道：
  * macOS：客户端自带 beacon_napi.node（N-API），LC_RPATH 含 @loader_path —— 把
    .node + BeaconAPI_Base.framework 复制到同一目录后 node require 即可出票；
    出站用 node 的 fetch（2026-12-06 实测 HTTP 200）。
  * Windows：客户端自带 python311 + ai_agent.utils.marvis_sdk + aiohttp
    （2026-11-19 定案）。

每请求起独立子进程：beacon init 每进程只能稳定一次，子进程天然规避，崩溃也不拖垮 agent。
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import tempfile
import uuid
from pathlib import Path

from . import platform_info

# ---------------------------------------------------------------- node（macOS）

_NODE_WORKER_SRC = r'''
const fs = require("fs")
const req = JSON.parse(fs.readFileSync(process.argv[1], "utf8"))
function out(s) { process.stdout.write(s + "\n") }
;(async () => {
  const ctrl = new AbortController()
  setTimeout(() => ctrl.abort(), (req.timeout || 300) * 1000)
  const res = await fetch(req.url, { method: "POST", headers: req.headers, body: req.body, signal: ctrl.signal })
  if (res.status !== 200) {
    const t = await res.text()
    out("__ERR__" + JSON.stringify({ status: res.status, body: t }))
    return
  }
  const reader = res.body.getReader()
  while (true) {
    const { done, value } = await reader.read()
    if (done) break
    out("__CHUNK__" + Buffer.from(value).toString("base64"))
  }
  out("__DONE__")
})().catch((e) => { out("__FATAL__" + String((e && e.message) || e)) })
'''

_BEACON_SIGN_SRC = r'''
const [modPath, appKey, appVer, busId, busInfo] = process.argv.slice(1)
let mod
try { mod = require(modPath) } catch (e) { console.error("require: " + e.message); process.exit(3) }
const rc = mod.init(appKey, appVer)
if (rc !== 0 && rc !== undefined) { console.error("init rc=" + rc); process.exit(4) }
const out = mod.getUskey(busId, busInfo)
const s = out == null ? "" : String(out)
if (!s || s === "null") { console.error("uskey empty"); process.exit(5) }
process.stdout.write(s)
'''

_BEACON_APP_KEY = "0WIN06Y06DKV1IUQ"
_BEACON_APP_VERSION = platform_info.default_platform_version()
_CLIENT_VERSION = platform_info.default_client_version()


class UpstreamError(RuntimeError):
    def __init__(self, status: int, body: str):
        super().__init__(f"upstream {status}: {body[:200]}")
        self.status = status
        self.body = body


# ---------------------------------------------------------------- 公共入口

async def stream_chat(body: dict, upstream_url: str, creds: dict, timeout: float = 300.0):
    """yield 上游 SSE 原文块；非 200 抛 UpstreamError(status, body)。"""
    if platform_info.MACOS and _node_ready():
        async for chunk in _stream_node(body, upstream_url, creds, timeout):
            yield chunk
        return
    async for chunk in _stream_python(body, upstream_url, creds, timeout):
        yield chunk


def _node_ready() -> bool:
    node, mod = platform_info.ensure_beacon_native()
    return bool(node) and bool(mod)


def _login_type_code(value: str) -> str:
    s = str(value or "").strip().upper()
    if s in ("QC", "1"):
        return "1"
    if s in ("WX", "2"):
        return "2"
    return s or "1"


def _build_bus_info(model: str, conv: str, rid: str, nonce: str, openid: str) -> str:
    return ("marvisAgentTag=main&marvisConversationID={}&marvisResponseID={}&"
            "marvisScene=agent_chat&model={}&nonce={}&originOpenID={}").format(
        conv, rid, model, nonce, openid)


def _mint_uskey(mod_path: str, bus_info: str, timeout: float = 25.0) -> str:
    node = platform_info.node_bin()
    if not node:
        return ""
    r = __import__("subprocess").run(
        [node, "-e", _BEACON_SIGN_SRC, mod_path, _BEACON_APP_KEY, _BEACON_APP_VERSION,
         "marvis", bus_info], capture_output=True, text=True, timeout=timeout)
    return (r.stdout or "").strip() if r.returncode == 0 else ""


def _headers(creds: dict, model: str, conv: str, rid: str, nonce: str, uskey: str) -> dict:
    platform_name = "Mac" if platform_info.MACOS else "Windows"
    ext = {
        "osVersion": creds.get("os_version") or platform_info.default_os_version(),
        "guid": creds.get("device_guid", ""),
        "uskey": uskey,
        "nonce": nonce,
        "reqScene": 1,
        "taskType": "user",
        "clientVersion": creds.get("client_version") or _CLIENT_VERSION,
        "clientPlatform": platform_name,
        "clientPlatformVersion": creds.get("client_platform_version")
        or platform_info.default_platform_version(),
        "isIoa": False,
    }
    if creds.get("qimei36"):
        ext["qimei36"] = creds["qimei36"]
    return {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "Authorization": "Bearer placeholder",
        "User-Agent": "AsyncOpenAI/Python 2.32.0",
        "Ual-Access-Openid": creds.get("openid", ""),
        "Ual-Access-Access-Token": creds.get("access_token", ""),
        "Ual-Access-Login-Type": _login_type_code(creds.get("login_type", "")),
        "Ual-Access-Guid": creds.get("device_guid", ""),
        "X-Device-GUID": creds.get("device_guid", ""),
        "Ual-Access-MarvisExt": json.dumps(ext, ensure_ascii=False, separators=(",", ":")),
        "Marvis-AgentTag": "main",
        "Marvis-Scene": "agent_chat",
        "Marvis-Protocol-Version": "1000",
        "Marvis-Model-Level": "1",
        "Marvis-Conversation-ID": conv,
        "Marvis-Response-ID": rid,
        "Ual-Access-Requestid": rid,
    }


# ---------------------------------------------------------------- node 通道

async def _stream_node(body: dict, upstream_url: str, creds: dict, timeout: float):
    node, mod = platform_info.ensure_beacon_native()
    if not node or not mod:
        raise RuntimeError("本机没有 node 或客户端 beacon 原生库，无法出票")
    model = str(body.get("model") or "main-auto")
    conv = "conv_" + uuid.uuid4().hex
    rid = "resp_" + uuid.uuid4().hex
    nonce = str(uuid.uuid4())
    uskey = _mint_uskey(str(mod), _build_bus_info(model, conv, rid, nonce, creds.get("openid", "")))
    if not uskey:
        raise RuntimeError("beacon 出票失败（uskey 为空）——检查客户端是否完整安装")
    req = {
        "url": upstream_url,
        "headers": _headers(creds, model, conv, rid, nonce, uskey),
        "body": json.dumps(body, ensure_ascii=False),
        "timeout": int(timeout),
    }
    td = tempfile.mkdtemp(prefix="mva_node_")
    try:
        req_path = os.path.join(td, "req.json")
        with open(req_path, "w", encoding="utf-8") as f:
            json.dump(req, f, ensure_ascii=False)
        proc = await asyncio.create_subprocess_exec(
            node, "-e", _NODE_WORKER_SRC, req_path,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        try:
            while True:
                line = await asyncio.wait_for(proc.stdout.readline(), timeout=timeout + 60)
                if not line:
                    break
                text = line.decode("utf-8", "replace").rstrip("\n")
                if text.startswith("__ERR__"):
                    payload = json.loads(text[len("__ERR__"):])
                    raise UpstreamError(int(payload.get("status") or 502), str(payload.get("body") or ""))
                if text.startswith("__FATAL__"):
                    raise RuntimeError(text[len("__FATAL__"):][:300])
                if text == "__DONE__":
                    return
                if text.startswith("__CHUNK__"):
                    import base64 as _b64
                    yield _b64.b64decode(text[len("__CHUNK__"):]).decode("utf-8", "replace")
        finally:
            if proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                try:
                    await proc.wait()
                except Exception:  # noqa: BLE001
                    pass
    finally:
        try:
            import shutil
            shutil.rmtree(td, ignore_errors=True)
        except Exception:  # noqa: BLE001
            pass


# ---------------------------------------------------------------- Windows python 通道

_WORKER_SRC = r'''
import sys, os, json
_ROOT = sys.argv[2]; _VER = sys.argv[3]
_AGENT_DIR = os.path.join(_ROOT, "MarvisAgent", _VER)
sys.path.insert(0, os.path.join(_AGENT_DIR, "_internal"))
try:
    os.add_dll_directory(os.path.join(_AGENT_DIR, "runtime", "python311"))
except (OSError, AttributeError):
    pass
sys.stdout.reconfigure(encoding="utf-8", errors="replace")
import marvis_agent  # 装 truststore patch + 注册 ai_agent 包
import importlib, asyncio

req = json.load(open(sys.argv[1], encoding="utf-8"))
sdk_mod = importlib.import_module("ai_agent.utils.marvis_sdk")
lh = importlib.import_module("ai_agent.services.llm_headers")
sdk_mod.init_sdk()
sdk = sdk_mod._SDK_INSTANCE

conv, rid, nonce = req["conv"], req["rid"], req["nonce"]
a = req["account"]
uc = lh.UskeyRequestContext(
    agent_name="main", conversation_id=conv, response_id=rid,
    scene="agent_chat", model=req["model"], origin_openid=a["openid"], nonce=nonce)
uskey = sdk.get_uskey(busiid="7800255", bus_info=lh.build_bus_info(uc)) or ""
ext = {"nonce": nonce, "reqScene": 1, "taskType": "user",
       "clientVersion": req.get("client_version") or _VER,
       "guid": a["device_guid"],
       "qimei36": a.get("qimei36") or "",
       "osVersion": a.get("os_version") or req.get("os_version_default") or "Windows-10-10.0.26100",
       "clientPlatform": req.get("client_platform") or "Windows",
       "clientPlatformVersion": req.get("client_platform_version") or "1.60.3400.35",
       "isIoa": False, "uskey": uskey}
h = {"Content-Type": "application/json", "Authorization": "Bearer placeholder",
     "User-Agent": "AsyncOpenAI/Python 2.32.0",
     "Ual-Access-Openid": a["openid"], "Ual-Access-Access-Token": a["access_token"],
     "Ual-Access-Login-Type": req.get("login_type_code") or "1",
     "Ual-Access-Guid": a["device_guid"], "X-Device-GUID": a["device_guid"],
     "Marvis-AgentTag": "main", "Marvis-Conversation-ID": conv,
     "Marvis-Response-ID": rid, "Marvis-Scene": "agent_chat",
     "Marvis-Model-Level": "1",
     "Ual-Access-Requestid": rid, "Marvis-Protocol-Version": "1000",
     "Ual-Access-MarvisExt": json.dumps(ext, ensure_ascii=False, separators=(",", ":"))}

async def main():
    import aiohttp
    async with aiohttp.ClientSession() as s:
        async with s.post(req["url"], headers=h,
                          data=json.dumps(req["body"], ensure_ascii=False).encode(),
                          timeout=aiohttp.ClientTimeout(total=req.get("timeout", 300))) as r:
            if r.status != 200:
                body = await r.text()
                sys.stdout.write("__ERR__" + json.dumps({"status": r.status, "body": body}, ensure_ascii=False) + "\n")
                sys.stdout.flush()
                return
            async for chunk in r.content.iter_any():
                sys.stdout.write("__CHUNK__" + chunk.decode("utf-8", "replace").replace("\n", "\\n") + "\n")
                sys.stdout.flush()
            sys.stdout.write("__DONE__\n")
            sys.stdout.flush()
asyncio.run(main())
'''


def _python_exe() -> str:
    """跑 worker 子进程的 python = 客户端自带运行时（出站风控硬要求）。"""
    env = os.environ.get("MARVIS_AGENT_PYTHON")
    if env and Path(env).is_file():
        return env
    exe = platform_info.client_python_exe()
    if exe is not None:
        return str(exe)
    raise RuntimeError(
        "未找到客户端自带 python 运行时：本机需安装腾讯 Marvis 客户端（聊天出站必须在"
        "客户端进程内生成 uskey）。请先在该节点安装客户端后再部署执行器。")


async def _stream_python(body: dict, upstream_url: str, creds: dict, timeout: float = 300.0):
    """yield 上游 SSE 原文块；非 200 抛 UpstreamError(status, body)。"""
    py = _python_exe()
    ver_dir = platform_info.agent_version_dir()
    if ver_dir is None:
        raise RuntimeError("未找到 MarvisAgent 版本目录（客户端未安装或不完整）")
    ver = ver_dir.name
    req = {
        "account": {
            "openid": creds.get("openid", ""),
            "access_token": creds.get("access_token", ""),
            "device_guid": creds.get("device_guid", ""),
            "qimei36": creds.get("qimei36", ""),
            "os_version": creds.get("os_version", ""),
        },
        "conv": "conv_" + uuid.uuid4().hex, "rid": "resp_" + uuid.uuid4().hex,
        "nonce": str(uuid.uuid4()),
        "model": body.get("model", "main-auto"),
        "body": body, "url": upstream_url, "timeout": int(timeout),
        "client_version": creds.get("client_version") or _CLIENT_VERSION,
        "client_platform": "Windows",
        "client_platform_version": creds.get("client_platform_version")
        or platform_info.default_platform_version(),
        "login_type_code": _login_type_code(creds.get("login_type", "")),
        "os_version_default": platform_info.default_os_version(),
    }
    td = tempfile.mkdtemp(prefix="mva_chat_")
    try:
        req_path = os.path.join(td, "req.json")
        with open(req_path, "w", encoding="utf-8") as f:
            json.dump(req, f, ensure_ascii=False)
        proc = await asyncio.create_subprocess_exec(
            py, "-c", _WORKER_SRC, req_path, str(platform_info.client_root()), ver,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        try:
            while True:
                line = await asyncio.wait_for(proc.stdout.readline(), timeout=timeout + 60)
                if not line:
                    break
                text = line.decode("utf-8", "replace").rstrip("\n")
                if text.startswith("__ERR__"):
                    payload = json.loads(text[len("__ERR__"):])
                    raise UpstreamError(int(payload.get("status") or 502), str(payload.get("body") or ""))
                if text == "__DONE__":
                    return
                if text.startswith("__CHUNK__"):
                    yield text[len("__CHUNK__"):].replace("\\n", "\n")
            err = ""
            try:
                err = (await proc.stderr.read()).decode("utf-8", "replace")[-400:]
            except Exception:  # noqa: BLE001
                pass
            raise RuntimeError(f"worker 提前结束：{err}")
        finally:
            if proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                try:
                    await proc.wait()
                except Exception:  # noqa: BLE001
                    pass
    finally:
        try:
            import shutil
            shutil.rmtree(td, ignore_errors=True)
        except Exception:  # noqa: BLE001
            pass
