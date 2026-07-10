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


def _usage_value_with_key(usage: dict, *keys: str) -> tuple[int, str | None]:
    """同 usage_value，但额外返回命中的 key（便于判断 token 来源口径）。"""
    for key in keys:
        value = usage
        for part in key.split("."):
            if not isinstance(value, dict):
                value = None
                break
            value = value.get(part)
        if value is not None:
            try:
                return int(value), key
            except (TypeError, ValueError):
                return 0, key
    return 0, None


def _usage_sum_value_with_key(usage: dict, *keys: str) -> tuple[int, str | None]:
    """同 usage_sum_value，但额外返回命中的 key。"""
    for key in keys:
        value = usage
        for part in key.split("."):
            if not isinstance(value, dict):
                value = None
                break
            value = value.get(part)
        if value is None:
            continue
        if isinstance(value, dict):
            total = 0
            stack = list(value.values())
            while stack:
                item = stack.pop()
                if isinstance(item, dict):
                    stack.extend(item.values())
                    continue
                try:
                    total += int(item)
                except (TypeError, ValueError):
                    continue
            if total:
                return total, key
            continue
        try:
            scalar = int(value)
        except (TypeError, ValueError):
            scalar = 0
        if scalar:
            return scalar, key
    return 0, None


def usage_value(usage: dict, *keys: str) -> int:
    value, _ = _usage_value_with_key(usage, *keys)
    return value


def usage_sum_value(usage: dict, *keys: str) -> int:
    """Return the first non-zero scalar value, or sum numeric leaves of a dict value.

    Some upstreams expose cache write as a scalar (cache_creation_tokens), while
    Anthropic-style payloads may expose cache_creation as a breakdown object, e.g.
    {ephemeral_5m_input_tokens, ephemeral_1h_input_tokens}.
    """
    for key in keys:
        value = usage
        for part in key.split("."):
            if not isinstance(value, dict):
                value = None
                break
            value = value.get(part)
        if value is None:
            continue
        if isinstance(value, dict):
            total = 0
            stack = list(value.values())
            while stack:
                item = stack.pop()
                if isinstance(item, dict):
                    stack.extend(item.values())
                    continue
                try:
                    total += int(item)
                except (TypeError, ValueError):
                    continue
            if total:
                return total
            continue
        try:
            scalar = int(value)
        except (TypeError, ValueError):
            scalar = 0
        if scalar:
            return scalar
    return 0


def _input_field_is_total_input(input_key: str | None, cached_key: str | None, cache_creation_key: str | None) -> bool:
    """判断命中的 input 字段是否已经是“总输入”。

    口径：total_tokens = 总输入 + 输出。

    - OpenAI chat: prompt_tokens 本身就是总输入，prompt_tokens_details.* 只是明细。
    - OpenAI Responses: input_tokens 本身是总输入，input_tokens_details.* 只是明细。
    - Anthropic: input_tokens 不含 cache_read/cache_creation；顶层
      cache_read_input_tokens/cache_creation_input_tokens 是并列输入块，需要加回。
    """
    if input_key in ("prompt_tokens", "promptTokens"):
        return True
    if input_key in ("input_tokens", "inputTokens"):
        # input_tokens_details.* 表示 input_tokens 已经是总输入（OpenAI Responses 风格）。
        return any(
            key is not None and key.startswith("input_tokens_details.")
            for key in (cached_key, cache_creation_key)
        )
    return False


def normalize_usage(usage: dict | None) -> dict:
    usage = usage or {}
    native_usage = usage.get("nativeUsage") if isinstance(usage.get("nativeUsage"), dict) else {}
    source = {**native_usage, **usage}
    # raw 分量 + 命中 key（用于判断上游是否已经提供“总输入”）
    input_val, input_key = _usage_value_with_key(
        source, "prompt_tokens", "input_tokens", "promptTokens", "inputTokens"
    )
    completion = usage_value(
        source, "completion_tokens", "output_tokens", "completionTokens", "outputTokens"
    )
    cached, cached_key = _usage_value_with_key(
        source,
        "cached_tokens",
        "cache_read_input_tokens",
        "prompt_tokens_details.cached_tokens",
        "input_tokens_details.cached_tokens",
    )
    cache_creation, cache_creation_key = _usage_sum_value_with_key(
        source,
        "cache_creation_tokens",
        "cache_creation_input_tokens",
        "cache_write_tokens",
        "prompt_cache_miss_tokens",
        "cache_creation",
        "prompt_tokens_details.cache_creation_input_tokens",
        "prompt_tokens_details.cache_creation_tokens",
        "prompt_tokens_details.cache_write_tokens",
        "prompt_tokens_details.prompt_cache_miss_tokens",
        "prompt_tokens_details.cache_creation",
        "input_tokens_details.cache_creation_tokens",
        "input_tokens_details.cache_creation_input_tokens",
        "input_tokens_details.cache_write_tokens",
        "input_tokens_details.prompt_cache_miss_tokens",
        "input_tokens_details.cache_creation",
    )
    reasoning = usage_value(
        source,
        "reasoning_tokens",
        "completion_tokens_details.reasoning_tokens",
        "output_tokens_details.reasoning_tokens",
    )

    # 缓存 = 缓存读 + 缓存写（两者都属于输入 token）。
    cache_total = cached + cache_creation

    if _input_field_is_total_input(input_key, cached_key, cache_creation_key):
        # 上游声称给了总输入（OpenAI 风格），缓存本应是这份输入里的明细子集。
        # 但部分渠道把缓存从 input 里扣掉了：当 输入 <= 缓存 时，说明缓存并未计入
        # 该 input，需要把缓存加回，令 输入 = 缓存 + 输入。缓存为 0 时不触发。
        if cache_total > 0 and input_val <= cache_total:
            prompt = input_val + cache_total
        else:
            prompt = input_val
    else:
        # 上游只有输入分量（典型 Anthropic）：常规输入 + 缓存读 + 缓存写 = 总输入。
        prompt = input_val + cache_total

    # total 恒等于 总输入 + 输出，不再采信上游自报 total（上游 total 可能漏缓存或口径不一致）。
    total = prompt + completion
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
