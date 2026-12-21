"""DeviceClient——device-control 协议的 pytest 同步门面。

脚本只见这一层。底层 ``DeviceTransport`` 鸭子协议两种实现：

* :class:`HttpTransport` —— 子进程模式默认，POST 方法面 ``device.command``
* :class:`InProcessTransport` —— ``--in-process`` 调试模式，直调进程内 driver

词汇表来源：``mcp_builtin/device_control/protocol.py`` 的 ``COMMANDS``（单一来源）。
便捷方法只是词汇表的同步包装 + 语义定位（读树→匹配→坐标），设备端串行锁
（spec §5）保证交互安全，本层不再加锁。
"""
from __future__ import annotations

import base64
import json as _json
import os as _os
import time as _time
import urllib.request as _urlreq
from typing import Any, Optional, Protocol

__all__ = [
    "DeviceTransport",
    "HttpTransport",
    "InProcessTransport",
    "DeviceClient",
    "Node",
    "ScreenState",
    "register_device",
    "current_device",
    "resolve_device_id",
]

# 与 mcp_builtin/device_control/protocol.COMMANDS 同步（子进程不 import 平台包，
# 这里是快照副本；protocol.py 变更时同步）。
COMMANDS: tuple[str, ...] = (
    "get_screen_state", "tap", "long_press", "double_tap", "swipe", "scroll",
    "scroll_to_node", "type_text", "set_text", "press_key", "dismiss_keyboard",
    "press_back", "press_home", "press_recents", "open_app", "list_apps",
    "get_foreground_app", "open_url", "install_apk", "install_status",
    "uninstall_app", "shell", "set_device_setting", "grant_permission",
    "push_file", "screen_record_start", "screen_record_stop", "screen_record_status",
)


class DeviceTransport(Protocol):
    """鸭子协议：把 (device_id, cmd, args, timeout_ms) 变成设备返回 data。"""

    def call(self, device_id: str, cmd: str, args: dict,
             timeout_ms: int) -> Any: ...


class DeviceCommandError(RuntimeError):
    """设备命令失败（HTTP 层错误信封 / 协议 DeviceError code）。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"[{code}] {message}")
        self.code = code


class HttpTransport:
    """经方法面 ``device.command`` 调用（子进程默认通道）。

    ``device.command`` 是写面：params 里必须带 ``api_key_id``（平台密钥）——
    这里从 runner 注入的 ``TESTING_API_KEY_ID`` 读，Authorization 头照旧带上
    （方法面未来接 header 鉴权时兼容）。
    """

    def __init__(self, base_url: str, api_key: str = "",
                 api_key_id: Optional[str] = None, project_id: Optional[str] = None) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.api_key_id = api_key_id or _os.environ.get("TESTING_API_KEY_ID", "").strip()
        self.project_id = project_id or _os.environ.get("TESTING_PROJECT_ID", "").strip()

    def call(self, device_id: str, cmd: str, args: dict, timeout_ms: int) -> Any:
        params: dict[str, Any] = {
            "device_id": device_id, "cmd": cmd,
            "args": args or {}, "timeout_ms": timeout_ms,
        }
        if self.api_key_id:
            params["api_key_id"] = int(self.api_key_id)
        if self.project_id:
            params["project_id"] = self.project_id
        body = _json.dumps({"params": params}).encode("utf-8")
        req = _urlreq.Request(
            f"{self.base_url}/api/v1/testing/methods/device.command",
            data=body, method="POST",
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.api_key}",
            },
        )
        try:
            with _urlreq.urlopen(req, timeout=max(timeout_ms / 1000 + 10, 30)) as resp:
                payload = _json.loads(resp.read().decode("utf-8"))
        except _urlreq.HTTPError as exc:
            try:
                detail = _json.loads(exc.read().decode("utf-8"))
                detail_msg = detail.get("detail")
                if isinstance(detail_msg, dict):
                    raise DeviceCommandError(
                        str(detail_msg.get("code", "http_error")),
                        str(detail_msg.get("message", exc.reason)),
                    ) from exc
                raise DeviceCommandError("http_error", str(detail_msg or exc.reason)) from exc
            except DeviceCommandError:
                raise
            except Exception:
                raise DeviceCommandError("http_error", f"HTTP {exc.code}") from exc
        result = payload.get("result") or {}
        return result.get("data")


class InProcessTransport:
    """进程内直调 device-control driver（``--in-process`` 调试模式）。

    server 事件循环跑在别的线程时用 ``run_coroutine_threadsafe`` 桥接；同线程
    asyncio 环境下退化为 ``loop.run_until_complete``。
    """

    def __init__(self) -> None:
        self._loop = None
        self._driver = None

    def _ensure(self) -> tuple[Any, Any]:
        if self._driver is None:
            import asyncio as _aio

            from mcp_builtin.device_control import driver as dc_driver

            self._driver = dc_driver.get_driver()
            if self._driver is None:
                raise DeviceCommandError("not_ready", "device-control 驱动未初始化")
            try:
                self._loop = _aio.get_running_loop()
            except RuntimeError:
                self._loop = None
        return self._driver, self._loop

    def call(self, device_id: str, cmd: str, args: dict, timeout_ms: int) -> Any:
        import asyncio as _aio

        drv, loop = self._ensure()
        coro = drv.call(device_id, cmd, args, timeout_ms)
        if loop is not None and loop.is_running():
            import concurrent.futures as _fut

            future = _aio.run_coroutine_threadsafe(coro, loop)
            return future.result(timeout=max(timeout_ms / 1000 + 10, 30))
        return loop.run_until_complete(coro) if loop else _aio.run(coro)


class Node:
    """a11y 树节点（TSV 行解析结果）。"""

    __slots__ = ("node_id", "cls", "text", "desc", "res_id", "bounds", "flags")

    def __init__(self, node_id: str, cls: str, text: str, desc: str,
                 res_id: str, bounds: tuple[int, int, int, int], flags: str) -> None:
        self.node_id = node_id
        self.cls = cls
        self.text = text
        self.desc = desc
        self.res_id = res_id
        self.bounds = bounds
        self.flags = flags

    @property
    def center(self) -> tuple[int, int]:
        left, top, right, bottom = self.bounds
        return ((left + right) // 2, (top + bottom) // 2)

    @property
    def clickable(self) -> bool:
        return "clk" in self.flags

    def __repr__(self) -> str:  # pragma: no cover - 调试便利
        return f"<Node {self.node_id} text={self.text!r} res_id={self.res_id!r}>"


class ScreenState:
    """get_screen_state 的解析结果。"""

    def __init__(self, screen: dict, tree_text: str, screenshot_b64: Optional[str],
                 raw: dict) -> None:
        self.screen = screen  # {w,h,density,orientation}
        self.tree_text = tree_text
        self.screenshot_b64 = screenshot_b64
        self.raw = raw
        self.nodes: list[Node] = _parse_tsv(tree_text)

    def width(self) -> int:
        return int(self.screen.get("w") or 0)

    def height(self) -> int:
        return int(self.screen.get("h") or 0)

    def app(self) -> str:
        """前台包名（tree_text 第 5 行 app:<package>）。"""
        for line in self.tree_text.splitlines()[:6]:
            if line.startswith("app:"):
                return line[4:].split(" ", 1)[0].strip()
        return ""

    def find(self, *, text: Optional[str] = None, res_id: Optional[str] = None,
             desc: Optional[str] = None, contains: bool = False) -> Optional[Node]:
        """按条件找第一个节点；text/desc/res_id 可组合（AND）。"""
        for node in self.nodes:
            if text is not None:
                hay = node.text
                hit = (text in hay) if contains else (hay == text)
                if not hit:
                    continue
            if desc is not None:
                hay = node.desc
                hit = (desc in hay) if contains else (hay == desc)
                if not hit:
                    continue
            if res_id is not None and node.res_id != res_id:
                continue
            return node
        return None

    def find_all(self, *, text: Optional[str] = None, res_id: Optional[str] = None,
                 desc: Optional[str] = None, contains: bool = False) -> list[Node]:
        """同 find，返回全部命中。"""
        out: list[Node] = []
        for node in self.nodes:
            if text is not None:
                hay = node.text
                hit = (text in hay) if contains else (hay == text)
                if not hit:
                    continue
            if desc is not None:
                hay = node.desc
                hit = (desc in hay) if contains else (hay == desc)
                if not hit:
                    continue
            if res_id is not None and node.res_id != res_id:
                continue
            out.append(node)
        return out

    def visible_nodes(self) -> list[Node]:
        """屏上节点（offscreen 标记的排除）。"""
        return [n for n in self.nodes if "off" not in n.flags]


def _parse_tsv(tree_text: str) -> list[Node]:
    """解析 CompactTreeFormatter 的 TSV 行（header: node_id\\tclass\\ttext\\tdesc\\tres_id\\tbounds\\tflags）。"""
    nodes: list[Node] = []
    in_rows = False
    for line in tree_text.splitlines():
        if line.startswith("node_id\t"):
            in_rows = True
            continue
        if not in_rows:
            continue
        if line.startswith("hierarchy:") or not line.strip():
            break
        parts = line.split("\t")
        if len(parts) < 7:
            continue
        node_id, cls, text, desc, res_id, bounds_s, flags = parts[:7]
        try:
            l, t, r, b = (int(v) for v in bounds_s.split(","))
        except ValueError:
            continue
        nodes.append(Node(node_id, cls, text, desc, res_id, (l, t, r, b), flags))
    return nodes


def resolve_device_id(explicit: Optional[str] = None) -> str:
    """device_id 解析：显式 > env ``TESTING_DEVICE_ID`` > 唯一在线设备。

    与引擎 ``device_control_tool`` 的解析口径一致；多台在线且无显式值时报错。
    """
    if explicit:
        return str(explicit)
    env = _os.environ.get("TESTING_DEVICE_ID", "").strip()
    if env:
        return env
    online = _list_online_ids()
    if not online:
        raise DeviceCommandError("not_ready", "没有已连接的设备——先在设备页把真机连上服务端")
    if len(online) > 1:
        raise DeviceCommandError(
            "bad_args", f"多台设备在线 {online}——请设置 TESTING_DEVICE_ID 或显式指定"
        )
    return online[0]


def _list_online_ids() -> list[str]:
    """在线设备列表：优先进程内 driver（in-process），否则方法面 device.online。"""
    try:
        from mcp_builtin.device_control import driver as dc_driver

        drv = dc_driver.get_driver()
        if drv is not None:
            return drv.online_ids()
    except Exception:
        pass
    base = _os.environ.get("TESTING_BASE_URL", "").strip()
    key = _os.environ.get("TESTING_API_KEY", "").strip()
    if not base:
        return []
    try:
        req = _urlreq.Request(
            f"{base.rstrip('/')}/api/v1/testing/methods/device.list",
            data=_json.dumps({"params": {}}).encode("utf-8"), method="POST",
            headers={"Content-Type": "application/json",
                     "Authorization": f"Bearer {key}"},
        )
        with _urlreq.urlopen(req, timeout=15) as resp:
            payload = _json.loads(resp.read().decode("utf-8"))
        devices = (payload.get("result") or {}).get("devices") or []
        return [d["device_id"] for d in devices if d.get("online") and d.get("device_id")]
    except Exception:
        return []


class DeviceClient:
    """脚本视角的设备客户端：28 命令便捷方法 + 语义定位 + 自动留证。"""

    def __init__(self, transport: DeviceTransport, device_id: Optional[str] = None) -> None:
        self.transport = transport
        self.device_id = resolve_device_id(device_id)

    # ── 原样透传 ────────────────────────────────────────────────
    def call(self, cmd: str, args: Optional[dict] = None,
             timeout_ms: int = 15000) -> Any:
        if cmd not in COMMANDS:
            raise DeviceCommandError("bad_args",
                                     f"未知命令 {cmd!r}（词汇表见 protocol.COMMANDS）")
        return self.transport.call(self.device_id, cmd, args or {}, timeout_ms)

    # ── 便捷方法（词汇表的同步包装）──────────────────────────────
    def tap(self, *, node: Optional[Node] = None, text: Optional[str] = None,
            res_id: Optional[str] = None, x: Optional[int] = None,
            y: Optional[int] = None, timeout_ms: int = 15000) -> None:
        """点击。定位优先级：node > text/res_id（读树解析）> 裸坐标。"""
        if node is not None:
            self.call("tap", {"node_id": node.node_id}, timeout_ms)
            return
        if text is not None or res_id is not None:
            hit = self.require_node(text=text, res_id=res_id, action="tap")
            self.call("tap", {"node_id": hit.node_id}, timeout_ms)
            return
        if x is None or y is None:
            raise DeviceCommandError("bad_args", "tap 需要 node/text/res_id 或 x+y 坐标")
        self.call("tap", {"x": x, "y": y}, timeout_ms)

    def long_press(self, *, node: Optional[Node] = None, text: Optional[str] = None,
                   x: Optional[int] = None, y: Optional[int] = None,
                   duration_ms: int = 500, timeout_ms: int = 15000) -> None:
        if node is not None or text is not None:
            hit = node or self.require_node(text=text, action="long_press")
            self.call("long_press", {"node_id": hit.node_id}, timeout_ms)
            return
        if x is None or y is None:
            raise DeviceCommandError("bad_args", "long_press 需要 node/text 或 x+y")
        self.call("long_press", {"x": x, "y": y, "duration_ms": duration_ms}, timeout_ms)

    def double_tap(self, *, node: Optional[Node] = None, text: Optional[str] = None,
                   x: Optional[int] = None, y: Optional[int] = None,
                   timeout_ms: int = 15000) -> None:
        if node is not None or text is not None:
            hit = node or self.require_node(text=text, action="double_tap")
            self.call("double_tap", {"node_id": hit.node_id}, timeout_ms)
            return
        if x is None or y is None:
            raise DeviceCommandError("bad_args", "double_tap 需要 node/text 或 x+y")
        self.call("double_tap", {"x": x, "y": y}, timeout_ms)

    def swipe(self, x1: int, y1: int, x2: int, y2: int,
              duration_ms: int = 300, timeout_ms: int = 15000) -> None:
        self.call("swipe", {"x1": x1, "y1": y1, "x2": x2, "y2": y2,
                            "duration_ms": duration_ms}, timeout_ms)

    def scroll(self, direction: str = "down", timeout_ms: int = 15000) -> None:
        self.call("scroll", {"direction": direction}, timeout_ms)

    def scroll_to_node(self, node: Node, timeout_ms: int = 20000) -> None:
        self.call("scroll_to_node", {"node_id": node.node_id}, timeout_ms)

    def type_text(self, text: str, timeout_ms: int = 15000) -> None:
        self.call("type_text", {"text": text}, timeout_ms)

    def set_text(self, node: Node, text: str, timeout_ms: int = 15000) -> None:
        self.call("set_text", {"node_id": node.node_id, "text": text}, timeout_ms)

    def press_key(self, key: str, timeout_ms: int = 15000) -> None:
        self.call("press_key", {"key": key}, timeout_ms)

    def dismiss_keyboard(self, timeout_ms: int = 15000) -> None:
        self.call("dismiss_keyboard", {}, timeout_ms)

    def press_back(self, timeout_ms: int = 15000) -> None:
        self.call("press_back", {}, timeout_ms)

    def press_home(self, timeout_ms: int = 15000) -> None:
        self.call("press_home", {}, timeout_ms)

    def press_recents(self, timeout_ms: int = 15000) -> None:
        self.call("press_recents", {}, timeout_ms)

    def open_app(self, package: str, timeout_ms: int = 20000) -> None:
        self.call("open_app", {"package": package}, timeout_ms)

    def open_url(self, url: str, timeout_ms: int = 20000) -> None:
        self.call("open_url", {"url": url}, timeout_ms)

    def list_apps(self, timeout_ms: int = 15000) -> list:
        return self.call("list_apps", {}, timeout_ms)

    def get_foreground_app(self, timeout_ms: int = 15000) -> str:
        data = self.call("get_foreground_app", {}, timeout_ms) or {}
        return str(data.get("package") or "")

    # ── 读屏 / 留证 ─────────────────────────────────────────────
    def screen_state(self, include_screenshot: bool = True,
                     timeout_ms: int = 20000) -> ScreenState:
        raw = self.call("get_screen_state",
                        {"include_screenshot": include_screenshot}, timeout_ms) or {}
        shot = raw.get("screenshot") or {}
        b64 = shot.get("b64") if isinstance(shot, dict) else None
        return ScreenState(raw.get("screen") or {}, str(raw.get("tree") or ""),
                           b64, raw)

    def screenshot(self) -> bytes:
        """截图 bytes（取自最近一次或新抓一次 get_screen_state）。"""
        state = self.screen_state(include_screenshot=True)
        if not state.screenshot_b64:
            raise DeviceCommandError("device_error", "设备未返回截图（screenshot 字段缺失）")
        return base64.b64decode(state.screenshot_b64)

    def dump_tree(self) -> str:
        return self.screen_state(include_screenshot=False).tree_text

    # ── 语义定位 / 等待 ─────────────────────────────────────────
    def find(self, *, text: Optional[str] = None, res_id: Optional[str] = None,
             desc: Optional[str] = None, contains: bool = False,
             timeout_s: float = 0, poll_s: float = 0.5) -> Optional[Node]:
        """找节点；``timeout_s>0`` 时轮询重试（等界面变化）。"""
        deadline = _time.monotonic() + timeout_s
        while True:
            state = self.screen_state(include_screenshot=False)
            hit = state.find(text=text, res_id=res_id, desc=desc, contains=contains)
            if hit is not None:
                return hit
            if _time.monotonic() >= deadline:
                return None
            _time.sleep(poll_s)

    def require_node(self, *, text: Optional[str] = None, res_id: Optional[str] = None,
                     desc: Optional[str] = None, contains: bool = False,
                     timeout_s: float = 5, action: str = "定位") -> Node:
        """find 的必中版：找不到抛带候选列表的可读异常（不静默点空）。"""
        hit = self.find(text=text, res_id=res_id, desc=desc, contains=contains,
                        timeout_s=timeout_s)
        if hit is not None:
            return hit
        state = self.screen_state(include_screenshot=False)
        candidates = [n.text or n.desc or n.res_id for n in state.nodes[:20]]
        where = text or res_id or desc
        raise DeviceCommandError(
            "not_found",
            f"{action}找不到 {where!r}（超时 {timeout_s}s）；屏上前 20 个节点：{candidates}",
        )

    def wait_visible(self, *, text: Optional[str] = None, res_id: Optional[str] = None,
                     timeout_s: float = 10) -> Node:
        """等节点出现（轮询）；超时抛错。"""
        return self.require_node(text=text, res_id=res_id, timeout_s=timeout_s,
                                 action="wait_visible")

    def wait_foreground(self, package: str, timeout_s: float = 15,
                        poll_s: float = 0.5) -> None:
        """等前台包名匹配。"""
        deadline = _time.monotonic() + timeout_s
        while True:
            if self.get_foreground_app() == package:
                return
            if _time.monotonic() >= deadline:
                actual = self.get_foreground_app()
                raise DeviceCommandError(
                    "timeout", f"等待前台 {package!r} 超时 {timeout_s}s（当前 {actual!r}）"
                )
            _time.sleep(poll_s)

    def visible_nodes(self) -> list[Node]:
        return self.screen_state(include_screenshot=False).visible_nodes()


# ── context.py 的设备注册（fixture 用）────────────────────────────
def register_device(client: DeviceClient) -> Any:
    """把 DeviceClient 注册为当前测试的自动截图源（fixture 里调用）。"""
    from .context import _current_device

    return _current_device.set(client)


def unregister_device(token: Any) -> None:
    from .context import _current_device

    _current_device.reset(token)
