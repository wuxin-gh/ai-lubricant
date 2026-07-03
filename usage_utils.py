import json
import re
from typing import Callable

from loguru import logger


_BUILTIN_TOKENIZER_RULES = [
    {
        "name": "OpenAI-like",
        "enabled": True,
        "pattern": r"^(gpt|o[134]|chatgpt)-",
        "type": "tiktoken",
        "encoding": "cl100k_base",
    },
]
_DEFAULT_TOKENIZER_RULE = {"type": "chars", "chars_per_token": 2}
_tokenizer_rules_getter: Callable[[], list[dict]] | None = None


def set_tokenizer_rules_getter(getter: Callable[[], list[dict]] | None) -> None:
    global _tokenizer_rules_getter
    _tokenizer_rules_getter = getter


def tokenizer_rules() -> list[dict]:
    custom_rules = []
    if _tokenizer_rules_getter is not None:
        try:
            rules = _tokenizer_rules_getter()
        except Exception as e:
            logger.warning(f"tokenizer 规则读取失败: error={e}")
            rules = []
        custom_rules = rules if isinstance(rules, list) else []
    return [*custom_rules, *_BUILTIN_TOKENIZER_RULES]


def resolve_tokenizer_rule(model: str) -> dict:
    model = model or ""
    for rule in tokenizer_rules():
        if not isinstance(rule, dict) or rule.get("enabled") is False:
            continue
        pattern = str(rule.get("pattern") or "")
        if not pattern:
            continue
        try:
            if re.search(pattern, model):
                return rule
        except re.error as e:
            logger.warning(f"tokenizer 规则正则无效: name={rule.get('name')}, pattern={pattern}, error={e}")
            continue
    return dict(_DEFAULT_TOKENIZER_RULE)


def estimate_chars_tokens(text: str, rule: dict) -> int:
    try:
        chars_per_token = float(rule.get("chars_per_token") or 2)
    except (TypeError, ValueError):
        chars_per_token = 2
    if chars_per_token <= 0:
        chars_per_token = 2
    return max(1, int((len(text) + chars_per_token - 1) // chars_per_token))


def estimate_tiktoken_tokens(text: str, rule: dict) -> int | None:
    try:
        import tiktoken
    except ImportError:
        return None
    encoding_name = str(rule.get("encoding") or "cl100k_base")
    try:
        encoding = tiktoken.get_encoding(encoding_name)
    except Exception as e:
        logger.warning(f"tiktoken encoding 不可用: encoding={encoding_name}, error={e}")
        return None
    return len(encoding.encode(text))


def request_part_to_text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def estimate_request_part_tokens(model: str, value) -> int:
    text = request_part_to_text(value)
    if not text:
        return 0
    rule = resolve_tokenizer_rule(model)
    if rule.get("type") == "tiktoken":
        tokens = estimate_tiktoken_tokens(text, rule)
        if tokens is not None:
            return max(1, tokens)
    return estimate_chars_tokens(text, rule)


def estimate_tokens_from_text(text: str) -> int:
    return estimate_request_part_tokens("", text)


def content_to_text(content) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                parts.append(str(item.get("text") or item.get("content") or item.get("input") or ""))
        return "\n".join(parts)
    return json.dumps(content, ensure_ascii=False)


def estimate_usage(request_body: dict | None, response_body: dict | None) -> dict:
    prompt_text = ""
    if isinstance(request_body, dict):
        prompt_text += content_to_text(request_body.get("system"))
        for message in request_body.get("messages") or []:
            if isinstance(message, dict):
                prompt_text += "\n" + content_to_text(message.get("content"))
                if message.get("tool_calls"):
                    prompt_text += "\n" + json.dumps(message.get("tool_calls"), ensure_ascii=False)
        if request_body.get("tools"):
            prompt_text += "\n" + json.dumps(request_body.get("tools"), ensure_ascii=False)

    completion_text = ""
    if isinstance(response_body, dict):
        choices = response_body.get("choices") or []
        if choices:
            message = (choices[0] or {}).get("message") or {}
            completion_text += content_to_text(message.get("content"))
            completion_text += content_to_text(message.get("reasoning_content"))
            if message.get("tool_calls"):
                completion_text += "\n" + json.dumps(message.get("tool_calls"), ensure_ascii=False)
        for block in response_body.get("content") or []:
            if isinstance(block, dict):
                completion_text += content_to_text(block.get("text") or block.get("content") or block.get("input"))
        for event in response_body.get("events") or []:
            for data in _stream_payloads(event):
                delta = data.get("delta") or {}
                completion_text += content_to_text(delta.get("text") or delta.get("partial_json"))
                if data.get("content_block"):
                    completion_text += content_to_text(data.get("content_block"))
                if data.get("message"):
                    completion_text += content_to_text((data.get("message") or {}).get("content"))

    prompt = estimate_tokens_from_text(prompt_text)
    completion = estimate_tokens_from_text(completion_text)
    return {"prompt_tokens": prompt, "completion_tokens": completion, "total_tokens": prompt + completion, "cached_tokens": 0, "cache_creation_tokens": 0, "reasoning_tokens": 0}


def _stream_payloads(chunk) -> list[dict]:
    if isinstance(chunk, dict):
        return [chunk]
    if not isinstance(chunk, str):
        return []
    try:
        from message_utils import iter_sse_payloads
    except Exception:
        return []
    return [payload for payload in iter_sse_payloads(chunk) if isinstance(payload, dict)]


def usage_value(usage: dict, *keys: str) -> int:
    for key in keys:
        value = usage
        for part in key.split("."):
            if not isinstance(value, dict):
                value = None
                break
            value = value.get(part)
        if value is not None:
            try:
                return int(value)
            except (TypeError, ValueError):
                return 0
    return 0


def normalize_usage(usage: dict | None) -> dict:
    usage = usage or {}
    native_usage = usage.get("nativeUsage") if isinstance(usage.get("nativeUsage"), dict) else {}
    source = {**native_usage, **usage}
    prompt = usage_value(source, "prompt_tokens", "input_tokens", "promptTokens", "inputTokens")
    completion = usage_value(source, "completion_tokens", "output_tokens", "completionTokens", "outputTokens")
    cached = usage_value(
        source,
        "cached_tokens",
        "cache_read_input_tokens",
        "prompt_tokens_details.cached_tokens",
        "input_tokens_details.cached_tokens",
    )
    cache_creation = usage_value(
        source,
        "cache_creation_tokens",
        "cache_creation_input_tokens",
        "prompt_tokens_details.cache_creation_input_tokens",
        "prompt_tokens_details.cache_creation_tokens",
        "input_tokens_details.cache_creation_tokens",
        "input_tokens_details.cache_creation_input_tokens",
    )
    reasoning = usage_value(
        source,
        "reasoning_tokens",
        "completion_tokens_details.reasoning_tokens",
        "output_tokens_details.reasoning_tokens",
    )
    upstream_total = usage_value(
        source,
        "total_tokens",
        "total",
        "usage.total_tokens",
        "usage.total",
    )
    total = upstream_total if upstream_total > 0 else prompt + completion
    return {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": total,
        "cached_tokens": cached,
        "cache_creation_tokens": cache_creation,
        "reasoning_tokens": reasoning,
    }


def merge_usage(current: dict | None, incoming: dict | None) -> dict:
    """合并两个 usage 字典，仅用 incoming 中的非零值更新 current。"""
    if not isinstance(incoming, dict):
        return dict(current or {})
    merged = dict(current or {})
    for key, value in incoming.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = merge_usage(merged[key], value)
        elif value is not None and value != 0:
            merged[key] = value
    return merged
