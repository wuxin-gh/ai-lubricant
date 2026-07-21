"""请求主链路的失败分类（纯函数，零 IO）。

设计目标：把原来散落在 main.py 各处的错误判定收敛到一个地方，且**不依赖**
config store / DB / Redis —— 所有配置（可重试规则、rate-limit 状态码等）由调用方
以参数注入。这样：

- 单元测试无需初始化 PostgreSQL / Redis 即可覆盖全部分类分支；
- 主链路只在一个入口做「这次失败该怎么办」的决策，不再让协议层 / stream 层 /
  选择层各自维护一套 retryable 判断。

本模块只回答两类问题：
1. 上游返回的错误是否属于「客户端请求本身不可继续」（参数错 / 模型不支持等），
   这类必须原样透传，不能重试、不能包装成 429。
2. 给定一次失败发生的阶段与「是否已向客户端输出」，主编排器下一步该做什么
   （重试 / 直接返回客户端错误 / 已输出后发 SSE 错误并结束 / 取消 / 最终 429）。

字段口径与旧实现保持一致，便于灰度对拍。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from enum import Enum
from typing import Any


# ── 错误明细解析 ────────────────────────────────────────────────

def parse_error_detail(detail: Any) -> tuple[str, str, str, str]:
    """把上游/内部错误 detail 解析成 (err_type, code, param, message)，全部小写。

    与旧 main._parse_error_detail 行为一致：dict 直接用；str 尝试 JSON，失败则整体
    当 message；其它类型 str 化当 message。
    """
    if isinstance(detail, dict):
        data = detail
    elif isinstance(detail, str):
        try:
            data = json.loads(detail)
        except (json.JSONDecodeError, ValueError):
            return "", "", "", detail.lower()
    else:
        return "", "", "", str(detail).lower()

    error = data.get("error") if isinstance(data, dict) else None
    if isinstance(error, dict):
        err_type = str(error.get("type") or "").lower()
        code = str(error.get("code") or "").lower()
        param = str(error.get("param") or "").lower()
        message = str(error.get("message") or data).lower()
        return err_type, code, param, message
    return (
        str(data.get("type") or "").lower(),
        str(data.get("code") or "").lower(),
        str(data.get("param") or "").lower(),
        str(data).lower(),
    )


def as_lower_str_list(value: Any) -> list[str]:
    """把配置里的字符串/列表规整成去空的小写列表。"""
    if isinstance(value, (str, int)):
        value = [value]
    if not isinstance(value, list):
        return []
    return [str(item).strip().lower() for item in value if str(item).strip()]


def as_int_set(value: Any) -> set[int]:
    """把配置里的状态码规整成 int 集合，忽略非法项。"""
    if isinstance(value, (str, int)):
        value = [value]
    if not isinstance(value, list):
        return set()
    codes: set[int] = set()
    for item in value:
        try:
            codes.add(int(item))
        except (TypeError, ValueError):
            continue
    return codes


# 参数类错误的通用标志词（与旧 main._is_protocol_parameter_error 一致）。
_PARAMETER_MARKERS: tuple[str, ...] = (
    "invalid_request_error",
    "invalid_request",
    "invalid parameter",
    "invalid_param",
    "unsupported parameter",
    "unsupported_param",
    "unsupported value",
    "invalid value",
    "invalid messages",
    "invalid message",
    "invalid tools",
    "invalid tool",
    "invalid schema",
    "json schema",
    "context_too_large",
    "context_length_exceeded",
    "context window",
    "context length",
    "maximum context",
    "too many tokens",
    "max tokens",
    "token limit",
    "request too large",
    "payload too large",
)


def is_protocol_parameter_error(err_type: str, code: str, param: str, message: str) -> bool:
    """是否是「协议/参数」类错误：有 param 字段，或命中参数标志词。"""
    haystack = f"{err_type} {code} {param} {message}"
    return bool(param) or any(marker in haystack for marker in _PARAMETER_MARKERS)


def is_non_retryable_upstream_error(status_code: int, detail: Any, rules: dict | None) -> bool:
    """上游错误是否「客户端请求本身不可继续」→ 不重试、原样透传。

    ``rules`` 即 config.Config.get_non_retryable_parameter_errors() 的返回值，由调用方
    读取后注入（本模块不碰 config）。判定顺序与旧实现一致：先确认是参数类错误，再按
    status_codes / types / codes / params / markers 命中任一即判为不可重试。
    """
    err_type, code, param, message = parse_error_detail(detail)
    if not is_protocol_parameter_error(err_type, code, param, message):
        return False
    rules = rules or {}
    if status_code in as_int_set(rules.get("status_codes")):
        return True
    if err_type and err_type in as_lower_str_list(rules.get("types")):
        return True
    if code and code in as_lower_str_list(rules.get("codes")):
        return True
    if param and param in as_lower_str_list(rules.get("params")):
        return True
    haystack = f"{err_type} {code} {param} {message}"
    return any(marker in haystack for marker in as_lower_str_list(rules.get("markers")))


# ── 上游错误语义归一 ─────────────────────────────────────────────
# 有些上游把真实错误语义丢进通用包装（例如 type/code = "bad_response_status_code"），
# 客户端（Claude Code / Codex / OpenAI SDK 等）靠 error.type / error.code 判断错误类别
# 来决定后续行为——最典型的是「上下文超限」时自动压缩上下文并重发。若 code 不是它们认
# 得的标准值，客户端只会把错误原样抛给用户，不触发任何自愈。
#
# 这里把**可识别**的上游错误归一到标准 type/code/status，只改这三个字段、不动 message，
# 其余一律返回 None 交回原透传逻辑（同协议原样直通口径不变）。表驱动：要支持新的错误类别，
# 只需在 _ERROR_CANONICAL_RULES 里加一条，无需改任何调用点。

@dataclass(frozen=True, slots=True)
class CanonicalError:
    """一条上游错误归一后的标准出口字段（协议无关，出口层按协议取用）。"""

    category: str
    openai_type: str
    openai_code: str
    anthropic_type: str
    status_code: int


@dataclass(frozen=True, slots=True)
class _CanonicalRule:
    category: str
    # 上游 error.code 精确命中（小写）任一即归类
    codes: tuple[str, ...]
    # err_type/code/param/message 拼成的 haystack 命中任一子串（小写）即归类
    markers: tuple[str, ...]
    openai_type: str
    openai_code: str
    anthropic_type: str
    status_code: int

    def result(self) -> CanonicalError:
        return CanonicalError(
            category=self.category,
            openai_type=self.openai_type,
            openai_code=self.openai_code,
            anthropic_type=self.anthropic_type,
            status_code=self.status_code,
        )


# 归一规则表：按顺序匹配，先命中先返回——把更具体的类别放前面。新增一类错误的
# 归一只需在此加一条，出口层无需改动。
_ERROR_CANONICAL_RULES: tuple[_CanonicalRule, ...] = (
    # 上下文/token 超限：客户端据此自动压缩上下文后重发。
    _CanonicalRule(
        category="context_length_exceeded",
        codes=(
            "context_too_large",
            "context_length_exceeded",
            "request_too_large",
            "payload_too_large",
        ),
        markers=(
            "context_too_large",
            "context_length_exceeded",
            "context window",
            "context length",
            "maximum context",
            "too many tokens",
            "token limit",
            "reduce the length",
            "prompt is too long",
            "input is too long",
            "request too large",
            "payload too large",
        ),
        openai_type="invalid_request_error",
        openai_code="context_length_exceeded",
        anthropic_type="invalid_request_error",
        status_code=400,
    ),
)


def canonicalize_upstream_error(status_code: int | None, detail: Any) -> CanonicalError | None:
    """把**可识别**的上游错误归一为标准出口字段；识别不出时返回 ``None``。

    纯函数、零 IO：只看错误 detail 的 type/code/param/message，命中
    ``_ERROR_CANONICAL_RULES`` 任一规则即返回该规则的标准 (type, code, status)，
    否则返回 None——调用方据此保留原样透传，绝不越权改写无关错误。

    ``status_code`` 目前不参与判定，保留在签名里供未来「仅在特定状态码下归一」的
    规则使用，也与 :func:`is_non_retryable_upstream_error` 的签名保持对称。
    """
    err_type, code, param, message = parse_error_detail(detail)
    haystack = f"{err_type} {code} {param} {message}"
    for rule in _ERROR_CANONICAL_RULES:
        if code and code in rule.codes:
            return rule.result()
        if any(marker in haystack for marker in rule.markers):
            return rule.result()
    return None


# ── 失败决策 ────────────────────────────────────────────────────

class FailureAction(str, Enum):
    """一次 attempt 失败后主编排器的下一步动作。"""

    RETRY = "retry"                          # 释放本次候选预占，继续选下一个候选
    RETURN_CLIENT_ERROR = "return_client_error"  # 原样透传 4xx，不重试
    STREAM_ERROR_AND_STOP = "stream_error_and_stop"  # 已向客户端输出，发 SSE 错误并结束
    CANCEL_AND_STOP = "cancel_and_stop"      # 客户端取消，释放资源直接退出
    NO_RESOURCE_429 = "no_resource_429"      # 无可用资源，最终 429


@dataclass(slots=True)
class FailureDecision:
    action: FailureAction
    # 冻结/排除范围交给现有 limits 逻辑执行，这里只表达意图
    freeze_scope: str | None = None
    exclusion_scope: str | None = None  # None / "candidate" / "account" / "provider"
    rollback_reservation: bool = True
    # 需要透传给客户端时的错误载荷
    client_status: int | None = None
    client_detail: Any = None
    # 诊断
    reason: str = ""
    details: dict = field(default_factory=dict)


@dataclass(slots=True)
class FailureInput:
    """classify_failure 的输入快照，全部由调用方填好，避免函数内部再查 IO。"""

    is_http_exception: bool
    status_code: int | None
    detail: Any
    # 是否已经向客户端输出过任何可见内容（stream 首个有效 SSE / 非流式已返回）
    downstream_started: bool
    stream: bool
    cancelled: bool
    # 是否还有候选可继续尝试（选择次数/候选是否耗尽由调用方判断后传入）
    candidates_remaining: bool
    # 上游是否已真正发起请求（区分「发送前构造失败」与「上游返回失败」）
    upstream_started: bool
    # 调用方已完成兼容/配置判定时可显式覆盖；None 表示按 rules 自行判定。
    non_retryable_override: bool | None = None
    non_retryable_rules: dict | None = None
    rate_limit_status_codes: set[int] = field(default_factory=set)


def classify_failure(inp: FailureInput) -> FailureDecision:
    """统一失败分类。语义对齐已确认的规则：

    1. 客户端取消 → 直接停止，不重试。
    2. 已向客户端输出（stream 输出后）→ 发 SSE 错误并结束，不再重试/切备选。
    3. 客户端请求本身不可继续（参数错/模型不支持）→ 原样透传 4xx。
    4. 其它失败 → 能继续选候选就重试；否则最终 429。
    上游 5xx / 429 / 网络错误等中间失败不直接暴露给客户端，统一走重试或最终 429。
    """
    # 1) 取消优先，避免被后续分支吞掉
    if inp.cancelled:
        return FailureDecision(
            action=FailureAction.CANCEL_AND_STOP,
            rollback_reservation=True,
            reason="client_cancelled",
        )

    # 2) 已经输出给客户端：无论上游什么错，都只能收尾
    if inp.downstream_started:
        return FailureDecision(
            action=FailureAction.STREAM_ERROR_AND_STOP,
            rollback_reservation=False,  # 已经消费，不回滚计量
            reason="downstream_already_started",
        )

    # 3) 客户端请求本身不可继续：原样透传，不重试、不冻结
    if inp.is_http_exception and inp.status_code is not None:
        non_retryable = inp.non_retryable_override
        if non_retryable is None:
            non_retryable = is_non_retryable_upstream_error(
                inp.status_code, inp.detail, inp.non_retryable_rules
            )
        if non_retryable:
            return FailureDecision(
                action=FailureAction.RETURN_CLIENT_ERROR,
                rollback_reservation=True,
                client_status=inp.status_code,
                client_detail=inp.detail,
                reason="non_retryable_client_error",
            )

    # 4) 可重试：还有候选就换下一个，否则最终 429
    if inp.candidates_remaining:
        is_rate_limit = bool(
            inp.status_code == 429
            or (inp.status_code is not None and inp.status_code in inp.rate_limit_status_codes)
        )
        exclusion = "account" if is_rate_limit else "candidate"
        return FailureDecision(
            action=FailureAction.RETRY,
            rollback_reservation=True,
            exclusion_scope=exclusion,
            freeze_scope=None,
            reason="retryable_failure",
            details={"is_rate_limit": is_rate_limit},
        )

    return FailureDecision(
        action=FailureAction.NO_RESOURCE_429,
        rollback_reservation=True,
        reason="candidates_exhausted",
    )
