"""device-control 安装/卸载 MCP 工具的服务端侧测试。

覆盖 MCP 插件的 install job 表（install_progress 事件镜像）与 install_app 的
同步语义 handler（url → apk_url 翻译、job_id 服务端生成）。不触网：driver.call
用假 driver 替身。
"""
from __future__ import annotations

import asyncio

import pytest


def _fresh_plugin():
    import importlib

    import mcp_runtime.builtin_plugins.device_control_plugin as plugin

    importlib.reload(plugin)
    return plugin


def test_command_vocabulary_keeps_install_uninstall_only():
    from mcp_builtin.device_control import protocol as proto

    # MCP 面为 18 公共命令 + install_app + uninstall_app + 录屏三件；协议词汇表保留
    # install_apk（设备 dispatch 表的线上命令名）与 install_status（网页控制台轮询），
    # adb 独占命令（shell/set_device_setting/grant_permission/push_file）2026-11 恢复
    # 到协议词汇（App 自连 adb 就绪才声明，MCP 面不暴露原始 shell）。
    assert {"install_apk", "install_status", "uninstall_app"} <= set(proto.COMMANDS)
    assert {"shell", "set_device_setting", "grant_permission", "push_file"} <= set(proto.COMMANDS)
    assert {"screen_record_start", "screen_record_stop", "screen_record_status"} <= set(proto.COMMANDS)


def test_install_uninstall_tools_are_registered_as_mcp_tools():
    plugin = _fresh_plugin()
    captured: list[tuple[str, dict]] = []

    class _Reg:
        def tool(self, *, name, description, params):
            def deco(fn):
                captured.append((name, params))
                return fn
            return deco

    plugin._load_dc = lambda: None  # 不初始化真 driver
    plugin.register(_Reg())  # type: ignore[arg-type]
    names = {name for name, _ in captured}
    # 23 个工具：18 公共 + install_app + uninstall_app + 录屏三件；install_status
    # 不再暴露；adb 原始 shell 类命令不进 MCP 面（走设备命令通道/前端）。
    assert "install_app" in names
    assert "uninstall_app" in names
    assert "install_status" not in names
    assert "install_apk" not in names
    assert "shell" not in names
    assert "set_device_setting" not in names
    assert "grant_permission" not in names
    assert "push_file" not in names
    assert {"screen_record_start", "screen_record_stop", "screen_record_status"} <= names
    assert len(names) == 23
    # 所有工具都带 device_id 路由参数
    for name, params in captured:
        assert "device_id" in params["properties"], name


def test_tool_descriptions_are_platform_split():
    """description 必须分平台写清差异（Android 系统安装器需确认 / iOS 静默）。"""
    plugin = _fresh_plugin()
    tools = {name: desc for name, desc, _ in plugin._install_uninstall_tools()}
    assert "Android" in tools["install_app"] and "iOS" in tools["install_app"]
    assert "Android" in tools["uninstall_app"] and "iOS" in tools["uninstall_app"]
    assert "signing_profile_id" in tools["install_app"]


def test_install_job_lifecycle_and_ttl_reap():
    plugin = _fresh_plugin()
    job_id = plugin.install_job_start("dev_x", "installer")
    job = plugin.install_job_snapshot(job_id)
    assert job is not None and job["stage"] == "started" and job["device_id"] == "dev_x"

    plugin.install_job_update(job_id, "downloading", 30)
    plugin.install_job_update(job_id, "failed", 100, error="sha256 mismatch")
    job = plugin.install_job_snapshot(job_id)
    assert job["stage"] == "failed"
    assert job["progress"] == 100
    assert job["error"] == "sha256 mismatch"

    # 未知 job_id 返回 None；跨 worker/重启丢表就是这种形态（设备才是真相源）。
    assert plugin.install_job_snapshot("ins_unknown") is None

    # 过期终结态被 reap 清理
    plugin._INSTALL_JOBS[job_id]["updated_at"] = 0.0
    plugin._reap_stale_jobs()
    assert plugin.install_job_snapshot(job_id) is None


def test_install_job_progress_clamped():
    plugin = _fresh_plugin()
    job_id = plugin.install_job_start("dev_x", "installer")
    plugin.install_job_update(job_id, "downloading", 500)
    assert plugin.install_job_snapshot(job_id)["progress"] == 100
    plugin.install_job_update(job_id, "downloading", -3)
    assert plugin.install_job_snapshot(job_id)["progress"] == 0


def test_install_app_handler_translates_url_and_creates_job(monkeypatch):
    plugin = _fresh_plugin()

    class _FakeDriver:
        def get(self, device_id):
            return None

        async def call(self, device_id, cmd, args=None, timeout_ms=None):
            assert cmd == "install_apk"
            # App ack 回带 job_id 与 route
            return {"job_id": args["job_id"], "route": "installer"}

    monkeypatch.setattr(
        "mcp_builtin.device_control.driver.get_driver", lambda: _FakeDriver(),
    )
    monkeypatch.setattr(plugin, "_resolve_device_id", _fake_resolve)

    handler = plugin._wrap_install_app({"properties": {}})
    result = asyncio.get_event_loop_policy().new_event_loop().run_until_complete(
        handler({"url": "https://x/y.apk", "device_id": "dev_x"}, None),
    )
    assert result["accepted"] is True
    job = plugin.install_job_snapshot(result["job_id"])
    assert job is not None and job["route"] == "installer"


def test_install_app_handler_requires_url(monkeypatch):
    plugin = _fresh_plugin()
    monkeypatch.setattr(plugin, "_resolve_device_id", _fake_resolve)

    class _FakeDriver:
        async def call(self, device_id, cmd, args=None, timeout_ms=None):
            raise AssertionError("url 缺失时不应下发命令")

    monkeypatch.setattr(
        "mcp_builtin.device_control.driver.get_driver", lambda: _FakeDriver(),
    )

    handler = plugin._wrap_install_app({"properties": {}})
    loop = asyncio.get_event_loop_policy().new_event_loop()
    # 缺 url = 参数错误（ValueError），不是权限拒绝。
    with pytest.raises(ValueError):
        loop.run_until_complete(handler({"device_id": "dev_x"}, None))


def test_install_app_handler_forwards_signing_profile(monkeypatch):
    plugin = _fresh_plugin()
    seen: dict = {}

    class _FakeDriver:
        async def call(self, device_id, cmd, args=None, timeout_ms=None):
            seen.update(args)
            return {"job_id": args["job_id"]}

    monkeypatch.setattr(
        "mcp_builtin.device_control.driver.get_driver", lambda: _FakeDriver(),
    )
    monkeypatch.setattr(plugin, "_resolve_device_id", _fake_resolve)

    handler = plugin._wrap_install_app({"properties": {}})
    loop = asyncio.get_event_loop_policy().new_event_loop()
    loop.run_until_complete(
        handler(
            {"url": "https://x/y.ipa", "sha256": "abc", "signing_profile_id": "7", "device_id": "dev_x"},
            None,
        ),
    )
    assert seen["apk_url"] == "https://x/y.ipa"
    assert seen["sha256"] == "abc"
    assert seen["signing_profile_id"] == 7


async def _fake_resolve(token, requested=None):  # noqa: ANN001
    return str(requested or "dev_x")


def test_install_app_handler_forwards_route_and_confirm(monkeypatch):
    """route/confirm 翻译进 cmd_args；默认 auto + confirm=true。"""
    plugin = _fresh_plugin()
    seen: dict = {}

    class _FakeDriver:
        async def call(self, device_id, cmd, args=None, timeout_ms=None):
            seen.update(args)
            return {"job_id": args["job_id"], "route": args["route"], "stage": "started"}

    monkeypatch.setattr(
        "mcp_builtin.device_control.driver.get_driver", lambda: _FakeDriver(),
    )
    monkeypatch.setattr(plugin, "_resolve_device_id", _fake_resolve)

    handler = plugin._wrap_install_app({"properties": {}})
    loop = asyncio.get_event_loop_policy().new_event_loop()
    result = loop.run_until_complete(
        handler({"url": "https://x/y.apk", "route": "installer", "confirm": False, "device_id": "dev_x"}, None),
    )
    assert seen["route"] == "installer"
    assert seen["confirm"] is False
    assert result["route"] == "installer"
    # server job 记录的 route 以 ack 为准
    job = plugin.install_job_snapshot(result["job_id"])
    assert job["route"] == "installer"


def test_install_app_handler_route_defaults(monkeypatch):
    plugin = _fresh_plugin()
    seen: dict = {}

    class _FakeDriver:
        async def call(self, device_id, cmd, args=None, timeout_ms=None):
            seen.update(args)
            return {"job_id": args["job_id"], "route": "adb"}

    monkeypatch.setattr(
        "mcp_builtin.device_control.driver.get_driver", lambda: _FakeDriver(),
    )
    monkeypatch.setattr(plugin, "_resolve_device_id", _fake_resolve)
    handler = plugin._wrap_install_app({"properties": {}})
    loop = asyncio.get_event_loop_policy().new_event_loop()
    result = loop.run_until_complete(handler({"url": "https://x/y.apk", "device_id": "dev_x"}, None))
    assert seen["route"] == "auto"
    assert seen["confirm"] is True
    assert result["route"] == "adb"


def test_install_app_handler_rejects_bad_route(monkeypatch):
    plugin = _fresh_plugin()
    monkeypatch.setattr(plugin, "_resolve_device_id", _fake_resolve)

    class _FakeDriver:
        async def call(self, device_id, cmd, args=None, timeout_ms=None):
            raise AssertionError("非法 route 不应下发命令")

    monkeypatch.setattr(
        "mcp_builtin.device_control.driver.get_driver", lambda: _FakeDriver(),
    )
    handler = plugin._wrap_install_app({"properties": {}})
    loop = asyncio.get_event_loop_policy().new_event_loop()
    with pytest.raises(ValueError):
        loop.run_until_complete(handler({"url": "https://x/y.apk", "route": "nope", "device_id": "dev_x"}, None))


def test_install_job_update_is_monotonic_and_latches():
    """迟到/乱序的低阶段事件不回退；终态 latch；扩展字段透传。"""
    plugin = _fresh_plugin()
    job_id = plugin.install_job_start("dev_x", "auto")
    plugin.install_job_update(job_id, "downloading", 40)
    plugin.install_job_update(job_id, "installing", 85, route="installer", package="com.example")
    # 迟到的 started（ack 竞态）不能把进度打回起点
    plugin.install_job_update(job_id, "started", 0)
    job = plugin.install_job_snapshot(job_id)
    assert job["stage"] == "installing"
    assert job["progress"] == 85
    assert job["route"] == "installer"
    assert job["package"] == "com.example"

    plugin.install_job_update(job_id, "succeeded", 100, evidence="package_added")
    plugin.install_job_update(job_id, "failed", 100, error="late")
    job = plugin.install_job_snapshot(job_id)
    assert job["stage"] == "succeeded"
    assert job["evidence"] == "package_added"


def test_install_tool_schema_exposes_route_and_confirm():
    plugin = _fresh_plugin()
    tools = {name: params for name, _desc, params in plugin._install_uninstall_tools()}
    props = tools["install_app"]["properties"]
    assert props["route"]["enum"] == ["auto", "adb", "installer"]
    assert props["confirm"]["default"] is True


# ── 设备授权域：agent identity 未绑实例 = 空 = 默认全部（2026-11-23 改口径）────

def test_resolve_device_id_agent_without_bind_defaults_to_all_owner_devices(monkeypatch):
    """agent identity token 没绑任何 device（直绑表空）→ 默认 owner 名下全部 enabled
    设备（不选择即全部）；显式绑定才是收窄。"""
    import mcp_runtime.builtin_plugins.device_control_plugin as plugin
    from datetime import datetime, timezone

    async def _resolve_identity(token):
        return 123  # principal 解析成功

    async def _grant_values(principal_id, key):
        return []  # principal 无 device_id param 行

    async def _token_owner(token):
        return "owner-1"

    async def _resolve_token(token):
        return {"kind": "identity", "token": {"target_type": "agent", "target_id": "7"}}

    async def _list_device_binds(agent_id):
        return []  # 直绑表空 → 默认全部

    async def _list_resources(**kwargs):
        return [{"id": 99, "resource_type": "device"}]

    async def _get_resource(rid):
        # _resource_value 已展平：顶层直接是资源字段。
        return {
            "id": int(rid),
            "resource_type": "device",
            "enabled": True,
            "token_hash": "h",
            "device_id": "dev_owner_default",
            "last_seen_at": datetime.now(timezone.utc).isoformat(),
            "device_info": {"adb_connected": True},
        }

    import builtin_tool_store
    import mcp_plugin_store

    monkeypatch.setattr(mcp_plugin_store, "resolve_identity_to_principal", _resolve_identity)
    monkeypatch.setattr(mcp_plugin_store, "get_principal_grant_values", _grant_values)
    monkeypatch.setattr(mcp_plugin_store, "resolve_token_owner_user_id", _token_owner)
    monkeypatch.setattr(mcp_plugin_store, "list_device_binds_for_agent", _list_device_binds)
    monkeypatch.setattr(builtin_tool_store, "resolve_token", _resolve_token)
    monkeypatch.setattr(builtin_tool_store, "list_resources", _list_resources)
    monkeypatch.setattr(builtin_tool_store, "get_resource", _get_resource)

    assert asyncio.run(plugin._resolve_device_id("identity-token", None)) == "dev_owner_default"


def test_resolve_device_id_agent_without_bind_explicit_outside_owner_refused(monkeypatch):
    """空绑定时显式 requested 仍必须落在 owner 设备域内，域外拒绝。"""
    import mcp_runtime.builtin_plugins.device_control_plugin as plugin

    async def _resolve_identity(token):
        return 123

    async def _grant_values(principal_id, key):
        return []

    async def _token_owner(token):
        return "owner-1"

    async def _resolve_token(token):
        return {"kind": "identity", "token": {"target_type": "agent", "target_id": "7"}}

    async def _list_device_binds(agent_id):
        return []

    async def _list_resources(**kwargs):
        return [{"id": 99, "resource_type": "device"}]

    import builtin_tool_store
    import mcp_plugin_store

    monkeypatch.setattr(mcp_plugin_store, "resolve_identity_to_principal", _resolve_identity)
    monkeypatch.setattr(mcp_plugin_store, "get_principal_grant_values", _grant_values)
    monkeypatch.setattr(mcp_plugin_store, "resolve_token_owner_user_id", _token_owner)
    monkeypatch.setattr(mcp_plugin_store, "list_device_binds_for_agent", _list_device_binds)
    monkeypatch.setattr(builtin_tool_store, "resolve_token", _resolve_token)
    monkeypatch.setattr(builtin_tool_store, "list_resources", _list_resources)

    with pytest.raises(PermissionError, match="not owned"):
        asyncio.run(plugin._resolve_device_id("identity-token", "123"))


def test_resolve_device_id_agent_with_bind_scopes_domain(monkeypatch):
    """agent identity 绑了设备：授权域 = 直绑行（requested 必须命中；未指定取首个）。"""
    import mcp_runtime.builtin_plugins.device_control_plugin as plugin

    async def _resolve_identity(token):
        return 123

    async def _grant_values(principal_id, key):
        return []

    async def _resolve_token(token):
        return {"kind": "identity", "token": {"target_type": "agent", "target_id": "7"}}

    async def _list_device_binds(agent_id):
        return [55]

    async def _get_resource(rid):
        if int(rid) == 55:
            # 2026-11-22 起未指定设备时优先在线设备：fake 需带新鲜 last_seen_at
            # 与就绪信号，否则会被判离线（真实设备行总是有 last_seen_at）。
            from datetime import datetime, timezone
            return {"resource_type": "device", "enabled": True,
                    "token_hash": "h", "device_id": "dev_bound",
                    "data": {"name": "dev55", "enabled": True,
                             "last_seen_at": datetime.now(timezone.utc).isoformat(),
                             "device_info": {"adb_connected": True}}}
        return None

    import builtin_tool_store
    import mcp_plugin_store

    monkeypatch.setattr(mcp_plugin_store, "resolve_identity_to_principal", _resolve_identity)
    monkeypatch.setattr(mcp_plugin_store, "get_principal_grant_values", _grant_values)
    monkeypatch.setattr(mcp_plugin_store, "list_device_binds_for_agent", _list_device_binds)
    monkeypatch.setattr(builtin_tool_store, "resolve_token", _resolve_token)
    monkeypatch.setattr(builtin_tool_store, "get_resource", _get_resource)

    # 未指定 requested → 取首个绑定。
    assert asyncio.run(plugin._resolve_device_id("identity-token", None)) == "dev_bound"
    # 域外设备 → 拒绝。
    with pytest.raises(PermissionError, match="not authorized"):
        asyncio.run(plugin._resolve_device_id("identity-token", "other-dev"))


def test_resolve_device_id_non_identity_principal_without_bind_falls_back(monkeypatch):
    """非 agent 身份的 principal（如任务派发未收窄）没绑 param 行 → 仍走 owner
    全量兜底（任务链路的既有语义保持不变）。"""
    import mcp_runtime.builtin_plugins.device_control_plugin as plugin

    async def _resolve_identity(token):
        return 456

    async def _grant_values(principal_id, key):
        return []

    async def _token_owner(token):
        return "owner-1"

    async def _resolve_token(token):
        return None  # 不是 identity token

    async def _list_resources(**kwargs):
        return [{"id": 99, "resource_type": "device"}]

    async def _get_resource(rid):
        from datetime import datetime, timezone
        return {
            "id": int(rid),
            "resource_type": "device", "enabled": True, "token_hash": "h",
            "device_id": "dev_x",
            "last_seen_at": datetime.now(timezone.utc).isoformat(),
            "device_info": {"adb_connected": True},
        }

    import builtin_tool_store
    import mcp_plugin_store

    monkeypatch.setattr(mcp_plugin_store, "resolve_identity_to_principal", _resolve_identity)
    monkeypatch.setattr(mcp_plugin_store, "get_principal_grant_values", _grant_values)
    monkeypatch.setattr(mcp_plugin_store, "resolve_token_owner_user_id", _token_owner)
    monkeypatch.setattr(builtin_tool_store, "resolve_token", _resolve_token)
    monkeypatch.setattr(builtin_tool_store, "list_resources", _list_resources)
    monkeypatch.setattr(builtin_tool_store, "get_resource", _get_resource)

    device_id = asyncio.run(plugin._resolve_device_id("principal-token", None))
    assert device_id == "dev_x"


def test_resolve_device_id_prefers_online_over_first_bind(monkeypatch):
    """未指定设备：优先在线设备，而不是 resource_id 最小的死设备（2026-11-22 修）。"""
    import mcp_runtime.builtin_plugins.device_control_plugin as plugin
    from datetime import datetime, timedelta, timezone

    async def _resolve_identity(token):
        return 123

    async def _grant_values(principal_id, key):
        return []

    async def _resolve_token(token):
        return {"kind": "identity", "token": {"target_type": "agent", "target_id": "7"}}

    async def _list_device_binds(agent_id):
        return [35, 66]  # 35 死设备在前（历史上就是这样）

    stale = (datetime.now(timezone.utc) - timedelta(days=10)).isoformat()
    fresh = datetime.now(timezone.utc).isoformat()

    async def _get_resource(rid):
        if int(rid) == 35:
            return {"resource_type": "device", "enabled": True, "token_hash": "h",
                    "device_id": "dev_dead",
                    "data": {"name": "123手机", "enabled": True, "last_seen_at": stale,
                             "device_info": {"adb_connected": False,
                                             "last_error": "网络错误"}}}
        if int(rid) == 66:
            return {"resource_type": "device", "enabled": True, "token_hash": "h",
                    "device_id": "dev_live",
                    "data": {"name": "模拟器1", "enabled": True, "last_seen_at": fresh,
                             "device_info": {"adb_connected": True}}}
        return None

    import builtin_tool_store
    import mcp_plugin_store

    monkeypatch.setattr(mcp_plugin_store, "resolve_identity_to_principal", _resolve_identity)
    monkeypatch.setattr(mcp_plugin_store, "get_principal_grant_values", _grant_values)
    monkeypatch.setattr(mcp_plugin_store, "list_device_binds_for_agent", _list_device_binds)
    monkeypatch.setattr(builtin_tool_store, "resolve_token", _resolve_token)
    monkeypatch.setattr(builtin_tool_store, "get_resource", _get_resource)

    import asyncio

    device_id = asyncio.run(plugin._resolve_device_id("tok"))
    assert device_id == "dev_live"


def test_resolve_device_id_all_offline_lists_devices(monkeypatch):
    """全离线：报错必须带设备清单（名字+状态），让 agent 一次讲清要人做什么。"""
    import mcp_runtime.builtin_plugins.device_control_plugin as plugin
    from datetime import datetime, timedelta, timezone

    async def _resolve_identity(token):
        return 123

    async def _grant_values(principal_id, key):
        return []

    async def _resolve_token(token):
        return {"kind": "identity", "token": {"target_type": "agent", "target_id": "7"}}

    async def _list_device_binds(agent_id):
        return [35]

    stale = (datetime.now(timezone.utc) - timedelta(days=10)).isoformat()

    async def _get_resource(rid):
        return {"resource_type": "device", "enabled": True, "token_hash": "h",
                "device_id": "dev_dead",
                "data": {"name": "123手机", "enabled": True, "last_seen_at": stale,
                         "device_info": {"adb_connected": False, "last_error": "网络错误"}}}

    import builtin_tool_store
    import mcp_plugin_store

    monkeypatch.setattr(mcp_plugin_store, "resolve_identity_to_principal", _resolve_identity)
    monkeypatch.setattr(mcp_plugin_store, "get_principal_grant_values", _grant_values)
    monkeypatch.setattr(mcp_plugin_store, "list_device_binds_for_agent", _list_device_binds)
    monkeypatch.setattr(builtin_tool_store, "resolve_token", _resolve_token)
    monkeypatch.setattr(builtin_tool_store, "get_resource", _get_resource)

    import asyncio
    import pytest

    with pytest.raises(PermissionError) as ei:
        asyncio.run(plugin._resolve_device_id("tok"))
    msg = str(ei.value)
    assert "123手机" in msg and "离线" in msg
