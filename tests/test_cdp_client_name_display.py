"""CDP 浏览器名字的可见性与改名同步。

多浏览器场景下各处都要能区分「我是哪台」：
- apply_clients 改名即时同步进活动 context（在线浏览器立刻用新名，不必重连）；
- client_names 离线回落配置行缓存（clients_by_hash 随 resync 刷新）——服务端
  重启后从未连过的浏览器也能列出名字，不再只剩 client_id；
- notify_client_renamed 把 client_name 帧推给在线客户端（离线返回 False，静默）。
"""
import hashlib
import json

from mcp_builtin.cdp_bridge.TMWebDriver import TMWebDriver


class FakeClient:
    def __init__(self, with_post=False):
        self._user_id = self._client_id = self._token = None
        self.closed = []
        self.frames = []

    def close_auth(self, code, reason):
        self.closed.append((code, reason))

    def post_message(self, payload):
        self.frames.append(payload)


def client_row(token="secret", *, row_id=7, name="Chrome"):
    return {"id": row_id, "instance_key": str(row_id), "name": name,
            "enabled": True, "token_hash": hashlib.sha256(token.encode()).hexdigest(),
            "token_hint": "sec...ret"}


def test_apply_clients_renames_active_context():
    """平台改名后 resync → apply_clients：活动 context 的名字立刻跟着改。"""
    driver = TMWebDriver(clients=[client_row(name="旧名")], external_ws=True)
    cfg = driver.authenticate_client("secret", "7")
    driver.bind_client(FakeClient(), cfg)
    assert driver.get_context("7").clients["7"].name == "旧名"

    driver.apply_clients([client_row(name="新名")])
    assert driver.get_context("7").clients["7"].name == "新名"


def test_client_names_offline_falls_back_to_config_rows():
    """离线/从未连过的浏览器名字回落配置行——快照里没有的也能查到。"""
    driver = TMWebDriver(clients=[client_row(row_id=7, name="在线机"),
                                  client_row("other", row_id=8, name="离线机")],
                         external_ws=True)
    cfg = driver.authenticate_client("secret", "7")
    driver.bind_client(FakeClient(), cfg)

    names = driver.client_names(["7", "8"])
    assert names["7"] == "在线机"  # 活动 context 优先
    assert names["8"] == "离线机"  # 离线 → 配置行缓存


def test_client_names_empty_for_unknown_and_unnamed():
    """配置行没起名且从未连接 → 空名（调用方用 client_id 兜底显示）。"""
    driver = TMWebDriver(clients=[client_row(row_id=9, name="")], external_ws=True)
    assert driver.client_names(["9"]) == {"9": ""}
    assert driver.client_names(["404"]) == {"404": ""}


def test_notify_client_renamed_posts_frame_when_online():
    driver = TMWebDriver(clients=[client_row(name="旧名")], external_ws=True)
    cfg = driver.authenticate_client("secret", "7")
    ws = FakeClient(with_post=True)
    driver.bind_client(ws, cfg)

    assert driver.notify_client_renamed("7", "新名") is True
    frame = json.loads(ws.frames[-1])
    assert frame["type"] == "client_name"
    assert frame["name"] == "新名"
    assert frame["protocol"] == 2


def test_notify_client_renamed_offline_is_silent_false():
    """离线浏览器没有控制通道可推：返回 False，不抛（重连时 auth_ok 带回新名）。"""
    driver = TMWebDriver(clients=[client_row()], external_ws=True)
    # 从未 bind：context 都不存在。
    assert driver.notify_client_renamed("7", "新名") is False
