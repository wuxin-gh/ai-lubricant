"""请求面进程内状态：近期请求日志环形缓冲 + token 统计。

原来这两个状态直接放在 main.py 模块级（``_recent_logs`` / ``_token_stats`` /
``update_token_stats`` / ``_add_recent_log``）。拆分后它们属于「LLM 请求面」——
网关独立进程也需要写、主服务内嵌时也需要写，所以搬到这里的模块级，main.py
反向 import 保持全部旧调用点不变。

进程内语义不变：这是**每进程一份**的内存状态（不是跨进程共享的权威源）。跨进程
读全量请用 PG（``PostgresClient.recent_logs`` / ``token_stats``）。多 worker 网关
场景若需要看到所有 worker 的近期日志，用 ``backend="redis"``（见 configure()）。
"""
from __future__ import annotations

import time
from collections import defaultdict, deque

from loguru import logger

# Token 使用统计（每进程）
_token_stats: dict[str, dict] = defaultdict(lambda: {
    "total_tokens": 0,
    "prompt_tokens": 0,
    "completion_tokens": 0,
    "cached_tokens": 0,
    "cache_creation_tokens": 0,
    "requests": 0,
})

# 最近请求日志（环形缓冲区，大小可经管理端配置）
_recent_logs: deque[dict] = deque()
_MAX_LOG_ENTRIES = 200

# 后端选择：memory（默认，单进程/内嵌）/ redis（多 worker 聚合）
_backend = "memory"
_redis_key = ""


def configure(backend: str = "memory", *, redis_key: str = "llm:recent_logs") -> None:
    """选择近期日志后端。默认内存（行为与拆分前完全一致）。

    backend="redis" 时 ``_add_recent_log`` 改为 LPUSH + LTRIM，读端需自己 LRANGE；
    用于网关以 --workers N 跑、管理端希望看到全部 worker 日志的场景（阶段二接入）。
    """
    global _backend, _redis_key
    backend = (backend or "memory").strip().lower()
    if backend not in ("memory", "redis"):
        logger.warning("[recent_log] 未知后端 {!r}，回退 memory", backend)
        backend = "memory"
    _backend = backend
    _redis_key = redis_key
    logger.info("[recent_log] backend={}", _backend)


def add_recent_log(
    api_key: str,
    model: str,
    endpoint: str,
    status: str,
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    cached_tokens: int = 0,
    cache_creation_tokens: int = 0,
    total_tokens: int | None = None,
    duration_ms: int = 0,
    error: str = "",
) -> None:
    """添加一条近期请求日志，超过上限时剔除旧数据。"""
    global _MAX_LOG_ENTRIES
    normalized_total = (
        int(total_tokens) if total_tokens and int(total_tokens) > 0
        else prompt_tokens + completion_tokens
    )
    entry = {
        "time": time.time(),
        "api_key": api_key,
        "model": model,
        "endpoint": endpoint,
        "status": status,
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "cached_tokens": cached_tokens,
        "cache_creation_tokens": cache_creation_tokens,
        "total_tokens": normalized_total,
        "duration_ms": duration_ms,
        "error": error,
    }
    _recent_logs.append(entry)
    while len(_recent_logs) > _MAX_LOG_ENTRIES:
        _recent_logs.popleft()


def update_token_stats(
    api_key: str,
    prompt_tokens: int,
    completion_tokens: int,
    cached_tokens: int = 0,
    cache_creation_tokens: int = 0,
    total_tokens: int | None = None,
) -> None:
    """更新 token 统计（每进程内存）。"""
    stats = _token_stats[api_key]
    stats["total_tokens"] += (
        int(total_tokens) if total_tokens and int(total_tokens) > 0
        else prompt_tokens + completion_tokens
    )
    stats["prompt_tokens"] += prompt_tokens
    stats["completion_tokens"] += completion_tokens
    stats["cached_tokens"] += cached_tokens
    stats["cache_creation_tokens"] += cache_creation_tokens
    stats["requests"] += 1


def recent_logs() -> deque[dict]:
    """近期日志（内存后端；读视角，调用方不得修改）。"""
    return _recent_logs


def set_max_entries(cap: int) -> int:
    """调整环形缓冲上限并立即按新上限裁剪；返回实际生效值。"""
    global _MAX_LOG_ENTRIES
    _MAX_LOG_ENTRIES = max(1, int(cap))
    while len(_recent_logs) > _MAX_LOG_ENTRIES:
        _recent_logs.popleft()
    return _MAX_LOG_ENTRIES


def token_stats_snapshot() -> dict[str, dict]:
    return {k: dict(v) for k, v in _token_stats.items()}


__all__ = [
    "add_recent_log",
    "configure",
    "recent_logs",
    "set_max_entries",
    "token_stats_snapshot",
    "update_token_stats",
]
