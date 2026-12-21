"""成功后自动解除冻结的单元测试。

覆盖 clear_runtime_freeze_on_success 的语义：
- 账号永久冻结状态（is_frozen）成功后清除；
- 账号级运行时冷却（_cooldown_until）成功后清除；
- 连续失败熔断（_failure_cooldown_until / _circuit_failures / _consecutive_failures）成功后归零；
- 仅成功模型的模型级冷却被清，其它模型冷却保留；
- 绝不动 disabled（账号开关关闭，禁用不是冻结）；
- 未冻结时返回 False，不做无谓广播；
- record_account_success 会顺带触发自动解冻。
"""
from __future__ import annotations

import time
from types import SimpleNamespace

from rate_limiter import AccountClient, ModelClientPool, ProviderPool


def _make_provider(provider_name: str = "custom", username: str = "acct1") -> SimpleNamespace:
    p = SimpleNamespace()
    p.PROVIDER_NAME = provider_name
    p.username = username
    p.quotas = None
    return p


def _make_pool(provider_name: str = "custom", username: str = "acct1") -> tuple[ProviderPool, AccountClient]:
    pool = ProviderPool(provider_name, object)
    client = AccountClient(_make_provider(provider_name, username), rpm_limit=0)
    pool.clients = [client]
    return pool, client


def _reset_mirror():
    # 模型级冻结已收进 AccountClient._freeze_state；每个测试都会创建新池。
    return None


def test_account_cooldown_cleared_on_success():
    _reset_mirror()
    pool, client = _make_pool()
    client.set_cooldown(300, reason="freeze_policy:rate_limit")
    assert client._cooldown_until > time.time()

    changed = pool.clear_runtime_freeze_on_success("acct1")

    assert changed is True
    assert client._cooldown_until == 0
    assert client.cooldown_reason == ""


def test_failure_stats_do_not_create_freeze_on_success():
    _reset_mirror()
    pool, client = _make_pool()
    client._stats.record_failure(time.time(), account_level=True)
    client._stats.record_failure(time.time(), account_level=True)
    client._stats._consecutive_failures = 3

    changed = pool.clear_runtime_freeze_on_success("acct1")

    # 失败统计只参与评分，不是冻结态；成功路径无需“解冻”统计。
    assert changed is False
    assert client.is_frozen is False
    assert client._stats.consecutive_failures() == 3


def test_model_cooldown_cleared_only_for_succeeded_model():
    _reset_mirror()
    pool, client = _make_pool()
    now = time.time()
    # 两个模型都被冻结；只有 m1 成功
    client.freeze(kind="account_model", model_id="m1", seconds=300)
    client.freeze(kind="account_model", model_id="m2", seconds=300)

    changed = pool.clear_runtime_freeze_on_success("acct1", "m1")

    assert changed is True
    # m1 解冻，m2 冷却保留
    assert not client.is_model_frozen("m1")
    assert client.is_model_frozen("m2")


def test_account_cooldown_clears_all_model_cooldowns():
    _reset_mirror()
    pool, client = _make_pool()
    now = time.time()
    client.set_cooldown(300, reason="account")
    client.freeze(kind="account_model", model_id="m1", seconds=300)
    client.freeze(kind="account_model", model_id="m2", seconds=300)

    # 账号级冷却存在时，即便只成功了 m1，也证明整账号可达 → 全部模型镜像清除
    changed = pool.clear_runtime_freeze_on_success("acct1", "m1")

    assert changed is True
    assert client._cooldown_until == 0
    assert not client.is_model_frozen("m1")
    assert not client.is_model_frozen("m2")


def test_is_frozen_cleared():
    _reset_mirror()
    pool, client = _make_pool()
    client.freeze(kind="account", seconds=None)

    changed = pool.clear_runtime_freeze_on_success("acct1")

    # 即使没有附带 TTL 冷却，永久冻结本身也应被识别并解除。
    assert changed is True
    assert client.is_frozen is False


def test_disabled_not_touched():
    _reset_mirror()
    pool, client = _make_pool()
    client.disabled = True
    client.disable_reason = "switch_off"
    client.set_cooldown(300, reason="freeze")

    pool.clear_runtime_freeze_on_success("acct1")

    # 账号关闭（开关）不是冻结，绝不动
    assert client.disabled is True
    assert client.disable_reason == "switch_off"


def test_no_freeze_returns_false():
    _reset_mirror()
    pool, client = _make_pool()

    changed = pool.clear_runtime_freeze_on_success("acct1")

    assert changed is False


def test_unknown_username_returns_false():
    _reset_mirror()
    pool, _ = _make_pool()

    assert pool.clear_runtime_freeze_on_success("nobody") is False


def test_record_account_success_triggers_unfreeze(monkeypatch):
    _reset_mirror()
    pool, client = _make_pool()
    client.set_cooldown(300, reason="freeze")
    monkeypatch.setitem(ModelClientPool._provider_pools, "custom", pool)

    ModelClientPool.record_account_success("custom", "acct1", "m1")

    assert client._cooldown_until == 0


# ==================== 模型级 quota 冻结的签到恢复（2026-11-08 死锁定案）====================
# 上游 1005/402 → 模型级永久冻结（category=quota），旧实现签到成功只查账号级桶与
# 条件态桶，模型级桶看不见 → 额度恢复后模型永远冻死（zcode 多套餐 / autoclaw 积分
# 不足双实锤）。定案：恢复挂签到/同步/领取等「不带 model_id 的成功路径」。


def test_checkin_clears_model_level_quota_freeze():
    """签到成功（不带 model_id）→ 模型级 quota 永久冻结一并解除。"""
    _reset_mirror()
    pool, client = _make_pool()
    client.freeze(kind="account_model", model_id="GLM-5.3-Flash", seconds=None,
                  reason="ZCode 模型额度告罄", category="quota")

    changed = pool.clear_runtime_freeze_on_success("acct1")

    assert changed is True
    assert not client.is_model_frozen("GLM-5.3-Flash")


def test_checkin_keeps_model_quota_free_freeze():
    """免费额度（category=model_quota）：积分同步/签到成功**不解除**。

    autoclaw GLM-5.3 免费额度耗尽后上游 403「free quota used up」，与积分钱包两套
    体系——积分回正也顶不上。若被成功路径清掉，选路会重新选中又 403，FREEZE↔CLEAR
    抽搐。必须保留，只由手动解冻/模型删除清除。
    """
    _reset_mirror()
    pool, client = _make_pool()
    client.freeze(kind="account_model", model_id="glm-5.3", seconds=None,
                  reason="AutoClaw 模型免费额度已用完（订阅会员或换号后恢复）",
                  category="model_quota")

    changed = pool.clear_runtime_freeze_on_success("acct1")

    assert changed is False
    assert client.is_model_frozen("glm-5.3")


def test_checkin_clears_quota_but_keeps_model_quota_together():
    """同账号混有 quota 与 model_quota 两个模型冻结：只清 quota，保留 model_quota。"""
    _reset_mirror()
    pool, client = _make_pool()
    client.freeze(kind="account_model", model_id="zcode-ok", seconds=None,
                  reason="quota", category="quota")
    client.freeze(kind="account_model", model_id="glm-5.3", seconds=None,
                  reason="free quota", category="model_quota")

    changed = pool.clear_runtime_freeze_on_success("acct1")

    assert changed is True
    assert not client.is_model_frozen("zcode-ok")
    assert client.is_model_frozen("glm-5.3")


def test_checkin_keeps_non_quota_model_freeze():
    """普通规则/临时模型冻结不由成功路径清——它们自己会到期。"""
    _reset_mirror()
    pool, client = _make_pool()
    client.freeze(kind="account_model", model_id="m-temp", seconds=300,
                  reason="channel rule", category="temporary")
    client.freeze(kind="account_model", model_id="m-rule", seconds=300, reason="rule")

    changed = pool.clear_runtime_freeze_on_success("acct1")

    assert changed is False
    assert client.is_model_frozen("m-temp")
    assert client.is_model_frozen("m-rule")


def test_checkin_clears_legacy_quota_freeze_by_reason():
    """旧 Redis 值回灌的条目没有 category：reason 带「额度」字样按额度语义兜底识别。"""
    _reset_mirror()
    pool, client = _make_pool()
    client.freeze(kind="account_model", model_id="GLM-5.3", seconds=None,
                  reason="ZCode 模型额度告罄（GLM-5.3，HTTP 403）：exceed quota limit")

    changed = pool.clear_runtime_freeze_on_success("acct1")

    assert changed is True
    assert not client.is_model_frozen("GLM-5.3")


def test_checkin_keeps_legacy_freeze_without_quota_reason():
    """无 category 且 reason 与额度无关 → 不动（普通规则冻结语义）。"""
    _reset_mirror()
    pool, client = _make_pool()
    client.freeze(kind="account_model", model_id="m1", seconds=None, reason="server error storm")

    changed = pool.clear_runtime_freeze_on_success("acct1")

    assert changed is False
    assert client.is_model_frozen("m1")


def test_success_on_one_model_keeps_other_quota_freezes():
    """带 model_id 的请求成功路径只清成功模型，其余模型级额度冻结保留（原语义不变）。"""
    _reset_mirror()
    pool, client = _make_pool()
    client.freeze(kind="account_model", model_id="m1", seconds=300)
    client.freeze(kind="account_model", model_id="m2", seconds=None,
                  reason="quota", category="quota")

    changed = pool.clear_runtime_freeze_on_success("acct1", "m1")

    assert changed is True
    assert not client.is_model_frozen("m1")
    assert client.is_model_frozen("m2")
