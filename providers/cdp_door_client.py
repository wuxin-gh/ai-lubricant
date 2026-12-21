"""跨进程浏览器门（调用侧）：宿主进程本地调，其余进程转发到 MCP runtime。

拆分部署下真实 CDP 连接只活在 MCP runtime 进程；gateway/scheduler/main 里的
SiteServer 读到的是自己那份空 driver —— list_clients 恒报全部离线、run_js 取不到
常驻 tab（静默返回 None）。渠道代码因此永远走不到浏览器，表现为「前端改了 CDP
绑定 / 调度方式却不生效」「验证码永远回落本地求解器」。

这里把门统一成双模，调用契约不变：
- 宿主进程（registry 里有 cdp-bridge 插件）→ 直接调 SiteServer，零额外开销；
- 其他进程 → POST /mcp/admin/cdp/rpc，由 MCP runtime 用同一份 driver 执行。

错误分类是刻意保留的语义（调用方据此决定要不要回落本地求解器）：
- NoCdpBrowserError：授权范围内没有在线浏览器 → 可回落；
- CdpDoorError(code=exec_failed)：有浏览器但执行失败 → 不回落，照实上抛；
- CdpDoorError(code=unavailable)：MCP runtime 连不上 / 未配置地址。
"""
from __future__ import annotations

import os


class CdpDoorError(RuntimeError):
    """浏览器门调用失败。code 区分 no_available_browser / exec_failed / unavailable。"""

    def __init__(self, message: str, *, code: str = "exec_failed") -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class NoCdpBrowserError(CdpDoorError):
    """授权范围内没有在线 CDP 浏览器（允许调用方回落本地路径）。"""

    def __init__(self, message: str = "没有在线的 CDP 浏览器") -> None:
        super().__init__(message, code="no_available_browser")


def _timeout_s() -> float:
    try:
        return max(1.0, float(os.environ.get("CDP_DOOR_TIMEOUT", "30") or 30))
    except (TypeError, ValueError):
        return 30.0


async def call(owner_user_id: str, verb: str, **args):
    """执行一次浏览器门动作，返回该动作的结果（list_tabs 归一成 set）。

    verb 与 SiteServer 的方法名对齐：list_clients / run_js / open_tab / find_tab /
    set_default_tab / close_tab / list_tabs / default_tab / navigate / browser_batch。
    """
    from server.mcp_runtime_state import is_mcp_host, request_internal

    owner = str(owner_user_id or "")
    if is_mcp_host():
        from mcp_runtime.cdp_door_host import dispatch

        res = await dispatch(owner, verb, args)
    else:
        from service_flags import mcp_url

        base = mcp_url()
        if not base:
            raise CdpDoorError(
                "MCP runtime 不在本进程，也没有配置 MCP_RUNTIME_URL —— 浏览器门不可用",
                code="unavailable",
            )
        status, body = await request_internal(
            "POST",
            "/mcp/admin/cdp/rpc",
            json={"owner_user_id": owner, "verb": verb, "args": args},
            timeout_s=_timeout_s(),
        )
        if status != 200 or not isinstance(body, dict):
            raise CdpDoorError(
                f"MCP runtime 浏览器门不可用（HTTP {status}）", code="unavailable")
        res = body

    if not isinstance(res, dict):
        raise CdpDoorError("MCP runtime 浏览器门返回非法响应", code="unavailable")
    if res.get("ok"):
        value = res.get("result")
        if verb == "list_tabs":
            return set(value or [])
        return value

    code = str(res.get("code") or "exec_failed")
    message = str(res.get("message") or code)
    if code == "no_available_browser":
        raise NoCdpBrowserError(message)
    raise CdpDoorError(message, code=code)
