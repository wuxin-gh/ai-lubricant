"""服务开关：每个后台服务一个开关，配置即事实源。

每个服务只有三种去处，按优先级：

1. **在别的机器**——填了服务地址（LLM_GATEWAY_URL / MCP_RUNTIME_URL），或该服务的
   ``*_REMOTE=true``。main 既不启动它、也不内嵌它（本机不起这一份）。
2. **本机独立子进程**——该服务的 ``*_ENABLED=true``。main 启动时拉成子进程
   （幂等：已在跑的跳过，绝不起第二份）。
3. **内嵌 main**——什么都不配（默认）。全部塞在 main 一个进程里，与拆分前一致。

    # 在服务器上跑，本机不启动也不内嵌
    LLM_GATEWAY_URL=http://192.168.1.50:8002     # gateway / mcp 用地址
    LLM_SCHEDULER_REMOTE=true                   # 其余服务用 *_REMOTE

    # 本机拉成独立子进程（main 重启不牵连它们）
    MARKET_ENABLED=true

    # 什么都不写 = 内嵌 main（默认，单体）
"""
from __future__ import annotations

import os

_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off"}


def _bool(name: str, default: bool = False) -> bool:
    raw = (os.environ.get(name) or "").strip().lower()
    if not raw:
        return default
    if raw in _TRUE:
        return True
    if raw in _FALSE:
        return False
    return default


def _url_set(name: str) -> bool:
    return bool((os.environ.get(name) or "").strip())


# --------------------------------------------------------------------------- #
# 三态解析：remote（在别处）/ enabled（本机子进程）/ embedded（内嵌 main）
# --------------------------------------------------------------------------- #

def _remote(name: str) -> bool:
    return _bool(f"{name}_REMOTE")


# ── LLM 网关（gateway）──────────────────────────────────────────────────────
# 唯一既有「服务地址」又有开关的服务：地址非空 = 在别处，优先级最高。

def gateway_remote() -> bool:
    return _url_set("LLM_GATEWAY_URL") or _remote("LLM_GATEWAY")


def gateway_enabled() -> bool:
    """LLM 请求面（/v1，端口 8002）作为本机独立子进程。"""
    return not gateway_remote() and _bool("LLM_GATEWAY_ENABLED")


def gateway_embedded() -> bool:
    return not gateway_remote() and not gateway_enabled()


def gateway_url() -> str:
    """agent 实际调用网关的地址；空 = 内嵌本进程（进程内直调）。

    填了 LLM_GATEWAY_URL 用它；没填但开了子进程 → 回环本机端口。
    """
    explicit = (os.environ.get("LLM_GATEWAY_URL") or "").strip()
    if explicit:
        return explicit
    if gateway_enabled():
        port = (os.environ.get("LLM_GATEWAY_PORT") or "8002").strip()
        return f"http://127.0.0.1:{port}"
    if _remote("LLM_GATEWAY"):
        # REMOTE=true 但没填地址 = 配置错误。之前静默返回 "" → main 不挂 /v1、agent
        # 回落进程内，全站 404 只有一行 warning。fail-fast 让错误在启动时就暴露。
        raise ValueError(
            "LLM_GATEWAY_REMOTE=true 但未配置 LLM_GATEWAY_URL：网关在别的机器必须有地址"
        )
    return ""


# ── MCP runtime（mcp）───────────────────────────────────────────────────────

def mcp_remote() -> bool:
    return _url_set("MCP_RUNTIME_URL") or _remote("MCP_RUNTIME")


def mcp_runtime_enabled() -> bool:
    """MCP runtime（/mcp/*，SSE 网关 + 插件 + 设备 WS，端口 8005）作为本机子进程。"""
    return not mcp_remote() and _bool("MCP_RUNTIME_ENABLED")


def mcp_runtime_embedded() -> bool:
    return not mcp_remote() and not mcp_runtime_enabled()


def mcp_url() -> str:
    """agent 实际调 MCP runtime 的地址；空 = 内嵌本进程。同 gateway_url。"""
    explicit = (os.environ.get("MCP_RUNTIME_URL") or "").strip()
    if explicit:
        return explicit
    if mcp_runtime_enabled():
        port = (os.environ.get("MCP_RUNTIME_PORT") or "8005").strip()
        return f"http://127.0.0.1:{port}"
    if _remote("MCP_RUNTIME"):
        raise ValueError(
            "MCP_RUNTIME_REMOTE=true 但未配置 MCP_RUNTIME_URL：MCP 在别的机器必须有地址"
        )
    return ""


# ── 没有服务地址的服务：只有 *_REMOTE / *_ENABLED 两个开关 ───────────────────

def scheduler_remote() -> bool:
    """LLM 定时面在别的机器上跑（本机不启动也不内嵌）。"""
    return _remote("LLM_SCHEDULER")


def scheduler_enabled() -> bool:
    """LLM 定时面（模型刷新/账号体检/签到/定时检测/小时聚合）作为本机子进程。"""
    return not scheduler_remote() and _bool("LLM_SCHEDULER_ENABLED")


def scheduler_embedded() -> bool:
    """LLM 定时面是否内嵌 main。"""
    return not scheduler_remote() and not scheduler_enabled()


def market_remote() -> bool:
    return _remote("MARKET")


def market_enabled() -> bool:
    """市场同步（渠道目录/版本目录/内容源/发布，14 个循环）作为本机子进程。"""
    return not market_remote() and _bool("MARKET_ENABLED")


def market_embedded() -> bool:
    return not market_remote() and not market_enabled()


def device_remote() -> bool:
    return _remote("DEVICE")


def device_enabled() -> bool:
    """设备对账（iOS/Android 对账/自动认领/WDA 续签，12 个循环）作为本机子进程。"""
    return not device_remote() and _bool("DEVICE_ENABLED")


def device_embedded() -> bool:
    return not device_remote() and not device_enabled()


def node_remote() -> bool:
    return _remote("NODE")


def node_url() -> str:
    """数据面访问节点控制面的地址。

    优先级：NODE_CONTROL_URL（显式）→ 本机子进程回环 8003 → REMOTE 时回落
    AGENT_COMPOSE_BASE_URL（它本来就是「数据面→控制面」的地址）→ 空。
    """
    explicit = (os.environ.get("NODE_CONTROL_URL") or "").strip()
    if explicit:
        return explicit
    if node_enabled():
        port = (os.environ.get("NODE_CONTROL_PORT") or "8003").strip()
        return f"http://127.0.0.1:{port}"
    if _remote("NODE"):
        base = (os.environ.get("AGENT_COMPOSE_BASE_URL") or "").strip()
        if base:
            return base.rstrip("/")
        raise ValueError(
            "NODE_REMOTE=true 但未配置 NODE_CONTROL_URL / AGENT_COMPOSE_BASE_URL："
            "控制面在别的机器必须有地址"
        )
    return ""


def node_enabled() -> bool:
    """节点控制面（/ws/node + unary，端口 8003）作为本机子进程。"""
    return not node_remote() and _bool("NODE_ENABLED")


def node_embedded() -> bool:
    return not node_remote() and not node_enabled()


def workflow_remote() -> bool:
    return _remote("WORKFLOW")


def workflow_enabled() -> bool:
    """工作流执行（无会话类 run 的执行进程）作为本机子进程。"""
    return not workflow_remote() and _bool("WORKFLOW_ENABLED")


def workflow_embedded() -> bool:
    return not workflow_remote() and not workflow_enabled()


def tunnel_remote() -> bool:
    return _remote("TUNNEL")


def tunnel_enabled() -> bool:
    """tunnel runtime（隧道客户端宿主，端口 8004）作为本机子进程。"""
    return not tunnel_remote() and _bool("TUNNEL_ENABLED")


def tunnel_embedded() -> bool:
    return not tunnel_remote() and not tunnel_enabled()


# ── main 是否在进程内代理 /v1 与 /mcp ────────────────────────────────────────
# 默认 true：main 挂转发层（aiohttp → 网关/mcp），客户端只打 main 一个地址。
#   —— 本地调试无常驻 nginx 时用这个。
# 设 false：main 不挂 /v1、/mcp 转发，流量必须经 nginx 直接打到网关/mcp
#   （少一跳，SSE/WS/负载均衡交给 nginx）。生产 nginx 入口时用这个。
# 注意：false 且没有 nginx 时，客户端直接打 main 的 /v1、/mcp 会 404——这是设计。
def main_proxy_enabled() -> bool:
    return _bool("MAIN_PROXY", True)


def main_supervise_enabled() -> bool:
    """main 是否负责拉起其他服务进程（*_ENABLED=true 的域拉成子进程）。

    默认 true（单体/本地一把起）。设 false 时 main 只做数据面，不拉任何进程——
    每个服务各自独立启动（python -m xxx / 各自容器 / systemd）。
    """
    return _bool("MAIN_SUPERVISE", True)
