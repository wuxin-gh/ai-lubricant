"""账号规范状态枚举 AccountClient.state() 的单元测试。

覆盖收敛后的 6 态及优先级
（disabled > credential_invalid > quota_exhausted > frozen > checking > available），
以及模型级冻结的实时性（TTL 到期后同一方法自动改判）与冻结条目清理。

2026-10-25 收敛：cooling 并入 frozen（时长差异不再是独立状态）、model_frozen 退出
账号状态（is_model_frozen 二维判）、uninitialized/auth_failed 并入 credential_invalid
或降为 auth_ok 诊断字段；凭证失效/额度耗尽改存 _condition 条件态（与时间冻结分离）。
"""
from __future__ import annotations

import time
from types import SimpleNamespace

from rate_limiter import AccountClient, AccountState


def _make_client(username: str = "acct1") -> AccountClient:
    provider = SimpleNamespace(PROVIDER_NAME="custom", username=username, quotas=None)
    return AccountClient(provider, rpm_limit=0)


def test_state_available_when_auth_ok_and_not_frozen():
    c = _make_client()
    c.auth_ok = True
    assert c.state() is AccountState.AVAILABLE


def test_state_checking_when_auth_unknown():
    c = _make_client()
    c.auth_ok = None
    assert c.state() is AccountState.CHECKING


def test_state_available_when_auth_false():
    """auth_ok=False 只是体检诊断（可能误判），不再产状态、不拦路。"""
    c = _make_client()
    c.auth_ok = False
    assert c.state() is AccountState.AVAILABLE


def test_state_frozen_for_temporary_freeze():
    """临时冻结与永久冻结是同一个 frozen 状态：时长差异由 cooldown_remaining 读。"""
    c = _make_client()
    c.auth_ok = True
    c.freeze(kind="account", seconds=300, reason="freeze_policy:today")
    # 临时冷却：is_frozen 为 True，有剩余秒数 → frozen（不再分 cooling）。
    assert c.is_frozen is True
    assert c.cooldown_remaining() > 0
    assert c.state() is AccountState.FROZEN


def test_state_frozen_for_permanent_freeze():
    c = _make_client()
    c.auth_ok = True
    c.freeze(kind="account", seconds=None, reason="permanent")
    assert c.is_frozen is True
    assert c.cooldown_remaining() == 0
    assert c.state() is AccountState.FROZEN


def test_state_disabled_regardless_of_auth():
    c = _make_client()
    c.auth_ok = False
    c.disabled = True
    assert c.state() is AccountState.DISABLED


def test_disabled_takes_priority_over_frozen():
    """禁用优先于冻结：账号 switch 关掉后即便还留着永久冻结，也判 disabled（对齐路由）。"""
    c = _make_client()
    c.auth_ok = True
    c.disabled = True
    c.freeze(kind="account", seconds=None, reason="permanent")
    assert c.is_frozen is True
    assert c.state() is AccountState.DISABLED


def test_state_value_is_plain_string():
    """AccountState 是 str 枚举，.value 可直接进 JSON 响应。"""
    c = _make_client()
    c.auth_ok = True
    assert c.state().value == "available"
    assert AccountState.FROZEN.value == "frozen"
    assert AccountState.CREDENTIAL_INVALID.value == "credential_invalid"


# ── 条件态：credential / quota（与时间冻结分离） ──


def test_state_credential_invalid_from_condition():
    """spec 抛 CredentialInvalid → 写 _condition → state 判 credential_invalid。"""
    c = _make_client()
    c.auth_ok = True
    assert c.set_condition("credential", "refresh_token 已被消耗")
    assert c.state() is AccountState.CREDENTIAL_INVALID


def test_state_quota_exhausted_from_condition():
    c = _make_client()
    c.auth_ok = True
    c.set_condition("quota", "积分耗尽")
    assert c.state() is AccountState.QUOTA_EXHAUSTED


def test_condition_takes_priority_over_frozen():
    """条件态先于时间冻结：不会互相吞。"""
    c = _make_client()
    c.auth_ok = True
    c.set_condition("credential", "dead")
    c.freeze(kind="account", seconds=300, reason="today")
    assert c.state() is AccountState.CREDENTIAL_INVALID


def test_clear_condition_credential():
    """credential 条件态由重新授权/探测成功清（clear_credential_condition）。"""
    c = _make_client()
    c.auth_ok = True
    c.set_condition("credential", "dead")
    assert c.clear_condition("credential") is True
    assert c.condition_kind == ""
    assert c.state() is AccountState.AVAILABLE


def test_clear_condition_credential_only():
    """credential 只能由重新授权/探测成功清（pool.clear_credential_condition）；
    这里锁住 AccountClient 层的分类清除语义：只清指定 kind。"""
    c = _make_client()
    c.auth_ok = True
    c.set_condition("credential", "dead")
    c.set_condition("quota", "积分耗尽")   # 后者覆盖前者（同一桶）
    # 单独清 credential 时不命中（当前是 quota），返回 False 且状态不变
    assert c.clear_condition("credential") is False
    assert c.condition_kind == "quota"
    # 清 quota 命中
    assert c.clear_condition("quota") is True
    assert c.state() is AccountState.AVAILABLE


def test_state_credential_invalid_when_is_init_false():
    """凭证字段不全（is_init False）= 凭证不可用，并入 credential_invalid。"""
    provider = SimpleNamespace(PROVIDER_NAME="custom", username="acct1", quotas=None,
                               is_init=lambda: False)
    c = AccountClient(provider, rpm_limit=0)
    c.auth_ok = True
    assert c.state() is AccountState.CREDENTIAL_INVALID


# ── 模型级冻结（已退出账号状态，is_model_frozen 二维判） ──


def test_state_available_when_only_a_model_is_frozen():
    """账号级未冻、单个模型被冻 → 账号 state 仍 available（模型挡由 is_model_frozen 判）。"""
    c = _make_client()
    c.auth_ok = True
    c.freeze(kind="account_model", model_id="m1", seconds=3600, reason="429")
    assert c.is_frozen is False
    assert c.frozen_model_ids() == ["m1"]
    assert c.state() is AccountState.AVAILABLE
    assert c.is_blocked("m1") is True      # 该模型被消费类操作过滤
    assert c.is_blocked("other") is False  # 其他模型不受影响


def test_account_freeze_takes_priority_over_model_frozen():
    """账号级冻结时 state=frozen（模型级冻结条目仍在）。"""
    c = _make_client()
    c.auth_ok = True
    c.freeze(kind="account", seconds=300, reason="today")
    c.freeze(kind="account_model", model_id="m1", seconds=3600, reason="429")
    assert c.state() is AccountState.FROZEN


def test_state_flips_back_to_available_when_account_ttl_expires(monkeypatch):
    """实时性：账号级 300s、模型级 3600s，时间推过 300s 后同一个 state() 自动改判。

    不需要任何刷新动作——状态是实时算出来的属性方法，这正是用户第 1 点的要求。
    """
    base = time.time()
    c = _make_client()
    c.auth_ok = True
    c.freeze(kind="account", seconds=300, reason="today")
    c.freeze(kind="account_model", model_id="m1", seconds=3600, reason="429")
    assert c.state() is AccountState.FROZEN

    import rate_limiter
    monkeypatch.setattr(rate_limiter.time, "time", lambda: base + 400)
    assert c.state() is AccountState.AVAILABLE
    # 再推过模型 TTL → 仍是 available（模型级只影响 is_model_frozen）
    monkeypatch.setattr(rate_limiter.time, "time", lambda: base + 4000)
    assert c.state() is AccountState.AVAILABLE


def test_frozen_model_ids_prunes_expired_entries(monkeypatch):
    """frozen_model_ids 惰性剔除已到期条目：过期条目此前只有 unfreeze 会删，会一直堆着。"""
    base = time.time()
    c = _make_client()
    c.auth_ok = True
    c.freeze(kind="account_model", model_id="m1", seconds=60, reason="429")
    c.freeze(kind="account_model", model_id="m2", seconds=3600, reason="429")
    import rate_limiter
    monkeypatch.setattr(rate_limiter.time, "time", lambda: base + 120)
    assert c.frozen_model_ids() == ["m2"]
    assert "m1" not in c._freeze_state["models"]


def test_frozen_model_ids_sorted_by_soonest_expiry():
    """返回顺序按最快到期优先，探测封顶时先测最快恢复的模型；永久冻结排最后。"""
    c = _make_client()
    c.auth_ok = True
    c.freeze(kind="account_model", model_id="slow", seconds=3600, reason="429")
    c.freeze(kind="account_model", model_id="fast", seconds=60, reason="429")
    c.freeze(kind="account_model", model_id="forever", seconds=None, reason="permanent")
    assert c.frozen_model_ids() == ["fast", "slow", "forever"]


def test_prune_freeze_for_models_removes_deleted_models():
    """模型从渠道模型表删除后，prune 清掉其冻结条目并返回被清列表（供调用方清 Redis）。"""
    c = _make_client()
    c.auth_ok = True
    c.freeze(kind="account_model", model_id="keep", seconds=3600, reason="429")
    c.freeze(kind="account_model", model_id="gone", seconds=3600, reason="429")
    removed = c.prune_freeze_for_models({"keep"})
    assert removed == ["gone"]
    assert c.frozen_model_ids() == ["keep"]
    # 只剩已删模型的冻结时，清完账号回到 available，不再有幽灵 model_frozen。
    assert c.prune_freeze_for_models(set()) == ["keep"]
    assert c.state() is AccountState.AVAILABLE


def test_auth_false_and_model_frozen_still_available():
    """auth_ok=False 是诊断字段；模型级冻结只挡该模型，账号 state 仍 available。"""
    c = _make_client()
    c.auth_ok = False
    c.freeze(kind="account_model", model_id="m1", seconds=3600, reason="429")
    assert c.state() is AccountState.AVAILABLE
    assert c.is_blocked("m1") is True
