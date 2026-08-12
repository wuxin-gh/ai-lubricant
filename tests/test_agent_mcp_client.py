"""MCP 客户端桥接单测：resolve_effective_services / _ensure_tools 注册 / 进程内网关调用。

MCP Runtime 已合并进主程序：agent 直调 sse_gateway._handle_rpc（同进程、同 registry
单例），不再绕 127.0.0.1:8003 回环。list_services、get_service_auth、_handle_rpc 都用
monkeypatch 替身。
"""
import json
import os
import sys

from unittest.mock import AsyncMock

import pytest

_proj = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _proj not in sys.path:
    sys.path.insert(0, _proj)

from agent.config import AgentConfig
from agent.mcp_client import MCPManager, resolve_effective_services  # noqa: E402
from agent.tools import ToolContext, ToolRegistry  # noqa: E402
import mcp_plugin_store as mps  # noqa: E402


# ── resolve_effective_services ────────────────────────────────────────────────

def _svc(name: str, *, builtin: bool = False, enabled: bool = True, kind: str | None = None,
         auth_enabled: bool = False, tools_cache=None, svc_id: int | None = None) -> dict:
    return {
        "id": svc_id if svc_id is not None else hash(name) & 0xFFFF,
        "name": name,
        "builtin": builtin,
        "kind": kind,
        "enabled": enabled,
        "auth_enabled": auth_enabled,
        "tools_cache": tools_cache if tools_cache is not None else [
            {"name": f"{name}_tool", "description": f"{name} tool", "input_schema": {}, "service_name": name},
        ],
    }


@pytest.mark.asyncio
async def test_resolve_builtin_default_on_even_without_agent_entry(monkeypatch):
    """无 agent_mcp_servers 时，内置服务默认全挂上（自动生效）。"""
    monkeypatch.setattr(mps, "list_services", lambda: _coro([
        _svc("cdp-bridge", builtin=True),
        _svc("custom-a", builtin=False),
    ]))
    services = await resolve_effective_services(None)
    assert [s["name"] for s in services] == ["cdp-bridge"]


@pytest.mark.asyncio
async def test_marketplace_builtin_requires_explicit_selection(monkeypatch):
    monkeypatch.setattr("mcp_plugin_store.list_services", AsyncMock(return_value=[
        _svc("cdp-bridge", builtin=True, svc_id=1),
        _svc("marketplace-status", builtin=True, svc_id=2),
    ]))

    default_services = await resolve_effective_services(None)
    assert [service["name"] for service in default_services] == ["cdp-bridge"]

    selected_services = await resolve_effective_services([
        {"service_id": 2, "enabled": True},
    ])
    assert [service["name"] for service in selected_services] == ["cdp-bridge", "marketplace-status"]


@pytest.mark.asyncio
async def test_marketplace_mcp_exposes_management_tools_only(monkeypatch):
    from mcp_runtime.builtin_plugins import marketplace_plugin
    from mcp_runtime.plugin_loader import PluginRegistrar

    registrar = PluginRegistrar("marketplace-status")
    marketplace_plugin.register(registrar)
    names = {tool.name for tool in registrar.tools}
    assert "marketplace_inspect_repository" not in names
    assert names == {
        "marketplace_get_status", "marketplace_list_items", "marketplace_get_item",
        "marketplace_validate_manifest", "marketplace_upsert_item",
        "marketplace_import_items", "marketplace_hide_item", "marketplace_delete_item",
    }


@pytest.mark.asyncio
async def test_resolve_builtin_explicit_disabled_is_skipped(monkeypatch):
    """agent 显式 enabled=False 的内置项被排除；其它内置仍默认挂。"""
    monkeypatch.setattr(mps, "list_services", lambda: _coro([
        _svc("cdp-bridge", builtin=True),
        _svc("another-builtin", builtin=True),
    ]))
    services = await resolve_effective_services([
        {"name": "cdp-bridge", "builtin": True, "enabled": False},
    ])
    assert [s["name"] for s in services] == ["another-builtin"]


@pytest.mark.asyncio
async def test_resolve_non_builtin_only_when_explicitly_selected(monkeypatch):
    """非内置服务必须 agent 显式勾选且服务 enabled 才入选。"""
    monkeypatch.setattr(mps, "list_services", lambda: _coro([
        _svc("cdp-bridge", builtin=True),
        _svc("custom-a", builtin=False),
        _svc("custom-b", builtin=False),
        _svc("custom-disabled", builtin=False, enabled=False),
    ]))
    services = await resolve_effective_services([
        {"name": "custom-a"},
        {"name": "custom-b", "enabled": True},
        {"name": "custom-disabled", "enabled": True},  # 勾了但服务本身 disabled
    ])
    names = [s["name"] for s in services]
    assert "cdp-bridge" in names  # 内置默认
    assert "custom-a" in names
    assert "custom-b" in names
    assert "custom-disabled" not in names  # 服务端 disabled 即过滤


@pytest.mark.asyncio
async def test_resolve_kind_builtin_treated_as_builtin(monkeypatch):
    """kind==='builtin' 也算内置（兼容 builtin 字段缺失的服务）。"""
    monkeypatch.setattr(mps, "list_services", lambda: _coro([
        _svc("bridge2", kind="builtin"),
    ]))
    services = await resolve_effective_services(None)
    assert [s["name"] for s in services] == ["bridge2"]


@pytest.mark.asyncio
async def test_resolve_list_services_failure_returns_empty(monkeypatch):
    """DB 不可用时退化为空集，不抛异常。"""
    async def boom():
        raise RuntimeError("db down")
    monkeypatch.setattr(mps, "list_services", boom)
    assert await resolve_effective_services(None) == []


# ── _ensure_tools 注册 MCP 代理工具 ───────────────────────────────────────────

@pytest.mark.asyncio
async def test_ensure_tools_attaches_mcp_proxy_tools_with_namespaced_name(monkeypatch, tmp_path):
    """给定内置服务 + tools_cache，_ensure_tools 应注册 service__tool 命名的代理工具到 schema。"""
    from agent.agent_main import GenericAgent

    monkeypatch.setattr(mps, "list_services", lambda: _coro([
        _svc("cdp-bridge", builtin=True, svc_id=1, tools_cache=[
            {"name": "browser_get_tabs", "description": "list tabs", "input_schema": {"type": "object"}, "service_name": "cdp-bridge"},
        ]),
    ]))
    monkeypatch.setattr(mps, "get_service_auth",
                       lambda sid: _coro({"auth_enabled": False, "allowed_tokens": set()}))

    config = AgentConfig(
        workspace_root=str(tmp_path / "ws"),
        allowed_roots=[str(tmp_path / "ws"), str(tmp_path / "tmp")],
    )
    agent = GenericAgent(config)
    tools = await agent._ensure_tools()
    schema = tools.get_schema()
    names = {entry["function"]["name"] for entry in schema}
    assert "cdp-bridge__browser_get_tabs" in names
    # MCP 挂载幂等：重复 _ensure_tools 不应重复注册同名工具。
    await agent._ensure_tools()
    assert len(tools.get_schema()) == len(schema)


@pytest.mark.asyncio
async def test_ensure_tools_injects_per_agent_config_into_tool_description(monkeypatch, tmp_path):
    """mcp_servers 条目带 config 时，注册出的工具 schema.description 应含「Agent 配置」+ 配置 JSON。"""
    from agent.agent_main import GenericAgent

    monkeypatch.setattr(mps, "list_services", lambda: _coro([
        _svc("cdp-bridge", builtin=True, svc_id=1, tools_cache=[
            {"name": "browser_scan", "description": "scan page", "input_schema": {"type": "object"}, "service_name": "cdp-bridge"},
        ]),
    ]))
    monkeypatch.setattr(mps, "get_service_auth",
                       lambda sid: _coro({"auth_enabled": False, "allowed_tokens": set()}))

    config = AgentConfig(
        workspace_root=str(tmp_path / "ws"),
        allowed_roots=[str(tmp_path / "ws"), str(tmp_path / "tmp")],
        mcp_servers=[{"name": "cdp-bridge", "builtin": True, "enabled": True,
                      "config": {"note": "只看 github", "default_tab_strategy": "first"}}],
    )
    agent = GenericAgent(config)
    tools = await agent._ensure_tools()
    entry = next(e for e in tools.get_schema() if e["function"]["name"] == "cdp-bridge__browser_scan")
    desc = entry["function"]["description"]
    assert "scan page" in desc
    assert "Agent 配置" in desc
    assert "只看 github" in desc
    assert "first" in desc


@pytest.mark.asyncio
async def test_ensure_tools_no_config_leaves_description_unchanged(monkeypatch, tmp_path):
    """老数据（mcp_servers 条目无 config）→ 工具描述不被改动，照常注册。"""
    from agent.agent_main import GenericAgent

    monkeypatch.setattr(mps, "list_services", lambda: _coro([
        _svc("cdp-bridge", builtin=True, svc_id=1, tools_cache=[
            {"name": "browser_scan", "description": "scan page", "input_schema": {"type": "object"}, "service_name": "cdp-bridge"},
        ]),
    ]))
    monkeypatch.setattr(mps, "get_service_auth",
                       lambda sid: _coro({"auth_enabled": False, "allowed_tokens": set()}))

    config = AgentConfig(
        workspace_root=str(tmp_path / "ws"),
        allowed_roots=[str(tmp_path / "ws"), str(tmp_path / "tmp")],
        mcp_servers=[{"name": "cdp-bridge", "builtin": True, "enabled": True}],
    )
    agent = GenericAgent(config)
    tools = await agent._ensure_tools()
    entry = next(e for e in tools.get_schema() if e["function"]["name"] == "cdp-bridge__browser_scan")
    assert entry["function"]["description"] == "scan page"
    assert "Agent 配置" not in entry["function"]["description"]


@pytest.mark.asyncio
async def test_agent_config_schema_aggregates_manifest_and_agent_scoped_config_json(monkeypatch):
    """_agent_config_schema 只聚合显式 Agent 侧字段，且按 manifest > config_json 去重。"""
    import mcp.api as mcp_api

    service = {
        "name": "cdp-bridge",
        "env_template": {
            "shared": "from_env",
            "env_only": 1,
        },
    }
    version = {
        "config_json": {
            "config_schema": [
                {"key": "shared", "label": "shared from config", "default": "from_cfg", "description": "cfg desc", "scope": "agent"},
                {"key": "cfg_only", "default": True, "scope": "agent"},
                {"key": "runtime_only", "default": "secret", "scope": "runtime"},
            ]
        }
    }
    monkeypatch.setattr(mcp_api, "_manifest_for_service", lambda _svc: {
        "agent_config": {
            "fields": [
                {"key": "shared", "label": "shared from manifest", "type": "string", "default": "from_manifest", "description": "manifest desc", "required": True, "enum": ["a", "b"], "secret": False},
                {"key": "manifest_only", "default": "x", "description": "manifest only", "secret": True},
            ]
        }
    })
    schema = mcp_api._agent_config_schema(service, version)
    assert schema["service_name"] == "cdp-bridge"
    fields = {item["key"]: item for item in schema["fields"]}
    assert list(fields) == ["shared", "manifest_only", "cfg_only"]
    assert fields["shared"]["source"] == "manifest"
    assert fields["shared"]["label"] == "shared from manifest"
    assert fields["shared"]["default"] == "from_manifest"
    assert fields["shared"]["required"] is True
    assert fields["manifest_only"]["source"] == "manifest"
    assert fields["manifest_only"]["secret"] is True
    assert fields["cfg_only"]["source"] == "config_json"
    assert fields["cfg_only"]["type"] == "boolean"
    assert "env_only" not in fields
    assert "runtime_only" not in fields


# ── MCPManager.call_tool 返回 ToolResult 形状 ──────────────────────────────────

@pytest.mark.asyncio
async def test_call_tool_returns_ok_toolresult_on_success(monkeypatch):
    """call_tool 成功时返回 {"status":"ok","content":[...]}；失败转 error ToolResult。"""
    mgr = MCPManager()

    async def fake_sse_call(self, service, tool, args):
        return [{"type": "text", "text": "executed"}]
    monkeypatch.setattr(MCPManager, "_sse_call", fake_sse_call)

    result = await mgr.call_tool("cdp-bridge__browser_get_tabs", {})
    assert result["status"] == "ok"
    assert result["service"] == "cdp-bridge"
    assert result["tool"] == "browser_get_tabs"
    assert result["content"] == [{"type": "text", "text": "executed"}]


@pytest.mark.asyncio
async def test_call_tool_missing_service_prefix_returns_error_toolresult():
    mgr = MCPManager()
    result = await mgr.call_tool("no_prefix_tool", {})
    assert result["status"] == "error"
    assert "缺少服务前缀" in result["msg"]


@pytest.mark.asyncio
async def test_call_tool_sse_failure_returns_error_toolresult(monkeypatch):
    mgr = MCPManager()
    from agent.mcp_client import MCPConnectionError

    async def boom(self, service, tool, args):
        raise MCPConnectionError("gateway 503")
    monkeypatch.setattr(MCPManager, "_sse_call", boom)

    result = await mgr.call_tool("cdp-bridge__oops", {})
    assert result["status"] == "error"
    assert "gateway 503" in result["msg"]


# ── 进程内网关路由：不再绕 8003，直调 _handle_rpc ──────────────────────────────

@pytest.mark.asyncio
async def test_call_tool_routes_through_in_process_gateway(monkeypatch):
    """call_tool 走进程内 _handle_rpc，透传 service/method/params/token，整形出 content。"""
    import mcp_runtime.sse_gateway as gw

    seen = {}

    async def fake_handle_rpc(service_name, payload, token):
        seen.update(service=service_name, payload=payload, token=token)
        return {"jsonrpc": "2.0", "id": payload["id"],
                "result": {"content": [{"type": "text", "text": "ran"}]}}
    monkeypatch.setattr(gw, "_handle_rpc", fake_handle_rpc)

    mgr = MCPManager(service_tokens={"cdp-bridge": "tok-abc"})
    result = await mgr.call_tool("cdp-bridge__browser_get_tabs", {"url": "x"})

    assert result["status"] == "ok"
    assert result["content"] == [{"type": "text", "text": "ran"}]
    assert seen["service"] == "cdp-bridge"
    assert seen["token"] == "tok-abc"  # 服务 token 透传给网关做鉴权 + ContextVar 注入
    assert seen["payload"]["method"] == "tools/call"
    assert seen["payload"]["params"] == {"name": "browser_get_tabs", "arguments": {"url": "x"}}


@pytest.mark.asyncio
async def test_gateway_rpc_maps_jsonrpc_error_to_connection_error(monkeypatch):
    """网关返回 JSON-RPC error（如鉴权失败）→ _gateway_rpc 抛 MCPConnectionError。"""
    import mcp_runtime.sse_gateway as gw
    from agent.mcp_client import MCPConnectionError

    async def fake_handle_rpc(service_name, payload, token):
        return {"jsonrpc": "2.0", "id": payload["id"],
                "error": {"code": -32000, "message": "token 未被授权访问该 MCP 服务"}}
    monkeypatch.setattr(gw, "_handle_rpc", fake_handle_rpc)

    mgr = MCPManager()
    with pytest.raises(MCPConnectionError, match="未被授权"):
        await mgr._gateway_rpc("cdp-bridge", "tools/list", {}, "")


@pytest.mark.asyncio
async def test_collect_service_tokens_uses_bound_mcp_user_for_all_services(monkeypatch, tmp_path):
    """绑定 mcp_user_id 的 agent 对**所有**开启鉴权的服务固定用该用户 token（前提是已获授权）。"""
    from agent.agent_main import GenericAgent

    monkeypatch.setattr(mps, "get_mcp_user", lambda uid, mask_token=True: _coro({
        "id": uid,
        "enabled": True,
        "token": "mcpu_bound",
    }))
    # 绑定用户 token 已在两个服务的 allowed_tokens 内 → 两个服务都固定用它。
    monkeypatch.setattr(mps, "get_service_auth", lambda sid: _coro({
        "auth_enabled": True,
        "allowed_tokens": {"mcpu_bound", "mcpu_other"},
    }))

    agent = GenericAgent(AgentConfig(
        workspace_root=str(tmp_path / "ws"),
        allowed_roots=[str(tmp_path / "ws"), str(tmp_path / "tmp")],
        mcp_user_id=7,
    ))
    tokens = await agent._collect_service_tokens([
        _svc("cdp-bridge", builtin=True, auth_enabled=True, svc_id=1),
        _svc("custom", auth_enabled=True, svc_id=2),
    ])

    assert tokens["cdp-bridge"] == "mcpu_bound"
    assert tokens["custom"] == "mcpu_bound"


@pytest.mark.asyncio
async def test_collect_service_tokens_skips_service_when_bound_user_unauthorized(monkeypatch, tmp_path):
    """绑定用户 token 不在服务 allowed_tokens 内 → 不任取，跳过该服务（避免跨用户串台）。"""
    from agent.agent_main import GenericAgent

    monkeypatch.setattr(mps, "get_mcp_user", lambda uid, mask_token=True: _coro({
        "id": uid,
        "enabled": True,
        "token": "mcpu_bound",
    }))
    monkeypatch.setattr(mps, "get_service_auth", lambda sid: _coro({
        "auth_enabled": True,
        "allowed_tokens": {"mcpu_other"},
    }))

    agent = GenericAgent(AgentConfig(
        workspace_root=str(tmp_path / "ws"),
        allowed_roots=[str(tmp_path / "ws"), str(tmp_path / "tmp")],
        mcp_user_id=7,
    ))
    tokens = await agent._collect_service_tokens([
        _svc("custom", auth_enabled=True, svc_id=2),
    ])

    assert "custom" not in tokens


@pytest.mark.asyncio
async def test_collect_service_tokens_never_falls_back_for_unbound_cdp(monkeypatch, tmp_path):
    """未绑定 MCP 用户时 cdp-bridge 禁止任取授权 token，避免跨用户串台。"""
    from agent.agent_main import GenericAgent

    monkeypatch.setattr(mps, "get_service_auth", lambda sid: _coro({
        "auth_enabled": True,
        "allowed_tokens": {"mcpu_allowed"},
    }))

    agent = GenericAgent(AgentConfig(
        workspace_root=str(tmp_path / "ws"),
        allowed_roots=[str(tmp_path / "ws"), str(tmp_path / "tmp")],
    ))
    tokens = await agent._collect_service_tokens([
        _svc("cdp-bridge", builtin=True, auth_enabled=True, svc_id=1),
    ])

    assert "cdp-bridge" not in tokens


# ── helpers ────────────────────────────────────────────────────────────────────

async def _coro(value):
    return value
