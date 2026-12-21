"""通知显示名回归：渠道/账号按备注优先展示，身份键保留给过滤与关联。

锁定两件事：
1. 发射点：冻结 / 条件态 / 退登体检的通知标题正文用显示名（渠道 remark、账号
   price_remark），params 仍传原始 provider_name / account_username（身份键，
   订阅过滤与前端关联查询依赖原值）。
2. 读取端：``_attach_provider_remark`` 给通知行补 provider_remark 并按词边界把
   title/message 里的渠道 id、账号 username 改写为显示名（历史行兜底；不碰
   detail 堆栈原文），词边界保证 ``zcode`` 不误伤 ``zcode-max``/``zcodezcode``。
"""
from __future__ import annotations

import asyncio

import pytest

import config
import rate_limiter
from rate_limiter import AccountClient, ProviderPool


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


@pytest.fixture
def display_snapshot(monkeypatch):
    """渠道 demo 有备注「演示渠道」；账号 acct1 有备注「一号账号」。"""
    monkeypatch.setattr(
        config.Config,
        "get_providers_snapshot",
        classmethod(
            lambda cls: {
                "demo": {
                    "remark": "演示渠道",
                    "accounts": [{"username": "acct1", "price_remark": "一号账号"}],
                }
            }
        ),
    )
    return {"provider": "演示渠道", "account": "一号账号"}


# ---- 发射点：标题正文用显示名，params 保留身份键 ----


@pytest.mark.asyncio
async def test_freeze_notification_uses_display_names(display_snapshot, monkeypatch):
    """账号级冻结：title/message 是显示名，params 仍是原始身份键。"""
    emits: list[dict] = []

    def _fake_bg(event_type: str, **kwargs):
        emits.append({"event_type": event_type, **kwargs})

    monkeypatch.setattr(
        "user_platform.notify_core.emit_notification_background", _fake_bg
    )
    pool = _make_pool()
    pool._notify_freeze("account", "acct1", None, 600, "连续 5 次 429", permanent=False)

    assert len(emits) == 1
    note = emits[0]
    # 显示名进标题/正文
    assert "一号账号" in note["title"]
    assert "一号账号" in note["message"]
    assert "acct1" not in note["title"]
    # 身份键保留给订阅过滤
    assert note["params"]["account_username"] == "acct1"
    assert note["params"]["provider_name"] == "demo"
    assert note["dedupe_key"] == "freeze:demo:account:acct1:"


@pytest.mark.asyncio
async def test_channel_freeze_notification_uses_provider_display(display_snapshot, monkeypatch):
    """渠道级冻结：渠道显示名进标题，账号不归因（None）。"""
    emits: list[dict] = []

    def _fake_bg(event_type: str, **kwargs):
        emits.append({"event_type": event_type, **kwargs})

    monkeypatch.setattr(
        "user_platform.notify_core.emit_notification_background", _fake_bg
    )
    pool = _make_pool()
    pool._notify_freeze("channel", "acct1", None, 600, "全部账号超限", permanent=True)

    assert len(emits) == 1
    note = emits[0]
    assert "演示渠道" in note["title"]
    assert "demo" not in note["title"]
    assert note["params"]["account_username"] is None
    assert note["params"]["provider_name"] == "demo"


@pytest.mark.asyncio
async def test_condition_state_uses_display_names(display_snapshot, monkeypatch):
    """条件态（凭证失效）：显示名进标题正文，params 原值。"""
    emits: list[dict] = []

    def _fake_bg(event_type: str, provider_name: str, **kwargs):
        emits.append({"event_type": event_type, **kwargs})

    monkeypatch.setattr(
        "user_platform.notify_core.emit_supplier_event_background", _fake_bg
    )
    pool = _make_pool()
    pool._notify_condition_state("acct1", "credential", "401 invalid")

    assert len(emits) == 1
    note = emits[0]
    assert "一号账号" in note["title"]
    assert "演示渠道" in note["message"]
    assert note["params"]["account_username"] == "acct1"
    assert note["params"]["provider_name"] == "demo"


def test_display_helpers_fall_back_without_remark(monkeypatch):
    """无备注/渠道不存在：显示名回落渠道 id 与原 username。"""
    monkeypatch.setattr(config.Config, "get_providers_snapshot", classmethod(lambda cls: {}))
    assert config.Config.provider_display_name("demo") == "demo"
    assert config.Config.account_display_name("demo", "acct1") == "acct1"


# ---- 读取端：_attach_provider_remark 的 title/message 词边界改写 ----


def _fake_providers(monkeypatch, providers: dict):
    async def _fake_get_providers():
        return providers

    monkeypatch.setattr(config.Config, "get_providers", _fake_get_providers)


@pytest.mark.asyncio
async def test_attach_provider_remark_rewrites_notification_text(monkeypatch):
    """历史行兜底：title/message 里的渠道 id 与账号 username 改写为显示名。"""
    from admin import _attach_provider_remark

    _fake_providers(
        monkeypatch,
        {
            "demo": {
                "remark": "演示渠道",
                "accounts": [{"username": "acct1", "price_remark": "一号账号"}],
            }
        },
    )
    row = {
        "provider_name": "demo",
        "account_username": "acct1",
        "title": "供应商账号 acct1 模型 gpt-x 已被冻结",
        "message": "渠道 demo 供应商账号 acct1 已冻结 600 秒",
        "detail": "stack trace mentions demo and acct1",
    }
    await _attach_provider_remark([row])

    assert row["provider_remark"] == "演示渠道"
    assert row["title"] == "供应商账号 一号账号 模型 gpt-x 已被冻结"
    assert row["message"] == "渠道 演示渠道 供应商账号 一号账号 已冻结 600 秒"
    # account_username 已就地覆盖为备注（显示字段口径）
    assert row["account_username"] == "一号账号"
    # detail（堆栈原文）不被改写
    assert row["detail"] == "stack trace mentions demo and acct1"


@pytest.mark.asyncio
async def test_attach_provider_remark_word_boundary(monkeypatch):
    """词边界：zcode 不误伤 zcode-max / zcodezcode；紧贴中文可命中。"""
    from admin import _attach_provider_remark

    _fake_providers(monkeypatch, {"zcode": {"remark": "子码", "accounts": []}})
    row = {
        "provider_name": "zcode",
        "title": "渠道 zcode-max 与 zcodezcode 与渠道zcode都被冻结",
        "message": "渠道zcode已被冻结",
    }
    await _attach_provider_remark([row])

    assert "zcode-max" in row["title"]
    assert "zcodezcode" in row["title"]
    assert row["message"] == "渠道子码已被冻结"


@pytest.mark.asyncio
async def test_attach_provider_remark_noop_without_remark(monkeypatch):
    """渠道无备注/已删除：不改写文本，provider_remark 留空（前端回落渠道 id）。"""
    from admin import _attach_provider_remark

    _fake_providers(monkeypatch, {})
    row = {
        "provider_name": "demo",
        "account_username": "acct1",
        "title": "渠道 demo 已被冻结",
        "message": "供应商账号 acct1 已冻结",
    }
    await _attach_provider_remark([row])

    assert row["provider_remark"] == ""
    assert row["title"] == "渠道 demo 已被冻结"
    assert row["account_username"] == "acct1"
