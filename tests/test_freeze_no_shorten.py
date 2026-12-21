"""AccountClient.freeze() 「时间冻结只增不减」契约。

现网事故（2026-11-03 ch-28 codebuddy）：上游 429/6004 把账号冻到重置时刻（数小时，
category=temporary），数毫秒后另一路请求的 ServerDisconnectedError 触发渠道级
「所有账号已冻结 120 秒」，逐账号 `_freeze_account(120)` 把到期点从 22:24 冲成
now+120、category 抹成空 → 账号每 ~2 分钟解冻复发，一上午被 6004 重打 40+ 次。

锁的规则：
1. 长冻结后接短冻结 → 保留长的（返回 False，不改 until/reason/category）；
2. 短冻结后接长冻结 → 正常延长；
3. 永久(None) vs 临时/长 → 永久视为最晚；临时来不来都保持永久；
4. 已过期的旧冻结（until<=now）按「未冻」处理，新冻结正常写；
5. account_model 桶同规则；桶里缺失该模型 ≠ 「永久」，不得误判；
6. refresh=False 已冻结返回 False 的旧语义不回归。

纯内存 AccountClient，不依赖 PG/Redis（freeze 只改桶；Redis/广播由 ProviderPool 下沉层负责）。
"""
from __future__ import annotations

import time
from types import SimpleNamespace

from rate_limiter import AccountClient, ROUTABLE_STATES


def _client(username: str = "acct1") -> AccountClient:
    provider = SimpleNamespace(PROVIDER_NAME="ch-28", username=username, quotas=None)
    provider.is_init = lambda: True
    return AccountClient(provider, rpm_limit=0)


def _until(c: AccountClient) -> object:
    return c._freeze_state["account"]["until"]


def test_long_then_short_keeps_long():
    """6004 长冻结 → 渠道 120s 短惩罚：不缩短、不改 category、返回 False。"""
    c = _client()
    assert c.freeze(kind="account", seconds=32169, reason="6004 usage", category="temporary") is True
    long_until = _until(c)
    assert c.state().name == "FROZEN" and c.state() not in ROUTABLE_STATES

    # 渠道级短惩罚（refresh=True 看重不缩短，而非无条件覆写）
    assert c.freeze(kind="account", seconds=120, reason="Server disconnected", category="") is False
    assert _until(c) == long_until
    assert c._freeze_state["account"].get("category") == "temporary"
    assert c._freeze_state["account"]["reason"] == "6004 usage"
    assert c.state().name == "FROZEN"


def test_short_then_long_extends():
    """短冻结后接更长的 → 正常延长（反复失败刷新 TTL 的语义不回归）。"""
    c = _client()
    assert c.freeze(kind="account", seconds=120) is True
    first = _until(c)
    assert c.freeze(kind="account", seconds=32169, category="temporary") is True
    assert _until(c) >= first + 32000


def test_permanent_beats_temporary():
    """永久冻结不被临时/长冻结缩短或改写类别。"""
    c = _client()
    assert c.freeze(kind="account", seconds=None, reason="persist", category="") is True
    assert _until(c) is None
    assert c.freeze(kind="account", seconds=32169, category="temporary") is False
    assert _until(c) is None


def test_temporary_then_permanent_upgrades():
    """临时冻结后补一笔永久冻结 → 升级为永久。"""
    c = _client()
    assert c.freeze(kind="account", seconds=32169) is True
    assert c.freeze(kind="account", seconds=None, reason="persist") is True
    assert _until(c) is None


def test_expired_freeze_treated_as_unfrozen():
    """已过期的旧冻结不被当成「还在冻」→ 新冻结照常写。"""
    c = _client()
    c._freeze_state["account"]["until"] = time.time() - 5  # 已过期
    assert c.freeze(kind="account", seconds=300, category="temporary") is True
    assert isinstance(_until(c), float) and _until(c) > time.time() + 290


def test_account_model_bucket_no_shorten():
    """模型级冻结同规则；缺失的 model 桶不是「永久」，不得误拦。"""
    c = _client()
    assert c.freeze(kind="account_model", model_id="opus", seconds=32169, category="temporary") is True
    long_until = c._freeze_state["models"]["opus"]["until"]
    assert c.freeze(kind="account_model", model_id="opus", seconds=120, category="") is False
    assert c._freeze_state["models"]["opus"]["until"] == long_until
    # 另一个模型从未冻过 → 正常写，不被误判成永久
    assert c.freeze(kind="account_model", model_id="sonnet", seconds=600) is True
    assert c._freeze_state["models"]["sonnet"]["until"] > time.time() + 590


def test_refresh_false_unchanged():
    """refresh=False 时已冻结不动的旧语义不回归。"""
    c = _client()
    assert c.freeze(kind="account", seconds=32169, refresh=False) is True
    kept = _until(c)
    assert c.freeze(kind="account", seconds=99999, refresh=False) is False
    assert _until(c) == kept