# -*- coding: utf-8 -*-
"""远程 anisette v3 协议（移植自 isideload RemoteV3AnisetteProvider）。

v2（GET / 根路径）返回共享 anisette 头，Apple 边缘识别为可疑直接 503；v3 用
专属 provisioning 数据（adi_pb）取头，Apple 认。iloader 用的就是 v3。

流程：
  1. fetch URL bag: GET gsa.apple.com/grandslam/GsService2/lookup（基础 anisette 头）
  2. provision: WebSocket wss://<server>/v3/provisioning_session，与服务器交互
     （GiveIdentifier / GiveStartProvisioningData / GiveEndProvisioningData /
     ProvisioningSuccess），中间调 Apple mid 端点，拿到 adi_pb
  3. get_headers: POST <server>/v3/get_headers {identifier, adi_pb} → 完整 anisette 头

依赖：websockets（纯 Python，pip install websockets）；requests；certifi；plistlib。
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import plistlib
import secrets
from typing import Any, Optional

import certifi
import requests

from .errors import AnisetteError

_GS_LOOKUP = "https://gsa.apple.com/grandslam/GsService2/lookup"
# GSA 登录身份必须是 Windows（见 gsa.CLIENT_INFO_WINDOWS 注释）：Apple 自
# 2026-10-12 拒 Mac+Xcode 身份（-80045）。**仅用于 GSA 登录请求**——mid
# provisioning 端点相反要 Mac 身份（见 _base_request_headers），两端点分开。
_UA = "akd/1.0 CFNetwork/808.1.4"
_TIMEOUT = 30


class _NotProvisioned(Exception):
    """服务器回 -45061「not provisioned for this server」——要求重新 provisioning。"""


def _ca_bundle() -> str:
    """certifi + 项目内嵌的 Apple 私有 CA（gsa.apple.com 证书链到 Apple Root CA）。"""
    import tempfile
    from pathlib import Path
    tmp = Path(tempfile.gettempdir()) / "apple_v3_ca_bundle.pem"
    apple_pem = Path(__file__).parent / "certs" / "apple_gsa_ca.pem"
    apple_bytes = apple_pem.read_bytes() if apple_pem.exists() else b""
    pub = Path(certifi.where()).read_bytes()
    tmp.write_bytes(pub + b"\n" + apple_bytes)
    return str(tmp)


def _state_path() -> str:
    from . import paths
    return str(paths.cache_dir() / "anisette_v3_state.plist")


def _load_state() -> dict:
    """AnisetteState: {keychain_identifier (16 bytes), adi_pb (bytes or None)}."""
    try:
        with open(_state_path(), "rb") as f:
            d = plistlib.load(f)
        ident = d.get("keychain_identifier")
        if isinstance(ident, (bytes, bytearray)) and len(ident) == 16:
            return {"keychain_identifier": bytes(ident), "adi_pb": d.get("adi_pb")}
    except Exception:
        pass
    return {"keychain_identifier": secrets.token_bytes(16), "adi_pb": None}


def _save_state(state: dict) -> None:
    try:
        os.makedirs(os.path.dirname(_state_path()), exist_ok=True)
        with open(_state_path(), "wb") as f:
            plistlib.dump(state, f)
    except Exception:
        pass


def _md_lu(ident: bytes) -> bytes:
    return hashlib.sha256(ident).digest()


def _device_id(ident: bytes) -> str:
    import uuid
    return str(uuid.UUID(bytes=ident))


def _base_headers(state: dict) -> dict:
    """provisioning 用的基础 anisette 头（无 OTP，含 MD-LU + Device-Id）。"""
    return {
        "X-Apple-I-MD-LU": _md_lu(state["keychain_identifier"]).hex(),
        "X-Mme-Device-Id": _device_id(state["keychain_identifier"]),
    }


def _base_request_headers() -> dict[str, str]:
    """isideload GrandSlam base_headers required by the URL bag/mid endpoints.

    **身份必须是 Mac**（2026-11-13 实测，`tools/` 同款探针）：Apple 对
    midStart/finishProvisioning 这两个供应端点回 -29003「environment mismatch」
    拒 Windows 身份（HTTP 401）——与 GSA 登录端点的要求正好相反（那边 2026-10-12
    起拒 Mac 报 -80045，见 gsa.CLIENT_INFO_WINDOWS）。两端点各用各的身份串，
    本地的 anisette 库（参考实现） provisioning 也一直是 Mac 身份。
    """
    from .gsa import CLIENT_INFO_MAC as _MAC_INFO
    return {
        "Content-Type": "text/x-xml-plist",
        "Accept": "text/x-xml-plist",
        "X-Mme-Client-Info": _MAC_INFO,
        "User-Agent": _UA,
        "X-Xcode-Version": "27.0 (27A5218g)",
        "X-Apple-App-Info": "com.apple.gs.xcode.auth",
    }


def _direct_session() -> "requests.Session":
    """不读代理环境变量的 requests 会话。

    requests 默认 trust_env=True，会吃 HTTP(S)_PROXY——主服务进程带着 Clash 等
    代理环境变量启动时，anisette/Apple 的 HTTPS 调用会被代理绕一道（抖动时
    22 秒一次请求、直接把 provisioning 拖到服务器超时）。anisette 链路默认
    **直连**；出口代理由 routes 层的 proxy_config_id 显式选择，不走环境变量。
    """
    s = requests.Session()
    s.trust_env = False
    return s


def _fetch_url_bag() -> dict:
    """GET GsService2/lookup，返回 URL bag dict（mid 端点都在里面）。"""
    r = _direct_session().get(_GS_LOOKUP, headers=_base_request_headers(), timeout=_TIMEOUT, verify=_ca_bundle())
    r.raise_for_status()
    d = plistlib.loads(r.content)
    urls = d.get("urls") if isinstance(d, dict) else None
    if not isinstance(urls, dict):
        raise RuntimeError("URL bag 缺 urls")
    return urls


def _plist_post(url: str, body: dict, extra_headers: dict | None = None) -> dict:
    headers = _base_request_headers()
    if extra_headers:
        headers.update(extra_headers)
    r = _direct_session().post(url, headers=headers,
                    data=plistlib.dumps(body), timeout=_TIMEOUT, verify=_ca_bundle())
    r.raise_for_status()
    d = plistlib.loads(r.content)
    # isideload GrandSlam.plist_request 只返回 Response 子字典；spim/ptm/tk
    # 都位于这里，不能从顶层 plist 直接取，否则会向 anisette server 发 null。
    response = d.get("Response") if isinstance(d, dict) else None
    if not isinstance(response, dict):
        raise RuntimeError("grandslam response 缺 Response: %s" % str(d)[:200])
    return response


def provision(state: dict, anisette_server: str) -> dict:
    """WebSocket provisioning，拿到 adi_pb。state 原地更新并持久化。

    稳定性两件事：
    1. ``proxy=None``——websockets >= 14 默认读 HTTPS_PROXY 等环境变量，主服务
       进程带着 Clash 等代理环境变量启动时，WSS 会被代理断成
       "no close frame received or sent"。anisette 走直连（TUN 透明接管也照常）。
    2. 整轮重试 3 次（瞬断/服务端抖动常见；每次重试都重新走完整 provisioning，
       因为失败时 session 已废）。
    """
    import websockets
    import asyncio

    if not anisette_server.startswith("http"):
        anisette_server = "https://" + anisette_server
    ws_url = anisette_server.rstrip("/") + "/v3/provisioning_session"
    ws_url = ws_url.replace("https://", "wss://").replace("http://", "ws://")

    urls = _fetch_url_bag()
    start_url = urls.get("midStartProvisioning")
    end_url = urls.get("midFinishProvisioning")
    if not start_url or not end_url:
        raise RuntimeError("URL bag 缺 mid 端点")

    async def _do() -> bytes:
        async with websockets.connect(ws_url, max_size=None, open_timeout=30, proxy=None) as ws:
            while True:
                msg = await ws.recv()
                data = json.loads(msg)
                kind = data.get("result")
                if kind == "GiveIdentifier":
                    ident_b64 = base64.b64encode(state["keychain_identifier"]).decode()
                    await ws.send(json.dumps({"identifier": ident_b64}))
                elif kind == "GiveStartProvisioningData":
                    resp = _plist_post(start_url, {"Header": {}, "Request": {}}, _base_headers(state))
                    spim = resp.get("spim")
                    await ws.send(json.dumps({"spim": spim}))
                elif kind == "GiveEndProvisioningData":
                    cpim = data.get("cpim")
                    resp = _plist_post(end_url, {"Header": {}, "Request": {"cpim": cpim}}, _base_headers(state))
                    await ws.send(json.dumps({"ptm": resp.get("ptm"), "tk": resp.get("tk")}))
                elif kind == "ProvisioningSuccess":
                    adi = data.get("adi_pb")
                    if not adi:
                        raise RuntimeError("ProvisioningSuccess 缺 adi_pb")
                    return base64.b64decode(adi)
                elif kind == "Timeout":
                    raise RuntimeError("anisette provisioning 超时")
                elif kind == "InvalidIdentifier":
                    raise RuntimeError("anisette provisioning：无效 identifier")
                else:
                    msg_text = data.get("message", "")
                    raise RuntimeError("anisette provisioning 失败: %s %s" % (kind, msg_text))

    adi_pb: bytes | None = None
    last_exc: Exception | None = None
    for attempt in range(3):
        try:
            adi_pb = asyncio.run(_do())
            break
        except Exception as exc:  # noqa: BLE001 — 网络/服务端瞬断统一重试
            last_exc = exc
            if "InvalidIdentifier" in str(exc) or "超时" in str(exc):
                raise  # 协议性错误重试无意义
            import time
            time.sleep(1.5 * (attempt + 1))
    if adi_pb is None:
        raise RuntimeError(
            f"anisette 服务器 WebSocket 连接失败（重试 3 次）：{last_exc}。"
            "请重试或换一个 anisette 服务器（前端登录弹框里可改，如 ani.sidestore.io 的备用源）。"
        )
    state["adi_pb"] = adi_pb
    _save_state(state)
    return state


def get_headers(anisette_server: str) -> dict:
    """v3: 取完整 anisette 头（先用本地缓存的 adi_pb，没有则先 provision）。

    get_headers 是**每次** Apple 请求（登录、物化、续签）都要过的热路径，公共
    anisette 服务器（ani.sidestore.io 等）偶发 502/503/超时是常态。单发即抛会让
    一次「初始化 Runner」直接失败——用户看到的就是那句 502 Bad Gateway。这里做
    短重试（3 次、退避），瞬断自愈；持续性故障（4xx）不重试，直接抛。

    adi_pb 是**按服务器绑定**的：服务器回 ``-45061 not provisioned for this
    server`` 是明确的「请补办」信号（缓存里的 blob 是按别的服务器 provision 的，
    原样重试必然三连败）。此时清缓存 → 重新 provision → 再试（每轮一次，不重
    三遍坏 blob），整轮最多补办 2 次。
    """
    import time

    if not anisette_server.startswith("http"):
        anisette_server = "https://" + anisette_server

    def _fetch_headers(state: dict) -> dict:
        ident_b64 = base64.b64encode(state["keychain_identifier"]).decode()
        adi_b64 = base64.b64encode(state["adi_pb"]).decode()
        url = anisette_server.rstrip("/") + "/v3/get_headers"
        last_exc: Exception | None = None
        for attempt in range(3):
            try:
                r = _direct_session().post(url,
                                  headers={"Content-Type": "application/json"},
                                  data=json.dumps({"identifier": ident_b64, "adi_pb": adi_b64}),
                                  timeout=_TIMEOUT, verify=_ca_bundle())
                # 5xx/429 是服务端瞬断（可重试）；4xx 是请求本身有问题（重试无意义）。
                if r.status_code >= 500 or r.status_code == 429:
                    raise RuntimeError("anisette get_headers HTTP %d" % r.status_code)
                r.raise_for_status()
                data = r.json()
                if "X-Apple-I-MD" not in data:
                    raise _NotProvisioned(str(data)[:200]) if "-45061" in str(data) else RuntimeError(
                        "v3 get_headers 返回无效: %s" % str(data)[:200]
                    )
                out = {k: str(v) for k, v in data.items()}
                # X-Mme-Device-Id 和 X-Apple-I-MD-LU 必须由本地 keychain_identifier 派生
                # （isideload AnisetteData 用的就是 state.get_device_id() / get_md_lu()，不取 server
                # 的值）。setdefault 在 server 也返回这俩时会用错值，导致 Apple -80009 MID is invalid。
                out["X-Apple-I-MD-LU"] = _md_lu(state["keychain_identifier"]).hex()
                out["X-Mme-Device-Id"] = _device_id(state["keychain_identifier"])
                return out
            except _NotProvisioned:
                raise  # 补办信号：外层处理，这里不重试
            except requests.HTTPError as exc:
                # 4xx（非 429）是请求本身的问题，重试无意义——直接抛。
                status = getattr(getattr(exc, "response", None), "status_code", 0)
                if 400 <= status < 500 and status != 429:
                    raise AnisetteError(
                        "anisette 服务器拒绝请求（HTTP %d）：%s" % (status, exc)
                    ) from exc
                last_exc = exc
                if attempt < 2:
                    time.sleep(1.5 * (attempt + 1))
            except Exception as exc:  # noqa: BLE001 — 网络/5xx 统一重试
                last_exc = exc
                if attempt < 2:
                    time.sleep(1.5 * (attempt + 1))
        raise AnisetteError(
            "anisette 服务器取头失败（重试 3 次）：%s。可稍后重试，或换一个 anisette "
            "服务器（登录弹框里可改，如 ani.sidestore.io 的备用源）。" % last_exc
        )

    state = _load_state()
    # 整轮：取头 →（-45061）补办 → 再取头，最多补办 2 次（正常一轮就好）。
    for reprovision in range(3):
        if not state.get("adi_pb"):
            state = provision(state, anisette_server)
        try:
            return _fetch_headers(state)
        except _NotProvisioned as exc:
            if reprovision == 2:
                raise AnisetteError(
                    "anisette 服务器要求补办 provisioning（-45061）但补办 %d 次仍被拒：%s。"
                    % (reprovision + 1, exc)
                ) from exc
            state["adi_pb"] = None  # 清掉这份按别的服务器 provision 的 blob
            state = provision(state, anisette_server)
