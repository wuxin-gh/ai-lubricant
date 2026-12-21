"""出站请求的 attempt 级采集（供应商请求体/路径/头的兜底来源）。

为什么需要这一层：框架只在 ``providers/custom.py`` 的标准出站路径里调
``record_router_request_body/headers/path``；代码渠道（spec）自己出站，只有少数
spec 会主动调这些回调。没调的渠道在请求日志详情里「供应商请求体」整块是空的——
这正是「很多渠道请求部分没有请求体」的根因。

做法：在真正发请求的唯一收口（``ProxyManager.request``）把本次 attempt 内的出站
请求记进一个 task 级 ContextVar；构造请求日志时用它补洞（渠道自己记录的值优先，
它可能做过签名/编码等加工）。采集只发生在 ``reset_outbound_capture()`` 之后，而
那一步只由网关的渠道 attempt 循环调用，因此模型列表/签到/OAuth 等非 attempt
出站不会进日志。

安全：headers 在采集时就用 ``security.sanitize_header_value`` 脱敏；body 原样保留
（与既有 ``record_router_request_body`` 一致），最终由 payload writer 的
``_sanitize_payload`` 再遮一次凭据键。体积在快照时统一截断，避免一次 attempt
带几 MB 的出站 trace 进 ClickHouse。
"""
from __future__ import annotations

import json
import time
from contextvars import ContextVar
from typing import Any
from urllib.parse import urlparse

# 一次 attempt 最多保留多少条出站请求（足够覆盖「刷新 token → 主请求」这类链路，
# 又不会让异常渠道把日志撑爆）。
MAX_STEPS = 12
# 快照进日志时的条数 / body 体积上限。body 只为「读的人最需要的那几条」保留全文。
# 取 6 而不是 2~3：真实渠道一次 attempt 常有「授权/刷新 → 取会话 → 正文」两三步，
# 留够余量才能让正文那条落在窗口内（窗口按「最近 N 条」截取）。
SNAPSHOT_STEPS = 6
SNAPSHOT_BODY_BUDGET = 48 * 1024
# 单条 body 超过这个大小就只留截断标记（避免一条 trace 就吃掉整个预算）。
SNAPSHOT_BODY_MAX = 32 * 1024

_BODY_KEYS = ("json", "data", "params")


class _Scope:
    """一次 attempt 的采集容器。只由网关 attempt 循环创建/替换。"""

    __slots__ = ("steps", "_snapshot", "_snapshot_at")

    def __init__(self) -> None:
        self.steps = []
        # 快照缓存：日志构造点可能不止一处（finalize + 失败诊断），而 body 的
        # json 体积计算要 dumps 一遍。步数未变就复用上次结果。
        self._snapshot = None
        self._snapshot_at = -1


_scope: ContextVar = ContextVar("outbound_log_scope", default=None)


def reset_outbound_capture() -> None:
    """开始新 attempt 的采集（清掉上一 attempt 的残留）。

    与 ``reset_outbound_proxy()`` 同一生命周期、同一调用点：四个渠道重试循环
    （chat / media / tts / embedding）在每次 attempt 开头各调一次。
    """
    _scope.set(_Scope())


def clear_outbound_capture() -> None:
    """退出 attempt 范围：停止采集，避免后续非模型出站误入日志。"""
    _scope.set(None)


def _sanitize_headers(headers: Any) -> dict:
    from security import sanitize_header_value

    out: dict = {}
    for key, value in dict(headers or {}).items():
        name = str(key)
        try:
            out[name] = sanitize_header_value(name, value)
        except Exception:  # noqa: BLE001 - 日志采集绝不能影响出站
            out[name] = "***"
    return out


def _extract_body(kwargs: dict) -> Any:
    """从 aiohttp 风格 kwargs 里摘出「这次出站到底发了什么」。

    保留原始对象（dict/str/bytes 均可），归一化推迟到快照时做——只有真要写日志
    的那一次 attempt 才付这份序列化成本。
    """
    payload = {
        key: kwargs[key]
        for key in _BODY_KEYS
        if kwargs.get(key) not in (None, b"", "", [], {})
    }
    return payload or None


# 浏览器渠道（CDP）的「出站」不经过 ProxyManager：请求在用户浏览器里由页面 JS 发出。
# 只有真正发网络请求的脚本才记一条（读 localStorage / 点按钮之类的 JS 不记，否则链路
# 会被无关脚本淹没）。判据是脚本里出现 fetch / XMLHttpRequest 调用。
_BROWSER_NETWORK_MARKERS = ("fetch(", "XMLHttpRequest", "navigator.sendBeacon")


def looks_like_browser_fetch(code: Any) -> bool:
    text = str(code or "")
    return any(marker in text for marker in _BROWSER_NETWORK_MARKERS)


def begin_browser_step(code: Any, *, client_id: str = "", tab_id: str = "") -> dict | None:
    """记录一次「经浏览器发出」的请求；非网络类脚本返回 None。"""
    scope = _scope.get()
    if scope is None or len(scope.steps) >= MAX_STEPS:
        return None
    if not looks_like_browser_fetch(code):
        return None
    step = {
        "via": "browser",
        "method": "FETCH",
        "url": "browser://cdp",
        "host": ("cdp:" + client_id) if client_id else "cdp",
        "path": "browser://cdp" + (("/" + tab_id) if tab_id else ""),
        # 浏览器渠道没有 HTTP 头可记（头在页面脚本里拼），body 记脚本本身——它是
        # 唯一能说明「到底发了什么」的原文，读的人可以据此还原请求。
        "headers": {},
        "body": {"js": str(code or "")},
        "started_at": time.time(),
        "status": None,
        "duration_ms": 0,
        "error": "",
    }
    scope.steps.append(step)
    scope._snapshot = None
    return step


def record_manual_step(
    *,
    method: str,
    path: str,
    body: Any = None,
    headers: Any = None,
    host: str = "",
    status: Any = None,
    error: str = "",
) -> dict | None:
    """手工登记一次出站（给不经过 ProxyManager、也不走 run_js 的渠道用）。

    目前只有 WebSocket 型渠道需要：它们在 spec 里自己 ``aiohttp.ClientSession()``
    建连后 ``send_str``，既不过出站收口、也不走浏览器门，框架看不到「发了什么」。
    这类渠道在发用户消息处调一次本函数即可让请求日志有正文，例如
    ``outbound_log.record_manual_step(method="WS", path="/chat", body=payload)``。
    非 attempt 作用域内调用是空操作。
    """
    scope = _scope.get()
    if scope is None or len(scope.steps) >= MAX_STEPS:
        return None
    step = {
        "via": "ws",
        "method": str(method or "").upper(),
        "url": str(path or ""),
        "host": host or "",
        "path": str(path or ""),
        "headers": _sanitize_headers(headers),
        "body": body,
        "started_at": time.time(),
        "status": status,
        "duration_ms": 0,
        "error": str(error)[:500] if error else "",
    }
    scope.steps.append(step)
    scope._snapshot = None
    return step


def begin_step(method: str, url: str, headers: Any, kwargs: dict) -> dict | None:
    """记录一次出站请求的开始；返回 step，交给 :func:`finish_step` 补状态。"""
    scope = _scope.get()
    if scope is None:
        return None
    if len(scope.steps) >= MAX_STEPS:
        return None
    parsed = urlparse(str(url))
    step = {
        "method": str(method or "GET").upper(),
        "url": str(url),
        "host": parsed.hostname or "",
        "path": (parsed.path or "/") + (("?" + parsed.query) if parsed.query else ""),
        "headers": _sanitize_headers(headers),
        "body": _extract_body(kwargs),
        "started_at": time.time(),
        "status": None,
        "duration_ms": 0,
        "error": "",
    }
    scope.steps.append(step)
    scope._snapshot = None
    return step


def finish_step(step: dict | None, *, status: Any = None, error: str = "") -> None:
    """补齐一次出站请求的结果（状态码/耗时/异常）。"""
    if step is None:
        return
    step["duration_ms"] = int((time.time() - float(step.get("started_at") or time.time())) * 1000)
    if status is not None:
        try:
            step["status"] = int(status)
        except (TypeError, ValueError):
            step["status"] = None
    if error:
        step["error"] = str(error)[:500]
    scope = _scope.get()
    if scope is not None:
        scope._snapshot = None


def _normalize_body(raw: Any) -> Any:
    """把 kwargs 形态的出站 body 还原成「实际发送的内容」。

    口径与 ``BaseProvider.record_router_request_body`` 一致：
    - ``{"json": {...}}`` → 那个 dict（aiohttp 的 json= 就是它）
    - ``{"data": bytes|str}`` → 解 utf-8；能 JSON 解析就解析
    - ``{"params": {...}}`` → 查询参数对象
    - 多键 / 其它形态 → 原样保留（但 bytes 一律解码，否则进 ClickHouse 会炸）
    """
    if not isinstance(raw, dict) or not raw:
        return raw
    keys = set(raw)
    if keys == {"json"}:
        return raw["json"]
    if keys == {"data"}:
        value = raw["data"]
        if isinstance(value, (bytes, bytearray)):
            value = bytes(value).decode("utf-8", errors="replace")
        if isinstance(value, str):
            text = value.strip()
            if text[:1] in ("{", "["):
                try:
                    return json.loads(text)
                except ValueError:
                    return value
            return value
        # 流式出站（aiohttp 允许 data 传 async 可迭代/生成器）：日志里只留类型，
        # 绝不把生成器对象本身带进 payload —— 它既不可序列化，也会拖住对象生命周期。
        if not isinstance(value, (dict, list, int, float, bool)):
            return {"_streamed": type(value).__name__}
        return value
    if keys == {"params"}:
        return raw["params"]
    out = {}
    for key, value in raw.items():
        if isinstance(value, (bytes, bytearray)):
            value = bytes(value).decode("utf-8", errors="replace")
        out[key] = value
    return out


def _json_size(value: Any) -> int:
    try:
        return len(json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str))
    except (TypeError, ValueError):
        return len(repr(value))


def compact_steps(*, steps: int = SNAPSHOT_STEPS, body_budget: int = SNAPSHOT_BODY_BUDGET) -> list[dict]:
    """把采集到的出站请求压成可入日志的形状（最近的在前，body 有总量预算）。

    返回的每一项都能直接 json.dumps：``body`` 缺失时看 ``body_truncated`` 说明被截断。
    """
    scope = _scope.get()
    if scope is None or not scope.steps:
        return []
    if (
        scope._snapshot is not None
        and scope._snapshot_at == len(scope.steps)
        and steps == SNAPSHOT_STEPS
        and body_budget == SNAPSHOT_BODY_BUDGET
    ):
        return [dict(item) for item in scope._snapshot]
    picked = list(scope.steps[-max(1, steps):])
    budget = max(0, int(body_budget))
    out: list[dict] = []
    for step in reversed(picked):
        body = _normalize_body(step.get("body"))
        item = {
            "method": step.get("method") or "",
            "path": step.get("path") or "",
            "host": step.get("host") or "",
            "status": step.get("status"),
            "duration_ms": int(step.get("duration_ms") or 0),
            "request_headers": step.get("headers") or {},
            "has_body": body not in (None, "", {}, []),
        }
        if step.get("via"):
            # via=browser：这一条是「页面里发出的请求」，没有真实 HTTP 头，
            # body 记的是发出它的脚本原文。
            item["via"] = step["via"]
        if step.get("error"):
            item["error"] = step["error"]
        if item["has_body"]:
            size = _json_size(body)
            if size > SNAPSHOT_BODY_MAX or size > budget:
                item["body_truncated"] = True
                item["body_bytes"] = size
            else:
                budget -= size
                item["body"] = body
        out.append(item)
    out.reverse()
    scope._snapshot = out
    scope._snapshot_at = len(scope.steps)
    return [dict(item) for item in out]


def step_count() -> int:
    scope = _scope.get()
    return len(scope.steps) if scope is not None else 0
