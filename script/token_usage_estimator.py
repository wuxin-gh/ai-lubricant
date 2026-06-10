#!/usr/bin/env python3
"""Standalone model-driven token estimator for manual debugging.

Edit the variables in the DEBUG INPUT section, then run:

  python script/token_usage_estimator.py

This script intentionally does not import project runtime modules.
"""
from __future__ import annotations

import json
import math
import re
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any


# ==================== DEBUG INPUT ====================

REQUEST_BODY: dict = {}
REQUEST_BODY_FILE = "script/request.json"
ALLOW_TRAILING_TEXT = True

# 为空时使用 REQUEST_BODY["model"]；ACTUAL_MODEL_NAME 优先于 REQUEST_MODEL_NAME。
REQUEST_MODEL_NAME = ""
ACTUAL_MODEL_NAME = ""
FALLBACK_ENCODING = "o200k_base"

# 是否批量跑 script/test_data/*.json 并和已知上游 prompt_tokens 对比。
RUN_TEST_DATA_BATCH = True
TEST_DATA_DIR = "script/test_data"
TEST_DATA_EXPECTED_PROMPT_TOKENS = {
    "1.json": 68565,
    "2.json": 41303,
    "3.json": 220712,
    "4.json": 15309,
    "5.json": 89143,
    "6.json": 6675,
    "7.json": 202562,
    "8.json": 99760,
}

# 额外 debug 输出，不作为最终推荐值。
DEBUG_ENCODINGS = ["cl100k_base", "o200k_base"]
CHARS_PER_TOKEN = 2.0

# 模型驱动规则。上面的规则优先级更高；不要按渠道写规则。
MODEL_TOKENIZER_RULES = [
    {
        "name": "gpt-o200k",
        "pattern": r"^(?:\[[^\]]+\])?(?:gpt-4o|gpt-4\.1|gpt-5|o[134])",
        "encoding": "o200k_base",
        "chat_format": "openai_chat",
        "tools_format": "openai_cookbook",
        # gpt-5.5 这类上游对历史 assistant.tool_calls / 顶层 tools 的计入通常低于原始 JSON 全量，
        # 用模型族权重做保守估算，不按渠道特化。
        "assistant_tool_calls_weight": 0.9,
        "tools_weight": 0.9,
    },
    {
        "name": "gpt-cl100k",
        "pattern": r"^(?:\[[^\]]+\])?(?:gpt-3\.5|gpt-4(?!o)|text-embedding)",
        "encoding": "cl100k_base",
        "chat_format": "openai_chat",
        "tools_format": "openai_cookbook",
        "assistant_tool_calls_weight": 1.0,
        "tools_weight": 1.0,
    },
    {
        "name": "claude-anthropic",
        "pattern": r"^(?:\[[^\]]+\])?(?:claude|anthropic)",
        "encoding": "cl100k_base",
        "chat_format": "anthropic_text",
        "tools_format": "json_schema_text",
        "assistant_tool_calls_weight": 1.0,
        "tools_weight": 1.0,
    },
    {
        "name": "gemini",
        "pattern": r"^(?:\[[^\]]+\])?(?:gemini)",
        "encoding": "o200k_base",
        "chat_format": "content_text",
        "tools_format": "json_schema_text",
        "assistant_tool_calls_weight": 1.0,
        "tools_weight": 1.0,
    },
    {
        "name": "openai-compatible-o200k",
        "pattern": r"^(?:\[[^\]]+\])?(?:qwen|deepseek|kimi|moonshot|glm|yi|doubao|hunyuan|ernie)",
        "encoding": "o200k_base",
        "chat_format": "openai_chat",
        "tools_format": "openai_cookbook",
        "assistant_tool_calls_weight": 1.0,
        "tools_weight": 1.0,
    },
    {
        "name": "fallback-o200k-openai-chat",
        "pattern": r".*",
        "encoding": "o200k_base",
        "chat_format": "openai_chat",
        "tools_format": "openai_cookbook",
        "assistant_tool_calls_weight": 1.0,
        "tools_weight": 1.0,
    },
]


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


def normalize_model_name(model: str) -> str:
    model = str(model or "").strip()
    # 去掉展示前缀：[浣溪沙]gpt-5.5 -> gpt-5.5
    model = re.sub(r"^\[[^\]]+\]", "", model).strip()
    return model


def resolve_model_rule(model: str) -> dict:
    normalized = normalize_model_name(model)
    for rule in MODEL_TOKENIZER_RULES:
        try:
            if re.search(rule["pattern"], normalized, re.IGNORECASE):
                return {**rule, "model": model, "normalized_model": normalized}
        except re.error:
            continue
    return {**MODEL_TOKENIZER_RULES[-1], "model": model, "normalized_model": normalized}


def tiktoken_encoding_by_rule(rule: dict):
    import tiktoken
    encoding_name = rule.get("encoding") or FALLBACK_ENCODING
    return tiktoken.get_encoding(encoding_name)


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


def count_text_tokens(text: str, rule_or_encoding: dict | str) -> int:
    if isinstance(rule_or_encoding, dict):
        enc = tiktoken_encoding_by_rule(rule_or_encoding)
    else:
        import tiktoken
        enc = tiktoken.get_encoding(rule_or_encoding)
    return len(enc.encode(text or ""))


def chars_tokens(text: str, chars_per_token: float = CHARS_PER_TOKEN) -> int:
    if not text:
        return 0
    if chars_per_token <= 0:
        chars_per_token = 2.0
    return max(1, int(math.ceil(len(text) / chars_per_token)))


def split_openai_chat_message_tokens(messages: list[dict], rule: dict) -> tuple[int, int]:
    enc = tiktoken_encoding_by_rule(rule)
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
                # 单独拆出，按模型规则决定计入权重。
                assistant_tool_calls_total += len(enc.encode(compact_json(value)))
                continue
            base_total += len(enc.encode(str(value)))
            if key == "name":
                base_total += tokens_per_name
    base_total += 3
    return base_total, assistant_tool_calls_total


def count_openai_tools_tokens(tools: list[dict], rule: dict) -> int:
    if not tools:
        return 0
    enc = tiktoken_encoding_by_rule(rule)

    # OpenAI cookbook-style tool schema constants.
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
        total += len(enc.encode(f"{name}:{description}"))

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
                total += len(enc.encode(f"{key}:{prop_type}:{prop_description}"))
                enum = prop.get("enum")
                if isinstance(enum, list) and enum:
                    total += enum_init
                    for item in enum:
                        total += enum_item + len(enc.encode(str(item)))
    total += func_end
    return total


def count_json_schema_text_tokens(tools: list[dict], rule: dict) -> int:
    if not tools:
        return 0
    return count_text_tokens(compact_json(tools), rule)


def openai_chat_prompt_tokens(messages: list[dict], tools: list[dict], rule: dict) -> tuple[int, int, int, int]:
    base_message_tokens, assistant_tool_calls_tokens = split_openai_chat_message_tokens(messages, rule)
    tools_tokens = count_openai_tools_tokens(tools, rule)
    weighted_assistant_tool_calls = round(assistant_tool_calls_tokens * float(rule.get("assistant_tool_calls_weight", 1.0)))
    weighted_tools = round(tools_tokens * float(rule.get("tools_weight", 1.0)))
    message_tokens = base_message_tokens + weighted_assistant_tool_calls
    return message_tokens + weighted_tools, message_tokens, weighted_tools, assistant_tool_calls_tokens


def content_text_prompt_tokens(messages: list[dict], tools: list[dict], rule: dict) -> tuple[int, int, int]:
    parts: list[str] = []
    for message in messages or []:
        if not isinstance(message, dict):
            continue
        role = message.get("role") or "message"
        parts.append(f"<{role}>\n{content_to_text(message.get('content'))}\n</{role}>")
        if message.get("tool_calls"):
            parts.append(f"<tool_calls>\n{compact_json(message.get('tool_calls'))}\n</tool_calls>")
    message_tokens = count_text_tokens("\n\n".join(parts), rule)
    tools_tokens = count_json_schema_text_tokens(tools, rule)
    weighted_tools = round(tools_tokens * float(rule.get("tools_weight", 1.0)))
    return message_tokens + weighted_tools, message_tokens, weighted_tools


def estimate_prompt_tokens_by_model(messages: list[dict], tools: list[dict], model: str) -> tuple[int, int, int, dict]:
    rule = resolve_model_rule(model)
    chat_format = rule.get("chat_format")
    if chat_format == "openai_chat":
        total, message_tokens, tool_tokens, assistant_tool_calls_tokens = openai_chat_prompt_tokens(messages, tools, rule)
        rule = {**rule, "assistant_tool_calls_tokens": assistant_tool_calls_tokens}
        return total, message_tokens, tool_tokens, rule
    # claude/gemini/unknown text-ish fallback by model rule.
    total, message_tokens, tool_tokens = content_text_prompt_tokens(messages, tools, rule)
    return total, message_tokens, tool_tokens, rule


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
    request_model = request_model or str(body.get("model") or "") or "unknown"
    final_model = actual_model or request_model
    messages = body.get("messages") if isinstance(body.get("messages"), list) else []
    tools = body.get("tools") if isinstance(body.get("tools"), list) else []
    prompt_text, breakdown = current_main_prompt_text(body)

    final_tokens, final_message_tokens, final_tool_tokens, rule = estimate_prompt_tokens_by_model(messages, tools, final_model)

    rows: list[EstimateRow] = [
        EstimateRow(
            "model_rule_final",
            final_tokens,
            "model-driven estimator selected by model name",
            (
                f"rule={rule.get('name')}, model={final_model!r}, normalized={rule.get('normalized_model')!r}, "
                f"encoding={rule.get('encoding')}, chat_format={rule.get('chat_format')}, tools_format={rule.get('tools_format')}, "
                f"messages={final_message_tokens}, tools={final_tool_tokens}, "
                f"assistant_tool_calls_raw={rule.get('assistant_tool_calls_tokens', 0)}, "
                f"assistant_tool_calls_weight={rule.get('assistant_tool_calls_weight')}, tools_weight={rule.get('tools_weight')}"
            ),
        )
    ]

    # Debug rows：不作为最终推荐值。
    for encoding_name in DEBUG_ENCODINGS:
        debug_rule = {**rule, "encoding": encoding_name, "assistant_tool_calls_weight": 1.0, "tools_weight": 1.0}
        if rule.get("chat_format") == "openai_chat":
            total, msg, tool, ast = openai_chat_prompt_tokens(messages, tools, debug_rule)
            rows.append(EstimateRow(
                f"debug_openai_chat_full_{encoding_name}",
                total,
                "OpenAI chat + tools with full weights for comparison",
                f"encoding={encoding_name}, messages={msg}, tools={tool}, assistant_tool_calls_raw={ast}",
            ))
        rows.append(EstimateRow(
            f"debug_tools_schema_text_{encoding_name}",
            count_text_tokens(compact_json(tools), encoding_name) if tools else 0,
            "tools compact JSON text tokens; debug only",
            f"tools_count={len(tools)}",
        ))
        rows.append(EstimateRow(
            f"debug_prompt_text_{encoding_name}",
            count_text_tokens(prompt_text, encoding_name),
            "current main.py fallback prompt text shape; debug only",
        ))

    rows.append(EstimateRow(
        "debug_current_main_chars_fallback",
        chars_tokens(prompt_text, 2.0),
        "current main.py fallback shape with chars/2; debug only",
    ))

    estimates = [asdict(row) for row in rows]
    return {
        "request_model": request_model,
        "actual_model": actual_model or None,
        "resolved_rule": {k: v for k, v in rule.items() if k not in {"pattern"}},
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
            "rule": result["resolved_rule"].get("name"),
            "messages_count": result["messages_count"],
            "tools_count": result["tools_count"],
        })
    abs_diffs = [abs(row["diff"]) for row in rows]
    return {
        "final_calc": "model_rule_final",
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
