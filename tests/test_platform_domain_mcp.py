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

def test_catalog_declares_platform_domains():
    from mcp_builtin.catalog import BUILTIN_SERVICE_SPECS

    by_name = {s.name: s for s in BUILTIN_SERVICE_SPECS}
    for name in ("squad", "worktask", "collab", "version", "automation", "kb", "defect", "testing"):
        spec = by_name.get(name)
        assert spec is not None, f"内置服务 {name} 未声明"
        assert spec.persisted, f"{name} 应持久化（mcp_services 行）"
        assert spec.required_param == "", f"{name} 是业务域，不绑设备资源"


def test_register_builtins_projects_all_domains():
    from mcp_runtime.registry import MCPRegistry

    reg = MCPRegistry()
    out = asyncio.run(reg.register_builtins({}))
    for name in ("squad", "worktask", "collab", "version", "automation", "kb", "defect", "testing"):
        plugin = out.get(name)
        assert plugin is not None, f"内置服务 {name} 注册失败"
        assert plugin.tools, f"{name} 没有投影出任何工具"

    # 单域服务：工具名去前缀（squad.list → list）。白名单口径=agent 动词。
    assert {t.name for t in out["squad"].tools} == {"list", "get", "assign_to_squad", "assign_member", "activity"}
    assert {t.name for t in out["worktask"].tools} == {"create", "list", "get", "update", "transition", "dispatch"}
    # 平台版本容器（mc_version，发布切片）是真实活跃域：7 个全是动词，无 UI 杂物。
    # link_doc 是 wiki↔版本切片的桥（需求进 wiki 后靠它关联）。
    # 区别于测试域版本（mc_test_project_version / project.version.*）。
    assert {t.name for t in out["version"].tools} == {
        "list", "get", "collect", "create", "update", "default_for_project", "link_doc",
    }
    assert {t.name for t in out["automation"].tools} == {"list", "get", "run", "run_status", "cancel"}
    # wiki 重做后 kb 只留页级方法（容器 kb.list/get 与目录已退役，见 kb_plugin 白名单）。
    assert {t.name for t in out["kb"].tools} == {
        "search", "doc.list", "doc.get", "doc.create", "doc.update", "doc.enrich",
    }
    # defect（2026-11-05）：+ triage/root_cause/available_actions/history ——
    # 交付小队的缺陷闭环动词（根因门在 service 层把关）。
    assert {t.name for t in out["defect"].tools} == {
        "create", "update", "transition", "list",
        "triage", "root_cause", "available_actions", "history",
    }
    # collab（2026-11-05 新增第八域）：任务评论读写 = 小队派活/汇报主通道。
    assert {t.name for t in out["collab"].tools} == {"comment.add", "comment.list"}

    # testing 已改白名单制（2026-10-30，49 个 agent 动词）：断言与白名单等值，
    # 注册表里任何新增方法都不会自动漏进 MCP 面。
    from mcp_runtime.builtin_plugins.testing_plugin import _ALLOW as TESTING_ALLOW

    assert {t.name for t in out["testing"].tools} == set(TESTING_ALLOW)
    # 2026-11-05：+13 交付小队动词（生成链触发/只读、波次执行、覆盖、疑问、需求）；
    # 人门三方法（testpoint.confirm/case.verdict/case.import）恒不进本面。
    # 2026-11-19 pytest_runner 接入：+7（pytest.save/get/list/validate/collect/
    # verify + run.execute_pytest）；同批 requirement.list/get 随需求迁 wiki 退役
    # （-2）→ 67。device.command 不进本面（走 device_control 双 token）。
    assert len(TESTING_ALLOW) == 67
    assert "env.save" in TESTING_ALLOW
    assert not any(n.startswith("env.var.") for n in TESTING_ALLOW)
    for gate in ("testpoint.confirm", "case.verdict", "case.import"):
        assert gate not in TESTING_ALLOW, f"人门 {gate} 不得进 agent 面"
    # 真机命令走 device_control 服务自己的 token 通道，不进 testing 面
    assert "device.command" not in TESTING_ALLOW
    for n in ("pytest.save", "pytest.validate", "pytest.collect", "run.execute_pytest"):
        assert n in TESTING_ALLOW
    # 平台已自带的域（任务/自动化/项目/知识库）随需求迁 wiki 的轨，除了
    # 交付小队显式放行的 requirement.get/list / testpoint.get/list 只读外都不在
    # 交付小队显式放行的 testpoint.get/list 只读外都不在（requirement.list/get
    # 随需求迁 wiki 已退役，agent 检索入口是 kb.*）。
    for n in TESTING_ALLOW:
        if n.startswith(("requirement.", "testpoint.")):
            assert n in ("testpoint.get", "testpoint.list")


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


# ── 4) caller 注入：只补方法声明为必填的归属键 ──────────────────
# 2026-11-16 TASK-003：盲目注入 user_id/created_by/requester_id 三键 → 撞
# validate_params 的「未知参数」→ 小队队长读不了任务、建不了子任务；同时广告
# 的 schema 仍把 user_id 标 required，agent 侧预检先拦，注入永远到不了。

def test_projected_schema_does_not_require_injected_identity_keys():
    from mcp_runtime.registry import MCPRegistry

    out = asyncio.run(MCPRegistry().register_builtins({}))
    worktask = {t.name: t for t in out["worktask"].tools}

    get_schema = worktask["get"].params
    assert "user_id" not in (get_schema.get("required") or [])
    assert "task_id" in get_schema["required"]       # 真业务必填原样保留
    assert "user_id" in get_schema["properties"]     # 仍可见（服务端会注入）

    create_schema = worktask["create"].params
    assert "user_id" not in (create_schema.get("required") or [])
    assert "title" in create_schema["required"]

    squad = {t.name: t for t in out["squad"].tools}
    assert "requester_id" not in (squad["assign_to_squad"].params.get("required") or [])
    collab = {t.name: t for t in out["collab"].tools}
    assert "user_id" not in (collab["comment.add"].params.get("required") or [])


@pytest.mark.asyncio
async def test_invoke_with_caller_only_fills_required_identity_keys(monkeypatch):
    import testing_platform.surface.methods as methods_mod
    from mcp_runtime.builtin_plugins import platform_service_plugin as psp

    calls: list[tuple[str, dict]] = []

    async def _fake_call(name, args):  # noqa: ANN001
        calls.append((name, dict(args)))
        return {"ok": True}

    monkeypatch.setattr(methods_mod, "call_method", _fake_call)

    class _Store:
        @staticmethod
        async def resolve_token_owner_user_id(_token):  # noqa: ANN001
            return "owner-1"

    monkeypatch.setitem(sys.modules, "mcp_plugin_store", _Store)
    token = psp.current_request_token.set("tok")
    try:
        class _M:
            def __init__(self, name, schema):  # noqa: ANN001
                self.name = name
                self.params_schema = schema

        get_schema = {
            "type": "object",
            "properties": {"user_id": {"type": "string"}, "task_id": {"type": "string"}},
            "required": ["user_id", "task_id"],
        }
        await psp._invoke_with_caller(_M("wt.get", get_schema), {"task_id": "t1"})
        assert calls[-1] == ("wt.get", {"task_id": "t1", "user_id": "owner-1"})

        # 显式传值不被覆盖
        await psp._invoke_with_caller(_M("wt.get", get_schema), {"task_id": "t1", "user_id": "u9"})
        assert calls[-1][1]["user_id"] == "u9"

        # 可选归属键（list 的 created_by 是筛选条件）不代填
        list_schema = {
            "type": "object",
            "properties": {"user_id": {"type": "string"}, "created_by": {"type": "string"}},
            "required": ["user_id"],
        }
        await psp._invoke_with_caller(_M("wt.list", list_schema), {"user_id": "u9", "limit": 5})
        assert calls[-1][1] == {"user_id": "u9", "limit": 5}

        # 未声明的归属键绝不注入（否则 validate_params 报「未知参数」）
        comment_schema = {
            "type": "object",
            "properties": {"user_id": {"type": "string"}, "task_id": {"type": "string"}, "body": {"type": "string"}},
            "required": ["user_id", "task_id", "body"],
        }
        await psp._invoke_with_caller(_M("collab.comment.add", comment_schema), {"task_id": "t1", "body": "hi"})
        assert calls[-1][1] == {"task_id": "t1", "body": "hi", "user_id": "owner-1"}
    finally:
        psp.current_request_token.reset(token)


# ── 4) 插件异常 → 分层 JSON-RPC 错误（2026-11-19 审计） ──────────
#
# 以前网关把插件抛的任何异常都塌成 ``-32000: str(e)``：权限拒绝（PermissionError）
# 与参数错误（ValueError）在客户端看起来一模一样，模型无法区分「改参数重试」和
# 「没权限放弃」；KeyError 还带着 Python 引号。这里锁住分层码与去引号。

def test_plugin_exceptions_map_to_layered_jsonrpc_codes():
    import mcp_runtime.sse_gateway as gw

    cases = [
        (PermissionError("task role design cannot update resolution_note"), -32003, "permission_denied"),
        (KeyError("unknown tool: testing/requirement.list"), -32004, "tool_not_found"),
        (ValueError("finding path must be repository-relative"), -32602, "invalid_params"),
        (TypeError("unexpected keyword argument 'foo'"), -32602, "invalid_params"),
        (RuntimeError("device-control driver not loaded"), -32603, "internal_error"),
    ]
    for exc, expected_code, expected_prefix in cases:
        resp = gw._tool_error_response(1, exc)
        error = resp["error"]
        assert error["code"] == expected_code, (type(exc).__name__, error)
        assert error["message"].startswith(expected_prefix + ": "), (type(exc).__name__, error)
        # KeyError 的 str() 会套引号——必须用 args[0] 去壳。
        assert not error["message"].startswith(("internal_error: '", "permission_denied: '"))


@pytest.mark.asyncio
async def test_tools_call_returns_layered_error_not_raw_32000(monkeypatch):
    """tools/call 里插件抛的异常走分层码，而不是统一 -32000 裸串。"""
    import mcp_runtime.sse_gateway as gw

    async def _allow_all(service_name, principal_id):
        return None

    async def _no_auth(service_name, token):
        return None

    class _Plugin:
        def find(self, name):
            return None

    class _Registry:
        def get(self, service_name):
            return _Plugin()

        async def call_tool(self, service_name, tool_name, arguments):
            raise PermissionError("device x is not authorized for this token")

    monkeypatch.setattr(gw, "_tool_grant_allowed", _allow_all)
    monkeypatch.setattr(gw, "_check_service_auth", _no_auth)
    monkeypatch.setattr(gw, "registry", _Registry())

    resp = await gw._handle_rpc(
        "device-control",
        {"jsonrpc": "2.0", "id": 7, "method": "tools/call",
         "params": {"name": "tap", "arguments": {}}},
        "",
    )
    assert resp["error"]["code"] == -32003
    assert resp["error"]["message"].startswith("permission_denied: ")
    assert "is not authorized" in resp["error"]["message"]
