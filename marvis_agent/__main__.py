"""marvis-agent 入口。

用法：
  marvis-agent --server-url wss://llm.example.com --register-code MVA-XXXX
  marvis-agent --server-url wss://llm.example.com           # 用已保存的 token 重连
  marvis-agent --status                                    # 打印本机状态
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys

from loguru import logger

__version__ = "1.1.0"


def _setup_logging(verbose: bool) -> None:
    logger.remove()
    logger.add(sys.stderr, level="DEBUG" if verbose else "INFO")


def main() -> int:
    ap = argparse.ArgumentParser(prog="marvis-agent", description="Marvis 执行器")
    ap.add_argument("--server-url", required=False, help="平台地址，如 wss://llm.example.com")
    ap.add_argument("--register-code", default="", help="一次性注册码（首次注册）")
    ap.add_argument("--token", default="", help="长期 token（一般从本地状态读取）")
    ap.add_argument("--agent-id", default="")
    ap.add_argument("--name", default="")
    ap.add_argument("--status", action="store_true", help="只打印本机状态后退出")
    ap.add_argument("--verbose", action="store_true")
    args = ap.parse_args()
    _setup_logging(args.verbose)

    if args.status:
        from .marvis import actions
        print(json.dumps(actions._status(), ensure_ascii=False, indent=2))
        return 0

    from .marvis import state
    saved_id, saved_token = state.load_identity()

    server_url = args.server_url or ""
    if not server_url:
        logger.error("缺少 --server-url")
        return 2
    register_code = args.register_code
    token = args.token or saved_token
    agent_id = args.agent_id or saved_id
    if not register_code and not (token and agent_id):
        logger.error("既无注册码也无已保存 token，请用 --register-code 首次注册")
        return 2

    from .marvis.client import MarvisAgentClient
    client = MarvisAgentClient(
        server_url=server_url, token=token, register_code=register_code,
        agent_id=agent_id, name=args.name,
    )
    try:
        asyncio.run(client.run_forever())
    except KeyboardInterrupt:
        client.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())