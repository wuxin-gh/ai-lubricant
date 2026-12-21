"""渠道徽章认证口径与自动刷新分类的单元测试。

覆盖三件事：
1. `_provider_summary_response` 的 auth 计数改用真实 `auth_ok`（而非 is_init），
   并新增 auth_failed / checking / supports_token_auto_refresh 字段；
2. provider 的 SUPPORTS_TOKEN_AUTO_REFRESH 标记正确（自动 vs 人工）；
3. ProviderPool.check_account 是**纯探针**：对自动刷新渠道走 spec 声明的
   check_auth/health_check 钩子（绝不 init_auth——那是探测+自愈，体检烧票），
   对人工凭据渠道只走 health_check（不隐藏登录）。
"""
from __future__ import annotations

import asyncio

import admin
import rate_limiter
from providers.base import BaseProvider
from providers.cloudflare import CloudflareProvider
from providers.custom import CustomProvider
from rate_limiter import AccountClient, ProviderPool


def _make_client(provider: BaseProvider, auth_ok, disabled=False) -> AccountClient:
    client = AccountClient(provider, rpm_limit=0, disabled=disabled)
    client.auth_ok = auth_ok
    return client


def test_summary_auth_counts_use_real_auth_ok_not_is_init(monkeypatch):
    """auth_account_count 应统计 auth_ok is True，而非 is_init()。
    人工凭据渠道 API Key 仍存在（is_init=True）但 auth_ok=False（已过期）时，
    徽章不能再误报为"正常"。"""
    # 人工凭据账号：API Key + base_url 存在 → is_init()=True，但体检失败 auth_ok=False
    manual = CustomProvider(username="u1", password="dead-token", base_url="https://api.example.com")
    assert manual.is_init() is True  # 凭据存在
    client = _make_client(manual, auth_ok=False)

    pool = ProviderPool("manual", CustomProvider)
    pool.clients = [client]

    monkeypatch.setattr(admin.ModelClientPool, "get_provider_pool", lambda name: pool)

    summary = admin._provider_summary_response(
        "manual",
        {"enabled": True, "base_url": "https://api.example.com", "accounts": [{"username": "u1", "password": "dead-token"}]},
    )

    assert summary["auth_account_count"] == 0          # 真实认证通过数
    assert summary["auth_failed_account_count"] == 1   # 过期账号
    assert summary["checking_account_count"] == 0
    assert summary["supports_token_auto_refresh"] is False  # 自定义人工
    # 关键：不再因为 is_init()=True 就把过期账号计入 auth_account_count
    assert summary["auth_account_count"] != 1


def test_summary_exposes_auto_refresh_flag_for_auto_provider(monkeypatch):
    """可自动重新登录的渠道，supports_token_auto_refresh 应为 True。"""
    class AutoRefreshProvider(CustomProvider):
        PROVIDER_NAME = "auto"
        SUPPORTS_TOKEN_AUTO_REFRESH = True

    auto = AutoRefreshProvider(username="u", password="p")
    client = _make_client(auto, auth_ok=True)
    pool = ProviderPool("auto", AutoRefreshProvider)
    pool.clients = [client]
    monkeypatch.setattr(admin.ModelClientPool, "get_provider_pool", lambda name: pool)

    summary = admin._provider_summary_response("auto", {"enabled": True, "accounts": [{"username": "u"}]})

    assert summary["supports_token_auto_refresh"] is True
    assert summary["auth_account_count"] == 1


def test_summary_checking_state_when_auth_ok_none(monkeypatch):
    """刚启动尚未体检（auth_ok=None）：不算过期，计入 checking。"""
    manual = CustomProvider(username="u", password="t", base_url="https://api.example.com")
    client = _make_client(manual, auth_ok=None)
    pool = ProviderPool("manual", CustomProvider)
    pool.clients = [client]
    monkeypatch.setattr(admin.ModelClientPool, "get_provider_pool", lambda name: pool)

    summary = admin._provider_summary_response("manual", {"enabled": True, "accounts": [{"username": "u"}]})

    assert summary["auth_account_count"] == 0
    assert summary["auth_failed_account_count"] == 0
    assert summary["checking_account_count"] == 1


def test_summary_does_not_count_disabled_accounts(monkeypatch):
    """switch off 的禁用账号不污染徽章认证计数。"""
    manual = CustomProvider(username="u", password="t", base_url="https://api.example.com")
    ok_client = _make_client(manual, auth_ok=True)
    disabled_client = _make_client(manual, auth_ok=False, disabled=True)
    pool = ProviderPool("manual", CustomProvider)
    pool.clients = [ok_client, disabled_client]
    monkeypatch.setattr(admin.ModelClientPool, "get_provider_pool", lambda name: pool)

    summary = admin._provider_summary_response(
        "manual",
        {"enabled": True, "accounts": [{"username": "a"}, {"username": "b", "switch": False}]},
    )

    assert summary["auth_account_count"] == 1
    assert summary["auth_failed_account_count"] == 0


def test_auto_refresh_classification_on_classes():
    """自动刷新 vs 人工凭据 的分类标记。

    CLI 逆向渠道（copilot/codebuddy/atomcode/eaichat）已下架为「代码渠道」spec，
    它们的 SUPPORTS_TOKEN_AUTO_REFRESH 由 spec 自己声明、在 loader 加载后生效，
    不再是这里静态枚举的类。这里只锁住剩余内置渠道的人工凭据口径。
    """

    class AutoRefreshProvider(CustomProvider):
        PROVIDER_NAME = "auto"
        SUPPORTS_TOKEN_AUTO_REFRESH = True

    assert AutoRefreshProvider.SUPPORTS_TOKEN_AUTO_REFRESH is True

    # 人工凭据渠道：custom / cloudflare
    for cls in [CustomProvider, CloudflareProvider]:
        assert cls.SUPPORTS_TOKEN_AUTO_REFRESH is False, f"{cls.__name__} 应为人工凭据"


def _build_auto_spec_adapter(src: str, name: str, spec_name: str, calls: list[str]):
    """用真 spec 源码造适配器（SUPPORTS_TOKEN_AUTO_REFRESH=True 的渠道在生产中**只有**
    代码渠道适配器这一种形态——内置渠道该类旗标恒 False），比手搓子类更贴近真实钩子表。

    spec 源码里用 ``_calls.append(...)`` 记录被调钩子；``_calls`` 注入进 exec 命名空间，
    钩子运行时的 ``__globals__`` 就是这份命名空间，故能直接写到调用方给的 list。
    """
    from providers.code_spec import build_adapter_class
    ns: dict = {"_calls": calls}
    exec(src, ns)
    adapter = build_adapter_class(name, ns[spec_name])
    adapter.SUPPORTS_TOKEN_AUTO_REFRESH = True
    return adapter


def test_check_account_auto_refresh_probes_without_touching_tokens():
    """可自愈渠道定时体检是**纯探针**：走 spec 声明的 check_auth 钩子，绝不调 init_auth。

    旧语义（体检 → recheck_auth → init_auth(is_check=True)，spec 把 init_auth 实现成
    「探测+自愈」）已退役——单次有效 refresh_token 的实网教训：体检探一次就烧一张票。
    token 换新统一收敛到 refresh_token 任务（admin 调度器按账号状态派发）。
    """
    calls: list[str] = []
    src = """
class ProbeSpec:
    @staticmethod
    async def init_auth(p, is_check=False):
        _calls.append("init_auth")
        return True

    @staticmethod
    async def check_auth(p):
        _calls.append("check_auth")
        return True

    @staticmethod
    async def health_check(p):
        _calls.append("health_check")
        return True

    @staticmethod
    def is_init(p):
        _calls.append("is_init")
        return True
"""
    adapter = _build_auto_spec_adapter(src, "auto-probe", "ProbeSpec", calls)
    provider = adapter(username="u", password="")
    client = _make_client(provider, auth_ok=None)
    pool = ProviderPool("auto-probe", adapter)
    pool.clients = [client]

    asyncio.run(pool.check_account())

    assert calls == ["check_auth"], f"体检只打 check_auth 探针，实际={calls}"
    assert client.auth_ok is True


def test_check_account_auto_refresh_falls_back_to_health_check():
    """spec 只声明 health_check、没声明 check_auth：体检走 health_check，仍不碰 init_auth。"""
    calls: list[str] = []
    src = """
class HealthOnlySpec:
    @staticmethod
    async def init_auth(p, is_check=False):
        _calls.append("init_auth")
        return True

    @staticmethod
    async def health_check(p):
        _calls.append("health_check")
        return True
"""
    adapter = _build_auto_spec_adapter(src, "health-only", "HealthOnlySpec", calls)
    provider = adapter(username="u", password="")
    client = _make_client(provider, auth_ok=None)
    pool = ProviderPool("health-only", adapter)
    pool.clients = [client]

    asyncio.run(pool.check_account())

    assert calls == ["health_check"], f"实际={calls}"
    assert client.auth_ok is True
    assert client.auth_error == ""


def test_check_account_auto_refresh_no_hooks_falls_back_to_is_init():
    """spec 两个探针钩子都没声明：回落 is_init() 本地判定，不发任何上游请求。"""
    calls: list[str] = []
    src = """
class NoProbeSpec:
    @staticmethod
    async def init_auth(p, is_check=False):
        _calls.append("init_auth")
        return True
"""
    adapter = _build_auto_spec_adapter(src, "no-probe", "NoProbeSpec", calls)
    provider = adapter(username="u", password="key", base_url="https://api.example.com")
    client = _make_client(provider, auth_ok=None)
    pool = ProviderPool("no-probe", adapter)
    pool.clients = [client]

    asyncio.run(pool.check_account())

    assert calls == [], f"无探针钩子不得发任何请求，实际={calls}"
    assert client.auth_ok is True, "CustomProvider.is_init()（api_key+base_url 齐备）→ 探测通过"


def test_check_account_manual_provider_only_health_check(monkeypatch):
    """人工凭据渠道定时体检只走 health_check，不执行隐藏登录。"""
    calls: list[str] = []

    class ManualProvider(CustomProvider):
        PROVIDER_NAME = "manual-test"
        SUPPORTS_TOKEN_AUTO_REFRESH = False

        def is_init(self) -> bool:
            return True

        async def init_auth(self, is_check: bool = False) -> bool:
            calls.append("init_auth")
            return False

        async def health_check(self) -> bool:
            calls.append("health_check")
            return False

        async def check_auth(self) -> bool:
            calls.append("check_auth")
            return False

    provider = ManualProvider(username="u", password="")
    client = _make_client(provider, auth_ok=None)
    pool = ProviderPool("manual-test", ManualProvider)
    pool.clients = [client]

    asyncio.run(pool.check_account())

    assert "health_check" in calls
    assert "init_auth" not in calls
    assert client.auth_ok is False
    assert "需人工" in client.auth_error


def test_check_account_force_bypasses_channel_gates_but_skips_disabled_accounts(monkeypatch):
    """手动全量检查绕过渠道级门禁，但不检查 switch off 账号。"""
    calls: list[str] = []

    class ManualProvider(CustomProvider):
        PROVIDER_NAME = "manual-force-test"
        SUPPORTS_TOKEN_AUTO_REFRESH = False

        def is_init(self) -> bool:
            return True

        async def health_check(self) -> bool:
            calls.append(self.username)
            return True

    enabled_provider = ManualProvider(username="enabled", password="")
    disabled_provider = ManualProvider(username="disabled", password="")
    pool = ProviderPool("manual-force-test", ManualProvider)
    pool.clients = [
        _make_client(enabled_provider, auth_ok=None),
        _make_client(disabled_provider, auth_ok=None, disabled=True),
    ]
    pool.channel.update({"enabled": False, "health_check": {"enabled": False}})
    monkeypatch.setattr("rate_limiter.random.uniform", lambda *_: 0)

    asyncio.run(pool.check_account(force=True))

    assert calls == ["enabled"]
    assert pool.clients[0].auth_ok is True
    assert pool.clients[1].auth_ok is None


def test_check_account_default_respects_channel_gates(monkeypatch):
    """定时检查仍遵守禁用渠道和 health_check.enabled。"""
    calls: list[str] = []

    class ManualProvider(CustomProvider):
        PROVIDER_NAME = "manual-gated-test"
        SUPPORTS_TOKEN_AUTO_REFRESH = False

        def is_init(self) -> bool:
            return True

        async def health_check(self) -> bool:
            calls.append(self.username)
            return True

    provider = ManualProvider(username="u", password="")
    pool = ProviderPool("manual-gated-test", ManualProvider)
    pool.clients = [_make_client(provider, auth_ok=None)]
    pool.channel.update({"enabled": True, "health_check": {"enabled": False}})
    debug_messages = []
    monkeypatch.setattr(rate_limiter.logger, "debug", lambda message: debug_messages.append(message))

    asyncio.run(pool.check_account())

    assert calls == []
    assert pool.clients[0].auth_ok is None
    assert debug_messages == []


def test_clear_conversations_presence_gated_on_adapter():
    """会话清理改 presence 探测：spec 声明 clear_conversations 钩子 → 适配器挂**分发方法**；
    未声明 → 适配器不注入分发方法，类上只剩 BaseProvider 的 no-op 空壳。

    注册表据此区分「spec 注册了清理」（钩子表里有 clear_conversations）与「no-op」
    （继承的空壳）；旧框架清理循环退役后 spec 的 SCHEDULED_TASKS 声明是唯一通路。"""
    from providers.code_spec import build_adapter_class

    with_declared_src = """
class ClearSpec:
    @staticmethod
    async def clear_conversations(p, max_age_hours: int = 2):
        return 0
"""
    without_declared_src = """
class NoClearSpec:
    @staticmethod
    async def init_auth(p, is_check=False):
        return True
"""
    ns: dict = {}
    exec(with_declared_src, ns)
    cleared_cls = build_adapter_class("clear-declared", ns["ClearSpec"])
    assert "clear_conversations" in cleared_cls._spec_hooks
    # 注入了自己的分发方法（不是 BaseProvider 的空壳）
    assert cleared_cls.__dict__.get("clear_conversations") is not None

    ns2: dict = {}
    exec(without_declared_src, ns2)
    plain_cls = build_adapter_class("clear-absent", ns2["NoClearSpec"])
    assert "clear_conversations" not in plain_cls._spec_hooks
    # 未声明 → 适配器不注入分发方法，clear_conversations 只剩继承的 BaseProvider 空壳
    assert plain_cls.__dict__.get("clear_conversations") is None
