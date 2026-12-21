"""CDP 调度路由单测：账号绑定优先 / 池限制 / 离线兜底 / 三种 cdp_client_mode。

回归背景（2026-12-04）：``cdp_route()`` 不传账号绑定，all 模式下账号表单里绑的
「CDP 浏览器」被静默忽略、每次随机换浏览器；绑定离线时也不按 help_text 兜底。
"""
import asyncio

import pytest
from fastapi import HTTPException

from providers.code_spec import _adapter_cdp_route, _resolve_cdp_target


def _run(coro):
    return asyncio.run(coro)


class _Stub:
    """最小 provider 桩：只提供 _resolve_cdp_target 需要的门。"""

    def __init__(self, *, bind="", clients=None, channel=None, pool=None):
        self.cdp_client_id = bind
        self._clients = clients or []
        self._channel = channel or {}
        self._pool = pool

    def _channel_get(self, name, default=None):
        return self._channel.get(name, default)

    async def list_clients(self):
        return self._clients

    async def _cdp_client_pool(self):
        return [] if self._pool is None else list(self._pool)


def _client(cid, connected=True):
    return {"client_id": cid, "name": cid, "connected": connected, "tabs": []}


def test_online_binding_wins_in_all_mode():
    """账号绑定在线：a11 模式必须稳定命中绑定值，不再随机。"""
    stub = _Stub(bind="cc_a", clients=[_client("cc_a"), _client("cc_b")])
    assert {_run(_adapter_cdp_route(stub)) for _ in range(30)} == {"cc_a"}


def test_offline_binding_falls_back_to_online_pool():
    """绑定离线 → 授权清单内在线兜底（help_text 承诺）。"""
    stub = _Stub(bind="cc_a", clients=[_client("cc_a", False), _client("cc_b")])
    assert {_run(_adapter_cdp_route(stub)) for _ in range(30)} == {"cc_b"}


def test_no_binding_picks_an_online_client():
    """未绑定 = 平台自动调度：只在在线池里选。"""
    stub = _Stub(clients=[_client("cc_a", False), _client("cc_b"), _client("cc_c")])
    picked = {_run(_adapter_cdp_route(stub)) for _ in range(40)}
    assert picked <= {"cc_b", "cc_c"} and picked


def test_bound_mode_without_binding_raises():
    """bound 模式没有绑定值 → 502（保持严格语义）。"""
    stub = _Stub(channel={"cdp_client_mode": "bound"}, clients=[_client("cc_a")])
    with pytest.raises(HTTPException) as exc:
        _run(_adapter_cdp_route(stub))
    assert exc.value.status_code == 502 and "未绑定" in str(exc.value.detail)


def test_bound_mode_offline_binding_falls_back():
    """bound 模式绑定离线 → 不再硬失败，按授权清单内在线兜底。"""
    stub = _Stub(channel={"cdp_client_mode": "bound"}, bind="cc_a",
                 clients=[_client("cc_a", False), _client("cc_b")])
    assert {_run(_adapter_cdp_route(stub)) for _ in range(30)} == {"cc_b"}


def test_binding_outside_pool_is_rejected():
    """越池是授权边界：硬拒绝（400），绝不静默换池外浏览器。"""
    stub = _Stub(bind="cc_a", clients=[_client("cc_a"), _client("cc_b")], pool=["cc_b"])
    with pytest.raises(HTTPException) as exc:
        _run(_adapter_cdp_route(stub))
    assert exc.value.status_code == 400


def test_fixed_mode_ignores_account_binding():
    """fixed 是渠道级硬策略（三选一），忽略账号绑定。"""
    stub = _Stub(channel={"cdp_client_mode": "fixed", "cdp_fixed_client_id": "cc_b"},
                 bind="cc_a", clients=[_client("cc_a"), _client("cc_b")])
    assert _run(_adapter_cdp_route(stub)) == "cc_b"


def test_pool_limits_fallback_selection():
    """兜底也只从池内在线浏览器里选。"""
    stub = _Stub(bind="cc_a",
                 clients=[_client("cc_a", False), _client("cc_b"), _client("cc_c")],
                 pool=["cc_a", "cc_b"])
    assert {_run(_adapter_cdp_route(stub)) for _ in range(30)} == {"cc_b"}


def test_explicit_target_is_used_when_online():
    """显式指定（如 get_cookies 传同一浏览器）优先，且不受 mode=all 随机影响。"""
    stub = _Stub(clients=[_client("cc_a"), _client("cc_b")])
    assert _run(_resolve_cdp_target(stub, "cc_b")) == "cc_b"
