"""供应商通知回归测试：账号额度耗尽 / 凭证失效 / 模型增删。

锁定三件事：
1. 条件态（credential/quota）真变更 → 发对应事件，且是 background 发射（不阻塞主流程）；
   同类同因的重复请求不再发（幂等去重）。
2. 模型增删通知只在自动拉取（notify_model_changes=True）时发；手动 refresh_models 不发。
3. 这些事件类型都在事件目录里（否则用户在「添加事件」弹框里配不了订阅）。
"""
from __future__ import annotations

import asyncio

import pytest

from user_platform import notify_core, notify_service
import rate_limiter
from rate_limiter import AccountClient, ModelClientPool, ProviderPool


class FakeProvider:
    PROVIDER_NAME = "custom"
    SUPPORTS_TOKEN_AUTO_REFRESH = False

    def __init__(self, username: str):
        self.username = username
        self.quotas = None
        self.invitation_interval = 0

    def is_init(self) -> bool:
        return True


def _make_pool(username: str = "acct1") -> ProviderPool:
    pool = ProviderPool("demo", object)
    pool.clients = [AccountClient(FakeProvider(username), rpm_limit=0)]
    return pool


def _capture_bg(monkeypatch) -> list[dict]:
    """截获 emit_supplier_event_background（双投递入口），收集每次调用。

    真实入口是 emit_supplier_event_background（同步 ensure_future），它内部
    emit_notification 两遍（platform + 渠道 owner）。测试只钉门控与幂等，
    不验证双投递内部细节——那是 emit_supplier_event 自己的事。
    """
    emits: list[dict] = []

    def _fake_bg(event_type: str, provider_name: str, **kwargs):
        emits.append({"event_type": event_type, "provider_name": provider_name, **kwargs})

    monkeypatch.setattr(notify_core, "emit_supplier_event_background", _fake_bg)
    return emits


# ---- 条件态事件类型都在目录里 ----

def test_supplier_event_types_are_in_catalogue():
    """四个供应商事件必须在事件目录里，否则「添加事件」弹框里看不到。"""
    all_events = {e["type"] for e in notify_service.NOTIFY_EVENT_TYPES}
    for t in (
        "account.quota_exhausted",
        "account.credential_invalid",
        "model.added",
        "model.removed",
    ):
        assert t in all_events, f"事件类型 {t} 不在目录里，无法配置订阅"
        assert t in notify_core._EVENT_TITLES, f"{t} 缺少标题映射"


# ---- 凭证失效 / 额度耗尽：条件态真变更才发，幂等不重复 ----

@pytest.mark.asyncio
async def test_credential_invalid_emits_event(monkeypatch):
    emits = _capture_bg(monkeypatch)
    pool = _make_pool()

    pool._apply_condition_state(pool.clients[0], "credential", "401 invalid token")

    assert [e["event_type"] for e in emits] == ["account.credential_invalid"]
    note = emits[0]
    assert note["provider_name"] == "demo"
    assert note["params"]["account_username"] == "acct1"
    assert note["params"]["provider_name"] == "demo"
    assert note["severity"] == "error"


@pytest.mark.asyncio
async def test_quota_exhausted_emits_event(monkeypatch):
    emits = _capture_bg(monkeypatch)
    pool = _make_pool()

    pool._apply_condition_state(pool.clients[0], "quota", "insufficient balance")

    assert [e["event_type"] for e in emits] == ["account.quota_exhausted"]
    assert emits[0]["provider_name"] == "demo"
    assert emits[0]["severity"] == "warning"


@pytest.mark.asyncio
async def test_condition_repeat_does_not_re_emit(monkeypatch):
    """同类同因重复请求：第二次 set_condition 幂等返回 False，不再重复发事件。"""
    emits = _capture_bg(monkeypatch)
    pool = _make_pool()

    pool._apply_condition_state(pool.clients[0], "credential", "401 invalid token")
    pool._apply_condition_state(pool.clients[0], "credential", "401 invalid token")

    assert len(emits) == 1, "重复的同类同因条件态不该重复通知"


@pytest.mark.asyncio
async def test_condition_switch_emits_again(monkeypatch):
    """不同类（凭证→额度）：状态真变更，应再次发事件。"""
    emits = _capture_bg(monkeypatch)
    pool = _make_pool()

    pool._apply_condition_state(pool.clients[0], "credential", "401 invalid token")
    pool._apply_condition_state(pool.clients[0], "quota", "insufficient balance")

    assert [e["event_type"] for e in emits] == [
        "account.credential_invalid",
        "account.quota_exhausted",
    ]
    assert emits[0]["provider_name"] == "demo"
    assert emits[1]["provider_name"] == "demo"


def test_no_loop_condition_does_not_emit(monkeypatch):
    """同步无事件循环（best-effort 守卫）：不发通知也不抛异常。"""
    emits = _capture_bg(monkeypatch)
    pool = _make_pool()

    pool._apply_condition_state(pool.clients[0], "credential", "401 invalid token")

    assert emits == [], "无运行 loop 时应静默跳过通知，不抛异常"


# ---- 模型增删：自动拉取才发，手动不发（端到端跑 refresh_models）----

def _patch_sync(monkeypatch, provider, provider_rows):
    """挂最小假 PostgresClient + 池，让 refresh_models 跑通一次增删同步。"""
    from channel import Channel

    class _Client:
        disabled = False

        def __init__(self):
            self.provider = provider

    class _Pool:
        clients = []
        channel = Channel("prov", {"provider_name": "prov"})

        async def get_initialized_provider(self):
            return self.clients[0].provider

    pool = _Pool()
    pool.clients = [_Client()]

    async def list_provider_models(cls, provider=None):
        return list(provider_rows)

    async def upsert_provider_model(cls, provider, upstream_model_id, model_id, extra_config=None, enabled=None,
                                    cost_multiplier=None, cost_multiplier_set=False):
        provider_rows.append({
            "provider": provider,
            "upstream_model_id": upstream_model_id,
            "model_id": model_id,
            "extra_config": extra_config or {},
        })

    async def delete_provider_model(cls, provider, upstream_model_id):
        provider_rows[:] = [r for r in provider_rows if r["upstream_model_id"] != upstream_model_id]
        return True

    async def update_provider_model_cost_multiplier(cls, provider, upstream_model_id, cost_multiplier):
        return False

    async def rebuild_model_response_cache(cls):
        return None

    monkeypatch.setattr(ModelClientPool, "get_provider_names", classmethod(lambda cls: ["prov"]))
    monkeypatch.setattr(ModelClientPool, "get_provider_pool", classmethod(lambda cls, name: pool))
    monkeypatch.setattr(ModelClientPool, "_provider_pools", {"prov": pool})
    monkeypatch.setattr(rate_limiter.PostgresClient, "list_provider_models", classmethod(list_provider_models))
    monkeypatch.setattr(rate_limiter.PostgresClient, "upsert_provider_model", classmethod(upsert_provider_model))
    monkeypatch.setattr(rate_limiter.PostgresClient, "delete_provider_model", classmethod(delete_provider_model))
    monkeypatch.setattr(
        rate_limiter.PostgresClient, "update_provider_model_cost_multiplier",
        classmethod(update_provider_model_cost_multiplier),
    )
    monkeypatch.setattr(ModelClientPool, "rebuild_model_response_cache", classmethod(rebuild_model_response_cache))
    return pool


def _sync_setup(monkeypatch):
    """上游本轮 = [new-model]，库内 = [gone-model] → 一次新增 + 一次下线。返回 emits 列表。"""
    class _Provider:
        auto_update_models = True
        _last_fetch_models_error = ""

        async def fetch_upstream_model_list(self):
            return [{"id": "new-model"}]

    provider = _Provider()
    provider_rows = [{
        "provider": "prov",
        "upstream_model_id": "gone-model",
        "model_id": "gone-model",
        "extra_config": {},
    }]
    _patch_sync(monkeypatch, provider, provider_rows)

    emits: list[dict] = []

    async def _fake_emit(event_type: str, provider_name: str, **kwargs):
        emits.append({"event_type": event_type, "provider_name": provider_name, **kwargs})

    # rate_limiter 里是函数内 import emit_supplier_event，故补丁打在 notify_core 模块上。
    monkeypatch.setattr(notify_core, "emit_supplier_event", _fake_emit)
    ModelClientPool._model_sync_deleted_extra.clear()
    return emits


def test_manual_sync_does_not_notify_model_changes(monkeypatch):
    """默认 refresh_models（手动/初始化路径）：增删模型也不发通知。"""
    emits = _sync_setup(monkeypatch)
    asyncio.run(ModelClientPool.refresh_models())  # notify_model_changes 默认 False
    assert emits == [], "手动拉取不该发模型增删通知"


def test_auto_sync_notifies_model_added_and_removed(monkeypatch):
    """notify_model_changes=True（定时循环）：增删各发一条供应商事件。"""
    emits = _sync_setup(monkeypatch)
    asyncio.run(ModelClientPool.refresh_models(notify_model_changes=True))
    types = [e["event_type"] for e in emits]
    assert "model.added" in types
    assert "model.removed" in types
    added = next(e for e in emits if e["event_type"] == "model.added")
    assert added["provider_name"] == "prov"
    assert added["params"]["models"] == ["new-model"]
    removed = next(e for e in emits if e["event_type"] == "model.removed")
    assert removed["params"]["models"] == ["gone-model"]


def test_refresh_models_signature_gates_notifications():
    """refresh_models 必须带 notify_model_changes 关键字参数，默认 False。"""
    import inspect

    sig = inspect.signature(ModelClientPool.refresh_models)
    param = sig.parameters.get("notify_model_changes")
    assert param is not None, "refresh_models 缺少 notify_model_changes 门控参数"
    assert param.default is False, "默认必须为 False（手动/初始化路径不通知）"
    assert param.kind is inspect.Parameter.KEYWORD_ONLY


# ---- 双投递：emit_supplier_event 平台 + 渠道 owner ----

def test_supplier_event_delivers_to_platform_and_owner(monkeypatch):
    """渠道有归属：同一事件发两条 outbox——platform 一条 + user(owner) 一条。"""
    delivered: list[tuple[str, str]] = []

    async def _fake_emit(event_type: str, *, owner_type: str, owner_id=None, **kwargs):
        delivered.append((owner_type, str(owner_id or "")))

    async def _fake_owner(cls, name):
        return "00000000-0000-0000-0000-00000000abcd"

    monkeypatch.setattr(notify_core, "emit_notification", _fake_emit)
    monkeypatch.setattr(
        rate_limiter.PostgresClient, "get_provider_owner_user_id",
        classmethod(_fake_owner),
    )
    asyncio.run(notify_core.emit_supplier_event(
        "model.added", "prov", params={"provider_name": "prov"}, severity="info",
    ))
    assert ("platform", "") in delivered
    assert ("user", "00000000-0000-0000-0000-00000000abcd") in delivered


def test_supplier_event_ownerless_delivers_platform_only(monkeypatch):
    """渠道无归属（管理员建）：只发 platform 一条，不报错。"""
    delivered: list[tuple[str, str]] = []

    async def _fake_emit(event_type: str, *, owner_type: str, owner_id=None, **kwargs):
        delivered.append((owner_type, str(owner_id or "")))

    async def _fake_owner(cls, name):
        return None

    monkeypatch.setattr(notify_core, "emit_notification", _fake_emit)
    monkeypatch.setattr(
        rate_limiter.PostgresClient, "get_provider_owner_user_id",
        classmethod(_fake_owner),
    )
    asyncio.run(notify_core.emit_supplier_event(
        "account.quota_exhausted", "prov", params={"provider_name": "prov"}, severity="warn",
    ))
    assert delivered == [("platform", "")]


def test_system_events_are_platform_scoped():
    """系统类事件（供应商账号/模型）归运维分组「系统通知」：owner_scope=platform。

    个人通知中心（用户分组）只配个人事件（任务/节点/iOS）；系统事件在用户侧
    既不可配也不可见（emit_supplier_event 双投递里 user 桶那条是收件箱直达，
    不依赖用户侧订阅配置）。
    """
    rows = {e["type"]: e for e in notify_service.NOTIFY_EVENT_TYPES}
    for t in (
        "account.quota_exhausted",
        "account.credential_invalid",
        "model.added",
        "model.removed",
        "ddns.changed",
        "ddns.failed",
    ):
        assert rows[t]["owner_scope"] == "platform", f"{t} 应归系统通知（platform）"
    admin_view = {e["type"] for e in notify_service.notify_service.list_event_types(owner_scope="platform")}
    user_view = {e["type"] for e in notify_service.notify_service.list_event_types(owner_scope="user")}
    for t in ("account.quota_exhausted", "account.credential_invalid", "model.added", "model.removed",
              "ddns.changed", "ddns.failed"):
        assert t in admin_view, f"{t} 应在管理端（系统通知）可见"
        assert t not in user_view, f"{t} 不应出现在用户侧事件目录"