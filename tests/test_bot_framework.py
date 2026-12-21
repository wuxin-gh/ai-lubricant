"""Bot 框架（抽象层）单测：注册表 / 收消息管线分支 / 提示词组合 / 通知投递映射。

不触网、不落库：Tortoise 需要 PG 基线（见 tests-need-postgres-baseline），
DB 路径用 monkeypatch 打桩；通道用内存假实现验证「通道只做三件事」契约。
"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from user_platform.bots import base as bots_base
from user_platform.bots import framework
from user_platform.bots import registry
from user_platform.bots.base import BotNoPeer, BotNotReady, BotTokenInvalid


# ==================== 假通道 ====================


class _FakeChannel(bots_base.BotChannel):
    kind = "fake"
    label = "假通道"
    connect_mode = "form"
    prompt_hint = "\n\n[Fake] hint text"

    def __init__(self) -> None:
        self.started: list[str] = []
        self.stopped: list[str] = []
        self.sent: list[tuple[str, str]] = []
        self.fail: Exception | None = None

    def start(self, bot) -> None:
        self.started.append(str(bot.id))

    def stop(self, bot_id: str) -> None:
        self.stopped.append(str(bot_id))

    async def send_text(self, bot, text: str, *, peer: str = "") -> int:
        if self.fail:
            raise self.fail
        if not peer:
            raise BotNoPeer("该 Bot 还没有聊过天的对端")
        self.sent.append((peer, text))
        return 1


class _FakeModels:
    """Bot/BotConversation 的鸭子桩（绕开 Tortoise）。"""

    def __init__(self, bot: SimpleNamespace) -> None:
        self.bot = bot


# ==================== 提示词组合 ====================


def test_compose_system_prompt_order():
    out = framework.compose_system_prompt("你是助手", "只处理退款", "\n\n[WeChat] hint")
    assert out == "你是助手\n\n[Bot Purpose]\n只处理退款\n\n[WeChat] hint"


def test_compose_system_prompt_no_purpose_backward_compatible():
    """purpose 为空时与旧微信拼法逐字节等价：instructions + hint，strip。"""
    assert framework.compose_system_prompt("A", "", "\n\n[H]") == "A\n\n[H]"
    assert framework.compose_system_prompt("", "", "") == ""


# ==================== 注册表 ====================


def test_registry_roundtrip_and_errors():
    ch = _FakeChannel()
    registry.register(ch)
    assert registry.get("fake") is ch
    assert registry.find("nope") is None
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as exc:
        registry.get("nope")
    assert exc.value.status_code == 400


# ==================== 通知投递（deliver_notification 分支映射） ====================


@pytest.mark.asyncio
async def test_deliver_notification_skips_without_peer(monkeypatch):
    ch = _FakeChannel()
    monkeypatch.setattr(framework, "find", lambda kind: ch)
    bot = SimpleNamespace(id="b1", kind="fake", enabled=True, peer_id="")
    status, error = await framework.deliver_notification(bot, title="t", message="m")
    assert status == "skipped"
    assert "聊过天" in error


@pytest.mark.asyncio
async def test_deliver_notification_disabled(monkeypatch):
    ch = _FakeChannel()
    monkeypatch.setattr(framework, "find", lambda kind: ch)
    bot = SimpleNamespace(id="b1", kind="fake", enabled=False, peer_id="P")
    status, error = await framework.deliver_notification(bot, title="t", message="m")
    assert status == "skipped"
    assert "停用" in error


@pytest.mark.asyncio
async def test_deliver_notification_success(monkeypatch):
    ch = _FakeChannel()
    monkeypatch.setattr(framework, "find", lambda kind: ch)
    bot = SimpleNamespace(id="b1", kind="fake", enabled=True, peer_id="P1")
    status, error = await framework.deliver_notification(bot, title="t", message="m")
    assert status == "success"
    assert ch.sent == [("P1", "t\nm")]


@pytest.mark.asyncio
async def test_deliver_notification_token_invalid_marks_bot(monkeypatch):
    ch = _FakeChannel()
    ch.fail = BotTokenInvalid("凭据失效")
    monkeypatch.setattr(framework, "find", lambda kind: ch)
    saved = {}

    class _Bot(SimpleNamespace):
        async def save(self):
            saved["status"] = self.status
            saved["info"] = self.status_info

    bot = _Bot(id="b1", kind="fake", enabled=True, peer_id="P1", status="active", status_info="")
    monkeypatch.setattr(framework, "detach", lambda bot_id: None)
    status, error = await framework.deliver_notification(bot, title="t", message="m")
    assert status == "failed"
    assert "凭据失效" in error
    assert saved["status"] == "invalid"


@pytest.mark.asyncio
async def test_deliver_notification_not_ready_and_send_error(monkeypatch):
    ch = _FakeChannel()
    ch.fail = BotNotReady("未就绪")
    monkeypatch.setattr(framework, "find", lambda kind: ch)
    bot = SimpleNamespace(id="b1", kind="fake", enabled=True, peer_id="P1")
    status, error = await framework.deliver_notification(bot, title="t", message="m")
    assert (status, error) == ("failed", "未就绪")

    from user_platform.bots.base import BotSendError

    ch.fail = BotSendError("网络炸了")
    status, error = await framework.deliver_notification(bot, title="t", message="m")
    assert status == "failed"
    assert "网络炸了" in error


# ==================== 凭据封存 JSON ====================


def test_credentials_roundtrip(monkeypatch):
    """无密钥降级 plain: 前缀也能 roundtrip（seal/open_token 既有行为）。"""
    bot = SimpleNamespace(credentials="")
    framework.update_credentials(bot, {"bot_token": "tok-1", "base_url": "https://x"})
    assert bot.credentials  # 已封存
    creds = framework.open_credentials(bot)
    assert creds == {"bot_token": "tok-1", "base_url": "https://x"}


def test_load_state_bad_json():
    bot = SimpleNamespace(state="not-json{")
    assert framework.load_state(bot) == {}
    bot.state = json.dumps({"cursor": "C1"})
    assert framework.load_state(bot) == {"cursor": "C1"}


# ==================== bot_to_dict 脱敏 ====================


def test_bot_to_dict_masks_credentials(monkeypatch):
    ch = _FakeChannel()
    ch.public_view = lambda bot: {"app_id": "cli_x", "has_app_secret": True}
    monkeypatch.setattr(framework, "find", lambda kind: ch)
    bot = SimpleNamespace(
        id="b1",
        kind="fake",
        name="n",
        agent_id=7,
        active_conversation_id="c1",
        enabled=True,
        status="active",
        status_info="",
        purpose_prompt="专用",
        peer_id="P",
        last_active_at=None,
        created_at=None,
    )
    d = framework.bot_to_dict(bot)
    assert d["kind"] == "fake" and d["label"] == "假通道" and d["agent_id"] == 7
    assert d["capabilities"] == {"receive": True, "conversations": True}
    assert d["app_id"] == "cli_x"
    # 绝不出现凭据明文（has_app_secret 是布尔视图，不是明文）
    blob = json.dumps(d, ensure_ascii=False)
    assert '"app_secret"' not in blob and '"bot_token"' not in blob


# ==================== 能力门禁 ====================


def test_require_capability_rejects(monkeypatch):
    ch = _FakeChannel()
    ch.capabilities = lambda bot: {"receive": False, "conversations": False}
    monkeypatch.setattr(framework, "get", lambda kind: ch)
    bot = SimpleNamespace(id="b1", kind="fake")
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as exc:
        framework._require_capability(bot, "conversations")
    assert exc.value.status_code == 400
    with pytest.raises(HTTPException) as exc:
        framework._require_capability(bot, "receive")
    assert exc.value.status_code == 400
