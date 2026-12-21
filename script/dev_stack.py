"""服务管理工具：看状态、重启某个服务、停掉托管子进程。

**平时根本不用本脚本**：`python main.py` 就是唯一入口——启动时会按开关
（server/service_flags.py）把开着的服务拉成子进程，幂等不重复起。

本脚本只做三件运维小事：

    python script/dev_stack.py --status        # 看谁在跑 + 健康
    python script/dev_stack.py --restart main  # 改完代码只重启某个服务
    python script/dev_stack.py --restart       # 重启全部开着的子服务（不动 main）
    python script/dev_stack.py --stop          # 停掉全部托管子进程

服务名（--restart/--stop 用）：gateway / scheduler / market / device / mcp /
node / workflow / tunnel（也认 market-sync / mcp-runtime 这类写法）。

日志：logs/services/<name>.log
"""
from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "server"))

from dotenv_loader import load_project_env  # noqa: E402

load_project_env()

import service_flags  # noqa: E402
from service_supervisor import MANAGED, ensure_service, stop_managed_services  # noqa: E402

LOG_DIR = Path(os.environ.get("SERVICE_LOG_DIR") or (ROOT / "logs" / "services"))
PID_DIR = Path(os.environ.get("SERVICE_PID_DIR") or (ROOT / "logs" / "services"))

# 服务名别名 → 规范短名（main 之外与 MANAGED 对齐）
_ALIASES = {
    "gateway": "gateway", "llm-gateway": "gateway", "llm.gateway": "gateway",
    "scheduler": "scheduler", "llm-scheduler": "scheduler", "llm.scheduler": "scheduler",
    "market": "market", "market-sync": "market", "market_sync": "market",
    "device": "device", "device-sync": "device", "device_sync": "device",
    "mcp": "mcp", "mcp-runtime": "mcp", "mcp_runtime": "mcp",
    "node": "node", "node-control": "node", "node_server": "node",
    "workflow": "workflow", "workflow-worker": "workflow", "workflow_worker": "workflow",
    "tunnel": "tunnel", "tunnel-server": "tunnel", "tunnel_server": "tunnel",
}

_ROLE_PATTERNS = [
    ("main", r"main\.py"),
    ("gateway", r"uvicorn\s+llm\.gateway\.app:app"),
    ("scheduler", r"-m\s+llm\.scheduler"),
    ("market", r"-m\s+services\.market_sync"),
    ("device", r"-m\s+services\.device_sync"),
    ("mcp", r"-m\s+mcp_runtime"),
    ("node", r"-m\s+node_server"),
    ("workflow", r"workflow_worker"),
    ("tunnel", r"-m\s+tunnel_server"),
]


def canonical(name: str) -> str | None:
    return _ALIASES.get((name or "").strip().lower())


def _port_of(entry: dict) -> int | None:
    raw = os.environ.get(entry.get("port_env") or "")
    if raw:
        try:
            return int(raw)
        except ValueError:
            pass
    return entry.get("port")


def _enabled(name: str) -> bool:
    entry = MANAGED.get(name)
    return bool(entry) and getattr(service_flags, entry["flag"])()


def _pid_file(name: str) -> Path:
    return PID_DIR / f"{name}.pid"


# ── 状态查看（只读，不做任何自动动作）──────────────────────────────────────
def _scan_running() -> list[dict]:
    """枚举本机实际在跑的服务进程（仅供展示/重启定位，不用于决定启动什么）。"""
    import psutil

    found = []
    for proc in psutil.process_iter(["pid", "cmdline", "create_time"]):
        try:
            cmd = " ".join(proc.info.get("cmdline") or [])
        except Exception:  # noqa: BLE001
            continue
        if not cmd or "multiprocessing" in cmd or "--run-child" in cmd:
            continue
        role = next((r for r, pat in _ROLE_PATTERNS if re.search(pat, cmd)), None)
        if role is None:
            continue
        ports = []
        try:
            for c in proc.net_connections(kind="inet"):
                if c.status == "LISTEN" and c.laddr:
                    ports.append(c.laddr.port)
        except Exception:  # noqa: BLE001
            pass
        found.append({
            "role": role, "pid": proc.info["pid"], "cmd": cmd,
            "started": time.strftime("%m-%d %H:%M", time.localtime(proc.info["create_time"])),
            "ports": sorted(set(ports)),
        })
    return found


def _probe_health(port: int) -> str:
    for path in ("/mcp/health", "/health", "/ready"):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=2) as resp:
                if resp.status == 200:
                    return "ok"
        except Exception:  # noqa: BLE001
            continue
    return "FAIL"


def _status() -> int:
    rows = _scan_running()
    by_role: dict[str, list[dict]] = {}
    for r in rows:
        by_role.setdefault(r["role"], []).append(r)

    remote_gw = service_flags.gateway_remote()
    remote_mcp = service_flags.mcp_remote()
    print("=" * 78)
    print("ai-lubricant 服务状态")
    print("=" * 78)
    if remote_gw:
        print("LLM_GATEWAY_URL 已配置 → 网关在别的进程/机器，本机不启动也不内嵌 /v1")
    if remote_mcp:
        print("MCP_RUNTIME_URL 已配置 → MCP 在别的进程/机器，本机不启动")
    print("-" * 78)
    print(f"{'服务':<10}{'配置':<22}{'实际':<10}{'PID':<8}{'端口':<14}{'健康'}")
    print("-" * 78)
    problems: list[str] = []

    mains = by_role.get("main", [])
    if mains:
        m = mains[0]
        print(f"{'main':<10}{'恒启动':<22}{'运行中':<10}{m['pid']:<8}{','.join(map(str, m['ports'])) or '-':<14}-")
    else:
        print(f"{'main':<10}{'恒启动':<22}{'未运行':<10}{'-':<8}{'-':<14}-")
        problems.append("main 没在跑")

    for name in MANAGED:
        entry = MANAGED[name]
        if _enabled(name):
            want = "子进程（开）"
        elif name == "gateway" and remote_gw:
            want = "远程（有地址）"
        elif name == "mcp" and remote_mcp:
            want = "远程（有地址）"
        else:
            want = "内嵌 main"
        items = by_role.get(name, [])

        if want.startswith("远程"):
            if items:
                problems.append(f"{name} 配为远程（有服务地址）却在本机跑着——会双跑")
                for it in items:
                    ports = ",".join(map(str, it["ports"])) or "-"
                    print(f"{name:<10}{want:<22}{'运行中':<10}{it['pid']:<8}{ports:<14}{_probe_health(it['ports'][0]) if it['ports'] else '-'}")
            else:
                print(f"{name:<10}{want:<22}{'-':<10}{'-':<8}{'-':<14}-")
            continue

        if not items:
            print(f"{name:<10}{want:<22}{'未运行':<10}{'-':<8}{'-':<14}-")
            if want == "子进程（开）":
                problems.append(f"{name} 开关是 true 但没在跑（重启 main 会补拉，或 --restart {name}）")
            continue

        if want == "内嵌 main":
            problems.append(f"{name} 内嵌 main 却还有独立进程在跑（pid={items[0]['pid']}）——重复")
        for idx, it in enumerate(items):
            label = name if idx == 0 else f"{name}#{idx+1}"
            ports = ",".join(map(str, it["ports"])) or "-"
            health = _probe_health(it["ports"][0]) if it["ports"] else "-"
            if health == "FAIL":
                problems.append(f"{label} (pid={it['pid']}) 端口无响应")
            print(f"{label:<10}{want:<22}{'运行中':<10}{it['pid']:<8}{ports:<14}{health}")
        if len(items) > 1:
            problems.append(f"** {name} 有 {len(items)} 个实例（会双跑打上游）**")
    print("-" * 78)
    if problems:
        print("问题：")
        for p in problems:
            print(f"  ! {p}")
    else:
        print("配置与实际一致 ✓")
    return 0 if not problems else 1


def _kill(pid: int) -> None:
    """杀整棵树（Windows taskkill /T；POSIX 递归 terminate）。"""
    from service_supervisor import _kill_tree
    _kill_tree(pid)


def _wait_http(port: int, path: str, label: str, deadline_s: float = 90.0) -> bool:
    deadline = time.time() + deadline_s
    url = f"http://127.0.0.1:{port}{path}"
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=3) as resp:
                if resp.status == 200:
                    print(f"  [ok] {label} ready  http://127.0.0.1:{port}{path}")
                    return True
        except Exception:  # noqa: BLE001
            pass
        time.sleep(2)
    print(f"  [TIMEOUT] {label} 未在 {deadline_s:.0f}s 内就绪（看 logs/services/{label}.log）")
    return False


def _restart(names: list[str]) -> int:
    """重启指定服务（main / 或 MANAGED 里的服务名）。不带参数 = 全部开着的子服务。"""
    targets: list[str] = []
    for n in (names or []):
        key = "main" if n.strip().lower() == "main" else canonical(n)
        if key is None:
            print(f"  未知服务: {n}（可选: main, {', '.join(MANAGED)}）")
            return 2
        if key not in targets:
            targets.append(key)

    if not names:
        targets = [n for n in MANAGED if _enabled(n)]

    for key in targets:
        if key == "main":
            killed = 0
            for r in _scan_running():
                if r["role"] == "main":
                    _kill(r["pid"])
                    print(f"  stopped main pid={r['pid']}")
                    killed += 1
            if killed:
                print("  main 已停。重新启动：python main.py（会顺带补拉开着的子服务）")
            else:
                print("  main 当前未运行。启动：python main.py")
            continue

        entry = MANAGED[key]
        killed = 0
        for r in _scan_running():
            if r["role"] == key:
                _kill(r["pid"])
                print(f"  stopped {key} pid={r['pid']}")
                killed += 1
        try:
            _pid_file(key).unlink()
        except OSError:
            pass
        if not killed:
            print(f"  {key} 当前未运行，直接拉起")
        time.sleep(1.5)
        r = ensure_service(key, entry["argv"], port=_port_of(entry), force=True)
        print(f"  {r['action']:<8} {key} pid={r['pid'] or '-'}  {r['detail']}")
        if r["action"] == "started" and _port_of(entry):
            _wait_http(_port_of(entry), "/mcp/health" if key == "gateway" else "/health", key)
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(
        description="服务管理：--status 看状态 / --restart 重启某个 / --stop 停托管子进程")
    ap.add_argument("--status", action="store_true", help="查看在跑什么 + 健康")
    ap.add_argument("--restart", nargs="*", metavar="SVC",
                    help="重启指定服务（main/gateway/scheduler/market/device/mcp/node/workflow/tunnel），不带参数=全部开着的子服务")
    ap.add_argument("--stop", action="store_true", help="停掉全部托管子进程（不动 main）")
    args = ap.parse_args()

    if args.status:
        return _status()
    if args.restart is not None:
        return _restart(args.restart)
    if args.stop:
        stopped = stop_managed_services()
        if stopped:
            for s in stopped:
                print(f"  stopped {s['name']} pid={s['pid']}")
        else:
            print(f"没有在跑的托管子进程（{PID_DIR} 下无 pid 文件）")
        return 0

    print("没有动作。用法：--status / --restart <名字> / --stop")
    print("启动全部：python main.py（按 .env 开关自动拉起子服务）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
