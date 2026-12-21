"""任务失败的规范分类（canonical failure taxonomy，2026-11-23 照搬 multica）。

multica 源码：``server/pkg/taskfailure/failure.go + classify.go`` + 重试判定
``server/internal/service/task.go``。设计动机（原文）：旧做法只写几个粗桶
（``agent_error``/``timeout``/``runtime_offline``…），其中 ``agent_error`` 占了
~30%，把真实原因（provider 401、配额、上下文溢出、runner 崩溃）全吞进自由文本
``error`` 列；本模块把分类提到**写入路径**，落库时就细化好。

我们之前的 ``_classify_task_failure``（task_service.py）只分三粗桶
``transient / poisoned / agent_error``，且不落码、不给小队看。本模块做两件事：

1. 给出**规范 reason 码**（platform 侧 17 个 + ``agent_error.*`` 14 组细分）。
2. ``classify(raw)`` 把自由文本映射到细码（照搬 Go 的规则顺序）。

向后兼容：三粗桶由 ``coarse_bucket(code)`` 从细码派生，重试判定仍走三粗桶，
但 ``last_error.code`` / 唤醒消息带细码——小队/人一眼看到真实原因。
"""
from __future__ import annotations

import re
from typing import Iterable

__all__ = [
    "classify",
    "coarse_bucket",
    "is_retryable",
    "retry_attempt_ceiling",
    "is_resume_unsafe",
    "display",
    "REASONS_PLATFORM",
    "REASONS_AGENT",
    "BUCKET_TRANSIENT",
    "BUCKET_POISONED",
    "BUCKET_AGENT",
]


# ── 规范 reason 码（与 multica failure.go 一一对应）────────────────────
# platform 侧：派工/调度/运行时层责任，不是 agent 进程干的。
REASONS_PLATFORM: tuple[str, ...] = (
    "queued_expired",                 # 排队超 TTL 无人认领
    "runtime_offline",                # 运行时掉线
    "runtime_access_revoked",         # 运行时 owner 收回访问 = 取消，非故障
    "runtime_reconnect_timeout",      # 离线重连宽限期满仍未回
    "runtime_recovery",               # daemon 重启，在飞任务不可恢复
    "timeout",                        # 服务端/运行时硬超时
    "cleanup_unconfirmed",            # 进程清理未确认
    "cleanup_blocked",                # 进程清理被阻塞
    "iteration_limit",                # agent 到达每 run 迭代上限（平台强加的预算）
    "agent_blocked",                  # agent 主动进入 blocked（要人输入，非系统错误）
    "api_invalid_request",            # 上游 LLM 400 invalid_request（会话被毒）
    "skill_bundle_unavailable",       # skill 包下载失败，agent 未启动
    "runtime_cli_timeout",            # 本地 runtime CLI 在规定时间内无响应
    "environment_prepare_failed",     # 执行环境构建/复用失败，agent 未启动
    "local_directory_missing",        # 项目绑定的本地目录被删/移走
    "invalid_task_identity",          # 任务行的 agent_id 缺失/与嵌套载荷矛盾
    "runtime_access_denied",          # 私有 runtime 不授权该 agent
)

# agent 侧：agent 进程/上游 LLM 报错，classify() 负责归类。
_REASONS_AGENT_TUPLE: tuple[tuple[str, str], ...] = (
    ("provider_auth_or_access",        "401/403、未登录、key 无效、无模型访问权"),
    ("provider_quota_limit",           "402、余额不足、月度上限、额度耗尽"),
    ("provider_capacity_or_rate_limit","429/529、限流、过载"),
    ("provider_server_error",          "5xx、内部错误、服务不可用"),
    ("provider_network",               "流断开、dial/dns/i/o 超时等传输故障"),
    ("process_failure",                "agent 子进程非零退出/崩溃/意外信号"),
    ("empty_or_unparseable_output",   "CLI 返回空/无法解析的输出"),
    ("agent_timeout",                  "agent 子进程硬超时（如 2h）"),
    ("context_overflow",               "提示/上下文超模型上限"),
    ("missing_config",                 "缺环境变量/API key/未配置 LLM provider"),
    ("model_not_found_or_unavailable","模型 id 不存在/无权限/404"),
    ("runtime_version_unsupported",   "本地 runner CLI 低于最低版本"),
    ("runtime_missing_executable",    "runner CLI 二进制缺失/不在 PATH"),
    ("unknown",                        "分类器未命中任何规则（含空输入）"),
)
REASONS_AGENT: tuple[str, ...] = tuple(
    f"agent_error.{name}" for name, _ in _REASONS_AGENT_TUPLE
)


# ── 三粗桶（向后兼容 _classify_task_failure）──────────────────────────
BUCKET_TRANSIENT = "transient"
BUCKET_POISONED = "poisoned"
BUCKET_AGENT = "agent_error"

# 可自动重试的细码（照搬 multica task.go retryableReasons）。agent 侧错误
# 原则不自动（编译失败/模型拒绝是人要看的真问题）；唯一例外 provider_network。.
# codex_semantic_inactivity 是 codex 专属，我们无此渠道，舍去。
_RETRYABLE: frozenset[str] = frozenset({
    "runtime_offline",
    "runtime_recovery",
    "timeout",
    "skill_bundle_unavailable",
    "agent_error.provider_network",
})

# multica provider_network 专用上限（其余用任务通用 max_attempts，默认 2 = 首跑+1 重试）。
_PROVIDER_NETWORK_MAX_ATTEMPTS = 3


# ── 规则匹配（照搬 classify.go，去掉 multica 专属 vendor shim）─────────

_HTTP_5XX_RE = re.compile(r"(^|[^0-9a-z])5[0-9][0-9]([^0-9a-z]|$)")
_HTTP_AUTH_RE = re.compile(r"(^|[^0-9a-z])(401|403)([^0-9a-z]|$)")
_HTTP_QUOTA_RE = re.compile(r"(^|[^0-9a-z])402([^0-9a-z]|$)")
_HTTP_CAPACITY_RE = re.compile(r"(^|[^0-9a-z])(429|529)([^0-9a-z]|$)")
_TOKEN_RATE_RE = re.compile(r"(^|[^0-9a-z])(tpm|rpm)([^0-9a-z]|$)")

_CONTEXT_OVERFLOW_WITNESSES = (
    "context length", "context_length_exceeded", "maximum context",
    "prompt is too long", "context size has been exceeded",
    "context window limit", "model_context_window_exceeded", "prompt_too_long",
)


def _any(lower: str, *subs: str) -> bool:
    return any(s in lower for s in subs)


def _explicit_context_overflow(lower: str) -> bool:
    return _any(lower, *_CONTEXT_OVERFLOW_WITNESSES)


def _is_token_rate_limit(lower: str) -> bool:
    return _any(lower, "per minute", "rate limit", "rate_limit_error") or bool(_TOKEN_RATE_RE.search(lower))


def _is_token_quota_rejection(lower: str) -> bool:
    return ("token" in lower and "limit" in lower and _is_token_rate_limit(lower)
            and "request too large" not in lower)


def classify(raw_error: str) -> str:
    """自由文本错误 → 细码。规则顺序照搬 multica Classify（细分优先于粗分）。

    空输入 / 无匹配 → ``agent_error.unknown``。永远返回合法码，不抛。
    """
    trimmed = (raw_error or "").strip()
    if not trimmed:
        return "agent_error.unknown"
    lower = trimmed.lower()

    # 并发请求限流见证（先于通用 auth/上下文规则：语义更具体，但不因此变可重试）。
    if "concurrent request limit" in lower:
        return "agent_error.provider_capacity_or_rate_limit"

    # Kimi 式 403 usage-limit（应作配额而非鉴权/限流）。
    if _HTTP_AUTH_RE.search(lower) and "usage limit" in lower:
        return "agent_error.provider_quota_limit"

    # 1a. 每分钟 token/请求配额（TPM/RPM）——先于「token+limit」上下文规则。
    if _is_token_quota_rejection(lower) and not _explicit_context_overflow(lower):
        return "agent_error.provider_capacity_or_rate_limit"

    # 1. 上下文窗口溢出。
    if _explicit_context_overflow(lower) or ("token" in lower and "limit" in lower):
        return "agent_error.context_overflow"

    # 2. 缺配置 / API key（先于 auth：missing api key 是配置错不是鉴权拒）。
    if _any(lower,
            "missing environment variable",
            ) or ("missing" in lower and "api_key" in lower) \
            or ("api key" in lower and "required" in lower) \
            or _any(lower, "no llm provider configured", "no provider configured"):
        return "agent_error.missing_config"

    # 3. 鉴权/访问：401/403/未登录/无效 token。
    if _HTTP_AUTH_RE.search(lower) or _any(lower,
            "unauthorized", "login required", "not logged in", "please login again",
            "refresh token", "invalid api key", "access token", "subscription access",
            "does not have access", "you may not have access",
            ):
        return "agent_error.provider_auth_or_access"

    # 4. 配额/计费：402/余额不足/月度上限/额度耗尽。
    if _HTTP_QUOTA_RE.search(lower) or _any(lower,
            "insufficient_balance", "insufficient balance", "balance is too low",
            "monthly usage limit", "usage limit", "you've hit your limit",
            "you’ve hit your limit", "hit your session limit", "hit your weekly limit",
            "credits", "quota",
            ):
        return "agent_error.provider_quota_limit"

    # 5. 容量/限流：429/529/过载。
    if _HTTP_CAPACITY_RE.search(lower) or _any(lower,
            "rate limit", "overloaded", "no capacity available",
            ):
        return "agent_error.provider_capacity_or_rate_limit"

    # 6. provider 5xx / 服务端错误。
    if _any(lower, "server had an error", "provider returned error", "internal error",
            "service unavailable", "bad gateway") or _HTTP_5XX_RE.search(lower):
        return "agent_error.provider_server_error"

    # 7. provider 网络（流断/dial/dns/i/o 超时）。
    if _any(lower,
            "stream disconnected", "connection closed", "mid-response", "error sending request",
            "unable to connect", "dial tcp", "connection refused", "connectionrefused",
            "dns", "i/o timeout", "deadline exceeded", "timeout exceeded while awaiting",
            ):
        return "agent_error.provider_network"

    # 8. 模型不存在/不可用。
    if ("model" in lower and "not found" in lower) or _any(lower,
            "unknown model", "selected model", "http 404", "404 page not found",
            ):
        return "agent_error.model_not_found_or_unavailable"

    # 9. CLI 空/不可解析输出。
    if _any(lower, "returned empty output", "returned no parseable output"):
        return "agent_error.empty_or_unparseable_output"

    # 10. agent 子进程硬超时。
    if "timed out after" in lower:
        return "agent_error.agent_timeout"

    # 11. runner 二进制缺失。
    if _any(lower, "executable not found", "exec format error"):
        return "agent_error.runtime_missing_executable"

    # 12. runner 版本过低。
    if _any(lower, "below the minimum supported version", "requires a newer version"):
        return "agent_error.runtime_version_unsupported"

    # 13. 进程级失败（最后排查具规则，因 exit status/signal 常与更具体的上游错误共存）。
    if _any(lower, "exit status", "signal", "panic", "sigsegv", "process exited",
            "pipe has been ended", "file already closed", "initialize failed",
            ):
        return "agent_error.process_failure"

    return "agent_error.unknown"


# ── 细码 → 三粗桶（向后兼容；重试判定用）─────────────────────────────

def coarse_bucket(code: str) -> str:
    """细码 → 三粗桶。语义：

    * ``transient``（可自动重试）：平台瞬态 + provider_network。
    * ``poisoned``（续 session 会再死）：上下文溢出 / api_invalid_request / 请求格式类。
    * ``agent_error``（等人工）：其余 agent 侧错误 + 平台侧需要人配置的（脱敏）。
    """
    if code in _RETRYABLE:
        return BUCKET_TRANSIENT
    if code in ("agent_error.context_overflow", "api_invalid_request", "iteration_limit"):
        return BUCKET_POISONED
    return BUCKET_AGENT


def is_retryable(code: str) -> bool:
    return code in _RETRYABLE


def retry_attempt_ceiling(code: str, task_max_attempts: int = 2) -> int:
    """某细码的自动重试上限（>=2 才重试；provider_network 提到 3 次）。"""
    if task_max_attempts <= 1:
        return task_max_attempts
    if code == "agent_error.provider_network" and task_max_attempts < _PROVIDER_NETWORK_MAX_ATTEMPTS:
        return _PROVIDER_NETWORK_MAX_ATTEMPTS
    return task_max_attempts


def is_resume_unsafe(code: str) -> bool:
    """该失败是否「同一会话续跑会再死」（续跑前要新开会话）。"""
    return code in (
        "iteration_limit",
        "api_invalid_request",
        "agent_error.context_overflow",
    )


def display(code: str) -> str:
    """细码 → 人话（队长/收件箱展示用，不必贴英文码）。"""
    for name, desc in _REASONS_AGENT_TUPLE:
        if code == f"agent_error.{name}":
            return desc
    return {
        "queued_expired": "排队超时无人认领",
        "runtime_offline": "运行时掉线",
        "runtime_access_revoked": "运行时访问被收回",
        "runtime_reconnect_timeout": "离线重连宽限期满",
        "runtime_recovery": "守护进程重启，任务不可恢复",
        "timeout": "超时",
        "cleanup_unconfirmed": "进程清理未确认",
        "cleanup_blocked": "进程清理被阻塞",
        "iteration_limit": "达到迭代上限",
        "agent_blocked": "智能体主动转入待处理",
        "api_invalid_request": "上游接口拒绝了请求（400）",
        "skill_bundle_unavailable": "技能包下载失败",
        "runtime_cli_timeout": "本地运行时命令超时",
        "environment_prepare_failed": "执行环境准备失败",
        "local_directory_missing": "绑定目录被删/移走",
        "invalid_task_identity": "任务身份矛盾",
        "runtime_access_denied": "运行时拒绝授权",
    }.get(code, code)


def iter_reasons() -> Iterable[str]:
    """全部规范码（观测/回填用）。"""
    return (*REASONS_PLATFORM, *REASONS_AGENT)