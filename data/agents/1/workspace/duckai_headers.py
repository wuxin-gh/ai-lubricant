"""
duck.ai /duckchat/v1/chat 四个头的来源与 Python 复现。

结论（均由浏览器实测验证，见文末注释）：

  x-fe-version      = f"{__DDG_BE_VERSION__}-{__DDG_FE_CHAT_HASH__}"
                      这两个全局量来自首页 <html> 上的
                      data-version-tag / data-version-sha 属性。纯 HTTP 可拿。
  x-fe-signals      = base64(JSON) ，明文形如
                      {"start":<epoch_ms>,"events":[],"end":<耗时ms>}
                      纯前端埋点，本地构造即可。
  x-ddg-journey-id   = 32 位随机 hex，前端 getJourneyId() 生成并在会话内复用。
                      本地 os.urandom(16).hex() 即可。
  x-vqd-hash-1      = base64(JSON)，其中 client_hashes 由一段**服务端下发的
                      混淆 JS 反爬挑战**运行后得出：
                        GET /duckchat/v1/status  (带 x-vqd-accept: 1)
                        → 响应头 x-vqd-hash-1 = base64(一段 async JS)
                        → 在浏览器里执行它，返回
                          {server_hashes, client_hashes, signals, meta}
                        → 再 base64 后作为请求头发出
                      这一项**无法纯 Python 计算**：挑战会读 navigator.userAgent、
                      创建 div/iframe 量 offsetWidth/offsetHeight/getComputedStyle、
                      用 Proxy 探测环境，并把调用栈写进 meta.stack。
                      所以下面用真实 Chromium(playwright) 执行挑战，再把结果
                      交给 requests 发正式请求。

依赖: pip install playwright requests && playwright install chromium
"""

import base64
import json
import os
import time

import requests
from playwright.sync_api import sync_playwright

BASE = "https://duck.ai"


# --------------------------------------------------------------------------
# 三个纯本地/纯 HTTP 可得的头
# --------------------------------------------------------------------------
def build_fe_signals(start_ms: int | None = None, elapsed_ms: int = 1200) -> str:
    """x-fe-signals：前端计时埋点，base64(紧凑 JSON)。"""
    payload = {
        "start": start_ms if start_ms is not None else int(time.time() * 1000),
        "events": [],
        "end": elapsed_ms,
    }
    raw = json.dumps(payload, separators=(",", ":")).encode()
    return base64.b64encode(raw).decode()


def new_journey_id() -> str:
    """x-ddg-journey-id：32 位随机 hex，一个会话固定一个。"""
    return os.urandom(16).hex()


def fe_version_from_html(html: str) -> str:
    """x-fe-version：从首页 <html data-version-tag=... data-version-sha=...> 拼出。"""
    import re

    tag = re.search(r'data-version-tag="([^"]+)"', html)
    sha = re.search(r'data-version-sha="([^"]+)"', html)
    if not (tag and sha):
        raise RuntimeError("首页里找不到 data-version-tag / data-version-sha")
    return f"{tag.group(1)}-{sha.group(1)}"


# --------------------------------------------------------------------------
# x-vqd-hash-1：必须执行服务端下发的 JS 挑战
# --------------------------------------------------------------------------
class VqdSolver:
    """开一个真实 Chromium 停在 duck.ai，用它跑挑战、要新的 vqd hash。"""

    def __init__(self, headless: bool = True):
        self._pw = sync_playwright().start()
        self._browser = self._pw.chromium.launch(headless=headless)
        self._page = self._browser.new_page()
        self._page.goto(BASE + "/", wait_until="domcontentloaded")

    @property
    def user_agent(self) -> str:
        return self._page.evaluate("navigator.userAgent")

    @property
    def fe_version(self) -> str:
        return self._page.evaluate(
            "`${document.documentElement.dataset.versionTag}`"
            "+'-'+document.documentElement.dataset.versionSha"
        )

    def cookies(self) -> dict:
        return {c["name"]: c["value"] for c in self._page.context.cookies()}

    def solve(self) -> str:
        """跑一轮 status → 挑战 → base64，返回可直接用的 x-vqd-hash-1。"""
        js = """
        async () => {
          const r = await fetch('/duckchat/v1/status', {
            headers: { 'x-vqd-accept': '1', accept: 'application/json' }
          });
          const challengeB64 = r.headers.get('x-vqd-hash-1');
          if (!challengeB64) throw new Error('status 未返回 x-vqd-hash-1');
          // 挑战体是 base64 包的一段 (async function(){...})() ，含非 ASCII 时按 UTF-8 解
          const bin = atob(challengeB64);
          const bytes = Uint8Array.from(bin, c => c.charCodeAt(0));
          const src = new TextDecoder().decode(bytes);
          const result = await eval(src);          // 页面上下文里执行，signals 才是真的
          const out = JSON.stringify(result);
          return btoa(String.fromCharCode(...new TextEncoder().encode(out)));
        }
        """
        return self._page.evaluate(js)

    def close(self):
        self._browser.close()
        self._pw.stop()


# --------------------------------------------------------------------------
# 组装并发送 /duckchat/v1/chat
# --------------------------------------------------------------------------
def chat(messages: list[dict], model: str = "gpt-5.6-luna", headless: bool = True):
    solver = VqdSolver(headless=headless)
    try:
        vqd = solver.solve()
        ua = solver.user_agent
        fe_version = solver.fe_version
        cookies = solver.cookies()
    finally:
        solver.close()

    t0 = time.time()
    headers = {
        "Content-Type": "application/json",
        "accept": "text/event-stream",
        "user-agent": ua,
        "origin": BASE,
        "referer": BASE + "/",
        "x-fe-version": fe_version,
        "x-fe-signals": build_fe_signals(int(t0 * 1000)),
        "x-vqd-hash-1": vqd,
        "x-ddg-journey-id": new_journey_id(),
    }
    body = {
        "model": model,
        "metadata": {
            "toolChoice": {
                "NewsSearch": False,
                "VideosSearch": False,
                "LocalSearch": False,
                "WeatherForecast": False,
            }
        },
        "messages": messages,
        "canUseTools": False,
        "reasoningEffort": "none",
        "canUseApproxLocation": None,
        "canDelegateImageGeneration": None,
    }

    with requests.post(
        BASE + "/duckchat/v1/chat",
        headers=headers,
        cookies=cookies,
        json=body,
        stream=True,
        timeout=120,
    ) as resp:
        print("HTTP", resp.status_code)
        # 服务端会在响应头回一枚新的 x-vqd-hash-1，供下一轮复用（省一次挑战）
        print("next x-vqd-hash-1:", (resp.headers.get("x-vqd-hash-1") or "")[:40], "...")
        if resp.status_code != 200:
            print(resp.text[:1000])
            return
        for line in resp.iter_lines(decode_unicode=True):
            if not line or not line.startswith("data: "):
                continue
            chunk = line[6:]
            if chunk == "[DONE]":
                break
            try:
                obj = json.loads(chunk)
            except json.JSONDecodeError:
                continue
            piece = obj.get("message") or obj.get("delta") or ""
            if piece:
                print(piece, end="", flush=True)
        print()


if __name__ == "__main__":
    chat([{"role": "user", "content": "1+1=?"}], headless=True)

# --------------------------------------------------------------------------
# 实测证据（本轮在用户浏览器 tab duck.ai 上跑出来的）：
#
# 1) 钩住 window.fetch 后点发送，捕到真实请求：
#    POST /duckchat/v1/chat
#    headers = {Content-Type: application/json, accept: text/event-stream,
#               x-fe-version: "serp_20260826_142506_ET-adf9f93dda09e39d239bd80088dddbcda0a2eaa5",
#               x-fe-signals: "eyJzdGFydCI6MTc4Nzk2NjQ3NDkwMiwiZXZlbnRzIjpbXSwiZW5kIjoxMDg2MjE3fQ==",
#               X-Vqd-Hash-1: "eyJzZXJ2ZXJfaGFzaGVz...",
#               x-ddg-journey-id: "9ffc093ae688b8d99ef19ca547f4aec4"}
#    x-fe-signals 解 base64 = {"start":1787966474902,"events":[],"end":1086217}
#    X-Vqd-Hash-1 解 base64 = {"server_hashes":[3个],"client_hashes":[3个],
#                              "signals":{}, "meta":{v,challenge_id,timestamp,
#                              debug,origin:"https://duck.ai",stack,duration}}
#
# 2) bundle 源码 entry.duckai.<hash>.js 里该请求的头就是：
#    "x-fe-version": `${window.__DDG_BE_VERSION__||"dev"}-${window.__DDG_FE_CHAT_HASH__||"hash"}`
#    "x-fe-signals": d
#    journey id 来自 new si("duck-chat-auth","authorize").getJourneyId()
#
# 3) 页面上取到：
#    document.documentElement data-version-tag = "serp_20260826_142506_ET"
#    document.documentElement data-version-sha = "adf9f93dda09e39d239bd80088dddbcda0a2eaa5"
#    window.__DDG_BE_VERSION__ / __DDG_FE_CHAT_HASH__ 与之逐字相等
#
# 4) GET /duckchat/v1/status (x-vqd-accept: 1) 的响应头 x-vqd-hash-1
#    解 base64 后是 "(async function(){...})()" 混淆 JS，内部可见
#    navigator.userAgent、document.createElement('div'/'iframe')、
#    offsetWidth/offsetHeight/getBoundingClientRect/getComputedStyle、
#    Proxy、以及写死的 server_hashes 字符串。
#
# 未验证：本文件未执行过（本轮 code_run 需要交互授权、被拒），
# playwright 路径属于按上述证据推导的实现，仍需在能联网的环境跑一次。
# --------------------------------------------------------------------------
