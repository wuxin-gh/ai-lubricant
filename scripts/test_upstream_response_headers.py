"""Directly inspect upstream HTTP response headers without using request logs.

Example:
    MODELSCOPE_TOKEN=xxx python scripts/test_upstream_response_headers.py \
      --url https://api-inference.modelscope.cn/v1/chat/completions \
      --model Qwen/Qwen3-32B --stream \
      --expect content-type --expect x-request-id --expect x-ratelimit-remaining

Use --body-file when the channel requires a custom request body. The script uses
``aiohttp`` like the provider runtime and compares four stages:

1. ``response.raw_headers`` received from the socket;
2. ``response.headers`` exposed by aiohttp;
3. ``dict(response.headers)`` used by BaseProvider;
4. values sanitized with the same ``sanitize_header_value`` used by main.py.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any

import aiohttp

# Allow running the file directly from scripts/ while importing project modules.
PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from security import sanitize_header_value


# ==================== 只修改这里 ====================
CONFIG = {
    # 魔搭实际请求地址。请使用渠道配置最终拼接出来的完整地址。
    "url": "https://api-inference.modelscope.cn/v1/chat/completions",

    # 魔搭访问令牌。测试完成后不要提交包含真实令牌的文件。
    "token": "ms-3f240714-8d37-47a0-b44a-f5262e1619b1",

    # 填写渠道实际使用的上游模型 ID。
    "model": "deepseek-ai/DeepSeek-V4-Pro",

    # 分别改成 False/True 测试非流式和流式响应。
    "stream": False,

    # 如果实际鉴权或客户端模拟还需要其他请求头，在这里添加。
    "extra_request_headers": {
        # "User-Agent": "你的实际 User-Agent",
        # "X-ModelScope-Client": "xxx",
    },

    # 默认请求正文。model 和 stream 会由上面的配置覆盖。
    # 如需复现具体请求，可以直接修改 messages/max_tokens 等字段。
    "request_body": {
        "messages": [
            {"role": "user", "content": "Reply with exactly: ok"},
        ],
        "max_tokens": 8,
    },

    # 填写你认为魔搭应该返回、日志中却没有的响应头名称。
    "expected_response_headers": [
        "content-type",
        # "x-request-id",
        # "x-ratelimit-remaining",
        # "retry-after",
    ],

    "timeout_seconds": 60.0,
    "response_preview_bytes": 2048,
}
# ==================== 配置结束 ====================


def parse_args() -> argparse.Namespace:
    """Keep optional CLI overrides while allowing direct execution from CONFIG."""
    parser = argparse.ArgumentParser(description="Inspect actual upstream response headers")
    parser.add_argument("--url", default=CONFIG["url"])
    parser.add_argument("--model", default=CONFIG["model"])
    parser.add_argument("--token-env", default="MODELSCOPE_TOKEN")
    parser.add_argument("--body-file", type=Path)
    parser.add_argument("--headers-file", type=Path)
    parser.add_argument("--stream", action="store_true", default=bool(CONFIG["stream"]))
    parser.add_argument("--timeout", type=float, default=float(CONFIG["timeout_seconds"]))
    parser.add_argument("--read-bytes", type=int, default=int(CONFIG["response_preview_bytes"]))
    parser.add_argument("--expect", action="append", default=list(CONFIG["expected_response_headers"]))
    return parser.parse_args()


def load_json_object(path: Path, label: str) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"{label} must contain a JSON object")
    return value


def build_request(args: argparse.Namespace) -> tuple[dict[str, str], dict[str, Any]]:
    env_token = os.environ.get(args.token_env, "").strip()
    configured_token = str(CONFIG.get("token") or "").strip()
    token = env_token or configured_token
    if not token or token == "在这里填写你的魔搭Token":
        raise ValueError("请先在脚本顶部 CONFIG['token'] 填写魔搭 Token")

    headers = {
        "content-type": "application/json",
        "authorization": f"Bearer {token}",
    }
    headers.update({str(k): str(v) for k, v in CONFIG.get("extra_request_headers", {}).items()})
    if args.headers_file:
        headers.update({str(k): str(v) for k, v in load_json_object(args.headers_file, "headers file").items()})

    if args.body_file:
        body = load_json_object(args.body_file, "body file")
    else:
        if not args.model or args.model == "在这里填写模型ID":
            raise ValueError("请先在脚本顶部 CONFIG['model'] 填写上游模型 ID")
        configured_body = CONFIG.get("request_body") or {}
        if not isinstance(configured_body, dict):
            raise ValueError("CONFIG['request_body'] 必须是字典")
        body = dict(configured_body)
        body["model"] = args.model
        body["stream"] = args.stream
    return headers, body


def decode_raw_headers(raw_headers: tuple[tuple[bytes, bytes], ...]) -> list[tuple[str, str]]:
    return [
        (key.decode("latin-1", errors="replace"), value.decode("latin-1", errors="replace"))
        for key, value in raw_headers
    ]


def current_runtime_sanitize(headers: dict[str, Any]) -> dict[str, str]:
    # This is intentionally identical to main.py::_sanitize_headers.
    return {str(key): sanitize_header_value(key, value) for key, value in dict(headers or {}).items()}


def print_pairs(title: str, pairs: list[tuple[str, str]]) -> None:
    print(f"\n=== {title} ({len(pairs)}) ===")
    for key, value in pairs:
        print(f"{key}: {value}")


def values_for(pairs: list[tuple[str, str]], name: str) -> list[str]:
    lowered = name.lower()
    return [value for key, value in pairs if key.lower() == lowered]


async def run(args: argparse.Namespace) -> int:
    headers, body = build_request(args)
    timeout = aiohttp.ClientTimeout(total=args.timeout)

    print(f"URL: {args.url}")
    print(f"Request stream: {body.get('stream')!r}")
    print(f"Authorization supplied: {'yes' if 'authorization' in {k.lower() for k in headers} else 'no'}")

    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.post(args.url, headers=headers, json=body, ssl=False) as response:
            print(response.headers)
            raw_pairs = decode_raw_headers(response.raw_headers)
            aiohttp_pairs = [(str(key), str(value)) for key, value in response.headers.items()]
            runtime_dict = dict(response.headers)
            runtime_dict[":status"] = str(response.status)
            sanitized = current_runtime_sanitize(runtime_dict)

            print(f"HTTP status: {response.status}")
            print_pairs("1. Socket raw_headers", raw_pairs)
            print_pairs("2. aiohttp response.headers", aiohttp_pairs)
            print("\n=== 3. dict(response.headers) + :status ===")
            print(json.dumps(runtime_dict, ensure_ascii=False, indent=2))
            print("\n=== 4. Current logged value after _sanitize_headers ===")
            print(json.dumps(sanitized, ensure_ascii=False, indent=2))

            raw_names = {key.lower() for key, _ in raw_pairs}
            logged_names = {key.lower() for key in sanitized}
            missing_after_runtime = sorted(raw_names - logged_names)
            changed_values = sorted(
                key for key, value in runtime_dict.items()
                if sanitized.get(str(key)) != str(value)
            )

            print("\n=== Comparison ===")
            print("Present on socket but absent after current runtime path:", missing_after_runtime or "none")
            print("Values changed by sanitization:", changed_values or "none")

            if args.expect:
                print("\n=== Expected headers ===")
                failed = False
                for name in args.expect:
                    raw_values = values_for(raw_pairs, name)
                    logged_values = [value for key, value in sanitized.items() if key.lower() == name.lower()]
                    state = "OK" if raw_values and logged_values else "MISSING"
                    failed = failed or state != "OK"
                    print(f"[{state}] {name}: socket={raw_values or None}, logged={logged_values or None}")
            else:
                failed = False

            preview = await response.content.read(max(0, args.read_bytes))
            print(f"\n=== Body preview ({len(preview)} bytes) ===")
            print(preview.decode(response.charset or "utf-8", errors="replace"))
            return 2 if failed else 0


def main() -> int:
    args = parse_args()
    try:
        return asyncio.run(run(args))
    except Exception as exc:
        print(f"ERROR: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
