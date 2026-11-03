"""平台七域 MCP 服务 + 方法级读写授权 + 一级工具提升的行为测试。

覆盖 2026-10「统一服务 MCP」三件事：

1. 七域内置服务注册（mcp_builtin.catalog → registry.register_builtins）：
   squad/worktask/version/automation/kb/defect/testing 各自投影成 MCP 工具。
2. 方法级读写授权（sse_gateway 的授权谓词 + tools/call 拦截）：
   read 随服务放行；write/execute 需 ``tool`` 或 ``tool_kind`` grant。
3. agent 侧一级工具提升（GenericAgent._promote_domain_tools）：
   绑定的域方法注册成 ``<service>_<tool>`` 一级工具，schema 合法。

不依赖 PG：授权谓词用 monkeypatch 的 grants；注册表用真实测试域方法面（import 期注册）。
"""
import asyncio
import os
import sys

import pytest

_proj = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _proj not in sys.path:
    sys.path.insert(0, _proj)
_server = os.path.join(_proj, "server")
if _server not in sys.path:
    sys.path.insert(0, _server)

# ── 1) 七域服务注册 ──────────────────────────────────────────────

def test_catalog_declares_seven_platform_domains():
    from mcp_builtin.catalog import BUILTIN_SERVICE_SPECS

    by_name = {s.name: s for s in BUILTIN_SERVICE_SPECS}
    for name in ("squad", "worktask", "version", "automation", "kb", "defect", "testing"):
        spec = by_name.get(name)
        assert spec is not None, f"内置服务 {name} 未声明"
        assert spec.persisted, f"{name} 应持久化（mcp_services 行）"
        assert spec.required_param == "", f"{name} 是业务域，不绑设备资源"


def test_register_builtins_projects_all_seven_domains():
    from mcp_runtime.registry import MCPRegistry

    reg = MCPRegistry()
    out = asyncio.run(reg.register_builtins({}))
    for name in ("squad", "worktask", "version", "automation", "kb", "defect", "testing"):
        plugin = out.get(name)
        assert plugin is not None, f"内置服务 {name} 注册失败"
        assert plugin.tools, f"{name} 没有投影出任何工具"

    # 单域服务：工具名去前缀（squad.list → list）。白名单口径=agent 动词。
    assert {t.name for t in out["squad"].tools} == {"list", "get", "assign_to_squad", "assign_member"}
    assert {t.name for t in out["worktask"].tools} == {"create", "list", "get", "update", "transition", "dispatch"}
    # 平台版本容器（mc_version，发布切片）是真实活跃域：7 个全是动词，无 UI 杂物。
    # link_doc 是 wiki↔版本切片的桥（需求进 wiki 后靠它关联）。
    # 区别于测试域版本（mc_test_project_version / project.version.*）。
    assert {t.name for t in out["version"].tools} == {
        "list", "get", "collect", "create", "update", "default_for_project", "link_doc",
    }
    assert {t.name for t in out["automation"].tools} == {"list", "get", "run", "run_status", "cancel"}
    # wiki 重做后 kb 只留页级方法（容器 kb.list/get 与目录已退役，见 kb_plugin 白名单）。
    assert {t.name for t in out["kb"].tools} == {"search", "doc.get", "doc.create", "doc.update", "doc.enrich"}
    assert {t.name for t in out["defect"].tools} == {"create", "update", "transition", "list"}

    # testing 已改白名单制（2026-10-30，49 个 agent 动词）：断言与白名单等值，
    # 注册表里任何新增方法都不会自动漏进 MCP 面。
    from mcp_runtime.builtin_plugins.testing_plugin import _ALLOW as TESTING_ALLOW

    assert {t.name for t in out["testing"].tools} == set(TESTING_ALLOW)
    assert len(TESTING_ALLOW) == 49
    # env 合并：一次写全的 env.save 在，来回调的 env.var.* 四个都不在
    assert "env.save" in TESTING_ALLOW
    assert not any(n.startswith("env.var.") for n in TESTING_ALLOW)
    # 平台已自带的域（任务/自动化/项目/知识库）与随需求迁 wiki 的轨都不在
    assert not any(
        n.startswith(("squad.", "worktask.", "version.", "automation.", "kb.",
                      "bug.", "project.", "workflow.", "task.", "strategy.",
                      "requirement.", "testpoint.", "transport.", "knowledge."))
        for n in TESTING_ALLOW
    )


def test_tool_kind_survives_projection():
    from mcp_runtime.registry import MCPRegistry

    reg = MCPRegistry()
    out = asyncio.run(reg.register_builtins({}))
    squad = {t.name: t for t in out["squad"].tools}
    assert squad["list"].kind == "read"
    assert squad["assign_to_squad"].kind == "execute"


# ── 2) 方法级读写授权 ────────────────────────────────────────────

def _mk_tooldef(name, kind):
    from mcp_runtime.plugin_loader import ToolDef

    async def _h(args, ctx):  # noqa: ANN001
        return {"ok": True}

    return ToolDef(name=name, description="", params={"type": "object", "properties": {}}, handler=_h, kind=kind)


@pytest.mark.asyncio
async def test_read_flows_with_service_grant_write_needs_tool_grant(monkeypatch):
    """read 随服务放行；write/execute 无授权 → False；tool/tool_kind 命中 → True。"""
    import mcp_plugin_store
    import mcp_runtime.sse_gateway as gw

    async def _fake_grants(principal_id):
        return {
            mcp_plugin_store.GRANT_TOOL_KEY: {"squad:assign_member"},
            mcp_plugin_store.GRANT_TOOL_KIND_KEY: {"defect:write"},
        }

    monkeypatch.setattr(mcp_plugin_store, "get_principal_tool_grants", _fake_grants)
    allowed = await gw._tool_grant_allowed("squad", 7)
    assert allowed is not None
    assert allowed("list", "read") is True           # read 随服务
    assert allowed("assign_member", "write") is True  # 单方法 tool 行
    assert allowed("update", "write") is False        # 未授权的 write
    assert allowed("assign_to_squad", "execute") is False

    allowed_defect = await gw._tool_grant_allowed("defect", 7)
    assert allowed_defect("create", "write") is True      # tool_kind=<svc>:write 命中
    assert allowed_defect("triage", "execute") is False   # tool_kind 只覆盖它声明的类


@pytest.mark.asyncio
async def test_no_principal_means_no_filter(monkeypatch):
    """resource token / editor user token 等无 principal 的路径：不过滤（None）。"""
    import mcp_runtime.sse_gateway as gw

    assert await gw._tool_grant_allowed("squad", None) is None


@pytest.mark.asyncio
async def test_tools_list_filtered_by_grants(monkeypatch):
    """tools/list 按授权收窄：无 tool_kind 时 write 工具不下发。"""
    import mcp_plugin_store
    import mcp_runtime.sse_gateway as gw

    class _P:
        def __init__(self, tools):
            self.tools = tools

    plugin = _P([
        _mk_tooldef("list", "read"),
        _mk_tooldef("create", "write"),
    ])

    import mcp_runtime.registry as registry_mod
    monkeypatch.setattr(registry_mod.registry, "get", lambda name: plugin)

    async def _no_grants(_pid):
        return {mcp_plugin_store.GRANT_TOOL_KEY: set(), mcp_plugin_store.GRANT_TOOL_KIND_KEY: set()}

    monkeypatch.setattr(mcp_plugin_store, "get_principal_tool_grants", _no_grants)

    # pid=None → 不过滤（resource/editor token 路径）
    unfiltered = gw._tools_for_service("squad", None)
    assert {t["name"] for t in unfiltered} == {"list", "create"}

    # principal 有 service grant 但无方法授权 → 只见 read
    allowed = await gw._tool_grant_allowed("squad", 7)
    filtered = gw._tools_for_service("squad", allowed)
    assert {t["name"] for t in filtered} == {"list"}


# ── 3) agent 侧一级工具提升 ──────────────────────────────────────

def _fake_manager_with_call_tool(capture):
    class _M:
        async def call_tool(self, namespaced, arguments):
            capture.append((namespaced, arguments))
            return {"status": "ok", "content": [{"type": "text", "text": "done"}]}

    return _M()


def test_promote_domain_tools_registers_first_class():
    from agent_service_v2.agent_main import GenericAgent
    from agent_service_v2.tools import ToolRegistry

    registry = ToolRegistry.__new__(ToolRegistry)
    # 最小化构造：直接借 _register_phase1 之外的状态（register 需要 tools/_schemas dict）
    registry.tools = {}
    registry._schemas = {}
    registry.current_tool_num = 1
    entry = {
        "service": "squad",
        "method_names": ["list", "create"],
        "methods": [
            {"name": "list", "description": "列出小队", "input_schema": {"type": "object", "properties": {"project_id": {"type": "string"}}}},
            {"name": "create", "description": "新建小队", "input_schema": {"type": "object", "properties": {}}},
        ],
        "browser": False,
        "first_class": True,
    }
    agent = object.__new__(GenericAgent)
    capture: list = []
    n = agent._promote_domain_tools(registry, _fake_manager_with_call_tool(capture), [entry])
    assert n == 2
    assert "squad_list" in registry.tools and "squad_create" in registry.tools
    schema = registry._schemas["squad_list"]
    assert schema["function"]["name"] == "squad_list"
    assert schema["function"]["parameters"]["properties"] == {"project_id": {"type": "string"}}
    assert "squad/list" in schema["function"]["description"]  # MCP 路径注记


    # handler 走 manager.call_tool 的 namespaced 路由，并把单文本 content 解成 str
    import asyncio as _aio
    out = _aio.run(registry.tools["squad_list"]({"project_id": "p1"}))
    assert out == "done"
    assert capture == [("squad__list", {"project_id": "p1"})]


def test_promote_skips_browser_and_non_domain_services():
    from agent_service_v2.agent_main import GenericAgent
    from agent_service_v2.tools import ToolRegistry

    registry = ToolRegistry.__new__(ToolRegistry)
    registry.tools = {}
    registry._schemas = {}
    entries = [
        {"service": "cdp-bridge", "methods": [{"name": "browser_scan", "description": "", "input_schema": {}}], "browser": True, "first_class": False},
        {"service": "mail", "methods": [{"name": "mail_list", "description": "", "input_schema": {}}], "browser": False, "first_class": False},
    ]
    agent = object.__new__(GenericAgent)
    n = agent._promote_domain_tools(registry, _fake_manager_with_call_tool([]), entries)
    assert n == 0
    assert registry.tools == {}
