# -*- coding: utf-8 -*-
"""输入窗口亲和评分（input_window_factor）回归测试。

小输入请求（预估输入 < INPUT_WINDOW_SMALL_THRESHOLD）优先选择「输入窗口小」的模型+渠道：
- 窗口越小因子越高（乘性升权，封顶 1 + INPUT_WINDOW_BOOST_MAX）。
- 窗口 >= INPUT_WINDOW_REFERENCE（1M）或窗口未知（<=0，渠道行与元数据都没声明）→ 中性 1.0。
- 输入 >= 阈值 → 整个因子中性（只服务小请求）。
intelligent 与 fast_intelligent 两条评分链路都必须接线，route_info 必须把
input_token_estimate / input_window_tokens 从 _collect_candidates 透传到评分调用。
"""

from rate_limiter import ModelClientPool as P


class _FakeStats:
    def consecutive_failures(self):
        return 0

    def consecutive_successes(self):
        return 0

    def error_rate(self, now, window):
        return 0.0

    def pick_factor(self, now, soft_cap, window_seconds):
        return 1.0


class _FakeClient:
    def __init__(self):
        self.username = "acct"
        self.balance = None
        self.balance_threshold = 0
        self.priority = 0
        self.weight = 80
        self.daily_requests_remaining = None
        self.daily_requests_limit = 0
        self.model_daily_remaining = {}
        self.rpm_limit = 0
        self.tpm_limit = 0
        self.concurrent_limit = 0
        self.concurrent_used = 0
        self._stats = _FakeStats()
        self._requests = []
        self._token_usages = []
        self.provider = None

    def is_blocked(self, model_id):
        return False


def test_neutral_for_large_input():
    assert P._input_window_factor(2000, 8192) == 1.0
    assert P._input_window_factor(P.INPUT_WINDOW_SMALL_THRESHOLD, 8192) == 1.0


def test_neutral_for_unknown_or_huge_window():
    assert P._input_window_factor(100, 0) == 1.0
    assert P._input_window_factor(100, -5) == 1.0
    assert P._input_window_factor(100, P.INPUT_WINDOW_REFERENCE) == 1.0
    assert P._input_window_factor(100, P.INPUT_WINDOW_REFERENCE * 2) == 1.0


def test_boost_within_cap_and_monotonic():
    factor = P._input_window_factor(100, 8192)
    assert factor > 1.0
    assert factor <= 1.0 + P.INPUT_WINDOW_BOOST_MAX
    # 窗口单调：窗口越小因子越高
    seq = [P._input_window_factor(100, w) for w in (1024, 4096, 65536, 131072, 524288)]
    assert all(a >= b for a, b in zip(seq, seq[1:])), seq
    # 输入单调：输入越小因子越高
    seq2 = [P._input_window_factor(i, 8192) for i in (10, 100, 300, 511)]
    assert all(a >= b for a, b in zip(seq2, seq2[1:])), seq2


def test_intelligent_score_wires_input_window():
    client = _FakeClient()
    small = P._intelligent_score("p", client, "m", None, 1.0, None, None, 0.0, 100, 8192)
    large = P._intelligent_score("p", client, "m", None, 1.0, None, None, 0.0, 100, P.INPUT_WINDOW_REFERENCE)
    assert small["input_window_factor"] > 1.0
    assert large["input_window_factor"] == 1.0
    assert small["score"] > large["score"], "小输入请求下小窗口候选得分必须更高"


def test_fast_intelligent_score_wires_input_window():
    client = _FakeClient()
    small = P._fast_intelligent_score("p", client, "m", None, 1.0, None, None, 0.0, 100, 8192)
    large = P._fast_intelligent_score("p", client, "m", None, 1.0, None, None, 0.0, 100, P.INPUT_WINDOW_REFERENCE)
    assert small["input_window_factor"] > 1.0
    assert large["input_window_factor"] == 1.0
    assert small["score"] > large["score"]


def test_default_args_keep_legacy_behavior():
    # 不传新参数（旧的同步测试调用方式）→ 因子中性，与未引入该维度时等价
    client = _FakeClient()
    info = P._intelligent_score("p", client, "m", None, 1.0, None, None, 0.0)
    assert info["input_window_factor"] == 1.0
