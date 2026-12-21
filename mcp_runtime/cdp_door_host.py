"""跨进程浏览器门（宿主侧）：真实 CDP 连接所在的 MCP runtime 进程执行门调用。

拆分部署（main / llm-gateway / llm-scheduler / mcp-runtime）下，CDP 连接只活在
MCP runtime 进程的 driver 里。别的进程 import SiteServer 读到的是自己那份空 driver：
list_clients 恒报全部离线、run_js 取不到常驻 tab（静默返回 None）。渠道代码于是永远
走不到浏览器，表现为「前端改了 CDP 绑定/调度方式却不生效」「验证码永远回落本地求解器」。

本模块是这条门路的宿主侧入口（POST /mcp/admin/cdp/rpc），由本进程的 driver 判定在线、
托管 tab、执行 JS。分工刻意如此：

- 调用方（渠道/账号）给**业务约束**：owner、允许的 client 池、优先钉位（账号绑定）；
- 本进程给**连接真相**：哪台真的在线、tab 在不在、JS 能不能跑。

选路不跨进程重复实现：调用方手工指定 client_id 时按它执行；没指定就按 allow/prefer
在这里选一台在线的。
"""
from __future__ import annotations

from loguru import logger

NO_BROWSER = "no_available_browser"
EXEC_FAILED = "exec_failed"
BAD_REQUEST = "bad_request"

# 这些动作必须落到一台具体浏览器上
_NEEDS_CLIENT = {
    "run_js", "open_tab", "find_tab", "set_default_tab", "close_tab",
    "navigate", "list_tabs", "default_tab", "browser_batch",
    "capture_start", "wait_capture", "capture_stop",
}


def verify_internal_token(headers) -> None:
    """校验进程间调用的内部 token（与 /mcp/admin/runtime-state 同口径）。

    未配置 AGENT_INTERNAL_TOKEN 时放行（内网/单机场景由网络边界兜底，与既有端点一致）。
    """
    import os

    expected = (os.environ.get("AGENT_INTERNAL_TOKEN") or "").strip()
    if not expected:
        return
    got = str(headers.get("x-internal-token") or "").strip()
    if got != expected:
        raise PermissionError("invalid internal token")


def _ok(result=None, **extra) -> dict:
    out = {"ok": True, "result": result}
    out.update(extra)
    return out


def _fail(code: str, message: str) -> dict:
    return {"ok": False, "code": code, "message": message}


async def _pick(owner_user_id: str, allowed, prefer: str) -> str:
    """在 owner 授权集内选一台在线浏览器；prefer（账号绑定）优先，不在线则回落。"""
    from mcp_builtin.site_server import SiteServer

    clients = await SiteServer.list_clients(owner_user_id or "")
    online = [str(c.get("client_id")) for c in (clients or []) if c.get("connected")]
    allow = [str(c) for c in (allowed or []) if str(c)]
    if allow:
        online = [c for c in online if c in allow]
    preferred = str(prefer or "")
    if preferred and preferred in online:
        return preferred
    return online[0] if online else ""


async def _browser_batch(raw: dict) -> str:
    """带 ContextVar token 调 cdp-bridge 的 browser_batch（cookie 收割等）。"""
    from mcp_builtin.cdp_bridge import server as cdp_server

    cid = str(raw.get("client_id") or "")
    tok = cdp_server.current_token.set(cid)
    try:
        return await cdp_server.browser_batch(
            commands=raw.get("commands") or [], tab_id=str(raw.get("tab_id") or ""))
    finally:
        cdp_server.current_token.reset(tok)


async def dispatch(owner_user_id: str, verb: str, args: dict | None = None) -> dict:
    """执行一次门调用。永远返回 ok 结构，失败用 code 区分语义。"""
    args = dict(args or {})
    from mcp_builtin.site_server import SiteServer

    if verb == "list_clients":
        return _ok(await SiteServer.list_clients(owner_user_id or ""))

    if verb not in _NEEDS_CLIENT:
        return _fail(BAD_REQUEST, f"未知的浏览器门动作: {verb}")

    cid = str(args.get("client_id") or "")
    if not cid:
        cid = await _pick(owner_user_id, args.get("allowed_client_ids"),
                          str(args.get("prefer_client_id") or ""))
    if not cid:
        return _fail(NO_BROWSER, "授权范围内没有在线的 CDP 浏览器")

    try:
        if verb == "run_js":
            value = await SiteServer.run_js(
                cid, str(args.get("code") or ""), tab_id=str(args.get("tab_id") or ""))
            return _ok(value, client_id=cid)
        if verb == "default_tab":
            return _ok(await SiteServer.default_tab(cid), client_id=cid)
        if verb == "list_tabs":
            tabs = await SiteServer.list_tabs(cid)
            return _ok(sorted(tabs), client_id=cid)
        if verb == "find_tab":
            return _ok(await SiteServer.find_tab(cid, str(args.get("url_contains") or "")),
                       client_id=cid)
        if verb == "open_tab":
            return _ok(await SiteServer.open_tab(cid, str(args.get("url") or ""),
                                                 active=bool(args.get("active"))),
                       client_id=cid)
        if verb == "set_default_tab":
            await SiteServer.set_default_tab(cid, str(args.get("session_key") or ""))
            return _ok(None, client_id=cid)
        if verb == "close_tab":
            await SiteServer.close_tab(cid, str(args.get("tab_id") or ""))
            return _ok(None, client_id=cid)
        if verb == "navigate":
            await SiteServer.navigate(cid, str(args.get("url") or ""),
                                      tab_id=str(args.get("tab_id") or ""))
            return _ok(None, client_id=cid)
        if verb == "browser_batch":
            return _ok(await _browser_batch({**args, "client_id": cid}), client_id=cid)
        if verb == "capture_start":
            return _ok(await SiteServer.capture_start(cid, str(args.get("url_pattern") or "")),
                       client_id=cid)
        if verb == "wait_capture":
            return _ok(await SiteServer.wait_capture(
                cid, str(args.get("capture_id") or ""),
                timeout=float(args.get("timeout") or 30)), client_id=cid)
        if verb == "capture_stop":
            await SiteServer.capture_stop(cid, str(args.get("capture_id") or ""))
            return _ok(None, client_id=cid)
    except Exception as exc:  # noqa: BLE001 - 单台失败就是 exec_failed，由调用方决定是否换台
        logger.warning(f"[cdp-door-host] {verb} 失败 client={cid}: {type(exc).__name__}: {exc}")
        return _fail(EXEC_FAILED, f"{type(exc).__name__}: {exc}")

    return _fail(BAD_REQUEST, f"未知的浏览器门动作: {verb}")
