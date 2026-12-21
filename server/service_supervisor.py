"""main 进程内的服务托管：按开关拉起独立子进程，幂等不重复起。

`python main.py` 一条命令启动全部。启动时逐个检查开关（``service_flags``），
对开着的（``*_ENABLED=true``）服务：pid 文件 + 进程存活 + 命令行匹配——

- 已在跑 → 跳过，绝不起第二份；
- 没在跑 → 作为**脱离的子进程**拉起，日志落 ``logs/services/<name>.log``。

子进程用和 main **同一个 python**（``sys.executable``）起，Windows 上加
``CREATE_NO_WINDOW`` 不弹窗、``CREATE_NEW_PROCESS_GROUP`` 隔离 Ctrl+C。
重启 main 不牵连它们（Windows 默认不杀子进程）。子进程崩了不自动拉起；main
重启时补上死掉的。

配置了服务地址（LLM_GATEWAY_URL / MCP_RUNTIME_URL）的服务不归本模块——它们在
别的进程/机器上，这里绝不起。
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from loguru import logger

ROOT = Path(__file__).resolve().parent.parent
PID_DIR = Path(os.environ.get("SERVICE_PID_DIR") or (ROOT / "logs" / "services"))
LOG_DIR = Path(os.environ.get("SERVICE_LOG_DIR") or (ROOT / "logs" / "services"))

# 开关名（service_flags）→ 启动 argv（不含解释器；{port} 由端口 env/默认值替换）
MANAGED = {
    "gateway": {
        "flag": "gateway_enabled",
        "argv": ["-m", "uvicorn", "llm.gateway.app:app", "--host", "0.0.0.0", "--port", "{port}"],
        "port_env": "LLM_GATEWAY_PORT", "port": 8002,
    },
    "scheduler": {
        "flag": "scheduler_enabled",
        "argv": ["-m", "llm.scheduler"],
    },
    "market": {
        "flag": "market_enabled",
        "argv": ["-m", "services.market_sync"],
    },
    "device": {
        "flag": "device_enabled",
        "argv": ["-m", "services.device_sync"],
    },
    "mcp": {
        "flag": "mcp_runtime_enabled",
        "argv": ["-m", "mcp_runtime"],
        "port_env": "MCP_RUNTIME_PORT", "port": 8005,
    },
    "node": {
        "flag": "node_enabled",
        "argv": ["-m", "node_server"],
        "port_env": "NODE_CONTROL_PORT", "port": 8003,
    },
    "workflow": {
        "flag": "workflow_enabled",
        "argv": ["-m", "agent_service_v2.workflow_worker"],
    },
    "tunnel": {
        "flag": "tunnel_enabled",
        "argv": ["-m", "tunnel_server"],
        "port_env": "TUNNEL_RUNTIME_PORT", "port": 8004,
    },
}


def _pid_file(name: str) -> Path:
    return PID_DIR / f"{name}.pid"


def _read_pid(name: str) -> int | None:
    """读主 pid（文件第一行）。

    文件可能记多行（venv launcher 壳 + 真身子进程），第一行是壳的 pid；进程树
    展开见 ``_tree_pids``。旧格式（单行）仍兼容。
    """
    try:
        first = _pid_file(name).read_text().strip().splitlines()[0]
        return int(first)
    except (FileNotFoundError, ValueError, IndexError):
        return None


def _read_pid_set(name: str) -> set[int]:
    """读全部记录的 pid（壳 + 真身）。"""
    out: set[int] = set()
    try:
        for line in _pid_file(name).read_text().splitlines():
            line = line.strip()
            if line.isdigit():
                out.add(int(line))
    except FileNotFoundError:
        pass
    return out


def _tree_pids(root_pid: int) -> set[int]:
    """root_pid 及其全部子孙进程（venv launcher 会 exec 出真身子进程）。"""
    import psutil
    out: set[int] = set()
    try:
        proc = psutil.Process(root_pid)
        out.add(proc.pid)
        for ch in proc.children(recursive=True):
            out.add(ch.pid)
    except Exception:  # noqa: BLE001
        pass
    return out


def _write_pid_file(name: str, root_pid: int) -> None:
    """pid 文件只记**根进程**（我们 spawn 的那个 python）。

    停止时用 ``taskkill /F /T /PID 根`` 连整棵树（含 venv launcher re-exec 的真身、
    conhost）一起杀——所以不需要把树展开写进文件；写进整棵树反而会让「按第一行杀」
    误杀到 conhost 而漏杀 python。
    """
    try:
        _pid_file(name).write_text(str(root_pid))
    except OSError:
        pass


def _alive(pid: int, marker: str) -> bool:
    """pid（或其真身子进程）活着且命令行匹配。"""
    if not pid:
        return False
    import psutil
    candidates = _tree_pids(pid) or {pid}
    for p in candidates:
        try:
            proc = psutil.Process(p)
            if not proc.is_running() or proc.status() == psutil.STATUS_ZOMBIE:
                continue
            cmd = " ".join(proc.cmdline())
            if not marker or marker in cmd:
                return True
        except Exception:  # noqa: BLE001
            continue
    return False


def _port_of(entry: dict) -> int | None:
    raw = os.environ.get(entry.get("port_env") or "")
    if raw:
        try:
            return int(raw)
        except ValueError:
            pass
    return entry.get("port")


def _popen(name: str, argv: list[str]) -> subprocess.Popen:
    PID_DIR.mkdir(parents=True, exist_ok=True)
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    # 拆分后每进程独立连池：PG max_connections 有限，子进程一律收紧。
    env["POSTGRES_POOL_MIN_SIZE"] = "1"
    env["POSTGRES_POOL_MAX_SIZE"] = "8"
    env["COMPAT_POOL_MAX_SIZE"] = "4"
    log = open(LOG_DIR / f"{name}.log", "ab")
    # 解释器：直接用**启动 main 的同一个 python**（sys.executable），venv 一致、依赖一致。
    # 不弹窗只需一点：Windows 上加 CREATE_NO_WINDOW（每个子进程自建隐藏控制台）；
    # **绝不能用 DETACHED_PROCESS**——它让子进程脱离父控制台，console 程序于是再申请一个
    # 新控制台窗口，这就是「一堆终端」的根源（实测：DETACHED → 弹窗；仅 CREATE_NO_WINDOW
    # → 无窗口且正常启动）。跨平台：非 Windows 不加任何 flag（用普通 python）。
    interpreter = sys.executable
    if os.name == "nt":
        flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        flags = 0
    return subprocess.Popen(
        [interpreter, *argv], cwd=str(ROOT), env=env,
        stdout=log, stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL, creationflags=flags,
        start_new_session=(os.name != "nt"),
    )


def _code_newer_than(pid: int, watch_dirs: list[Path]) -> bool:
    """子进程启动后，其源码目录里有没有 .py 被改过（是→该重启，否则改了代码不生效）。"""
    try:
        import psutil
        started = psutil.Process(pid).create_time()
    except Exception:  # noqa: BLE001
        return False
    for d in watch_dirs:
        try:
            for f in d.rglob("*.py"):
                if "__pycache__" in f.parts:
                    continue
                try:
                    if f.stat().st_mtime > started + 1.0:
                        return True
                except OSError:
                    continue
        except OSError:
            continue
    return False


def ensure_service(name: str, argv: list[str], *, port: int | None = None,
                   force: bool = False, watch_dirs: list[Path] | None = None) -> dict:
    """确保某服务在跑：在跑就跳过，没跑就拉起。返回 {name, action, pid, detail}。

    watch_dirs 给了就做代码变更检测：子进程启动后源码改过 → 视为过期，重启它。
    这样「改完代码重启 main」能真正让子进程也跑上新代码（之前 pid 活着就跳过，
    改了代码永远不生效）。
    """
    pid = _read_pid(name)
    marker = next((p for p in argv if "." in p and not p.startswith("-")), argv[-1] if argv else name)
    if pid and _alive(pid, marker):
        if watch_dirs and _code_newer_than(pid, watch_dirs):
            logger.info("[supervisor] {} 源码已更新，重启（旧 pid={}）", name, pid)
            _kill_tree(pid)
            try:
                _pid_file(name).unlink()
            except OSError:
                pass
            pid = None
        else:
            return {"name": name, "action": "skipped", "pid": pid, "detail": "已在运行"}

    if pid:  # pid 文件过期（进程已死）→ 清掉
        try:
            _pid_file(name).unlink()
        except OSError:
            pass

    # 端口已被别的进程占着 → 不盲目再起一份（会 bind 失败刷日志），明确报告。
    # force=True（--restart 刚杀完本服务）跳过：端口可能还在 TIME_WAIT。
    if port and not force:
        import socket
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(0.5)
            if s.connect_ex(("127.0.0.1", port)) == 0:
                return {"name": name, "action": "skipped", "pid": None,
                        "detail": f"端口 {port} 已被占用（像是已有一份在跑，未重复启动）"}

    argv = [a.replace("{port}", str(port)) if isinstance(a, str) else a for a in argv]
    try:
        proc = _popen(name, argv)
    except Exception as exc:  # noqa: BLE001
        logger.exception("[supervisor] 拉起 {} 失败", name)
        return {"name": name, "action": "failed", "pid": None, "detail": str(exc)}
    # 只记根 pid：停止走 taskkill /T（POSIX 递归）杀整棵树，不需要把真身展开进文件。
    # 之前「等 launcher re-exec 出真身」每次固定 sleep 满 5s（非 launcher 环境根本等不到），
    # 8 个服务全开白等 40s，把 uvicorn 的 lifespan 卡住整站不可用。已删除。
    _write_pid_file(name, proc.pid)
    logger.info("[supervisor] 已拉起 {} pid={} 日志=logs/services/{}.log", name, proc.pid, name)
    return {"name": name, "action": "started", "pid": proc.pid, "detail": "已启动"}


def _kill_tree(root_pid: int) -> None:
    """杀整棵进程树（launcher 壳 + 真身 + 孙进程），Windows 用 taskkill /T。"""
    import subprocess as _sp
    pids = _tree_pids(root_pid)
    if os.name == "nt" and pids:
        _sp.run(["taskkill", "/F", "/T", "/PID", str(root_pid)], capture_output=True)
    else:
        import psutil
        for p in sorted(pids, reverse=True):
            try:
                psutil.Process(p).terminate()
            except Exception:  # noqa: BLE001
                pass


def _wait_port(port: int, deadline_s: float = 60.0) -> bool:
    """等 TCP 端口可连（子进程监听到位）。超时返回 False，不抛。"""
    import socket
    import time as _t
    end = _t.time() + deadline_s
    while _t.time() < end:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(0.5)
            if s.connect_ex(("127.0.0.1", port)) == 0:
                return True
        _t.sleep(0.5)
    return False


def _watch_dirs_of(name: str) -> list[Path]:
    """每个服务「改了什么该重启」的源码目录（只扫相关目录，不全库 rglob）。"""
    server = ROOT / "server"
    common = [server]  # 各服务都依赖 server/ 里的平铺业务模块
    mapping = {
        "gateway": [ROOT / "llm", server, ROOT / "providers"],
        "scheduler": [ROOT / "llm" / "scheduler", server, ROOT / "providers"],
        "market": [ROOT / "services" / "market_sync", server, ROOT / "user_platform"],
        "device": [ROOT / "services" / "device_sync", server, ROOT / "user_platform"],
        "mcp": [ROOT / "mcp_runtime", ROOT / "mcp_builtin", server],
        "node": [ROOT / "node_server", server],
        "workflow": [ROOT / "agent_service_v2", server, ROOT / "agent"],
        "tunnel": [ROOT / "tunnel_server", server, ROOT / "user_platform"],
    }
    return mapping.get(name, common)


def start_enabled_services() -> list[dict]:
    """按开关拉起全部独立服务（幂等），并对有端口的服务**等就绪**。

    main 上的 /v1、/mcp 是转发到这些子进程的——子进程拉起≠已监听，转发请求
    打过去会 ClientConnectorError: 拒绝连接。所以这里拉起后逐个探测端口，
    等它真正 LISTEN 再返回（每个最多 60s）。无端口的（scheduler/market/device/
    workflow）不等，拉起即返回。
    """
    import service_flags

    results = []
    for name, entry in MANAGED.items():
        enabled = getattr(service_flags, entry["flag"])()
        if not enabled:
            # 开关关掉 / 切回内嵌：若还留着上次拉起的子进程，必须停掉，否则
            # 「main 内嵌 MCP」和「8005 上旧 MCP 子进程」双跑（双打上游 / SSE 会话分裂）。
            stale = _read_pid(name)
            if stale and _alive(stale, entry["argv"][-1] if entry["argv"] else name):
                logger.info("[supervisor] {} 已切回内嵌，停掉残留子进程 pid={}", name, stale)
                _kill_tree(stale)
                try:
                    _pid_file(name).unlink()
                except OSError:
                    pass
                results.append({"name": name, "action": "stopped", "pid": stale,
                                "detail": "已切回内嵌，停掉残留子进程"})
            continue
        port = _port_of(entry)
        r = ensure_service(name, entry["argv"], port=port, watch_dirs=_watch_dirs_of(name))
        if r["action"] == "started" and port:
            if _wait_port(port):
                r["detail"] = f"已启动并就绪（:{port}）"
                logger.info("[supervisor] {} 就绪 :{}", name, port)
            else:
                r["detail"] = f"已启动但 60s 内未监听 :{port}（看 logs/services/{name}.log）"
                logger.warning("[supervisor] {} 拉起后 60s 未监听 :{}", name, port)
        results.append(r)
    return results


def stop_managed_services() -> list[dict]:
    """停掉 logs/services/*.pid 记录的全部托管子进程（整棵树：壳 + 真身）。"""
    stopped = []
    if not PID_DIR.exists():
        return stopped
    for pf in sorted(PID_DIR.glob("*.pid")):
        name = pf.stem
        pid = _read_pid(name)
        if not pid:
            continue
        pids = _tree_pids(pid) or {pid}
        _kill_tree(pid)
        try:
            pf.unlink()
        except OSError:
            pass
        stopped.append({"name": name, "pid": pid, "tree": sorted(pids)})
    return stopped
