"""Frozen-mode import probe.

Run against the packaged exe:
    dist\\ModelAPI\\ModelAPI.exe --run-child D:\\code\\model-api\\_frozen_probe.py

Covers the imports that PyInstaller's static analysis cannot see (string-path
module registration, dynamic adapter loading) plus the full shell import, which
is the path that actually boots the service.
"""
import importlib
import sys

print("frozen:", getattr(sys, "frozen", False))
print("meipass:", (getattr(sys, "_MEIPASS", None) or "")[-40:])

MODULES = (
    # Tortoise registers models by string path
    "monkeycode_compat.models_tunnel",
    "node_server.store",
    "tortoise.backends.asyncpg",
    # protobuf gencode does a hard runtime-version check
    "node_server.agentcompose_v2_pb2",
    # Hypercorn picks its protocol by ALPN at runtime
    "hypercorn.protocol.h2",
    # mcp_runtime/registry.py resolves these via import_module()
    "mcp_runtime.builtin_plugins",
    "mcp_runtime.builtin_plugins.cdp_bridge_plugin",
    "mcp_runtime.builtin_plugins.mail_plugin",
    "mcp_runtime.builtin_plugins.marketplace_plugin",
    "mcp_runtime.builtin_plugins.issue_workflow_plugin",
    "mcp_runtime.builtin_plugins.review_result_plugin",
    # the registry module itself executes those imports at import time
    "mcp_runtime.registry",
    "mcp_runtime.sse_gateway",
    "webview",
    "coredis",
    "asyncpg",
)

failed = []
for name in MODULES:
    try:
        importlib.import_module(name)
        print("OK  ", name)
    except Exception as exc:  # noqa: BLE001
        print("FAIL", name, type(exc).__name__, str(exc)[:110])
        failed.append(name)

# The real boot path: shell_asgi imports main, which pulls in everything.
try:
    from desktop.shell_asgi import shell  # noqa: F401

    print("OK   desktop.shell_asgi (full app import)")
except Exception as exc:  # noqa: BLE001
    print("FAIL desktop.shell_asgi", type(exc).__name__, str(exc)[:160])
    failed.append("desktop.shell_asgi")

print("\nfailed:", len(failed), failed if failed else "none")
