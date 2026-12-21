"""统一智能体访问口径（2026-11-03 定版）行为测试。

守四条口径：
1. 列表 = 自己的 + 可使用的；管理员无全量豁免（应急 Bearer 解析成真实 uid 后同口径）。
2. 同团队隐式放行已废除：同团队但未授权 → 看不到。
3. specific_squad：绑小队，判定现查 mc_squad.members；小队进人即时生效。
4. 可使用 ≠ 可管理：被授权者列表行/详情不带配置字段；配置写接口 403。
"""
import os
import sys


import pytest

_proj = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _proj not in sys.path:
    sys.path.insert(0, _proj)

from user_platform import agent_access


def _row(**kw):
    base = {
        "id": 1,
        "user_id": "owner-uid",
        "access": "only_me",
        "access_members": [],
        "access_squad_id": None,
        "enabled": True,
        "instructions": "secret-instructions",
        "main_model": "gpt-x",
        "model_mapping": {"main": "m1"},
        "thinking": "high",
        "metadata": {"k": "v"},
    }
    base.update(kw)
    return base


class _FakeConn:
    """fetchval 只服务两类查询：小队成员表 / 用户角色。"""

    def __init__(self, squads, roles):
        self._squads = squads  # squad_id(str) -> members list
        self._roles = roles    # uid -> role

    async def fetchval(self, sql, *args):
        if "FROM mc_squad" in sql:
            return self._squads.get(str(args[0]))
        if "FROM mc_users" in sql:
            return self._roles.get(str(args[0]))
        return None


class _FakePool:
    def __init__(self, conn):
        self._conn = conn

    def acquire(self):
        import contextlib

        @contextlib.asynccontextmanager
        async def _cm():
            yield self._conn

        return _cm()


class _FakeClient:
    pool = None


def _patch_db(monkeypatch, squads=None, roles=None):
    import db as db_mod
    conn = _FakeConn(squads or {}, roles or {})
    monkeypatch.setattr(db_mod.PostgresClient, "pool", _FakePool(conn))
    return conn


# ---------------------------------------------------------------------------
# agent_can_use / agent_can_manage（纯逻辑 + mock 成员/角色查询）
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_can_use_owner_and_admin_and_workspace(monkeypatch):
    _patch_db(monkeypatch)
    assert await agent_access.agent_can_use(_row(), "owner-uid")
    # 管理员单点可达（None = 应急 Bearer）
    assert await agent_access.agent_can_use(_row(), None)
    assert await agent_access.agent_can_use(_row(access="entire_workspace"), "anyone")
    # only_me 默认：别人不可用
    assert not await agent_access.agent_can_use(_row(), "stranger")


@pytest.mark.asyncio
async def test_can_use_specific_people(monkeypatch):
    _patch_db(monkeypatch)
    r = _row(access="specific_people", access_members=["alice", "bob"])
    assert await agent_access.agent_can_use(r, "alice")
    assert not await agent_access.agent_can_use(r, "carol")


@pytest.mark.asyncio
async def test_can_use_specific_squad_live_membership(monkeypatch):
    """绑小队：判定现查成员表——小队进人后无需改授权即可用（不快照）。"""
    squads = {"sq-1": [{"type": "member", "id": "alice"}, {"type": "agent", "id": "7"}]}
    _patch_db(monkeypatch, squads=squads)
    r = _row(access="specific_squad", access_squad_id="sq-1")
    assert await agent_access.agent_can_use(r, "alice")
    assert not await agent_access.agent_can_use(r, "carol")
    # agent 型成员不等于该 agent 的 owner 有使用权
    assert not await agent_access.agent_can_use(_row(access="specific_squad", access_squad_id="sq-1"), "7")
    # 小队进人后即时生效
    squads["sq-1"].append({"type": "member", "id": "carol"})
    assert await agent_access.agent_can_use(r, "carol")


@pytest.mark.asyncio
async def test_can_use_squad_lookup_failure_is_tight(monkeypatch):
    """小队查不到/库挂了 → 宁紧不松（不可用）。"""
    _patch_db(monkeypatch, squads={})
    assert not await agent_access.agent_can_use(_row(access="specific_squad", access_squad_id="gone"), "alice")


@pytest.mark.asyncio
async def test_can_manage_owner_and_admin_role(monkeypatch):
    _patch_db(monkeypatch, roles={"boss": "admin", "alice": "user"})
    assert await agent_access.agent_can_manage(_row(), "owner-uid")
    assert await agent_access.agent_can_manage(_row(), None)
    # C 端管理员账号可管理任意
    assert await agent_access.agent_can_manage(_row(), "boss")
    # 普通用户（含被授权使用者）不可管理
    assert not await agent_access.agent_can_manage(_row(access="entire_workspace"), "alice")


def test_strip_agent_config_clears_but_keeps_shape():
    d = agent_access.strip_agent_config(_row())
    assert d["instructions"] == ""
    assert d["main_model"] == ""
    assert d["access_members"] == []
    assert d["model_mapping"] == {}
    assert d["metadata"] == {}
    assert d["thinking"] == ""
    # 非配置字段不动
    assert d["user_id"] == "owner-uid"
    assert d["access"] == "only_me"


# ---------------------------------------------------------------------------
# 列表过滤（_fetch_agent_rows：管理员无全量豁免 + 同团队废除）
# ---------------------------------------------------------------------------

@pytest.fixture
def unified(monkeypatch):
    import user_platform.service_agent_unified as unified_mod
    return unified_mod


@pytest.mark.asyncio
async def test_list_admin_no_full_exemption(monkeypatch, unified):
    """管理员（应急 Bearer=None）解析成真实 uid 后同口径：只看自己的+可使用的。"""
    admin_id = "00000000-0000-0000-0000-0000000000a1"
    rows = [
        _row(id=1, user_id=admin_id),
        _row(id=2, user_id="alice", access="only_me"),
        _row(id=3, user_id="alice", access="entire_workspace"),
        _row(id=4, user_id="bob", access="specific_people", access_members=[admin_id]),
    ]

    class _Conn:
        async def fetch(self, sql, *args):
            return rows

    class _Pool:
        def acquire(self):
            import contextlib

            @contextlib.asynccontextmanager
            async def _cm():
                yield _Conn()

            return _cm()

    import db as db_mod
    monkeypatch.setattr(db_mod.PostgresClient, "pool", _Pool())

    class _Admin:
        id = admin_id

    async def _fake_admin():
        return _Admin()

    monkeypatch.setattr("user_platform.deps._ensure_emergency_admin", _fake_admin)

    got = await unified._fetch_agent_rows(None, None)
    ids = {r["id"] for r in got}
    # 自己的(1) + entire_workspace(3) + 指定成员含我(4)；别人的私有(2)不可见
    assert ids == {1, 3, 4}


@pytest.mark.asyncio
async def test_list_user_sees_accessible_not_private(monkeypatch, unified):
    rows = [
        _row(id=1, user_id="alice"),
        _row(id=2, user_id="bob", access="entire_workspace"),
        _row(id=3, user_id="carol", access="specific_people", access_members=["alice"]),
        _row(id=4, user_id="dave"),
    ]

    class _Conn:
        async def fetch(self, sql, *args):
            return rows

    class _Pool:
        def acquire(self):
            import contextlib

            @contextlib.asynccontextmanager
            async def _cm():
                yield _Conn()

            return _cm()

    import db as db_mod
    monkeypatch.setattr(db_mod.PostgresClient, "pool", _Pool())
    monkeypatch.setattr(agent_access, "is_squad_member", _no_squad)
    monkeypatch.setattr(agent_access, "is_admin_user", _no_admin)

    got = await unified._fetch_agent_rows("alice", None)
    assert {r["id"] for r in got} == {1, 2, 3}


async def _no_squad(squad_id, user_id):
    return False


async def _no_admin(user_id):
    return False


# ---------------------------------------------------------------------------
# 归一函数（api 层）：档位/成员/小队互斥清空
# ---------------------------------------------------------------------------

def test_normalize_access_mutual_exclusive():
    from agent_service_v2.api import _normalize_agent_access

    level, members, squad = _normalize_agent_access("specific_people", [" u1 ", "u1", "", "u2"])
    assert (level, members, squad) == ("specific_people", ["u1", "u2"], None)

    # 非指定成员档清成员表
    level, members, squad = _normalize_agent_access("entire_workspace", ["u1"], "sq-1")
    assert (level, members, squad) == ("entire_workspace", [], None)

    # 指定小队档保留小队、清成员
    level, members, squad = _normalize_agent_access("specific_squad", ["u1"], " sq-9 ")
    assert (level, members, squad) == ("specific_squad", [], "sq-9")

    # 非法档位回落 only_me 且全清
    level, members, squad = _normalize_agent_access("bogus", ["u1"], "sq-1")
    assert (level, members, squad) == ("only_me", [], None)


# ---------------------------------------------------------------------------
# 列表行归一（_row_to_list_item）：内置在线判定 + main_api_key_id 回传
# ---------------------------------------------------------------------------

def test_row_to_list_item_builtin_online_when_enabled(unified):
    """内置（node_id=''）智能体：enabled 且代码就绪即在线。

    此前 online 一律按节点心跳算，内置行 node_id 为空 → 恒 False，
    列表/选择器里永远挂「离线」。"""
    row = _row(id=3, provider="lubricant", node_id="", enabled=True,
               main_api_key_id=121, main_model="opus", provision_state="ready")
    item = unified._row_to_list_item(row, node_states={}, user_names={}, task_stats={})
    assert item["online"] is True
    # 网关主 Key 必须回传：前端以 main_api_key_id && model 判「可对话」，
    # 缺了它 /chats 的输入框永远禁用。
    assert item["main_api_key_id"] == 121


def test_row_to_list_item_builtin_offline_when_provisioning_or_disabled(unified):
    row = _row(node_id="", enabled=True, provision_state="provisioning")
    assert unified._row_to_list_item(row, node_states={}, user_names={}, task_stats={})["online"] is False

    row = _row(node_id="", enabled=True, provision_state="failed")
    assert unified._row_to_list_item(row, node_states={}, user_names={}, task_stats={})["online"] is False

    row = _row(node_id="", enabled=False, provision_state="ready")
    assert unified._row_to_list_item(row, node_states={}, user_names={}, task_stats={})["online"] is False

    # 老行 provision_state 为 NULL → 按 ready 兜底，在线。
    row = _row(node_id="", enabled=True, provision_state=None)
    assert unified._row_to_list_item(row, node_states={}, user_names={}, task_stats={})["online"] is True


def test_row_to_list_item_node_editor_online_follows_heartbeat(unified):
    """节点型编辑器不变：节点心跳新鲜才在线；心跳表没有该节点 → 离线。"""
    row = _row(node_id="node-1", enabled=True, provision_state="ready")
    assert unified._row_to_list_item(
        row, node_states={"node-1": {"online": True, "name": "n1"}}, user_names={}, task_stats={},
    )["online"] is True
    assert unified._row_to_list_item(row, node_states={}, user_names={}, task_stats={})["online"] is False
