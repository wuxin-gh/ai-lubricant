"""无障碍（a11y）Bot 通道 + 脚本部署服务单测。

不触网、不落库（同 test_bot_framework 口径）：Tortoise 需要 PG 基线，
DB/设备路径全部 monkeypatch 打桩。覆盖：接入校验 / send_text 四态 /
单消费者踢旧连接 / 对账纯决策 / 系统脚本加载 / 出参视图。
"""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from user_platform import bot_script_service as svc
from user_platform.bots.base import BotNoPeer, BotNotReady, BotSendError
from user_platform.bots.channels import wechat_a11y as a11y


# ==================== 打桩基建 ====================


class _FakeDriver:
    def __init__(self, online: bool = True) -> None:
        self.online = online

    def is_online(self, device_id: str) -> bool:
        return self.online


class _FakeLink:
    def __init__(self, *, ack: tuple[bool, str] | None = None, hang: bool = False) -> None:
        self.sent: list[dict] = []
        self.pending: dict[str, asyncio.Future] = {}
        self.closed = False
        self.closed_with: tuple[int, str] | None = None
        self._ack = ack
        self._hang = hang

    async def send(self, frame: dict) -> None:
        self.sent.append(frame)
        if self._hang:
            return  # ack 永远不来 → 超时
        fut = self.pending.pop(str(frame.get("id")), None)
        if fut is not None and not fut.done():
            fut.set_result(self._ack or (True, ""))

    async def close(self, code: int, reason: str) -> None:
        self.closed = True
        self.closed_with = (code, reason)
        for fut in list(self.pending.values()):
            if not fut.done():
                fut.set_exception(RuntimeError(reason))
        self.pending.clear()

    def fail_pending(self, exc: Exception) -> None:
        for fut in list(self.pending.values()):
            if not fut.done():
                fut.set_exception(exc)
        self.pending.clear()


class _FakeWebSocket:
    """accept 后第一条 receive 就断开（借同一收尾路径摘账）。"""

    def __init__(self) -> None:
        self.sent: list[str] = []
        self.close_code: int | None = None

    async def accept(self) -> None:
        pass

    async def send_text(self, raw: str) -> None:
        self.sent.append(raw)

    async def receive_text(self) -> str:
        raise RuntimeError("disconnect")

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.close_code = code


def _fake_bot(rid: int = 7) -> SimpleNamespace:
    return SimpleNamespace(
        id="bot-1", owner_id="owner-1", kind="wechat_a11y", credentials="{}",
        state="{}", status="active", status_info="", peer_id="", enabled=True,
    )


@pytest.fixture()
def online_env(monkeypatch):
    """设备存在 + 归属 + Android + 在线。"""
    import builtin_tool_store

    resource = {
        "id": 7, "resource_type": "device", "owner_user_id": "owner-1",
        "platform": "android", "device_id": "dev-1", "name": "测试机",
    }
    monkeypatch.setattr(builtin_tool_store, "get_resource", _fake_get(resource))
    monkeypatch.setattr("mcp_builtin.device_control.driver.get_driver", lambda: _FakeDriver(True))
    return resource


def _fake_get(resource):
    async def _get(rid, *, owner_user_id=None, include_secrets=False):
        if owner_user_id not in (None, "owner-1"):
            return None
        return dict(resource) if resource is not None else None
    return _get


# ==================== ① 接入校验 ====================


@pytest.mark.asyncio
async def test_validate_and_create_rejects_missing_device(online_env):
    with pytest.raises(HTTPException) as exc:
        await a11y.CHANNEL.validate_and_create("owner-1", {})
    assert exc.value.status_code == 400


@pytest.mark.asyncio
async def test_validate_and_create_rejects_not_owned(online_env, monkeypatch):
    import builtin_tool_store

    monkeypatch.setattr(builtin_tool_store, "get_resource", _fake_get(None))
    with pytest.raises(HTTPException) as exc:
        await a11y.CHANNEL.validate_and_create("owner-1", {"device_resource_id": 7})
    assert "设备不存在" in exc.value.detail


@pytest.mark.asyncio
async def test_validate_and_create_rejects_non_android(monkeypatch):
    import builtin_tool_store

    # 裸行没有顶层 platform——校验按列表投影同口径推导：device_info.platform
    # 最权威，其次 ios 块，最后非 iOS 即 Android。这里给 iOS 的 device_info。
    ios = {"id": 7, "resource_type": "device", "owner_user_id": "owner-1",
           "device_info": {"platform": "ios"}, "device_id": "dev-1", "name": "iPhone"}
    monkeypatch.setattr(builtin_tool_store, "get_resource", _fake_get(ios))
    monkeypatch.setattr("mcp_builtin.device_control.driver.get_driver", lambda: _FakeDriver(True))
    with pytest.raises(HTTPException) as exc:
        await a11y.CHANNEL.validate_and_create("owner-1", {"device_resource_id": 7})
    assert "Android" in exc.value.detail


@pytest.mark.asyncio
async def test_validate_and_create_rejects_offline(monkeypatch):
    import builtin_tool_store

    resource = {"id": 7, "resource_type": "device", "owner_user_id": "owner-1",
                "platform": "android", "device_id": "dev-1", "name": "测试机"}
    monkeypatch.setattr(builtin_tool_store, "get_resource", _fake_get(resource))
    monkeypatch.setattr("mcp_builtin.device_control.driver.get_driver", lambda: _FakeDriver(False))
    with pytest.raises(HTTPException) as exc:
        await a11y.CHANNEL.validate_and_create("owner-1", {"device_resource_id": 7})
    assert "不在线" in exc.value.detail


@pytest.mark.asyncio
async def test_validate_and_create_ok(online_env):
    fields = await a11y.CHANNEL.validate_and_create(
        "owner-1", {"device_resource_id": 7, "name": "群 Bot", "params": {"groups": ["a"]}}
    )
    assert fields["external_id"] == "device:7"
    assert fields["name"] == "群 Bot"
    creds = fields["credentials"]
    assert creds["token"] and a11y.token_hash(creds["token"]) == creds["token_hash"]
    assert creds["device_resource_id"] == 7 and creds["device_id"] == "dev-1"
    assert creds["params"] == {"groups": ["a"]}


# ==================== ② send_text 四态 ====================


def _stub_link(monkeypatch, link):
    monkeypatch.setattr(a11y, "_LINKS", {"bot-1": link})


@pytest.mark.asyncio
async def test_send_text_no_peer(monkeypatch):
    _stub_link(monkeypatch, _FakeLink())
    with pytest.raises(BotNoPeer):
        await a11y.CHANNEL.send_text(_fake_bot(), "hi", peer="")


@pytest.mark.asyncio
async def test_send_text_no_link(monkeypatch):
    monkeypatch.setattr(a11y, "_LINKS", {})
    with pytest.raises(BotNotReady):
        await a11y.CHANNEL.send_text(_fake_bot(), "hi", peer="room-1")


@pytest.mark.asyncio
async def test_send_text_ack_ok(monkeypatch):
    link = _FakeLink(ack=(True, ""))
    _stub_link(monkeypatch, link)
    sent = await a11y.CHANNEL.send_text(_fake_bot(), "hi", peer="room-1")
    assert sent == 1
    assert link.sent[0]["type"] == "send"
    assert link.sent[0]["peer"] == "room-1"
    assert link.sent[0]["text"] == "hi"
    assert link.sent[0]["id"]


@pytest.mark.asyncio
async def test_send_text_ack_fail(monkeypatch):
    link = _FakeLink(ack=(False, "群不存在"))
    _stub_link(monkeypatch, link)
    with pytest.raises(BotSendError) as exc:
        await a11y.CHANNEL.send_text(_fake_bot(), "hi", peer="room-1")
    assert "群不存在" in str(exc.value)


@pytest.mark.asyncio
async def test_send_text_ack_timeout(monkeypatch):
    link = _FakeLink(hang=True)
    _stub_link(monkeypatch, link)
    monkeypatch.setattr(a11y, "ACK_TIMEOUT_S", 0.05)
    with pytest.raises(BotSendError):
        await a11y.CHANNEL.send_text(_fake_bot(), "hi", peer="room-1")


# ==================== 单消费者：新连接踢旧连接 ====================


@pytest.mark.asyncio
async def test_new_link_replaces_old(monkeypatch):
    old = _FakeLink()
    monkeypatch.setattr(a11y, "_LINKS", {"bot-1": old})

    async def fake_find(token):
        return _fake_bot()

    state_holder: dict = {}

    async def save_state(bot, state):
        state_holder["state"] = state

    monkeypatch.setattr(a11y, "_find_bot_by_token", fake_find)
    monkeypatch.setattr(a11y, "save_state", save_state)
    monkeypatch.setattr(a11y, "on_message", lambda *a, **k: _noop())
    monkeypatch.setattr(a11y, "open_credentials", lambda bot: {"params": {"x": 1}})

    ws = _FakeWebSocket()
    await a11y.handle_link_ws(ws, "tok")

    await asyncio.sleep(0)  # 踢旧连接的 task 跑一拍
    assert old.closed and old.closed_with[0] == a11y.LINK_CODE_REPLACED
    # 收到 config 帧（params 下发），随后读循环断开收尾
    assert any(json.loads(f)["type"] == "config" for f in ws.sent)
    assert a11y._LINKS.get("bot-1") is None
    assert state_holder["state"]["online"] is True


async def _noop() -> None:
    return None


# ==================== 对账纯决策 ====================


def test_decide_action_table():
    cases = [
        ("running", "", "deploy_start"),
        ("running", "not_deployed", "deploy_start"),
        ("running", "starting", "wait"),
        ("running", "running", "none"),
        ("running", "crashed", "start"),
        ("running", "exited", "start"),
        ("running", "timeout", "start"),
        ("running", "hung", "start"),
        ("running", "killed", "start"),
        ("stopped", "running", "stop"),
        ("stopped", "starting", "stop"),
        ("stopped", "crashed", "none"),
        ("stopped", "", "none"),
    ]
    for desired, actual, want in cases:
        assert svc.decide_action(desired, actual) == want, (desired, actual)


def test_decide_action_version_lag_redeploys():
    """running 但设备上装的版本落后（系统脚本更新过）：必须 deploy+start 换新。"""
    # 落后 → deploy_start
    assert svc.decide_action("running", "running", installed_version=3, wanted_version=4) == "deploy_start"
    # installed=0（还没装过）也视为落后 → deploy_start
    assert svc.decide_action("running", "running", installed_version=0, wanted_version=4) == "deploy_start"
    # 同版本 → none（不无谓重部署）
    assert svc.decide_action("running", "running", installed_version=4, wanted_version=4) == "none"
    # 设备没报版本（None）→ 不做版本判定，保持幂等
    #（reconcile 调用侧把未上报的 0 归一成 None，所以 running 状态不会误触发重部署）
    assert svc.decide_action("running", "running", installed_version=None, wanted_version=4) == "none"


# ==================== 系统脚本加载 / 出参视图 ====================


def test_system_script_missing_raises_503(tmp_path, monkeypatch):
    monkeypatch.setattr(svc, "_SCRIPT_DIR", tmp_path)
    with pytest.raises(HTTPException) as exc:
        svc.system_script_source("wechat_group_bot")
    assert exc.value.status_code == 503
    assert "系统脚本未安装" in exc.value.detail


def test_system_script_loads(tmp_path, monkeypatch):
    (tmp_path / "wechat_group_bot.js").write_text("// demo", encoding="utf-8")
    (tmp_path / "wechat_group_bot.manifest.json").write_text(
        json.dumps({"name": "主脚本", "timeout_ms": 0}), encoding="utf-8"
    )
    monkeypatch.setattr(svc, "_SCRIPT_DIR", tmp_path)
    source, manifest = svc.system_script_source("wechat_group_bot")
    assert source == "// demo"
    assert manifest["id"] == "wechat_group_bot"
    assert manifest["name"] == "主脚本"


@pytest.mark.asyncio
async def test_start_args_omit_empty_server_url(monkeypatch):
    """server_url 三层来源全空时不下发该键——空串会遮蔽设备侧 dc.serverUrl() 回退。"""
    row = SimpleNamespace(bot_id=None, args_json="")
    monkeypatch.setattr(svc, "ws_server_url", lambda: "")
    args = await svc._start_args(row)
    assert "server_url" not in args
    assert args["link_path"] == svc.LINK_PATH
    assert args["params"] == {}
    monkeypatch.setattr(svc, "ws_server_url", lambda: "ws://host:8000")
    args = await svc._start_args(row)
    assert args["server_url"] == "ws://host:8000"
    assert args["link_path"] == svc.LINK_PATH


def test_deployment_view_defaults():
    row = SimpleNamespace(
        script_id="wechat_group_bot", name="主脚本", role="main", source="system",
        version=3, desired_state="running", actual_state="", last_error="",
        updated_at=None, manifest_json="{}",
    )
    assert svc.deployment_view(row)["status"] == "not_deployed"
    row.desired_state = "stopped"
    assert svc.deployment_view(row)["status"] == "stopped"
    row.actual_state = "crashed"
    assert svc.deployment_view(row)["status"] == "crashed"


# ==================== public_view 的 script 对象（前端 BotScriptInfo 契约）====================


def _stub_public_view_env(monkeypatch, *, state, driver):
    bot = _fake_bot()
    monkeypatch.setattr(
        a11y, "open_credentials",
        lambda b: {"device_id": "dev-1", "device_resource_id": 7, "device_name": "测试机"},
    )
    monkeypatch.setattr(a11y, "load_state", lambda b: state)
    monkeypatch.setattr("mcp_builtin.device_control.driver.get_driver", lambda: driver)
    return bot


def test_public_view_script_shape(monkeypatch):
    bot = _stub_public_view_env(
        monkeypatch,
        state={"online": True, "script_status": "running", "script_version": 3},
        driver=_FakeDriver(True),
    )
    view = a11y.CHANNEL.public_view(bot)
    assert view["transport"] == "a11y"
    assert view["device"] == {"resource_id": 7, "name": "测试机", "online": True}
    assert view["online"] is True
    assert view["script_status"] == "running"
    assert view["script"] == {
        "script_id": a11y.MAIN_SCRIPT_ID,
        "status": "running",
        "version": 3,
    }


def test_public_view_offline_or_empty_maps_not_deployed(monkeypatch):
    # 设备离线：script.status 一律 not_deployed（脚本不可能在跑）
    bot = _stub_public_view_env(
        monkeypatch,
        state={"online": False, "script_status": "crashed", "script_version": 3},
        driver=_FakeDriver(False),
    )
    view = a11y.CHANNEL.public_view(bot)
    assert view["device"]["online"] is False
    assert view["script"]["status"] == "not_deployed"
    assert view["script"]["version"] == 3
    # 无任何缓存：version 回落 0
    monkeypatch.setattr(a11y, "load_state", lambda b: {})
    view = a11y.CHANNEL.public_view(bot)
    assert view["script"]["version"] == 0
    assert view["script"]["status"] == "not_deployed"


# ==================== 设备侧急停（悬浮按钮）====================


class _FakeDeployment:
    """最小部署行：只带急停路径用到的字段。"""

    def __init__(self, row_id="r1", desired="running", resource_id=7):
        self.id = row_id
        self.desired_state = desired
        self.device_resource_id = resource_id
        self.script_id = "wechat_group_bot"
        self.bot_id = None
        self.args_json = ""  # 急停会写入 suspended_by_local 标记
        self.version = 1  # 对账版本比对用
        self.saves = 0

    async def save(self):
        self.saves += 1


def _stub_deployments(monkeypatch, rows):
    async def _filter(**kwargs):
        rid = kwargs.get("device_resource_id")
        return [r for r in rows if rid is None or int(r.device_resource_id) == int(rid)]

    monkeypatch.setattr(svc.BotScriptDeployment, "filter", staticmethod(_filter))


@pytest.mark.asyncio
async def test_mark_stopped_for_device_isolated(monkeypatch):
    """急停只动本设备的部署行：设备 7 的停、设备 8 的一动不动。"""
    row7 = _FakeDeployment("r7", "running", 7)
    row8 = _FakeDeployment("r8", "running", 8)
    _stub_deployments(monkeypatch, [row7, row8])

    rows = await svc.mark_stopped_for_device(7)

    assert [r.id for r in rows] == ["r7"]
    assert row7.desired_state == "stopped" and row7.saves == 1
    assert row8.desired_state == "running" and row8.saves == 0


@pytest.mark.asyncio
async def test_mark_stopped_for_device_idempotent(monkeypatch):
    row = _FakeDeployment("r1", "running", 7)
    _stub_deployments(monkeypatch, [row])

    await svc.mark_stopped_for_device(7)
    await svc.mark_stopped_for_device(7)  # 第二次：已 stopped，不再落库

    assert row.desired_state == "stopped" and row.saves == 1


@pytest.mark.asyncio
async def test_stop_scripts_for_device_offline_skips(monkeypatch, online_env):
    import builtin_tool_store

    monkeypatch.setattr(builtin_tool_store, "get_resource", _fake_get(online_env))
    monkeypatch.setattr("mcp_builtin.device_control.driver.get_driver", lambda: _FakeDriver(False))
    called = []

    async def fake_stop(row, *, device_id):
        called.append(row.id)

    monkeypatch.setattr(svc, "stop", fake_stop)
    row = _FakeDeployment("r1", "stopped", 7)
    await svc.stop_scripts_for_device(7, [row])
    assert called == []  # 离线：不发命令，desired 已由 mark 落库


@pytest.mark.asyncio
async def test_stop_scripts_for_device_sends_stop(monkeypatch, online_env):
    import builtin_tool_store

    monkeypatch.setattr(builtin_tool_store, "get_resource", _fake_get(online_env))
    monkeypatch.setattr("mcp_builtin.device_control.driver.get_driver", lambda: _FakeDriver(True))
    called = []

    async def fake_stop(row, *, device_id):
        called.append((row.id, device_id))

    async def fake_cache(row, actual, item):
        return None

    monkeypatch.setattr(svc, "stop", fake_stop)
    monkeypatch.setattr(svc, "_cache_status_for_bot", fake_cache)
    rows = [_FakeDeployment("r1", "stopped", 7), _FakeDeployment("r2", "stopped", 7)]
    await svc.stop_scripts_for_device(7, rows)
    assert called == [("r1", "dev-1"), ("r2", "dev-1")]


@pytest.mark.asyncio
async def test_reconcile_does_not_restart_after_emergency_stop(monkeypatch, online_env):
    """对账在途拿到的是旧快照（desired=running）：动 start 前必须重读，用户已停就跳过。"""
    row = _FakeDeployment("r1", "running", 7)
    row.actual_state = "running"
    row.last_error = ""
    row.bot_id = None

    async def _all():
        return [row]

    async def _get_or_none(**kwargs):
        return SimpleNamespace(desired_state="stopped")  # 急停已落库

    async def fake_sync(row_, *, device_id):
        return {"script_id": row_.script_id, "status": "crashed"}  # 触发 start

    started, deployed = [], []

    async def fake_start(row_, *, device_id):
        started.append(row_.id)

    async def fake_deploy(row_, *, device_id):
        deployed.append(row_.id)

    monkeypatch.setattr(svc.BotScriptDeployment, "all", staticmethod(_all))
    monkeypatch.setattr(svc.BotScriptDeployment, "get_or_none", staticmethod(_get_or_none))
    monkeypatch.setattr(svc, "sync_status", fake_sync)
    monkeypatch.setattr(svc, "start", fake_start)
    monkeypatch.setattr(svc, "deploy", fake_deploy)
    monkeypatch.setattr(svc, "_last_action", {})

    stats = await svc.reconcile_once()
    assert started == [] and deployed == []
    assert stats["skipped"] >= 1
