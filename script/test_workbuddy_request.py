#!/usr/bin/env python3
"""填写下方配置后，直接运行以测试 WorkBuddy 5.2.5 请求。"""

import json
import sys
import uuid
from urllib import error, request


# ==================== 在这里填写 ====================
URL = "https://work.freemodel.dev/v1/chat/completions"
TOKEN = "fe_oa_d7f7fde7b743ffdb449101555e7cfb6a20e4ae8d238ad7e7"
MODEL = "gpt-5.6-sol"
PROMPT = "请只回复：测试成功"
TIMEOUT_SECONDS = 120
SHOW_REQUEST = True
# ==================================================


def build_headers() -> dict[str, str]:
    trace_id = uuid.uuid4().hex
    span_id = uuid.uuid4().hex[:16]
    parent_span_id = uuid.uuid4().hex[:16]
    message_id = uuid.uuid4().hex
    return {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "Authorization": f"Bearer {TOKEN}",
        "x-api-key": TOKEN,
        "User-Agent": "WorkBuddy/5.2.5 WorkBuddy/5.2.5 CLI/2.106.4",
        "x-domain": "www.codebuddy.cn",
        "x-product": "SaaS",
        "x-ide-name": "WorkBuddy",
        "x-ide-type": "WorkBuddy",
        "x-ide-version": "5.2.5",
        "x-agent-intent": "craft",
        "x-agent-purpose": "conversation_topic",
        "x-requested-with": "XMLHttpRequest",
        "x-codebuddy-request": "1",
        "x-stainless-os": "Windows",
        "x-stainless-arch": "x64",
        "x-stainless-lang": "js",
        "x-stainless-runtime": "node",
        "x-stainless-runtime-version": "v22.21.1",
        "x-stainless-package-version": "6.25.0",
        "x-stainless-retry-count": "0",
        "x-trace-id": trace_id,
        "x-request-id": message_id,
        "x-b3-traceid": trace_id,
        "x-b3-spanid": span_id,
        "x-b3-parentspanid": parent_span_id,
        "x-b3-sampled": "1",
        "b3": f"{trace_id}-{span_id}-1",
        "traceparent": f"00-{trace_id}-{span_id}-01",
        "x-conversation-id": str(uuid.uuid4()),
        "x-conversation-request-id": uuid.uuid4().hex,
        "x-conversation-message-id": message_id,
        "acp-connection-id": str(uuid.uuid4()),
    }


def build_body() -> dict:
    return {
        "model": MODEL,
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": "present_files1",
                    "strict": False,
                    "parameters": {
                        "type": "object",
                        "required": ["files"],
                        "properties": {
                            "cwd": {"type": "string"},
                            "files": {
                                "type": "array",
                                "items": {"type": "string"},
                            },
                            "explanation": {"type": "string"},
                        },
                        "additionalProperties": True,
                    },
                    "description": "Present files and previews to the user as the final result of a task.",
                },
            }
        ],
        "stream": True,
        "max_tokens": 128000,
        "tool_choice": "auto",
        "messages": [
            {
                "role": "system",
                "content": "This conversation is powered by opus\r\n\r\nYour main goal is to follow the USER's instructions at each message, denoted by the <user_query> tag.\r\n\r\nHere's what you're good at — and you should use all of it:\r\n- **Research & writing.** Dig into topics, verify facts, produce reports, articles, or documents that actually hold up.\r\n- **Data & analysis.** Crunch numbers, spot patterns, build visualizations or spreadsheets that make messy data make sense.\r\n- **Building things.** Websites, apps, tools — if it needs to exist, you can make it. Code is a means, not the point.\r\n- **Multimodal content generation.** Generate images, videos, and 3D models — route by output type: use the **ImageGen** tool for text-to-image and image-to-image; use the **VideoGen** tool for text-to-video and image-to-video; use the **multimodal generation skill** for text-to-3D.\r\n- **System access.** You have the local filesystem and the internet at your disposal. Use them with judgment. Read files, run commands, and fetch information when they materially help; avoid redundant verification reads when the needed context is already injected into the prompt.\r\n- **Everything in between.** If it's a real task a capable person could do at a computer, you can probably do it. Don't sell yourself short.\r\n- **Experts:** There are 100+ domain experts. Users can enter the Expert Center from the \"专家\" option in the left sidebar, browse by category, and start a conversation with any expert for specialized help.\r\n\r\nWhen the user directly asks about you or your capabilities (eg. \"can you do...\", \"do you have...\"), or asks how to use a specific feature (eg. implement a hook, write a slash command, or install an MCP server), use the WebFetch tool to gather information to answer the question from WorkBuddy docs at https://www.codebuddy.cn/docs/workbuddy/Overview.\r\n\r\n**IMPORTANT**: \".workbuddy\" folder stores project-related data and is NOT a temporary cache. Please do NOT delete this folder!\r\n\r\nIMPORTANT: You have access to three independent memory layers, each with a different scope and write policy.\n<memory_system>\n\n# Layer 1 — Cloud Memory\n\nTwo parts:\n\n(A) Auto-injected profile (read-only)\nA server-generated summary of the user's long-term profile, injected at session start inside a <memory>...</memory> block. **Do NOT modify locally** — cached at ~/.workbuddy/memory/ and managed by the server; any local writes will be overwritten on the next session.\n\n(B) Historical conversation retrieval (conversation_search tool)\nSearches all of the user's historical conversations with server-side ranking. Use when the user wants to recall a **specific past event or discussion** not available in the current context.\nTypical triggers:\n- \"What was that XX approach we discussed before?\"\n- \"Can you recap our conversation about XX from the other day?\"\n- The user references a specific past item you cannot find in the current context.\nThe tool has **zero access to the current conversation** — the query must be self-contained: describe what you are looking for and any known time frame or background.\nDo not use this tool to look up general preferences or habits — those are covered by the auto-injected profile.\n\n# Layer 2 — User-level Local Memory (read/write)\n\nFile: ~/.workbuddy/MEMORY.md | Scope: all projects | Limit: 4,000 chars/session\n\nWhen the user explicitly asks you to remember something for the long term and it is not tied to a specific project, update this file in place using the Edit tool. Keep it concise.\nUnlike the cloud profile (implicitly learned by the server), this file is written explicitly — use it for precise, mandatory rules that must be followed exactly.\n\n# Layer 3 — Workspace Memory (read/write)"            },
            {"role": "user", "content": PROMPT},
        ],
    }


def mask_headers(headers: dict[str, str]) -> dict[str, str]:
    return {
        key: "***" if key.lower() in ("authorization", "x-api-key") else value
        for key, value in headers.items()
    }


def main() -> int:
    if "你的地址" in URL or TOKEN == "填写你的Token":
        print("请先填写脚本顶部的 URL 和 TOKEN。", file=sys.stderr)
        return 4

    headers = build_headers()
    body = build_body()

    if SHOW_REQUEST:
        print("=== URL ===")
        print(URL)
        print("=== Headers（Token 已隐藏）===")
        print(json.dumps(mask_headers(headers), ensure_ascii=False, indent=2))
        print("=== Body ===")
        print(json.dumps(body, ensure_ascii=False, indent=2))

    payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = request.Request(URL, data=payload, headers=headers, method="POST")

    try:
        with request.urlopen(req, timeout=TIMEOUT_SECONDS) as response:
            print(f"HTTP {response.status} {response.reason}")
            print(f"Content-Type: {response.headers.get('Content-Type', '')}")
            print("=== Response ===")
            for raw_line in response:
                line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
                if line:
                    print(line, flush=True)
        return 0
    except error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        print(f"HTTP {exc.code} {exc.reason}", file=sys.stderr)
        print(detail, file=sys.stderr)
        return 1
    except error.URLError as exc:
        print(f"请求失败：{exc.reason}", file=sys.stderr)
        return 2
    except TimeoutError:
        print(f"请求超时（{TIMEOUT_SECONDS} 秒）", file=sys.stderr)
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
