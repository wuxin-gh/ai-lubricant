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
    total = prompt + completion
    return {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": total,
        "cached_tokens": cached,
        "cache_creation_tokens": cache_creation,
        "reasoning_tokens": reasoning,
    }
