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
    prompt = usage_value(usage, "prompt_tokens", "input_tokens")
    completion = usage_value(usage, "completion_tokens", "output_tokens")
    cached = usage_value(
        usage,
        "cached_tokens",
        "cache_read_input_tokens",
        "prompt_tokens_details.cached_tokens",
        "input_tokens_details.cached_tokens",
    )
    cache_creation = usage_value(
        usage,
        "cache_creation_tokens",
        "cache_creation_input_tokens",
        "prompt_tokens_details.cache_creation_input_tokens",
        "input_tokens_details.cache_creation_tokens",
        "input_tokens_details.cache_creation_input_tokens",
    )
    upstream_total = usage_value(
        usage,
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
    }
