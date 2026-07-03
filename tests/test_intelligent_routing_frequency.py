"""频率惩罚（短期滑窗降权）单元测试。

验证：用多了降权 + 窗口过期恢复 + 与智能评分的联动打破粘性。
"""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from rate_limiter import ModelClientPool, AccountClient


def _make_account(provider=None, username="u1"):
    prov = provider or type("P", (), {"PROVIDER_NAME": "p1", "username": "u1"})()
    # 用最小参数构造 AccountClient，避免触发真实 provider 依赖
    return AccountClient(provider=prov, rpm_limit=0, priority=0, weight=1)


def test_frequency_factor_no_penalty_below_soft_cap():
    acc = _make_account()
    now = time.time()
    for _ in range(ModelClientPool.PICK_SOFT_CAP):
        acc._recent_picks.append(now)
    assert ModelClientPool._frequency_factor(acc) == 1.0


def test_frequency_factor_decays_after_soft_cap_with_floor():
    acc = _make_account()
    now = time.time()
    # 远超 SOFT_CAP，应被地板 0.3 封住
    for _ in range(20):
        acc._recent_picks.append(now)
    factor = ModelClientPool._frequency_factor(acc)
    assert factor == 0.3


def test_frequency_factor_linear_decay_between_cap_and_floor():
    acc = _make_account()
    now = time.time()
    # 超额 1 次：1.0 - 1*0.15 = 0.85
    for _ in range(ModelClientPool.PICK_SOFT_CAP + 1):
        acc._recent_picks.append(now)
    assert ModelClientPool._frequency_factor(acc) == 0.85


def test_frequency_factor_recovers_after_window_expires():
    acc = _make_account()
    now = time.time()
    # 全部是过期时间戳
    expired = now - (ModelClientPool.PICK_WINDOW_SECONDS + 5)
    for _ in range(20):
        acc._recent_picks.append(expired)
    assert ModelClientPool._frequency_factor(acc) == 1.0
    # 过期时间戳被顺手清理
    assert acc._recent_picks == []


def test_intelligent_score_drops_when_account_over_picked(monkeypatch):
    """同一账号在窗口内被选多次后，intelligent 评分的 frequency_score 下降，total 随之下降。"""
    acc = _make_account()
    monkeypatch.setattr(ModelClientPool, "_account_error_rate", classmethod(lambda cls, c: 0.0))
    monkeypatch.setattr(ModelClientPool, "_quota_factor", classmethod(lambda cls, c, m: 1.0))
    monkeypatch.setattr(ModelClientPool, "_headroom_factor", classmethod(lambda cls, c: 1.0))
    monkeypatch.setattr(ModelClientPool, "_channel_scores", {"p1": {"ttft_ewma_ms": 100}})

    fresh = ModelClientPool._intelligent_score("p1", acc, "m1")
    over_picked_score = fresh["score"]
    over_picked_freq = fresh["frequency_score"]

    now = time.time()
    for _ in range(10):
        acc._recent_picks.append(now)

    after = ModelClientPool._intelligent_score("p1", acc, "m1")
    assert after["frequency_score"] < over_picked_freq
    assert after["frequency_score"] == 0.3
    assert after["score"] < over_picked_score


def test_frequency_penalty_breaks_stickiness():
    """两个账号 A/B，A 静态分略高；不接频率惩罚 A 必中，接入后 B 命中率显著上升。"""
    pa = _make_account(username="A", provider=type("P", (), {"PROVIDER_NAME": "p1"})())
    pb = _make_account(username="B", provider=type("P", (), {"PROVIDER_NAME": "p1"})())
    # A 的 speed 略优（更快的 TTFT），其余维度相同
    ModelClientPool._channel_scores = {"p1": {"ttft_ewma_ms": 100}}  # speed_score=1.0

    import rate_limiter as rl

    candidates = [
        {"provider_name": "p1", "account_client": pa, "routed_model": "m1", "route_info": {}},
        {"provider_name": "p1", "account_client": pb, "routed_model": "m1", "route_info": {}},
    ]

    # 先不触发频率惩罚（A 命中后 _recent_picks 才增长）
    a_hits = b_hits = 0
    now = time.time()
    for _ in range(50):
        # 模拟 A 已被连续选中多次（粘性场景）
        pa._recent_picks = [now] * 8
        pb._recent_picks = []
        picked = ModelClientPool._close_score_random_pick(_scored_copy(candidates))
        if picked["account_client"] is pa:
            a_hits += 1
        else:
            b_hits += 1

    # 频率惩罚后，B 应被显著选中（>30%）
    assert b_hits > 15, f"频率惩罚未生效：B 仅命中 {b_hits}/50"


def _scored_copy(candidates):
    """给候选打分（复用 intelligent 评分），返回带 route_info.score 的浅拷贝列表。"""
    out = []
    for c in candidates:
        info = ModelClientPool._intelligent_score(c["provider_name"], c["account_client"], c["routed_model"])
        cc = dict(c)
        cc["route_info"] = {"score": info["score"]}
        out.append(cc)
    return out
