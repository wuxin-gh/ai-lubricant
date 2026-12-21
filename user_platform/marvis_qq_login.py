"""Marvis 网页登录（CDP 后台浏览器方案，QQ / 微信通用）。

⚠ **已弃用（2026-12-06）**：登录不再放在服务端/容器里做——机房出口 IP 是上游风控的
明确触发点，且无头 Chrome 在容器里重、易 OOM、OAuth code 约 5 分钟一次性，多副本还会
丢会话。现在的口径：容器只做出站与续票；登录在容器外完成（用户浏览器扫码后粘
openid:accesstoken:guid / 节点客户端导入 / 手机端登录）。见 docs/marvis-exec-plan.md §4.6。
本文件保留仅作历史参考与代码引用，不要在新流程里接它。

与客户端 `OpenQCLoginWindow` 同构：后台开一个 headless Chrome，加载授权页，
**从网络响应里抓二维码图片** 返回给前端显示；用户扫码登录后浏览器会跳向
`marvis_oauth?code=...`，在请求发出前拦下拿 code，再用 code 换凭据。

为什么这么做（不是纯 HTTP）：
  * QQ 登录的 code 只在「真实浏览器跑完登录页 JS」后回跳签发；纯 HTTP / 注入
    cookie 都拿不到（`fast_authorize` 恒空）。
  * 二维码来自网络响应：QQ 是 `ptqrshow`(PNG)，微信是 `connect/qrcode/<uuid>`(JPEG)
    ——监听网络即可拿到，无需截屏/解析 DOM。

⚠️ 重要边界（2026-11-28 实测）：网页扫码票（QQ/微信）**只能用于账号登录/续票，
不能直接聊天**——聊天接口对网页票返回 403/4100404（风控层），即使换成真 uskey +
真 qimei36 且 guid 完全一致也一样。聊天必须用客户端原生会话的票。

对外 API（给渠道 step-auth 用）：
    sess = MarvisLoginSession(platform="QC")   # 或 "WX"
    sess.start()                     # 起浏览器、打开授权页
    step = sess.poll()               # {status, qr_png_b64?, message?}
        status: "waiting" / "scanned" / "authorized" / "error"
    sess.close()

依赖：本机 Chrome + 标准库（内置最小 CDP 客户端，不依赖第三方）。
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import random
import shutil
import socket
import struct
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request

API_BASE = "https://yybadaccess.3g.qq.com"
OAUTH_PATH = "/marvis_client_login/marvis_oauth"
CHECK_LOGIN_PATH = "/marvis_client/marvis_check_login"
REFRESH_KEY = "fpzkeTlcGLVP37qiOWd29MyaOqaJYxMi"   # businessId=marvis_client 的签名密钥
QQ_CLIENT_ID = "1903794758"
WX_APPID = "wxb650708317d56f88"
DEFAULT_CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"


# ---------------------------------------------------------------- 最小 CDP 客户端

class _WS:
    def __init__(self, url: str, timeout: float = 30):
        u = urllib.parse.urlparse(url)
        self.sock = socket.create_connection((u.hostname, u.port or 80), timeout=timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        path = u.path + ("?" + u.query if u.query else "")
        req = (f"GET {path} HTTP/1.1\r\nHost: {u.hostname}:{u.port}\r\n"
               f"Upgrade: websocket\r\nConnection: Upgrade\r\n"
               f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n")
        self.sock.sendall(req.encode())
        resp = b""
        while b"\r\n\r\n" not in resp:
            resp += self.sock.recv(4096)
        if b"101" not in resp.split(b"\r\n")[0]:
            raise RuntimeError(f"WS 握手失败：{resp[:120]!r}")
        self.buf = resp.split(b"\r\n\r\n", 1)[1]

    def _read_exact(self, n: int) -> bytes:
        while len(self.buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise ConnectionError("ws closed")
            self.buf += chunk
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def send(self, payload: str) -> None:
        data = payload.encode()
        mask = os.urandom(4)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
        n = len(data)
        if n < 126:
            hdr = bytes([0x81, 0x80 | n])
        elif n < 65536:
            hdr = bytes([0x81, 0x80 | 126]) + struct.pack(">H", n)
        else:
            hdr = bytes([0x81, 0x80 | 127]) + struct.pack(">Q", n)
        self.sock.sendall(hdr + mask + masked)

    def recv(self) -> str:
        while True:
            b1, b2 = self._read_exact(2)
            opcode = b1 & 0x0F
            ln = b2 & 0x7F
            if ln == 126:
                ln = struct.unpack(">H", self._read_exact(2))[0]
            elif ln == 127:
                ln = struct.unpack(">Q", self._read_exact(8))[0]
            payload = self._read_exact(ln)
            if opcode == 0x8:
                raise ConnectionError("ws close")
            if opcode == 0x9:
                self.sock.sendall(bytes([0x8A, 0x80]) + os.urandom(4))
                continue
            if opcode == 0xA:
                continue
            return payload.decode("utf-8", "replace")


class _CDP:
    def __init__(self, ws_url: str):
        self.ws = _WS(ws_url)
        self.id = 0
        self.events: list[dict] = []

    def call(self, method: str, params: dict | None = None, timeout: float = 30) -> dict:
        self.id += 1
        mid = self.id
        self.ws.send(json.dumps({"id": mid, "method": method, "params": params or {}}))
        end = time.time() + timeout
        while time.time() < end:
            msg = json.loads(self.ws.recv())
            if msg.get("id") == mid:
                if "error" in msg:
                    raise RuntimeError(f"{method}: {msg['error']}")
                return msg.get("result", {})
            self.events.append(msg)
        raise TimeoutError(method)

    def drain(self, seconds: float) -> list[dict]:
        out, self.events = list(self.events), []
        end = time.time() + seconds
        self.ws.sock.settimeout(0.4)
        try:
            while time.time() < end:
                try:
                    msg = json.loads(self.ws.recv())
                except socket.timeout:
                    continue
                except ConnectionError:
                    break
                out.append(msg)
        finally:
            self.ws.sock.settimeout(30)
        return out


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401
        return None


_NO_REDIRECT = urllib.request.build_opener(_NoRedirect())


# ---------------------------------------------------------------- check_login 激活

def check_login(acct: dict) -> dict:
    """用网页登录凭据调 marvis_check_login，返回激活后的新凭据（空 dict=未成功）。

    与客户端 uGe.featchCheckLoginApi 一致：POST /marvis_client/marvis_check_login，
    签名 md5(body+timestamp+accessKey+nonce)，body {userInfo:{openId,refreshToken,
    accessToken,loginType}}；响应 user_info.{access_token,refresh_token,open_id,
    login_type,expires_in}。
    """
    body = json.dumps({"userInfo": {
        "openId": acct.get("openid", ""),
        "refreshToken": acct.get("refresh_token", ""),
        "accessToken": acct.get("access_token", ""),
        "loginType": acct.get("login_type", "QC"),
    }}, separators=(",", ":")).encode("utf-8")
    ts = str(int(time.time() * 1000))
    nonce = str(int(random.random() * 10000))
    sig = hashlib.md5(body + ts.encode() + REFRESH_KEY.encode() + nonce.encode()).hexdigest()
    req = urllib.request.Request(
        API_BASE + CHECK_LOGIN_PATH, data=body, method="POST",
        headers={"content-type": "application/json",
                 "Ual-Access-Businessid": "marvis_client",
                 "Ual-Access-Timestamp": ts,
                 "Ual-Access-Nonce": nonce,
                 "Ual-Access-Signature": sig})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            data = json.loads(r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        data = {"code": None, "msg": f"HTTP {e.code}: {e.read().decode('utf-8', 'replace')[:120]}"}
    if not isinstance(data, dict) or data.get("code") != 0:
        return {}
    ui = data.get("user_info") or {}
    out: dict = {}
    if ui.get("access_token"):
        out["access_token"] = str(ui["access_token"])
    if ui.get("refresh_token"):
        out["refresh_token"] = str(ui["refresh_token"])
    if ui.get("open_id"):
        out["openid"] = str(ui["open_id"])
    if ui.get("login_type"):
        out["login_type"] = str(ui["login_type"])
    if ui.get("expires_in") is not None:
        out["expires_in"] = str(ui["expires_in"])
    return out


# ---------------------------------------------------------------- 会话

class MarvisLoginSession:
    """Marvis 网页登录会话（QQ / 微信通用）。

    platform: "QC"（QQ，默认）| "WX"（微信）。
    两者都走「浏览器打开授权页 → 抓二维码 → 扫码 → 拦回跳拿 code → marvis_oauth 换票」，
    区别只在 authUrl 构造与换票 login_type。
    """

    def __init__(self, platform: str = "QC", chrome_bin: str | None = None,
                 headless: bool = True):
        self.platform = (platform or "QC").upper()
        self.chrome_bin = chrome_bin or os.environ.get("MARVIS_CHROME", DEFAULT_CHROME)
        self.headless = headless
        self._proc: subprocess.Popen | None = None
        self._cdp: _CDP | None = None
        self._port = 0
        self._profile = ""
        self._state = ""
        self._auth_url = ""
        self._qr_png: bytes = b""
        self._qr_fp = ""          # 当前二维码指纹（去重：仅变更时才刷新）
        self._code = ""
        self._scanned = False
        self._authorized = False
        self._account: dict = {}
        self._error = ""
        self._deadline = 0.0

    # ---- 生命周期
    def start(self) -> None:
        redirect = API_BASE + OAUTH_PATH + "?login_type=" + self.platform
        if self.platform == "WX":
            # 微信与客户端一致：state=guid（网页登录 guid 由调用方注入，缺省随机），
            # 走 open.weixin.qq.com qrconnect。
            self._state = str(random.random() * 100)
            self._auth_url = (
                "https://open.weixin.qq.com/connect/qrconnect"
                f"?appid={WX_APPID}"
                "&redirect_uri=" + urllib.parse.quote(redirect, safe="")
                + "&response_type=code&scope=snsapi_login,snsapi_runtime_pcsdk"
                + "&state=" + self._state)
        else:
            # QQ 与客户端一致：state=随机小数，走 graph.qq.com authorize。
            self._state = str(random.random() * 100)
            self._auth_url = (
                "https://graph.qq.com/oauth2.0/authorize?which=Login&display=pc"
                "&response_type=code&client_id=" + QQ_CLIENT_ID
                + "&redirect_uri=" + urllib.parse.quote(redirect, safe="")
                + "&state=" + self._state)
        self._launch_chrome()
        self._cdp = _CDP(self._page_ws())
        self._cdp.call("Page.enable")
        self._cdp.call("Network.enable")
        # 在请求发出前拦截 marvis_oauth，保住 code 不被浏览器消费
        self._cdp.call("Fetch.enable", {"patterns": [
            {"urlPattern": "*marvis_client_login/marvis_oauth*", "requestStage": "Request"},
        ]})
        self._cdp.call("Page.navigate", {"url": self._auth_url})
        self._deadline = time.time() + 300
        # 等首张二维码
        self._pump(until_qr=True, timeout=20)

    def close(self) -> None:
        try:
            if self._proc is not None:
                self._proc.terminate()
        except Exception:  # noqa: BLE001
            pass
        shutil.rmtree(self._profile, ignore_errors=True)

    # ---- 对外轮询
    def poll(self) -> dict:
        if self._authorized:
            return {"status": "authorized", "account": dict(self._account)}
        if self._error:
            return {"status": "error", "message": self._error}
        if time.time() > self._deadline:
            self._error = "300s 内未完成 QQ 扫码登录"
            return {"status": "error", "message": self._error}

        self._pump(until_qr=False, timeout=1.5)
        if self._authorized:
            return {"status": "authorized", "account": dict(self._account)}
        if self._error:
            return {"status": "error", "message": self._error}
        qr_b64 = base64.b64encode(self._qr_png).decode("ascii") if self._qr_png else ""
        status = "scanned" if self._scanned else "waiting"
        return {"status": status, "qr_png_b64": qr_b64}

    # ---- 内部：泵事件
    def _pump(self, until_qr: bool, timeout: float) -> None:
        end = time.time() + timeout
        while time.time() < end:
            got_qr_this_round = False
            for e in self._cdp.drain(0.4):
                meth = e.get("method", "")
                p = e.get("params", {})
                if meth == "Fetch.requestPaused":
                    rid = p.get("requestId")
                    u = (p.get("request") or {}).get("url", "")
                    if "marvis_oauth" in u and "code=" in u:
                        qs = urllib.parse.parse_qs(urllib.parse.urlparse(u).query)
                        self._code = (qs.get("code") or [""])[0]
                        if qs.get("state"):
                            self._state = qs["state"][0]
                        try:
                            self._cdp.call("Fetch.failRequest",
                                           {"requestId": rid, "errorReason": "Aborted"}, timeout=8)
                        except Exception:  # noqa: BLE001
                            pass
                        self._finish_exchange()
                        return
                    else:
                        try:
                            self._cdp.call("Fetch.continueRequest", {"requestId": rid}, timeout=8)
                        except Exception:  # noqa: BLE001
                            pass
                elif meth == "Network.responseReceived":
                    r = p.get("response", {})
                    u = r.get("url", "")
                    # QQ 二维码来自 ptqrshow；微信二维码来自 connect/qrcode/<uuid>
                    qr_hit = ("ptqrshow" in u) if self.platform != "WX" else (
                        "connect/qrcode/" in u or "/connect/l/qrconnect" in u)
                    if qr_hit:
                        self._grab_body(p.get("requestId"), u)
                elif meth == "Network.loadingFinished":
                    rid = p.get("requestId")
                    if rid in getattr(self, "_pending_qr", {}):
                        self._grab_body(rid, self._pending_qr.pop(rid))
            if until_qr and self._qr_png:
                return
        return

    def _grab_body(self, request_id: str, url: str) -> None:
        if not hasattr(self, "_pending_qr"):
            self._pending_qr = {}
        if not request_id:
            return
        try:
            body = self._cdp.call("Network.getResponseBody", {"requestId": request_id}, timeout=10)
        except Exception:  # noqa: BLE001
            # 响应体还没就绪，登记待 loadingFinished 再取
            self._pending_qr[request_id] = url
            return
        data = body.get("body", "")
        raw = base64.b64decode(data) if body.get("base64Encoded") else data.encode("latin-1")
        # QQ 二维码是 PNG；微信 connect/qrcode 是 JPEG。都接受。
        is_img = (raw[:8] == b"\x89PNG\r\n\x1a\n" or raw[:3] == b"\xff\xd8\xff"
                  or raw[:3] == b"GIF")
        if is_img and len(raw) > 200:
            import hashlib
            fp = hashlib.md5(raw).hexdigest()
            if fp != self._qr_fp:      # 仅变更才刷新（检测二维码更新）
                self._qr_fp = fp
                self._qr_png = raw

    def _finish_exchange(self) -> None:
        res_cookies: dict[str, str] = {}
        for hdr in ({"User-Agent": "Mozilla/5.0", "Ual-Access-Guid": self._state},):
            u = (API_BASE + OAUTH_PATH + "?login_type=" + self.platform
                 + "&code=" + urllib.parse.quote(self._code)
                 + "&state=" + urllib.parse.quote(self._state))
            cur, hops = u, 0
            while cur and hops < 6:
                hops += 1
                try:
                    r = _NO_REDIRECT.open(urllib.request.Request(cur, headers=hdr), timeout=25)
                    scs = r.headers.get_all("Set-Cookie") or []
                    loc = ""
                except urllib.error.HTTPError as e:
                    scs = e.headers.get_all("Set-Cookie") or []
                    loc = e.headers.get("Location") or ""
                for raw in scs:
                    head = str(raw).split(";", 1)[0].strip()
                    if "=" in head:
                        k, v = head.split("=", 1)
                        if v.strip():
                            res_cookies[k.strip().lower()] = v.strip()
                cur = loc if loc.startswith("http") else ""
        token = res_cookies.get("accesstoken") or res_cookies.get("access_token")
        if not token:
            self._error = f"换票未拿到 access_token（cookies={sorted(res_cookies)}）"
            return
        acct = {
            "openid": res_cookies.get("openid", ""),
            "access_token": token,
            "refresh_token": res_cookies.get("refreshtoken") or res_cookies.get("refresh_token", ""),
            "expires_in": res_cookies.get("expires_in", ""),
            "login_type": self.platform,
        }
        # 关键：网页登录拿到的票需经 marvis_check_login 激活/换取真正的聊天票，
        # 否则聊天接口返回 401 4100403（客户端拿到 code 后也必走这一步）。
        try:
            activated = check_login(acct)
            if activated:
                acct.update(activated)
        except Exception as exc:  # noqa: BLE001
            self._error = f"check_login 失败：{exc!r}"
            return
        self._account = acct
        self._authorized = True

    # ---- Chrome 启动
    def _launch_chrome(self) -> None:
        self._port = random.randint(20000, 40000)
        self._profile = f"/tmp/marvis_qq_chrome_{self._port}"
        shutil.rmtree(self._profile, ignore_errors=True)
        args = [self.chrome_bin, f"--remote-debugging-port={self._port}",
                f"--user-data-dir={self._profile}", "--no-first-run",
                "--no-default-browser-check"]
        if self.headless:
            args.append("--headless=new")
        args.append("about:blank")
        self._proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(80):
            time.sleep(0.25)
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{self._port}/json/version", timeout=2)
                return
            except Exception:  # noqa: BLE001
                continue
        raise RuntimeError("Chrome 未能启动")

    def _page_ws(self) -> str:
        for _ in range(40):
            try:
                ts = json.loads(urllib.request.urlopen(
                    f"http://127.0.0.1:{self._port}/json/list", timeout=5).read())
                pg = next((t for t in ts if t["type"] == "page"), None)
                if pg:
                    return pg["webSocketDebuggerUrl"]
            except Exception:  # noqa: BLE001
                pass
            time.sleep(0.25)
        raise RuntimeError("未找到 Chrome page target")

# 兼容旧名：QQLoginSession = MarvisLoginSession(platform="QC")
class QQLoginSession(MarvisLoginSession):
    def __init__(self, chrome_bin: str | None = None, headless: bool = True):
        super().__init__(platform="QC", chrome_bin=chrome_bin, headless=headless)
