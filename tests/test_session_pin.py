"""会话→账号硬绑定（session_pin）的单元测试。

背景：free-pi 这类上游把「一段对话」钉在第一个服务它的账号上，续写到别的账号会被判成
共享/轮换账号并拒绝（且拒绝方式是 200 + 一句正文，错误映射层看不到）。平台侧只能靠
「同一段对话只走同一账号」来避免，本文件锁住这套选路语义。
"""
import sys
import time
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest

from rate_limiter import AccountClient, ModelClientPool


def _make_client(username: str) -> AccountClient:
    provider = SimpleNamespace(PROVIDER_NAME="freepi", username=username, quotas=None)
    return AccountClient(provider, rpm_limit=0)


def _candidate(provider_name: str, client: AccountClient) -> dict:
    return {"provider_name": provider_name, "account_client": client, "route_info": {}}


def _register(provider_name: str, *, pin: bool = True, channel_pin: bool = False):
    """注册一个最小 provider pool；pin 走 spec 类开关，channel_pin 走渠道配置。"""
    spec_class = type("Spec", (), {"PIN_SESSION_ACCOUNT": pin})
    client_class = type("Client", (), {"spec": spec_class})
    channel = SimpleNamespace(get=lambda key, default=None: channel_pin if key == "session_pin" else default)
    pool = SimpleNamespace(client_class=client_class, channel=channel)
    ModelClientPool._provider_pools[provider_name] = pool
    return pool


@pytest.fixture(autouse=True)
def _reset():
    ModelClientPool._session_pin.clear()
    ModelClientPool._session_affinity.clear()
    yield
    ModelClientPool._session_pin.clear()
    ModelClientPool._session_affinity.clear()
    for name in ("freepi", "plain"):
        ModelClientPool._provider_pools.pop(name, None)


def test_pin_flag_off_by_default():
    """没声明开关的渠道行为完全不变（默认不钉）。"""
    _register("plain", pin=False)
    assert ModelClientPool._provider_pins_session("plain") is False


def test_pin_flag_from_spec_or_channel():
    _register("freepi", pin=True)
    assert ModelClientPool._provider_pins_session("freepi") is True
    _register("plain", pin=False, channel_pin=True)
    assert ModelClientPool._provider_pins_session("plain") is True


def test_success_pins_account_for_session():
    _register("freepi")
    ModelClientPool.record_session_success("sess-1", "freepi", "acctA", "m1")
    assert ModelClientPool._pinned_account("sess-1", "freepi") == "acctA"
    # 别的渠道不受影响：pin 记的是 provider + username
    assert ModelClientPool._pinned_account("sess-1", "other-provider") is None


def test_no_pin_when_channel_does_not_opt_in():
    _register("plain", pin=False)
    ModelClientPool.record_session_success("sess-1", "plain", "acctA", "m1")
    assert ModelClientPool._pinned_account("sess-1", "plain") is None


def test_pin_expires():
    _register("freepi")
    ModelClientPool.record_session_success("sess-1", "freepi", "acctA", "m1")
    ModelClientPool._session_pin["sess-1"]["last_success_ts"] = time.time() - ModelClientPool.SESSION_PIN_TTL - 1
    assert ModelClientPool._pinned_account("sess-1", "freepi") is None


def test_pin_filter_keeps_only_pinned_account():
    _register("freepi")
    a, b = _make_client("acctA"), _make_client("acctB")
    candidates = [_candidate("freepi", a), _candidate("freepi", b)]
    ModelClientPool.record_session_success("sess-1", "freepi", "acctA", "m1")
    reasons: dict = {}
    kept = ModelClientPool._apply_session_pin(candidates, "sess-1", reasons)
    assert [c["account_client"].username for c in kept] == ["acctA"]
    assert reasons[ModelClientPool.SESSION_PIN_SKIP_REASON] == 1


def test_pin_filter_drops_channel_when_pinned_account_gone():
    """钉住的账号不可用时整条渠道剔除，而不是偷偷换号。"""
    _register("freepi")
    b = _make_client("acctB")
    ModelClientPool.record_session_success("sess-1", "freepi", "acctA", "m1")
    reasons: dict = {}
    kept = ModelClientPool._apply_session_pin([_candidate("freepi", b)], "sess-1", reasons)
    assert kept == []
    assert reasons[ModelClientPool.SESSION_PIN_SKIP_REASON] == 1


def test_pin_filter_leaves_other_channels_alone():
    _register("freepi")
    _register("plain", pin=False)
    ModelClientPool.record_session_success("sess-1", "freepi", "acctA", "m1")
    a, b = _make_client("acctA"), _make_client("acctB")
    candidates = [_candidate("freepi", a), _candidate("plain", b)]
    kept = ModelClientPool._apply_session_pin(candidates, "sess-1", {})
    assert {c["provider_name"] for c in kept} == {"freepi", "plain"}


def test_pin_filter_noop_without_session():
    _register("freepi")
    a, b = _make_client("acctA"), _make_client("acctB")
    candidates = [_candidate("freepi", a), _candidate("freepi", b)]
    assert ModelClientPool._apply_session_pin(candidates, None, {}) == candidates


def test_release_pin_allows_new_account():
    """401 判死必须解钉，否则该会话在 TTL 内永远选不到账号。"""
    _register("freepi")
    ModelClientPool.record_session_success("sess-1", "freepi", "acctA", "m1")
    ModelClientPool.release_session_pin("sess-1", "freepi")
    assert ModelClientPool._pinned_account("sess-1", "freepi") is None


def test_release_pin_ignores_other_provider():
    _register("freepi")
    ModelClientPool.record_session_success("sess-1", "freepi", "acctA", "m1")
    ModelClientPool.release_session_pin("sess-1", "plain")
    assert ModelClientPool._pinned_account("sess-1", "freepi") == "acctA"

# ==================== clear_quota_condition：清条件态 + 模型级额度冻结 ====================

def _pool_with_user(username: str = "acct-1"):
    """构造一个带单账号的 ProviderPool 桩池（只测清点逻辑，不碰 Redis 广播）。

    ProviderPool 的 add_accounts 会实例化 client_class 并注入 channel，这里用它，
    避免手搓 AccountClient（username 是只读 property，读 provider.username）。
    """
    from rate_limiter import ProviderPool

    class _Provider:
        PROVIDER_NAME = "quota-test"

        def __init__(self, username="", password="", proxy=None, url_prefix=None, **kw):
            self.username = username
            self.password = password
            self.proxy = proxy
            self.url_prefix = url_prefix
            self.quotas = None

        def is_init(self):
            return True

        def attach_channel(self, channel):
            self._channel = channel

    pool = ProviderPool("quota-test", _Provider)
    pool.add_accounts([{"username": username, "password": "x"}], rpm_limit=0)
    return pool, pool.clients[0]


def test_clear_quota_condition_clears_condition_state():
    pool, client = _pool_with_user()
    client.set_condition("quota", "今日额度已用完")
    assert client.condition_kind == "quota"
    assert pool.clear_quota_condition("acct-1") is True
    assert client.condition_kind == ""


def test_clear_quota_condition_also_clears_model_quota_freeze():
    """额度耗尽的模型级冻结（category=quota）一并清，否则账号不再被挡、模型仍冻死。"""
    pool, client = _pool_with_user()
    client.set_condition("quota", "额度用完")
    client.set_freeze_state_raw(model_untils={"m-1": None}, reason="402", category="quota")
    assert client.is_model_frozen("m-1") is True
    assert pool.clear_quota_condition("acct-1") is True
    assert client.condition_kind == ""
    assert client.is_model_frozen("m-1") is False


def test_clear_quota_condition_keeps_credential_condition():
    """只清额度：凭证失效不能被顺带清掉（那是另一条恢复路径）。"""
    pool, client = _pool_with_user()
    client.set_condition("credential", "token 被吊销")
    assert pool.clear_quota_condition("acct-1") is False
    assert client.condition_kind == "credential"


def test_clear_quota_condition_keeps_temporary_freeze():
    """临时冻结（category 非 quota）不归额度恢复清。"""
    pool, client = _pool_with_user()
    client.set_condition("quota", "额度用完")
    client.set_freeze_state_raw(model_untils={"m-2": time.time() + 300}, reason="上游抖动")
    pool.clear_quota_condition("acct-1")
    assert client.is_model_frozen("m-2") is True, "非额度类模型冻结不能被额度恢复清掉"


def test_clear_quota_condition_unknown_user_returns_false():
    pool, _ = _pool_with_user()
    assert pool.clear_quota_condition("nobody") is False
