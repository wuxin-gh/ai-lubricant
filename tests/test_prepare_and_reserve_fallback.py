"""回归：候选「偏好」只做先试，不做只试。

组1 带绑定协议行 / 上游亲和命中时，``_prefer_same_protocol_candidates`` /
``_prefer_same_upstream_model_candidates`` 会把候选集收缩成组1子集。若组1 的候选
预占全部失败，``_prepare_and_reserve`` 必须回退到被偏好排除的组2..N，而不是直接
返回 None（上层据此抛 no_available_account）——否则表现为「组1 没选上就跳过后面
所有组」，候选明明还在池子里却报不可用。

同时验证两个收尾约束：
- 两批共用同一个总时限（deadline），耗时不会翻倍；
- 优先批的「耗尽」告警被压掉（回退批可能成功），回退批照常报。
"""
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from rate_limiter import ModelClientPool


def _candidate(name: str) -> dict:
    return {
        "provider_name": "p1",
        "account_client": object(),
        "routed_model": name,
        "route_info": {},
    }


def _prepare(candidates, *, request_protocol="openai", strategy="sequential", is_test=False, is_probe=False):
    return asyncio.run(ModelClientPool._prepare_and_reserve(
        candidates,
        select_fn=None,
        request_protocol=request_protocol,
        strategy=strategy,
        volume_factor=1.0,
        messages=[],
        session_id=None,
        reasons={},
        candidate_started=None,
        is_test=is_test,
        is_probe=is_probe,
    ))


def _stub_preference(monkeypatch, preferred: list[dict]) -> None:
    """让协议偏好固定收缩到 ``preferred``（模拟组1 命中绑定行）。"""
    monkeypatch.setattr(
        ModelClientPool, "_prefer_same_protocol_candidates",
        staticmethod(lambda candidates, request_protocol: preferred),
    )
    monkeypatch.setattr(
        ModelClientPool, "_prefer_same_upstream_model_candidates",
        staticmethod(lambda candidates, strategy=None: candidates),
    )


def test_falls_back_to_non_preferred_when_preferred_exhausted(monkeypatch):
    """组1 预占全失败 → 回退组2，而不是跳过；两批共用同一 deadline。"""
    c_group1 = _candidate("g1")
    c_group2 = _candidate("g2")
    reserved = ("provider", "p1", "acct")
    _stub_preference(monkeypatch, [c_group1])

    calls = []

    async def fake_select_and_reserve(cls, candidates, select_fn, messages, session_id, reasons, **kwargs):
        calls.append((list(candidates), kwargs))
        return reserved if c_group2 in candidates else None

    monkeypatch.setattr(
        ModelClientPool, "_select_and_reserve_candidates", classmethod(fake_select_and_reserve)
    )

    assert _prepare([c_group1, c_group2]) == reserved
    assert [c for c, _ in calls] == [[c_group1], [c_group2]]
    # 优先批：压掉耗尽告警（后面还有回退批）；回退批：不压。
    assert calls[0][1]["suppress_exhausted_log"] is True
    assert calls[1][1].get("suppress_exhausted_log", False) is False
    # 两批拿到的是同一个 deadline 对象（总时限不翻倍）。
    assert calls[0][1]["deadline"] is calls[1][1]["deadline"]


def test_preferred_wins_without_fallback(monkeypatch):
    """组1 预占成功 → 不回退。"""
    c_group1 = _candidate("g1")
    c_group2 = _candidate("g2")
    reserved = ("provider", "p1", "acct")
    _stub_preference(monkeypatch, [c_group1])

    calls = []

    async def fake_select_and_reserve(cls, candidates, select_fn, messages, session_id, reasons, **kwargs):
        calls.append((list(candidates), kwargs))
        return reserved

    monkeypatch.setattr(
        ModelClientPool, "_select_and_reserve_candidates", classmethod(fake_select_and_reserve)
    )

    assert _prepare([c_group1, c_group2]) == reserved
    assert [c for c, _ in calls] == [[c_group1]]


def test_no_fallback_when_preference_did_not_narrow(monkeypatch):
    """偏好未收缩候选集（返回全集）→ 只跑一次，耗尽照常报（不压告警）。"""
    c1 = _candidate("g1")
    c2 = _candidate("g2")
    _stub_preference(monkeypatch, [c1, c2])

    calls = []

    async def fake_select_and_reserve(cls, candidates, select_fn, messages, session_id, reasons, **kwargs):
        calls.append((list(candidates), kwargs))
        return None

    monkeypatch.setattr(
        ModelClientPool, "_select_and_reserve_candidates", classmethod(fake_select_and_reserve)
    )

    assert _prepare([c1, c2]) is None
    assert [c for c, _ in calls] == [[c1, c2]]
    # 没有回退批，耗尽告警不能被压掉。
    assert calls[0][1]["suppress_exhausted_log"] is False