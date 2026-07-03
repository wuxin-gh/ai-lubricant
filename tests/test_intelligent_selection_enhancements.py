"""智能选择增强的单元测试：连续失败指数降权+秒级熔断、计费滑动偏好+余量联动、session 亲和/反亲和。"""
import sys
import time
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest

from rate_limiter import AccountClient, ModelClientPool


def _make_provider(provider_name: str = "custom", username: str = "acct1") -> SimpleNamespace:
    """构造最小可用的假 provider，满足 AccountClient 评分所需的属性访问。"""
    p = SimpleNamespace()
    p.PROVIDER_NAME = provider_name
    p.username = username
    p.quotas = None  # _quota_factor 读 daily_requests_remaining 时返回 None
    return p


def _make_client(priority: int = 0, weight: int = 10, balance: float | None = None,
                 balance_threshold: float = 0) -> AccountClient:
    provider = _make_provider()
    client = AccountClient(provider, rpm_limit=0, priority=priority, weight=weight,
                           balance=balance, balance_threshold=balance_threshold)
    return client


@pytest.fixture(autouse=True)
def _reset_session_state():
    """每个测试前后清理 ModelClientPool 的 session 状态，避免相互污染。"""
    ModelClientPool._session_affinity.clear()
    ModelClientPool._session_failures.clear()
    ModelClientPool._channel_scores.clear()
    yield
    ModelClientPool._session_affinity.clear()
    ModelClientPool._session_failures.clear()
    ModelClientPool._channel_scores.clear()


# ── 一、连续失败指数降权 + 秒级熔断 ──────────────────────────────

def test_consecutive_failures_exponential_decay():
    """连续失败 3 次，error_score 应乘 0.8**3；score 显著低于无失败账号。"""
    clean = _make_client()
    failing = _make_client()
    failing._consecutive_failures = 3

    clean_info = ModelClientPool._intelligent_score("custom", clean, "m1")
    fail_info = ModelClientPool._intelligent_score("custom", failing, "m1")

    assert fail_info["consecutive_factor"] == pytest.approx(0.8 ** 3)
    assert fail_info["score"] < clean_info["score"]
    assert fail_info["consecutive_failures"] == 3


def test_fast_intelligent_decays_more_aggressively():
    """fast_intelligent 用 0.7 衰减，比 intelligent 的 0.8 更激进。"""
    client = _make_client()
    client._consecutive_failures = 3
    intel = ModelClientPool._intelligent_score("custom", client, "m1")
    fast = ModelClientPool._fast_intelligent_score("custom", client, "m1")
    assert intel["consecutive_factor"] == pytest.approx(0.8 ** 3)
    assert fast["consecutive_factor"] == pytest.approx(0.7 ** 3)
    assert fast["consecutive_factor"] < intel["consecutive_factor"]


def test_circuit_breaker_after_threshold_failures():
    """连续失败 >=5 次触发秒级熔断，评分短路为 0。"""
    client = _make_client()
    client._consecutive_failures = 5
    client._failure_cooldown_until = time.time() + 30
    info = ModelClientPool._intelligent_score("custom", client, "m1")
    assert info["score"] == 0
    assert info.get("consecutive_cooldown") is True


def test_circuit_breaker_expires_and_recovers():
    """熔断到期后恢复评分（不再短路为 0）。"""
    client = _make_client()
    client._consecutive_failures = 5
    client._failure_cooldown_until = time.time() - 1  # 已过期
    info = ModelClientPool._intelligent_score("custom", client, "m1")
    assert info["score"] > 0
    assert "consecutive_cooldown" not in info


def test_record_account_failure_triggers_cooldown_at_threshold(monkeypatch):
    """record_account_failure 累加计数，>=5 次设置冷却时间戳。"""
    monkeypatch.setattr(ModelClientPool, "_score_enabled", classmethod(lambda cls, name: True))
    pool = SimpleNamespace()
    pool.client_class = SimpleNamespace(__name__="CustomProvider")
    client = _make_client()
    pool.clients = [client]
    monkeypatch.setattr(ModelClientPool, "_provider_pools", {"custom": pool})

    for _ in range(5):
        ModelClientPool.record_account_failure("custom", "acct1", reason="upstream 429")

    assert client._consecutive_failures == 5
    assert client._failure_cooldown_until > time.time()
    assert client._failure_cooldown_until <= time.time() + 120


def test_record_account_success_resets_consecutive_failures(monkeypatch):
    """成功清零连续失败计数。"""
    monkeypatch.setattr(ModelClientPool, "_score_enabled", classmethod(lambda cls, name: True))
    pool = SimpleNamespace()
    pool.client_class = SimpleNamespace(__name__="CustomProvider")
    client = _make_client()
    client._consecutive_failures = 3
    pool.clients = [client]
    monkeypatch.setattr(ModelClientPool, "_provider_pools", {"custom": pool})

    ModelClientPool.record_account_success("custom", "acct1", "m1")

    assert client._consecutive_failures == 0


def test_non_account_failure_not_counted(monkeypatch):
    """参数错误等非账号级失败不计入 _consecutive_failures。"""
    monkeypatch.setattr(ModelClientPool, "_score_enabled", classmethod(lambda cls, name: True))
    pool = SimpleNamespace()
    pool.client_class = SimpleNamespace(__name__="CustomProvider")
    client = _make_client()
    pool.clients = [client]
    monkeypatch.setattr(ModelClientPool, "_provider_pools", {"custom": pool})

    ModelClientPool.record_account_failure("custom", "acct1", reason="invalid_request_error: bad parameter")

    assert client._consecutive_failures == 0
    # 仍记入滑窗失败次数（error_rate 分子）
    assert len(client._recent_failure) == 1


# ── 二、计费滑动偏好 + 余量联动 ──────────────────────────────────

def test_billing_preference_short_messages_unchanged():
    """短请求 token 计费账号偏好较高（~1.2）。"""
    ModelClientPool._provider_billing_mode["custom"] = "token"
    msgs = [{"role": "user", "content": "hi"}]  # <500 字符走粗估
    factor = ModelClientPool._billing_preference("custom", msgs, "m1")
    # 短请求 ratio 接近 0，token 模式 ≈ 1.2
    assert factor == pytest.approx(1.2, abs=0.05)


def test_billing_preference_continuous_and_monotonic():
    """token 账号偏好随 token 数单调递减；request 账号单调递增。"""
    ModelClientPool._provider_billing_mode["tok"] = "token"
    ModelClientPool._provider_billing_mode["req"] = "request"

    # 构造不同长度消息，绕过 <500 粗估：用足够长内容
    def msgs_for(tokens_approx):
        # estimate_request_part_tokens 对长文本按 tiktoken 计；这里用字符数近似控制
        text = "x" * (tokens_approx * 4)
        return [{"role": "user", "content": text}]

    tok_factors = [ModelClientPool._billing_preference("tok", msgs_for(t), "m1") for t in (500, 1500, 3000, 6000)]
    req_factors = [ModelClientPool._billing_preference("req", msgs_for(t), "m1") for t in (500, 1500, 3000, 6000)]

    assert all(tok_factors[i] >= tok_factors[i + 1] - 1e-9 for i in range(len(tok_factors) - 1)), tok_factors
    assert all(req_factors[i] <= req_factors[i + 1] + 1e-9 for i in range(len(req_factors) - 1)), req_factors


def test_billing_preference_clamped():
    """超大请求偏好被钳制在区间内（token 模式下限 0.3，request 模式上限 2.0）。"""
    ModelClientPool._provider_billing_mode["tok"] = "token"
    ModelClientPool._provider_billing_mode["req"] = "request"
    big = [{"role": "user", "content": "x" * 100000}]
    assert ModelClientPool._billing_preference("tok", big, "m1") >= 0.3
    assert ModelClientPool._billing_preference("req", big, "m1") <= 2.0


def test_quota_factor_request_mode_low_remaining_protects():
    """按次计费账号余量 <20% 时 _quota_factor 被乘 0.3。"""
    ModelClientPool._provider_billing_mode["custom"] = "request"
    client = _make_client()

    # 注入 daily 配额：模拟 provider.quotas.dimension("requests_daily")
    dim = SimpleNamespace(name="requests_daily", limit=1000, remaining=100)  # 10% < 20%
    quotas = SimpleNamespace()
    quotas.dimension = lambda name: dim if name == "requests_daily" else None
    quotas.dimensions = lambda: [dim]
    quotas.daily_limit = 1000
    quotas.daily_remaining = 100
    client.provider.quotas = quotas

    factor = ModelClientPool._quota_factor(client, "m1", "custom")
    # 无 model_remaining 时 factor = 0.5 + min(1, 100/1000) = 0.6，再乘 0.3 = 0.18
    assert factor == pytest.approx(0.6 * 0.3, abs=1e-6)


def test_quota_factor_token_mode_no_protection():
    """token 计费账号低余量不触发 0.3 保护。"""
    ModelClientPool._provider_billing_mode["custom"] = "token"
    client = _make_client()
    dim = SimpleNamespace(name="requests_daily", limit=1000, remaining=100)
    quotas = SimpleNamespace()
    quotas.dimension = lambda name: dim if name == "requests_daily" else None
    quotas.dimensions = lambda: [dim]
    client.provider.quotas = quotas
    factor = ModelClientPool._quota_factor(client, "m1", "custom")
    assert factor == pytest.approx(0.6, abs=1e-6)


# ── 三、session 亲和 + 反亲和 ────────────────────────────────────

def test_session_anti_affinity_downweights():
    """同一 session 在某账号连续失败 2 次，该账号 session_factor = 0.3**2。"""
    client = _make_client()
    sid = "sess-1"
    ModelClientPool.record_session_failure(sid, "custom", "acct1")
    ModelClientPool.record_session_failure(sid, "custom", "acct1")
    factor = ModelClientPool._session_factor(sid, "custom", client)
    assert factor == pytest.approx(0.3 ** 2)


def test_session_anti_affinity_excludes_after_threshold():
    """连续失败 >=4 次，session 直接排除该账号（factor=0）。"""
    client = _make_client()
    sid = "sess-1"
    for _ in range(4):
        ModelClientPool.record_session_failure(sid, "custom", "acct1")
    factor = ModelClientPool._session_factor(sid, "custom", client)
    assert factor == 0.0


def test_session_affinity_upweights():
    """session 上次成功在此账号，权重 ×1.3。"""
    client = _make_client()
    sid = "sess-1"
    ModelClientPool.record_session_success(sid, "custom", "acct1", "m1")
    factor = ModelClientPool._session_factor(sid, "custom", client)
    assert factor == pytest.approx(1.3)


def test_session_affinity_expires():
    """亲和 TTL 过期后失效。"""
    client = _make_client()
    sid = "sess-1"
    ModelClientPool.record_session_success(sid, "custom", "acct1", "m1")
    # 手动老化记录
    ModelClientPool._session_affinity[sid]["last_success_ts"] = time.time() - ModelClientPool.SESSION_AFFINITY_TTL - 1
    factor = ModelClientPool._session_factor(sid, "custom", client)
    assert factor == 1.0


def test_session_isolation_between_sessions():
    """session X 在账号 A 失败，不影响 session Y 选 A。"""
    client = _make_client()
    for _ in range(3):
        ModelClientPool.record_session_failure("sess-X", "custom", "acct1")
    factor_y = ModelClientPool._session_factor("sess-Y", "custom", client)
    assert factor_y == 1.0


def test_session_success_clears_failures():
    """成功记录亲和时，清除该 session 对该账号的失败记录。"""
    client = _make_client()
    sid = "sess-1"
    ModelClientPool.record_session_failure(sid, "custom", "acct1")
    ModelClientPool.record_session_success(sid, "custom", "acct1", "m1")
    assert "custom:acct1" not in ModelClientPool._session_failures.get(sid, {})


def test_no_session_returns_neutral():
    """无 session_id 时 session_factor 恒为 1.0。"""
    client = _make_client()
    assert ModelClientPool._session_factor(None, "custom", client) == 1.0


def test_cleanup_session_state_removes_expired():
    """cleanup_session_state 清理过期亲和与反亲和记录。"""
    sid = "sess-1"
    ModelClientPool.record_session_success(sid, "custom", "acct1", "m1")
    ModelClientPool._session_affinity[sid]["last_success_ts"] = time.time() - ModelClientPool.SESSION_AFFINITY_TTL - 1
    ModelClientPool.record_session_failure(sid, "custom", "acct2")
    ModelClientPool._session_failures[sid]["custom:acct2"]["last_ts"] = time.time() - ModelClientPool.SESSION_FAILURE_TTL - 1

    ModelClientPool.cleanup_session_state()

    assert sid not in ModelClientPool._session_affinity
    assert sid not in ModelClientPool._session_failures
