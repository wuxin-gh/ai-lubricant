"""平台管理域 MCP 方法面测试（node/agent/provider/model/proxy/resource + squad CRUD 扩面）。

锁定三件事，防止回归：
1. 方法注册进统一能力面注册表（``default_method_registry``），kind 标注正确
   （write/execute 需要显式授权，read 随服务授权放行）。
2. 每个域的投影插件只暴露白名单方法、不泄漏域外工具；工具描述/参数齐全。
3. catalog 声明与投影插件一一对应，且服务名进入 agent 侧一级工具提升清单。
"""
from __future__ import annotations

import os
import sys

import pytest

_proj = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _proj not in sys.path:
    sys.path.insert(0, _proj)
_server = os.path.join(_proj, "server")
if _server not in sys.path:
    sys.path.insert(0, _server)

# 触发全部方法注册（import 即注册）
import testing_platform.surface  # noqa: F401,E402
from testing_platform.surface import default_method_registry  # noqa: E402

from mcp_runtime.plugin_loader import PluginRegistrar  # noqa: E402
from mcp_runtime.builtin_plugins import (  # noqa: E402
    agent_plugin,
    model_plugin,
    node_plugin,
    provider_plugin,
    proxy_plugin,
    resource_plugin,
    squad_plugin,
)

DOMAINS = {
    "node": node_plugin,
    "agent": agent_plugin,
    "provider": provider_plugin,
    "model": model_plugin,
    "proxy": proxy_plugin,
    "resource": resource_plugin,
}

EXPECTED = {
    "node": {
        "node.list", "node.get", "node.list_terminals", "node.shell_approval_catalog",
        "node.shell_approval", "node.onboard", "node.approve", "node.delete",
        "node.upgrade", "node.upgrade_status", "node.editor_install",
        "node.editor_install_status", "node.exec", "node.shell_approval_set",
        "node.shell_approval_clear",
    },
    "agent": {
        "agent.list", "agent.get", "agent.create", "agent.update",
        "agent.delete", "agent.toggle",
    },
    "provider": {
        "provider.list", "provider.get", "provider.models", "provider.create",
        "provider.update", "provider.delete", "provider.refresh_models",
    },
    "model": {
        "model.metadata_list", "model.metadata_get",
        "model.metadata_upsert", "model.metadata_delete",
    },
    "proxy": {"proxy.list", "proxy.upsert", "proxy.delete"},
    "resource": {
        "resource.search", "resource.get", "resource.list", "resource.install",
        "resource.publish", "resource.unpublish", "resource.delete",
    },
}

EXECUTE_METHODS = {"node.exec", "node.upgrade", "node.editor_install"}
WRITE_METHODS = {
    "node.onboard", "node.approve", "node.delete", "node.shell_approval_set",
    "node.shell_approval_clear",
    "agent.create", "agent.update", "agent.delete", "agent.toggle",
    "provider.create", "provider.update", "provider.delete", "provider.refresh_models",
    "model.metadata_upsert", "model.metadata_delete",
    "proxy.upsert", "proxy.delete",
    "resource.install", "resource.publish", "resource.unpublish", "resource.delete",
}


def test_all_expected_methods_registered():
    registry = default_method_registry()
    names = {m.name for m in registry.all()}
    for domain, expected in EXPECTED.items():
        missing = expected - names
        assert not missing, f"{domain} 缺少方法: {sorted(missing)}"


def test_method_kinds_are_correct():
    registry = default_method_registry()
    for name in EXECUTE_METHODS:
        assert registry.get(name).kind == "execute", name
    for name in WRITE_METHODS:
        assert registry.get(name).kind == "write", name
    # 读类抽查
    for name in ("node.list", "agent.get", "provider.list", "model.metadata_list",
                 "proxy.list", "resource.search"):
        assert registry.get(name).kind == "read", name


@pytest.mark.parametrize("service,module", sorted(DOMAINS.items()))
def test_plugin_projects_only_whitelisted_methods(service: str, module):
    reg = PluginRegistrar(service)
    module.register(reg)
    expected = EXPECTED[service]
    assert len(reg.tools) == len(expected), (service, len(reg.tools), len(expected))
    # 投影层工具名去前缀；逐一对回方法全名
    projected = {f"{service}.{t.name}" for t in reg.tools}
    assert projected == expected, (service, projected ^ expected)
    for tool in reg.tools:
        assert tool.description, f"{service}/{tool.name} 缺描述"
        assert isinstance(tool.params, dict), f"{service}/{tool.name} 缺参数 schema"
        assert tool.kind in ("read", "write", "execute")


def test_catalog_declares_all_new_services():
    from mcp_builtin.catalog import BUILTIN_SERVICE_SPECS

    by_name = {s.name: s for s in BUILTIN_SERVICE_SPECS}
    for service in DOMAINS:
        spec = by_name.get(service)
        assert spec is not None, f"catalog 缺少服务 {service}"
        assert spec.persisted, f"{service} 应为持久化内置服务"
        assert spec.adapter_module.endswith(f"{service}_plugin"), spec.adapter_module


def test_first_class_promotion_includes_new_services():
    from agent.agent_main import _PLATFORM_DOMAIN_SERVICES

    for service in DOMAINS:
        assert service in _PLATFORM_DOMAIN_SERVICES, service


def test_squad_crud_whitelisted():
    reg = PluginRegistrar("squad")
    squad_plugin.register(reg)
    names = {f"squad.{t.name}" for t in reg.tools}
    for name in ("squad.create", "squad.update", "squad.add_member", "squad.remove_member"):
        assert name in names, name


@pytest.mark.asyncio
async def test_identity_gate_rejects_anonymous_token():
    """无 token（HTTP 直调）→ (None, False)：管理动作一律被拒，不静默匿名放行。"""
    from mcp_runtime.plugin_loader import current_request_token
    from user_platform.mcp_identity import resolve_caller

    tok = current_request_token.set("")
    try:
        user, is_admin = await resolve_caller()
    finally:
        current_request_token.reset(tok)
    assert (user, is_admin) == (None, False)


@pytest.mark.asyncio
async def test_platform_gate_blocks_anonymous():
    """匿名调用方调 node.onboard 这类平台专属方法必须被拒（forbidden）。"""
    from mcp_runtime.plugin_loader import current_request_token
    from testing_platform.surface.methods import MethodError
    from user_platform import node_methods

    tok = current_request_token.set("")
    try:
        with pytest.raises(MethodError) as exc:
            await node_methods.node_onboard({"role": "execution"})
    finally:
        current_request_token.reset(tok)
    assert exc.value.code == "forbidden"