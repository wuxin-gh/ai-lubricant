"""各服务独立启动器（不经 main）。

用法：
    python script/start_services.py            # 按 .env 的 *_ENABLED 拉起全部开着的域
    python script/start_services.py gateway mcp   # 只起指定的几个
    python script/start_services.py --list     # 看有哪些服务、开关状态
    python script/start_services.py --stop     # 停掉本脚本拉起的进程

每个服务都是独立进程（python -m xxx / uvicorn），输出到 logs/services/<name>.log。
与 main 的内置托管共用同一套 pid 文件与幂等判定——已在跑的不会重复起。

注意：main 自己也要单独跑（python main.py），且建议设 MAIN_SUPERVISE=false，
让 main 只做数据面、不再拉进程。
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "server"))

from dotenv_loader import load_project_env  # noqa: E402

load_project_env()

import service_flags  # noqa: E402
from service_supervisor import (  # noqa: E402
    MANAGED, ensure_service, stop_managed_services, _port_of, _watch_dirs_of,
)


def _enabled(name: str) -> bool:
    entry = MANAGED.get(name)
    return bool(entry) and getattr(service_flags, entry["flag"])()


def main() -> int:
    ap = argparse.ArgumentParser(description="各服务独立启动（不经 main）")
    ap.add_argument("names", nargs="*", help="要起的服务名；留空=按 .env 开关起全部开着的")
    ap.add_argument("--list", action="store_true", help="列出服务与开关状态")
    ap.add_argument("--stop", action="store_true", help="停掉托管的子进程")
    args = ap.parse_args()

    if args.list:
        print(f"{'服务':<12}{'开关':<8}{'端口':<8}启动命令")
        for name, e in MANAGED.items():
            port = _port_of(e) or "-"
            argv = [a.replace("{port}", str(port)) if isinstance(a, str) else a for a in e["argv"]]
            print(f"{name:<12}{'开' if _enabled(name) else '关':<8}{str(port):<8}python {' '.join(argv)}")
        return 0

    if args.stop:
        stopped = stop_managed_services()
        for s in stopped:
            print(f"  stopped {s['name']} pid={s['pid']}")
        if not stopped:
            print("没有在跑的托管子进程")
        return 0

    targets = args.names or [n for n in MANAGED if _enabled(n)]
    if not targets:
        print("没有开着的服务（.env 里 *_ENABLED 都是空）。用 --list 查看，或显式指定名字。")
        return 0

    for name in targets:
        e = MANAGED.get(name)
        if e is None:
            print(f"  未知服务: {name}（可选: {', '.join(MANAGED)}）")
            continue
        r = ensure_service(name, e["argv"], port=_port_of(e), watch_dirs=_watch_dirs_of(name))
        print(f"  {r['action']:<9} {name:<12} pid={r['pid'] or '-'}  {r['detail']}")
    print("\n日志：logs/services/<name>.log   停止：python script/start_services.py --stop")
    return 0


if __name__ == "__main__":
    sys.exit(main())
