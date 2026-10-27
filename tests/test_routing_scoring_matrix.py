# -*- coding: utf-8 -*-
"""选路评分矩阵预览（preview_scoring_matrix）回归测试。

行 = (渠道+账号+模型) 候选，列 = SCORING_MATRIX_COLUMNS + final_score + probability；
渠道视图按渠道聚合（最高分 + 因子均值 + 渠道概率）。验证：
- 列结构与评分器返回的键一一对应；
- 每个候选的 final_score 与直接调 _intelligent_score 一致（复用真实评分器）；
- probability 归一化到该视图候选集；
- provider / model 筛选生效；
- 输入窗口亲和体现在 input_window_factor 列。
"""

import asyncio
from enum import Enum

import pytest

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


class _FakeState(Enum):
    AVAILABLE = "available"


class _FakeClient:
    def __init__(self, user, prio=0, weight=80):
        self.username = user
        self.balance = None
        self.balance_threshold = 0
        self.priority = prio
        self.weight = weight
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

    def state(self):
        return _FakeState.AVAILABLE


class _FakeChannel:
    def __init__(self, models):
        self.models = models


class _FakePool:
    def __init__(self, models, clients):
        self.channel = _FakeChannel(models)
        self.clients = clients


@pytest.fixture
def fake_pools(monkeypatch):
    small = [{"model_id": "gpt-x", "enabled": True, "extra_config": {"max_context_tokens": 8192}}]
    big = [{"model_id": "gpt-x", "enabled": True, "extra_config": {"max_context_tokens": 1048576}}]
    other = [{"model_id": "gpt-y", "enabled": True, "extra_config": {"max_context_tokens": 32768}}]
    pools = {
        "chan_small": _FakePool(small, [_FakeClient("a1"), _FakeClient("a2", prio=1)]),
        "chan_big": _FakePool(big, [_FakeClient("b1", weight=100)]),
        "chan_other": _FakePool(other, [_FakeClient("o1")]),
    }
    monkeypatch.setattr(P, "_provider_pools", pools)
    return pools


def test_matrix_columns_match_scorer_keys(fake_pools):
    res = asyncio.run(P.preview_scoring_matrix(input_token_estimate=100))
    assert res["columns"], "必须有列定义"
    # 每列 key 都应是评分器返回的键
    info = P._intelligent_score(
        "chan_small", fake_pools["chan_small"].clients[0], "gpt-x",
        None, 1.0, None, None, 0.0, 100, 8192,
    )
    for col in res["columns"]:
        assert col["key"] in info, f"列 {col['key']} 不在评分器输出中"


def test_matrix_rows_final_score_matches_scorer(fake_pools):
    res = asyncio.run(P.preview_scoring_matrix(input_token_estimate=100))
    assert len(res["rows"]) == 4  # 2 + 1 + 1
    # 抽查一行：final_score 与直接调用一致
    row = next(r for r in res["rows"] if r["provider"] == "chan_other")
    direct = P._intelligent_score(
        "chan_other", fake_pools["chan_other"].clients[0], "gpt-y",
        None, 1.0, None, None, 0.0, 100, 32768,
    )
    assert row["final_score"] == pytest.approx(round(direct["score"], 4), abs=1e-4)


def test_probability_normalized(fake_pools):
    res = asyncio.run(P.preview_scoring_matrix(input_token_estimate=100))
    total = sum(r["probability"] for r in res["rows"])
    assert total == pytest.approx(1.0, abs=1e-3)


def test_input_window_factor_present_and_boosted(fake_pools):
    res = asyncio.run(P.preview_scoring_matrix(input_token_estimate=100))
    small = [r for r in res["rows"] if r["provider"] == "chan_small"]
    big = [r for r in res["rows"] if r["provider"] == "chan_big"]
    assert all(r["factors"]["input_window_factor"] > 1.0 for r in small)
    assert all(r["factors"]["input_window_factor"] == 1.0 for r in big)


def test_provider_filter(fake_pools):
    res = asyncio.run(P.preview_scoring_matrix(provider="chan_big", input_token_estimate=100))
    assert {r["provider"] for r in res["rows"]} == {"chan_big"}
    assert {c["provider"] for c in res["channels"]} == {"chan_big"}


def test_model_filter(fake_pools):
    res = asyncio.run(P.preview_scoring_matrix(model="gpt-y", input_token_estimate=100))
    assert {r["model"] for r in res["rows"]} == {"gpt-y"}


def test_channel_aggregate_uses_max(fake_pools):
    res = asyncio.run(P.preview_scoring_matrix(input_token_estimate=100))
    chan_small = next(c for c in res["channels"] if c["provider"] == "chan_small")
    row_max = max(
        r["final_score"] for r in res["rows"]
        if r["provider"] == "chan_small" and not r["blocked"]
    )
    assert chan_small["final_score"] == pytest.approx(row_max, abs=1e-4)
    assert chan_small["candidates"] == 2