"""节点载体（Node Carrier）框架的契约测试。

覆盖三块：
1. ``carrier_loader``：载入 spec、MANIFEST 校验、钩子签名校验、错误报文。
2. ``models_carrier``：保活策略取值（前端/路由共用的三选一）。
3. ``carrier_service`` 的 ctx 契约：install prompt 是两发命令、可字节对账。

载体 spec 源码在 ``user_platform/carrier_builtins/``（**不在 specs/**——那棵被
.gitignore，出厂默认会丢），所以这些 spec 总是可测的。
"""
from __future__ import annotations

import asyncio

import pytest

from user_platform.carrier_loader import (
    ALL_HOOKS,
    CarrierSpecError,
    load_carrier_class,
    invalidate_cache,
    hook_names,
    validate_manifest,
)
from user_platform.models_carrier import (
    KEEPALIVE_POLICIES,
    KEEPALIVE_OFF,
    KEEPALIVE_ON_DEMAND,
    KEEPALIVE_TIMED,
)

GOOD_SPEC = """
class DemoCarrier:
    MANIFEST = {"name": "demo", "label": "演示载体", "fields": []}

    @classmethod
    async def provision(cls, ctx):
        return None

    @classmethod
    async def bootstrap(cls, ctx):
        return {"note": "ok"}

    @classmethod
    async def keepalive(cls, ctx):
        return {"ok": True, "note": "在线"}
"""


def _load(name: str, source: str):
    try:
        return load_carrier_class(name, source)
    finally:
        pass


# ── 载体 spec 载入 ──────────────────────────────────────────────────────────────

def test_load_carrier_class_extracts_hooks_and_manifest():
    invalidate_cache("demo")
    cls = load_carrier_class("demo", GOOD_SPEC)
    assert cls.MANIFEST["name"] == "demo"
    assert set(hook_names(cls)) >= {"provision", "bootstrap"}
    # MANIFEST 不是钩子，不该进 hook_names
    assert "MANIFEST" not in hook_names(cls)


def test_load_is_cached_by_sha1():
    invalidate_cache("demo")
    a = load_carrier_class("demo", GOOD_SPEC)
    b = load_carrier_class("demo", GOOD_SPEC)
    assert a is b, "同源码必须命中缓存（不重复 exec）"
    c = load_carrier_class("demo", GOOD_SPEC.replace("演示载体", "改过的"))
    assert c is not a, "源码变了必须重 exec"


def test_empty_source_rejected():
    with pytest.raises(CarrierSpecError):
        load_carrier_class("demo", "   ")


def test_syntax_error_reported_with_line():
    with pytest.raises(CarrierSpecError) as e:
        load_carrier_class("bad_syntax", "class X:\n    def broken(:\n")
    assert "语法错误" in str(e.value)


def test_missing_class_rejected():
    with pytest.raises(CarrierSpecError) as e:
        load_carrier_class("no_class", "X = 1\n")
    assert "未定义任何 spec 类" in str(e.value)


def test_multiple_classes_rejected():
    src = "class A:\n    def m(self): pass\n\nclass B:\n    def n(self): pass\n"
    with pytest.raises(CarrierSpecError) as e:
        load_carrier_class("two_classes", src)
    assert "只能定义一个类" in str(e.value)


def test_missing_required_hooks_rejected():
    src = "class OnlyProvision:\n    MANIFEST = {'name':'x','label':'y'}\n" \
          "    async def provision(cls, ctx):\n        return None\n"
    with pytest.raises(CarrierSpecError) as e:
        load_carrier_class("no_bootstrap", src)
    assert "缺少必需钩子" in str(e.value)


def test_sync_hook_rejected():
    src = ("class SyncCarrier:\n"
           "    MANIFEST = {'name':'s','label':'s'}\n"
           "    async def provision(cls, ctx): return None\n"
           "    async def bootstrap(cls, ctx): return {}\n"
           "    def keepalive(cls, ctx): return {}   # 漏了 async\n")
    with pytest.raises(CarrierSpecError) as e:
        load_carrier_class("sync_hook", src)
    assert "必须是 async def" in str(e.value)


def test_unknown_hook_rejected():
    """拼错的钩子名不能静默不生效（最难查的一类 bug）。"""
    src = ("class Typo:\n"
           "    MANIFEST = {'name':'t','label':'t'}\n"
           "    async def provision(cls, ctx): return None\n"
           "    async def bootstrap(cls, ctx): return {}\n"
           "    async def keepalve(cls, ctx): return {}   # 少个 i\n")
    with pytest.raises(CarrierSpecError) as e:
        load_carrier_class("typo_hook", src)
    assert "未识别的钩子" in str(e.value) and "keepalve" in str(e.value)


def test_extra_positional_param_rejected():
    src = ("class Extra:\n"
           "    MANIFEST = {'name':'e','label':'e'}\n"
           "    async def provision(cls, ctx, something): return None\n"
           "    async def bootstrap(cls, ctx): return {}\n")
    with pytest.raises(CarrierSpecError) as e:
        load_carrier_class("extra_param", src)
    assert "形参" in str(e.value)


def test_manifest_validation():
    with pytest.raises(CarrierSpecError):
        validate_manifest("not a dict", "x")
    with pytest.raises(CarrierSpecError):
        validate_manifest({"name": "x"}, "x")          # 缺 label
    with pytest.raises(CarrierSpecError):
        validate_manifest({"name": "x", "label": "y", "fields": "nope"}, "x")  # fields 非 list
    assert validate_manifest({"name": "x", "label": "y"}, "x")["name"] == "x"


# ── 内置 spec：AutoClaw 沙箱载体 ────────────────────────────────────────────────

def test_autoclaw_builtin_spec_loads():
    path = (
        __import__("pathlib").Path(__file__).resolve().parent.parent
        / "user_platform" / "carrier_builtins" / "autoclaw_sandbox.py"
    )
    if not path.exists():
        pytest.skip("carrier_builtins 缺失")
    invalidate_cache("autoclaw_sandbox")
    cls = load_carrier_class("autoclaw_sandbox", path.read_text(encoding="utf-8"))
    m = cls.MANIFEST
    assert m["name"] == "autoclaw_sandbox"
    assert m["role_supported"] == ["execution"]
    # 等拨回预算必须够长（下 28MB + 189MB + 起 daemon）
    assert int(m["register_timeout_seconds"]) >= 300
    # 默认保活：按需 + 8 分钟（必须小于 AutoClaw 的 10 分钟 access_hold）
    d = m["default_keepalive"]
    assert d["policy"] == KEEPALIVE_ON_DEMAND
    assert 0 < int(d["interval_minutes"]) < 10
    assert set(hook_names(cls)) >= {"provision", "bootstrap", "keepalive", "status", "teardown"}
    # 表单字段都得有 key/label，否则前端渲染空行
    for f in m["fields"]:
        assert f.get("key") and f.get("label"), f


def test_autoclaw_builtin_tail_int():
    from user_platform.carrier_builtins.autoclaw_sandbox import _tail_int

    assert _tail_int("6728 /tmp/node-install.sh") == 6728
    assert _tail_int("执行完毕，输出为\n  6728 /tmp/x\n") == 6728
    assert _tail_int("") == -1
    assert _tail_int("没有数字这行") == -1


# ── 上游偶发的有界重试（第三方 AI 会 502，不能整发作废）─────────────────────────

def test_autoclaw_retry_classifier():
    from user_platform.carrier_builtins.autoclaw_sandbox import _is_retryable

    # 上游 5xx / 网络 / 超时 → 可重试（E2E 实测的 502 就在这类）
    assert _is_retryable(RuntimeError(
        "CarrierError: AI 渠道 autoclaw 调用失败: HTTPException: 502: "
        "AutoClaw 会话错误: LLM request failed."))
    assert _is_retryable(RuntimeError("AI 渠道 autoclaw 超时（300s）未返回"))
    assert _is_retryable(RuntimeError("AI 渠道 autoclaw 没返回正文（空响应）"))

    # 4xx / 配置错 → 立刻失败，别白烧次数
    assert not _is_retryable(RuntimeError(
        "CarrierError: AI 渠道 autoclaw 调用失败: HTTPException: 404: Not Found"))
    # 402 积分不足（spec 会把「LLM request failed 且余额 0」升级成 402）：
    # 重试也不会自己好，必须等签到/充值
    assert not _is_retryable(RuntimeError(
        "CarrierError: AI 渠道 autoclaw 调用失败: HTTPException: 402: AutoClaw 积分不足（等待积分恢复"))
    assert not _is_retryable(RuntimeError("CarrierError: 代码渠道 autoclaw 不存在或未加载"))
    assert not _is_retryable(RuntimeError("渠道 autoclaw 没有可用账号"))
    assert not _is_retryable(RuntimeError("未指定模型（config.model）"))


def test_autoclaw_chat_retries_transient_then_succeeds(monkeypatch):
    """502 重来、4xx 不重来；成功那次的正文原样返回。"""
    from user_platform.carrier_builtins import autoclaw_sandbox as mod

    # 退避压到 0：测的是「重不重试」，不是「等多久」
    monkeypatch.setattr(mod, "_RETRY_BASE_DELAY", 0.0)

    class _Ctx:
        def __init__(self, outcomes):
            self.outcomes = list(outcomes)
            self.calls = 0
            self.progress: list[tuple] = []

        async def call_channel_chat(self, provider, prompt, *, model, username, timeout=300.0):
            self.calls += 1
            outcome = self.outcomes.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        async def set_progress(self, step, status, message=""):
            self.progress.append((step, status, message))

    transient = RuntimeError(
        "CarrierError: AI 渠道 autoclaw 调用失败: HTTPException: 502: LLM request failed.")

    # 两次 502 后成功：重试到第 3 次才返回
    ctx = _Ctx([transient, transient, "6728 /tmp/node-install.sh"])
    text = asyncio.run(mod._chat_with_retry(
        ctx, "autoclaw", "prompt", model="m", username="", what="落盘"))
    assert text == "6728 /tmp/node-install.sh"
    assert ctx.calls == 3
    assert any("重试" in (msg or "") for _, _, msg in ctx.progress)

    # 4xx 一次就抛，绝不重试
    ctx = _Ctx([RuntimeError(
        "CarrierError: AI 渠道 autoclaw 调用失败: HTTPException: 404: Not Found")])
    with pytest.raises(RuntimeError):
        asyncio.run(mod._chat_with_retry(
            ctx, "autoclaw", "prompt", model="m", username="", what="落盘"))
    assert ctx.calls == 1

    # 一直 502 → 到 BOOTSTRAP_RETRIES 次就停（有界）
    ctx = _Ctx([transient] * 10)
    with pytest.raises(RuntimeError):
        asyncio.run(mod._chat_with_retry(
            ctx, "autoclaw", "prompt", model="m", username="", what="落盘"))
    assert ctx.calls == mod.BOOTSTRAP_RETRIES


# ── 保活策略取值 ────────────────────────────────────────────────────────────────

def test_keepalive_policies_are_three():
    assert set(KEEPALIVE_POLICIES) == {KEEPALIVE_OFF, KEEPALIVE_ON_DEMAND, KEEPALIVE_TIMED}
    assert KEEPALIVE_POLICIES[0] in ("off", "on_demand", "timed")


def test_all_hooks_tuple_is_stable():
    """钩子表被 MANIFEST/路由/前端共用，改名要显式改测试。"""
    assert set(ALL_HOOKS) == {
        "MANIFEST", "provision", "bootstrap", "keepalive", "status", "teardown", "logs",
    }


# ── 路由注册 ────────────────────────────────────────────────────────────────────

def test_carrier_routes_registered():
    """载体的全部端点都得挂上（漏一个前端就 404）。"""
    from user_platform.routes_carriers import admin_router

    got = {r.path for r in admin_router.routes}
    assert "/api/v1/admin/node-carriers" in got
    assert "/api/v1/admin/node-carriers/specs/{name}" in got
    assert "/api/v1/admin/nodes/{node_id}/carrier" in got
    assert "/api/v1/admin/nodes/{node_id}/carrier/deploy" in got
    assert "/api/v1/admin/nodes/{node_id}/carrier/keepalive" in got
    assert "/api/v1/admin/nodes/{node_id}/carrier/policy" in got
    assert "/api/v1/admin/nodes/{node_id}/carrier/teardown" in got


def test_carrier_routes_do_not_collide_with_studio():
    """载体前缀不能和创空间撞车（两者同在 /api/v1/admin）。"""
    from user_platform.routes_carriers import admin_router as carrier_router
    from user_platform.routes_studio import admin_router as studio_router

    carrier_paths = {(tuple(sorted(r.methods)), r.path) for r in carrier_router.routes}
    studio_paths = {(tuple(sorted(r.methods)), r.path) for r in studio_router.routes}
    assert not (carrier_paths & studio_paths)


# ── 自定义管理节点：代码挂在管理节点行上 ────────────────────────────────────────

def test_load_spec_inline_source_resolves_without_db():
    """resolve_spec 的「source 非空」分支不走 DB：直接 load_carrier_class。"""
    import types as _t

    from user_platform import carrier_service as cs

    binding = _t.SimpleNamespace(
        node_id="node-mgr", carrier_name="custom", source=GOOD_SPEC, manager_node_id="")
    cls = asyncio.run(cs.load_spec_for_binding(binding))
    assert cls.MANIFEST["name"] == "demo"


def test_carrier_manager_routes_registered():
    from user_platform.routes_carriers import admin_router

    got = {r.path for r in admin_router.routes}
    assert "/api/v1/admin/nodes/{node_id}/carrier/custom" in got
    assert "/api/v1/admin/nodes/{node_id}/carrier/source" in got
    assert "/api/v1/admin/nodes/{manager_node_id}/carrier/children" in got


def test_resolve_spec_source_priority_over_carrier_name():
    """source 非空时直接用 source，忽略 carrier_name（避免冲突）。"""
    import types as _t

    from user_platform import carrier_service as cs

    # carrier_name 是 "will_be_ignored"，但 source 指向 GOOD_SPEC → 必须走 source
    binding = _t.SimpleNamespace(
        node_id="node-x", carrier_name="will_be_ignored", source=GOOD_SPEC, manager_node_id="")
    cls = asyncio.run(cs.load_spec_for_binding(binding))
    assert cls.MANIFEST["name"] == "demo"


def test_seed_builtin_specs_updates_stale_builtin_row(monkeypatch):
    """出厂行（builtin=True）sha1 过期 → 更新；运营改过的（builtin=False）→ 不动。

    回归（2026-09-30）：重试改动写在文件里（12474B），DB 还是老源码（9004B），
    因为旧实现「有行就跳过」——文件改了生产跑的却不是那份，对不上。
    """
    import hashlib as _hashlib
    from user_platform import carrier_service as cs
    from user_platform import models_carrier

    builtin_path = cs._BUILTIN_DIR / "autoclaw_sandbox.py"
    if not builtin_path.exists():
        pytest.skip("carrier_builtins/autoclaw_sandbox.py 缺失")
    file_source = builtin_path.read_text(encoding="utf-8")
    file_sha1 = _hashlib.sha1(file_source.encode()).hexdigest()

    class _Row:
        def __init__(self, name, source, sha1, builtin, label=""):
            self.name, self.source, self.sha1 = name, source, sha1
            self.builtin, self.label, self.load_error = builtin, label, "old"
            self.saved = 0

        async def save(self):
            self.saved += 1

    # ① 过期的出厂行 → 必须更新到文件里的新源码
    stale = _Row("autoclaw_sandbox", "<old builtin source>", "0" * 40, True)

    class _Model:
        calls: list = []

        @classmethod
        async def get_or_none(cls, **kw):
            return stale

        @classmethod
        async def create(cls, **kw):
            raise AssertionError("已存在行时不该走 create")

    monkeypatch.setattr(models_carrier, "NodeCarrierSpec", _Model)
    monkeypatch.setattr("user_platform.models_carrier.NodeCarrierSpec", _Model)
    n = asyncio.run(cs.seed_builtin_specs())
    assert stale.source == file_source, "过期出厂行未更新到文件源码"
    assert stale.sha1 == file_sha1
    assert stale.saved == 1, "未触发 save（改动没落库）"
    assert stale.load_error == "", "更新后应清掉 load_error"
    assert n >= 1

    # ② 运营改过的行（builtin=False）→ 绝不覆盖
    edited = _Row("autoclaw_sandbox", "# 运营改的版本", "1" * 40, False)
    edited.source, edited.sha1 = "# 运营改的版本", "1" * 40

    class _ModelEdited(_Model):
        @classmethod
        async def get_or_none(cls, **kw):
            return edited

    monkeypatch.setattr(models_carrier, "NodeCarrierSpec", _ModelEdited)
    monkeypatch.setattr("user_platform.models_carrier.NodeCarrierSpec", _ModelEdited)
    asyncio.run(cs.seed_builtin_specs())
    assert edited.source == "# 运营改的版本", "运营改过的出厂行被冲掉了"
    assert edited.saved == 0

    # ③ sha1 未变 → 不动
    fresh = _Row("autoclaw_sandbox", file_source, file_sha1, True)

    class _ModelFresh(_Model):
        @classmethod
        async def get_or_none(cls, **kw):
            return fresh

    monkeypatch.setattr(models_carrier, "NodeCarrierSpec", _ModelFresh)
    monkeypatch.setattr("user_platform.models_carrier.NodeCarrierSpec", _ModelFresh)
    asyncio.run(cs.seed_builtin_specs())
    assert fresh.saved == 0, "sha1 未变不该重写"

