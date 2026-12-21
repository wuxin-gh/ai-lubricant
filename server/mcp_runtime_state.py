"""跨进程访问 MCP 运行时：CDP 浏览器/设备在线状态 + 设备命令下发。

拆分部署后 CDP 与设备的真实连接只活在 **MCP runtime 进程**内存里。其他进程
（main 的管理接口、device_sync 子进程的对账循环）如果直接
`from mcp_builtin.xxx import get_driver()`，读的是自己进程的空 driver ——
浏览器全显离线、设备命令永远 409、对账把设备全置离线。

统一入口：
- **本进程就是 MCP 宿主**（内嵌时的 main、或 `python -m mcp_runtime` 自己）→ 本地读；
- 否则一律 HTTP 打到 MCP runtime（`mcp_url()`；内嵌场景下子进程打 main 自己的
  `/mcp/admin/runtime-state`，因为 main 内嵌时也挂了 admin 路由）。

判定用「本进程里 driver 是否真的被加载过」（`registry` 里有没有 cdp-bridge 插件），
**不能用** `service_flags.mcp_runtime_embedded()`——那是 main 视角的配置语义，
device_sync 子进程里同样返回 True，会误判成本地读空 driver。
"""
from __future__ import annotations

import asyncio
import os
from typing import Any

from loguru import logger


def _internal_token() -> str:
    return (os.environ.get("AGENT_INTERNAL_TOKEN") or "").strip()


def _is_mcp_host() -> bool:
    """本进程是否就是 MCP 宿主：registry 里已经加载了 cdp-bridge 插件。

    只有真正跑过 restore_active_plugins 的进程才会满足；子进程（device_sync、
    workflow_worker…）即便 env 说「MCP 内嵌」，它的 registry 也是空的。
    """
    try:
        from mcp_runtime.registry import registry
        return registry.get("cdp-bridge") is not None or registry.get("device-control") is not None
    except Exception:  # noqa: BLE001
        return False


async def _request(method: str, path: str, *, json: dict | None = None,
                 timeout_s: float | None = None) -> tuple[int, Any]:
    """打 MCP runtime 的内部接口。返回 (status, body)；连不上 status=0。

    ``timeout_s`` 只覆盖总超时（默认 5s）；浏览器执行这类慢动作（run_js 可能 20s）
    必须由调用方显式放大，否则会把「真在跑」误判成「runtime 挂了」。
    """
    import aiohttp
    from service_flags import mcp_url

    base = mcp_url()
    if not base:
        return 0, None
    url = f"{base.rstrip('/')}{path}"
    headers = {}
    tok = _internal_token()
    if tok:
        headers["x-internal-token"] = tok
    try:
        total = float(timeout_s) if timeout_s else 5.0
        timeout = aiohttp.ClientTimeout(total=total, sock_connect=min(3.0, total))
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.request(method, url, headers=headers, json=json) as resp:
                try:
                    body = await resp.json()
                except Exception:  # noqa: BLE001
                    body = None
                return resp.status, body
    except Exception as exc:  # noqa: BLE001
        logger.warning("[mcp-state] {} {} 失败: {}", method, path, exc)
        return 0, None


def _read_local() -> dict[str, Any]:
    cdp_contexts: list = []
    device_online_ids: list = []
    device_snapshots: list = []
    try:
        from mcp_builtin.cdp_bridge import server as cdp_server
        cdp_contexts = cdp_server.get_driver().snapshot_contexts() or []
    except Exception:  # noqa: BLE001
        cdp_contexts = []
    try:
        from mcp_builtin.device_control import driver as dc_driver
        drv = dc_driver.get_driver()
        if drv is not None:
            device_online_ids = [str(x) for x in drv.online_ids()]
            device_snapshots = drv.snapshot_devices()
    except Exception:  # noqa: BLE001
        device_online_ids = []
    return {"cdp_contexts": cdp_contexts, "device_online_ids": device_online_ids,
            "device_snapshots": device_snapshots}


async def get_runtime_state() -> dict[str, Any] | None:
    """运行时状态快照。**拿不到返回 None**（调用方保留上一轮值，不要当成「全离线」）。"""
    if _is_mcp_host():
        return _read_local()
    status, body = await _request("GET", "/mcp/admin/runtime-state")
    if status == 200 and isinstance(body, dict):
        return body
    return None


async def cdp_contexts() -> list:
    """CDP 客户端连接快照（与 TMWebDriver.snapshot_contexts 同结构）。拿不到返回 []。"""
    st = await get_runtime_state()
    return (st or {}).get("cdp_contexts") or []


async def device_online_ids() -> list[str] | None:
    """当前在线设备 id；**拿不到返回 None**（与「没设备在线」的 [] 区分）。"""
    st = await get_runtime_state()
    if st is None:
        return None
    return [str(x) for x in (st.get("device_online_ids") or [])]


async def device_snapshots() -> list[dict]:
    st = await get_runtime_state()
    return (st or {}).get("device_snapshots") or []


def device_online_ids_sync(timeout_s: float = 2.0) -> list[str] | None:
    """同步版 device_online_ids（供同步上下文如 public_view 用；短超时，失败返回 None）。

    在跑着事件循环的线程里（如 FastAPI 的 handler）不能 asyncio.run——此时若已有
    loop 则退回「本进程是宿主就读本地」，否则返回 None。
    """
    if _is_mcp_host():
        return list(_read_local().get("device_online_ids") or [])
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        pass
    else:
        return None  # 已在 loop 内：同步路径不阻塞，交由异步调用方自己处理

    async def _go() -> list[str] | None:
        return await asyncio.wait_for(device_online_ids(), timeout=timeout_s)

    try:
        return asyncio.run(_go())
    except Exception:  # noqa: BLE001
        return None


class DeviceCommandError(Exception):
    """设备命令失败。kind ∈ offline / device_error / unsupported / unavailable。"""

    def __init__(self, kind: str, detail: str = "", code: int = 0) -> None:
        super().__init__(detail or kind)
        self.kind = kind
        self.detail = detail
        self.code = code


async def device_call(device_id: str, cmd: str, args: dict | None = None,
                      timeout_ms: int | None = None) -> Any:
    """向设备下发命令并等结果（跨进程统一入口）。

    本进程是 MCP 宿主 → 直接调 driver；否则 POST 到 MCP runtime 的 /mcp/admin/device-command。
    失败抛 DeviceCommandError（offline / device_error / unsupported / unavailable）。
    """
    if _is_mcp_host():
        from mcp_builtin.device_control import driver as dc_driver
        from mcp_builtin.device_control import protocol as proto
        if cmd not in proto.COMMANDS:
            raise DeviceCommandError("unsupported", f"不支持的命令：{cmd}")
        driver = dc_driver.get_driver()
        ctx = driver.get(device_id) if driver is not None else None
        if ctx is None or ctx.closed:
            raise DeviceCommandError("offline", "设备离线，连上服务端后才能操作")
        try:
            return await ctx.call(cmd, args or {}, timeout_ms)
        except dc_driver.DeviceOffline:
            raise DeviceCommandError("offline", "设备连接已断开") from None
        except proto.DeviceError as exc:
            raise DeviceCommandError(
                "device_error", str(getattr(exc, "message", "") or ""), int(getattr(exc, "code", 0) or 0),
            ) from exc

    status, body = await _request("POST", "/mcp/admin/device-command", json={
        "device_id": device_id, "cmd": cmd, "args": args or {}, "timeout_ms": timeout_ms,
    })
    if status == 200 and isinstance(body, dict) and "data" in body:
        return body["data"]
    if status == 0 or body is None:
        raise DeviceCommandError("unavailable", "MCP runtime 不可达，无法下发设备命令")
    err = str(body.get("error") or "")
    if err in ("offline", "device_error", "unsupported"):
        raise DeviceCommandError(err, str(body.get("detail") or ""), int(body.get("code") or 0))
    raise DeviceCommandError("unavailable", str(body.get("detail") or f"HTTP {status}"))

# ── 跨进程门（通用入口）────────────────────────────────────────────────────
# 「只在 MCP 宿主进程成立」的能力（CDP 浏览器门、设备命令）统一从这里判断与转发，
# 不要在各模块里各自 import driver —— 非宿主进程读到的永远是空 driver。

def is_mcp_host() -> bool:
    """本进程是否就是 MCP 宿主（cdp-bridge / device-control 插件在本进程 registry 里）。"""
    return _is_mcp_host()


async def request_internal(method: str, path: str, *, json: dict | None = None,
                           timeout_s: float | None = None) -> tuple[int, Any]:
    """打 MCP runtime 的内部接口（自动带 x-internal-token）。

    返回 (status, body)；连不上返回 (0, None)。慢动作（浏览器 run_js）必须显式给
    timeout_s，默认 5s 会把还在执行的请求误判成失败。
    """
    return await _request(method, path, json=json, timeout_s=timeout_s)
