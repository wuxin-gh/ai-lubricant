#!/usr/bin/env python3
"""Standalone OpenAI-style request token estimator for manual debugging.

Edit the variables in the DEBUG INPUT section, then run:

  python script/token_usage_estimator.py

This script intentionally does not import project runtime modules.
"""
from __future__ import annotations

import json
import math
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any


# ==================== DEBUG INPUT ====================

REQUEST_BODY: dict = {}
REQUEST_BODY_FILE = "script/request.json"
ALLOW_TRAILING_TEXT = True

# 为空时使用 REQUEST_BODY["model"]；如果模型名 tiktoken 不认识，会回退到 FALLBACK_ENCODING。
REQUEST_MODEL_NAME = ""
ACTUAL_MODEL_NAME = ""
FALLBACK_ENCODING = "o200k_base"

# 是否批量跑 script/test_data/*.json 并和已知上游 prompt_tokens 对比。
RUN_TEST_DATA_BATCH = True
TEST_DATA_DIR = "script/test_data"
TEST_DATA_EXPECTED_PROMPT_TOKENS = {
    "1.json": 68565,
    "2.json": 41303 ,
    "3.json": 220712 ,
    "4.json": 15309 ,
    "5.json": 89143 ,
    "6.json": 6675  ,
    "7.json": 202562   ,
    "8.json": 99760   ,
}

# 额外 debug 输出，不作为最终推荐值。
DEBUG_ENCODINGS = ["cl100k_base", "o200k_base"]
CHARS_PER_TOKEN = 2.0


# ==================== CORE CODE ====================

PROJECT_ROOT = Path(__file__).resolve().parents[1]


@dataclass
class EstimateRow:
    name: str
    tokens: int
    basis: str
    notes: str = ""


def compact_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def pretty_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2)


def load_body_from_text(text: str) -> dict:
    stripped = text.lstrip("﻿\n\r\t ")
    body, end = json.JSONDecoder().raw_decode(stripped)
    if not isinstance(body, dict):
        raise ValueError("Top-level JSON must be an object")
    trailing = stripped[end:].strip()
    if trailing and not ALLOW_TRAILING_TEXT:
        raise ValueError("Trailing text after JSON detected; set ALLOW_TRAILING_TEXT=True to ignore it")
    return body


def load_debug_body() -> dict:
    if REQUEST_BODY:
        return REQUEST_BODY
    if not REQUEST_BODY_FILE:
        raise ValueError("Set REQUEST_BODY or REQUEST_BODY_FILE first")
    path = Path(REQUEST_BODY_FILE)
    if not path.is_absolute():
        path = PROJECT_ROOT / path
    return load_body_from_text(path.read_text(encoding="utf-8"))


def tiktoken_encoding_for_model(model: str):
    import tiktoken
    try:
        return tiktoken.encoding_for_model(model)
    except KeyError:
        return tiktoken.get_encoding(FALLBACK_ENCODING)


def tiktoken_encoding(encoding_name: str):
    import tiktoken
    return tiktoken.get_encoding(encoding_name)


def count_openai_chat_messages_tokens(messages: list[dict], model: str = "gpt-4o-mini") -> int:
    encoding = tiktoken_encoding_for_model(model)
    tokens_per_message = 3
    tokens_per_name = 1

    total = 0
    for message in messages or []:
        if not isinstance(message, dict):
            continue
        total += tokens_per_message
        for key, value in message.items():
            total += len(encoding.encode(str(value)))
            if key == "name":
                total += tokens_per_name
    total += 3
    return total


def count_openai_chat_messages_tokens_by_encoding(messages: list[dict], encoding_name: str) -> int:
    encoding = tiktoken_encoding(encoding_name)
    tokens_per_message = 3
    tokens_per_name = 1

    total = 0
    for message in messages or []:
        if not isinstance(message, dict):
            continue
        total += tokens_per_message
        for key, value in message.items():
            total += len(encoding.encode(str(value)))
            if key == "name":
                total += tokens_per_name
    total += 3
    return total


def split_openai_chat_message_tokens(messages: list[dict], model: str = "gpt-4o-mini") -> tuple[int, int]:
    encoding = tiktoken_encoding_for_model(model)
    tokens_per_message = 3
    tokens_per_name = 1

    base_total = 0
    assistant_tool_calls_total = 0
    for message in messages or []:
        if not isinstance(message, dict):
            continue
        base_total += tokens_per_message
        for key, value in message.items():
            if key == "tool_calls" and message.get("role") == "assistant":
                assistant_tool_calls_total += len(encoding.encode(compact_json(value)))
                continue
            base_total += len(encoding.encode(str(value)))
            if key == "name":
                base_total += tokens_per_name
    base_total += 3
    return base_total, assistant_tool_calls_total


def count_openai_tools_tokens(tools: list[dict], model: str = "gpt-4o-mini") -> int:
    if not tools:
        return 0
    encoding = tiktoken_encoding_for_model(model)

    func_init = 7
    prop_init = 3
    prop_key = 3
    enum_init = -3
    enum_item = 3
    func_end = 12

    total = 0
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        function = tool.get("function") if isinstance(tool.get("function"), dict) else tool
        total += func_init
        name = str(function.get("name") or "")
        description = str(function.get("description") or "").rstrip(".")
        total += len(encoding.encode(f"{name}:{description}"))

        parameters = function.get("parameters") if isinstance(function.get("parameters"), dict) else {}
        properties = parameters.get("properties") if isinstance(parameters.get("properties"), dict) else {}
        if properties:
            total += prop_init
            for key, prop in properties.items():
                if not isinstance(prop, dict):
                    continue
                total += prop_key
                prop_type = str(prop.get("type") or "")
                prop_description = str(prop.get("description") or "").rstrip(".")
                total += len(encoding.encode(f"{key}:{prop_type}:{prop_description}"))
                enum = prop.get("enum")
                if isinstance(enum, list) and enum:
                    total += enum_init
                    for item in enum:
                        total += enum_item + len(encoding.encode(str(item)))
    total += func_end
    return total


def count_openai_tools_tokens_by_encoding(tools: list[dict], encoding_name: str) -> int:
    if not tools:
        return 0
    encoding = tiktoken_encoding(encoding_name)

    func_init = 7
    prop_init = 3
    prop_key = 3
    enum_init = -3
    enum_item = 3
    func_end = 12

    total = 0
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        function = tool.get("function") if isinstance(tool.get("function"), dict) else tool
        total += func_init
        name = str(function.get("name") or "")
        description = str(function.get("description") or "").rstrip(".")
        total += len(encoding.encode(f"{name}:{description}"))

        parameters = function.get("parameters") if isinstance(function.get("parameters"), dict) else {}
        properties = parameters.get("properties") if isinstance(parameters.get("properties"), dict) else {}
        if properties:
            total += prop_init
            for key, prop in properties.items():
                if not isinstance(prop, dict):
                    continue
                total += prop_key
                prop_type = str(prop.get("type") or "")
                prop_description = str(prop.get("description") or "").rstrip(".")
                total += len(encoding.encode(f"{key}:{prop_type}:{prop_description}"))
                enum = prop.get("enum")
                if isinstance(enum, list) and enum:
                    total += enum_init
                    for item in enum:
                        total += enum_item + len(encoding.encode(str(item)))
    total += func_end
    return total


def count_openai_chat_prompt_tokens(messages: list[dict], tools: list[dict], model: str = "gpt-4o-mini") -> tuple[int, int, int]:
    base_message_tokens, assistant_tool_calls_tokens = split_openai_chat_message_tokens(messages, model)
    tools_tokens = count_openai_tools_tokens(tools, model)
    weighted_assistant_tool_calls = round(assistant_tool_calls_tokens * 0.9)
    weighted_tools = round(tools_tokens * 0.9)
    return base_message_tokens + weighted_assistant_tool_calls + weighted_tools, base_message_tokens + weighted_assistant_tool_calls, weighted_tools


def chars_tokens(text: str, chars_per_token: float = CHARS_PER_TOKEN) -> int:
    if not text:
        return 0
    if chars_per_token <= 0:
        chars_per_token = 2.0
    return max(1, int(math.ceil(len(text) / chars_per_token)))


def count_text_tokens(text: str, encoding_name: str) -> int:
    return len(tiktoken_encoding(encoding_name).encode(text or ""))


def content_to_text(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                parts.append(str(item.get("text") or item.get("content") or item.get("input") or ""))
        return "\n".join(parts)
    return json.dumps(content, ensure_ascii=False)


def current_main_prompt_text(request_body: dict) -> tuple[str, dict[str, int]]:
    prompt_text = content_to_text(request_body.get("system"))
    breakdown = {
        "system_chars": len(prompt_text),
        "message_content_chars": 0,
        "message_tool_calls_chars": 0,
        "tools_chars": 0,
    }
    for message in request_body.get("messages") or []:
        if not isinstance(message, dict):
            continue
        part = "\n" + content_to_text(message.get("content"))
        prompt_text += part
        breakdown["message_content_chars"] += len(part)
        if message.get("tool_calls"):
            part = "\n" + json.dumps(message.get("tool_calls"), ensure_ascii=False)
            prompt_text += part
            breakdown["message_tool_calls_chars"] += len(part)
    if request_body.get("tools"):
        part = "\n" + json.dumps(request_body.get("tools"), ensure_ascii=False)
        prompt_text += part
        breakdown["tools_chars"] = len(part)
    breakdown["prompt_text_chars"] = len(prompt_text)
    return prompt_text, breakdown


def build_estimates(body: dict, request_model: str = "", actual_model: str = "") -> dict:
    request_model = request_model or str(body.get("model") or "gpt-4o-mini")
    final_model = actual_model or request_model
    messages = body.get("messages") if isinstance(body.get("messages"), list) else []
    tools = body.get("tools") if isinstance(body.get("tools"), list) else []
    prompt_text, breakdown = current_main_prompt_text(body)

    rows: list[EstimateRow] = []
    final_tokens, final_message_tokens, final_tool_tokens = count_openai_chat_prompt_tokens(messages, tools, final_model)
    rows.append(EstimateRow(
        "openai_chat_formula_final_model",
        final_tokens,
        "tiktoken chat messages formula with assistant tool_calls and top-level tools weighted at 0.9",
        f"model={final_model!r}, messages={final_message_tokens}, tools={final_tool_tokens}, fallback_encoding={FALLBACK_ENCODING}",
    ))

    rows.append(EstimateRow(
        "openai_chat_messages_only_final_model",
        final_message_tokens,
        "tiktoken chat messages formula only; debug only",
        f"model={final_model!r}, fallback_encoding={FALLBACK_ENCODING}",
    ))

    rows.append(EstimateRow(
        "openai_tools_formula_final_model",
        final_tool_tokens,
        "OpenAI cookbook-style tools formula only; debug only",
        f"model={final_model!r}, tools_count={len(tools)}, fallback_encoding={FALLBACK_ENCODING}",
    ))

    for weight in (0.25, 0.5, 0.75):
        weighted_tools = round(final_tool_tokens * weight)
        rows.append(EstimateRow(
            f"openai_chat_formula_tools_weight_{weight:g}",
            final_message_tokens + weighted_tools,
            "messages formula + weighted tools formula; debug calibration only",
            f"model={final_model!r}, messages={final_message_tokens}, tools={final_tool_tokens}*{weight:g}={weighted_tools}",
        ))

    if actual_model:
        req_total, req_message_tokens, req_tool_tokens = count_openai_chat_prompt_tokens(messages, tools, request_model)
        rows.append(EstimateRow(
            "openai_chat_formula_request_model",
            req_total,
            "same messages + tools formula, using request model for comparison",
            f"model={request_model!r}, messages={req_message_tokens}, tools={req_tool_tokens}, fallback_encoding={FALLBACK_ENCODING}",
        ))

    for encoding_name in DEBUG_ENCODINGS:
        msg_tokens = count_openai_chat_messages_tokens_by_encoding(messages, encoding_name)
        tool_tokens = count_openai_tools_tokens_by_encoding(tools, encoding_name)
        rows.append(EstimateRow(
            f"openai_chat_formula_{encoding_name}",
            msg_tokens + tool_tokens,
            "same messages + tools formula, forced encoding for comparison",
            f"encoding={encoding_name}, messages={msg_tokens}, tools={tool_tokens}",
        ))

    for encoding_name in DEBUG_ENCODINGS:
        tools_tokens = count_text_tokens(compact_json(tools), encoding_name) if tools else 0
        rows.append(EstimateRow(
            f"tools_schema_{encoding_name}",
            tools_tokens,
            "top-level tools schema only; debug only, not included in final formula",
            f"tools_count={len(tools)}",
        ))

    for encoding_name in DEBUG_ENCODINGS:
        rows.append(EstimateRow(
            f"prompt_text_{encoding_name}",
            count_text_tokens(prompt_text, encoding_name),
            "current main.py fallback prompt text shape; debug only",
        ))

    rows.append(EstimateRow(
        "current_main_chars_fallback",
        chars_tokens(prompt_text, 2.0),
        "current main.py fallback shape with chars/2; debug only",
    ))

    estimates = [asdict(row) for row in rows]
    return {
        "request_model": request_model,
        "actual_model": actual_model or None,
        "final_recommended": estimates[0],
        "messages_count": len(messages),
        "tools_count": len(tools),
        "breakdown": breakdown,
        "estimates": estimates,
    }


def test_data_batch() -> dict:
    path = Path(TEST_DATA_DIR)
    if not path.is_absolute():
        path = PROJECT_ROOT / path
    rows = []
    for file_name, expected in TEST_DATA_EXPECTED_PROMPT_TOKENS.items():
        body = load_body_from_text((path / file_name).read_text(encoding="utf-8"))
        result = build_estimates(body, REQUEST_MODEL_NAME, ACTUAL_MODEL_NAME)
        final = result["final_recommended"]
        estimate_tokens = int(final["tokens"])
        diff = estimate_tokens - expected
        rows.append({
            "file": file_name,
            "expected_prompt_tokens": expected,
            "estimated_prompt_tokens": estimate_tokens,
            "diff": diff,
            "diff_pct": round(diff / expected * 100, 4) if expected else 0,
            "final_name": final["name"],
            "messages_count": result["messages_count"],
            "tools_count": result["tools_count"],
        })
    abs_diffs = [abs(row["diff"]) for row in rows]
    return {
        "final_calc": "openai_chat_formula_final_model",
        "mean_abs_diff": round(sum(abs_diffs) / len(abs_diffs), 2) if abs_diffs else 0,
        "max_abs_diff": max(abs_diffs) if abs_diffs else 0,
        "rows": rows,
    }


def main() -> None:
    if RUN_TEST_DATA_BATCH:
        print(json.dumps(test_data_batch(), ensure_ascii=False, indent=2))
        return
    body = load_debug_body()
    result = build_estimates(body, REQUEST_MODEL_NAME, ACTUAL_MODEL_NAME)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
