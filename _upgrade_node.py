"""本地节点自升级（从网关本机二进制镜像下载，不需要 GitHub/市场）。

用法：
    python _upgrade_node.py                 # 自动选已连接的执行节点
    python _upgrade_node.py node-3dc459be-...  # 指定 node_id

升级包来自 nodes/dist/<version>/，由网关的 /api/v1/public/nodes/binaries/* 提供。
调的是 NodeService.self_upgrade_node 的 legacy 路径（target=None），不经 version.json、
不走 HTTPS 校验——本机调试用。生产升级请走管理端「升级」按钮（市场 version.json）。
"""
from __future__ import annotations

import asyncio
import sys

from dotenv_loader import load_project_env

load_project_env()

from loguru import logger

from monkeycode_compat.node_client import NodeServerUnavailable, get_local_node_client
from monkeycode_compat.node_client.errors import RPCError


async def _pick_node(client, want: str | None) -> str | None:
    try:
        nodes = await client.list_nodes()
    except (NodeServerUnavailable, RPCError) as exc:
        print(f"[fatal] 控制面不可达: {exc}")
        return None
    connected = [n for n in nodes if n.get("connected")]
    if want:
        for n in nodes:
            if n.get("node_id") == want:
                if not n.get("connected"):
                    print(f"[warn] 节点 {want} 当前未连接（connected=False）；升级会失败。")
                return want
        print(f"[fatal] 没找到 node_id={want}。当前节点：")
        for n in nodes:
            print(f"  {n.get('node_id')}  connected={n.get('connected')}  role={n.get('role') or n.get('node_role')}")
        return None
    if not connected:
        print("[fatal] 没有已连接的节点。当前节点：")
        for n in nodes:
            print(f"  {n.get('node_id')}  connected={n.get('connected')}")
        return None
    if len(connected) == 1:
        n = connected[0]
        print(f"[pick] {n.get('node_id')} (role={n.get('role') or n.get('node_role')}, client_version={_cv(n)})")
        return n.get("node_id")
    print("[fatal] 有多个已连接节点，请指定 node_id：")
    for n in connected:
        print(f"  {n.get('node_id')}  role={n.get('role') or n.get('node_role')}  client_version={_cv(n)}")
    return None


def _cv(node: dict) -> str:
    caps = node.get("capabilities") or {}
    return str(caps.get("client_version") or node.get("client_version") or "?")


async def main() -> int:
    want = sys.argv[1] if len(sys.argv) > 1 else None
    client = get_local_node_client()
    if not client.enabled:
        print("[fatal] 控制面 base_url/token 未配置")
        return 2
    node_id = await _pick_node(client, want)
    if not node_id:
        return 1

    before = _cv(next((n for n in await client.list_nodes() if n.get("node_id") == node_id), {}))
    print(f"\n[upgrade] self_upgrade_node({node_id})  (current client_version={before})")
    try:
        result = await client.self_upgrade_node(node_id)
    except RPCError as exc:
        print(f"[upgrade] RPCError code={exc.code!r} message={exc.message!r}")
        return 1
    except NodeServerUnavailable as exc:
        print(f"[upgrade] 控制面不可达: {exc}")
        return 1
    print(f"[upgrade] accepted={result.get('accepted')} target_version={result.get('target_version')!r}")
    print(f"[upgrade] download_url={result.get('download_url')}")

    # 节点收到帧后异步重启；等它重连，确认 client_version 变成 target_version。
    target = str(result.get("target_version") or "")
    if not target:
        print("[upgrade] target_version 为空（nodes/dist 没写 VERSION 文件）；跳过重连确认。")
        print("        节点重启后看管理端 client_version 是否更新。")
        return 0
    print(f"\n[wait] 节点重启中，轮询重连（最多 60s）确认 client_version -> {target} …")
    for _ in range(30):
        await asyncio.sleep(2)
        try:
            nodes = await client.list_nodes()
        except (NodeServerUnavailable, RPCError):
            continue
        n = next((x for x in nodes if x.get("node_id") == node_id), None)
        if n and n.get("connected"):
            cv = _cv(n)
            if cv == target:
                print(f"[ok] 节点已重连，client_version={cv} ✓")
                return 0
            print(f"[wait] 已重连但 client_version={cv}（还没变成 {target}）")
    print(f"[warn] 60s 内没看到 client_version={target}；节点可能还在重启或升级失败，去管理端确认。")
    return 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
