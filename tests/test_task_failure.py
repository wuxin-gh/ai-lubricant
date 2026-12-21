"""失败分类器（task_failure，照搬 multica taskfailure）的单元测试（纯函数、无 DB）。"""
from __future__ import annotations

import sys
import pathlib

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from user_platform.task_failure import (  # noqa: E402
    BUCKET_AGENT,
    BUCKET_POISONED,
    BUCKET_TRANSIENT,
    classify,
    coarse_bucket,
    display,
    is_resume_unsafe,
    is_retryable,
    retry_attempt_ceiling,
)


def test_classify_provider_codes():
    assert classify("API Error: 429 rate limit") == "agent_error.provider_capacity_or_rate_limit"
    assert classify("529 overloaded") == "agent_error.provider_capacity_or_rate_limit"
    assert classify("401 Unauthorized") == "agent_error.provider_auth_or_access"
    assert classify("402 Payment Required") == "agent_error.provider_quota_limit"
    assert classify("insufficient balance") == "agent_error.provider_quota_limit"
    assert classify("503 Service Unavailable") == "agent_error.provider_server_error"


def test_classify_context_and_format():
    assert classify("context_length_exceeded") == "agent_error.context_overflow"
    assert classify("prompt is too long") == "agent_error.context_overflow"
    # 请求格式类（request too large 不走 token+limit 的配额分支）
    assert classify("invalid_request_error: unsupported parameter") == "agent_error.unknown"


def test_classify_network_and_process():
    assert classify("connection closed mid-response") == "agent_error.provider_network"
    assert classify("dial tcp 1.2.3.4:443: connect: connection refused") == "agent_error.provider_network"
    assert classify("agent exited with error: exit status 1") == "agent_error.process_failure"
    assert classify("panic: runtime error") == "agent_error.process_failure"


def test_classify_missing_config_and_model():
    assert classify("No LLM provider configured") == "agent_error.missing_config"
    assert classify("missing environment variable OPENAI_API_KEY") == "agent_error.missing_config"
    assert classify("model gpt-x not found") == "agent_error.model_not_found_or_unavailable"


def test_classify_unknown_and_empty():
    assert classify("") == "agent_error.unknown"
    assert classify("something completely unrelated") == "agent_error.unknown"


def test_status_code_boundaries():
    # 十六进制 id / 长数字不应误判为 HTTP 码
    assert classify("commit c429f4b failed") == "agent_error.unknown"
    assert classify("402913 tokens processed") != "agent_error.provider_quota_limit"


def test_coarse_buckets():
    assert coarse_bucket("runtime_offline") == BUCKET_TRANSIENT
    assert coarse_bucket("agent_error.provider_network") == BUCKET_TRANSIENT
    assert coarse_bucket("agent_error.context_overflow") == BUCKET_POISONED
    assert coarse_bucket("agent_error.provider_auth_or_access") == BUCKET_AGENT
    assert coarse_bucket("agent_error.unknown") == BUCKET_AGENT


def test_retry_rules():
    assert is_retryable("runtime_offline")
    assert is_retryable("agent_error.provider_network")
    assert not is_retryable("agent_error.provider_auth_or_access")
    # provider_network 上限放宽到 3；其余沿用任务上限
    assert retry_attempt_ceiling("agent_error.provider_network", 2) == 3
    assert retry_attempt_ceiling("runtime_offline", 2) == 2
    # max_attempts<=1 显式禁用，绝不放大
    assert retry_attempt_ceiling("agent_error.provider_network", 1) == 1


def test_resume_unsafe():
    assert is_resume_unsafe("agent_error.context_overflow")
    assert is_resume_unsafe("api_invalid_request")
    assert not is_resume_unsafe("agent_error.provider_network")


def test_display_is_human_readable():
    assert "上下文" in display("agent_error.context_overflow")
    assert display("runtime_offline") == "运行时掉线"