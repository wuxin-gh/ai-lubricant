"""Marketplace management MCP built-in.

The caller identity comes exclusively from the runtime token. Tool arguments never
carry a user id or role, and the GitHub write token remains inside marketplace
configuration.
"""
from __future__ import annotations

from typing import Any

import builtin_tool_store
from mcp_runtime.plugin_loader import PluginContext, PluginRegistrar, current_request_token
from monkeycode_compat.marketplace import config as mp_config
from monkeycode_compat.marketplace.routes import (
    catalog,
    delete_item,
    export,
    get_channel_import_job,
    get_item,
    import_current_channels,
    import_data,
    list_exportable_channels,
    start_channel_import_job,
    status,
    batch_delete_channel_templates,
    upsert,
)
from monkeycode_compat.marketplace.validator import validate_manifest
from monkeycode_compat.models import User


async def _admin() -> User:
    if not mp_config.settings.writable:
        raise PermissionError("marketplace management is not writable")
    token = current_request_token.get().strip()
    resolved = await builtin_tool_store.resolve_token(token)
    if not resolved or resolved.get("kind") != "identity":
        raise PermissionError("marketplace management requires an authenticated Agent identity")
    row = resolved.get("token") or {}
    if row.get("target_type") != "user":
        raise PermissionError("marketplace management requires a user identity")
    target_id = str(row.get("target_id") or "")
    if target_id == "__admin__":
        return type("AdminActor", (), {"role": "admin", "id": target_id})()
    user = await User.get_or_none(id=target_id)
    if user is None or user.role != "admin" or user.is_deleted or user.is_blocked:
        raise PermissionError("marketplace management requires an active platform administrator")
    return user


def _module(args: dict) -> str:
    module = str(args.get("module") or "").strip()
    if module not in mp_config.settings.modules:
        raise ValueError(f"unknown module: {module}")
    return module


async def _status(_args: dict, _ctx: PluginContext) -> dict:
    await _admin()
    return await status()


async def _list(args: dict, _ctx: PluginContext) -> dict:
    user = await _admin()
    return await catalog(_module(args), str(args.get("q") or "") or None, str(args.get("kind") or "") or None, user)


async def _get(args: dict, _ctx: PluginContext) -> dict:
    user = await _admin()
    return await get_item(_module(args), str(args.get("item") or ""), user)


async def _validate(args: dict, _ctx: PluginContext) -> dict:
    await _admin()
    module = _module(args)
    manifest = args.get("manifest")
    if not isinstance(manifest, dict):
        raise ValueError("manifest must be an object")
    errors = validate_manifest(module, manifest)
    return {"valid": not errors, "module": module, "errors": errors}


async def _upsert(args: dict, _ctx: PluginContext) -> dict:
    user = await _admin()
    module = _module(args)
    manifest = args.get("manifest")
    if not isinstance(manifest, dict):
        raise ValueError("manifest must be an object")
    return await upsert({"module": module, "manifest": manifest}, user)


async def _import(args: dict, _ctx: PluginContext) -> dict:
    user = await _admin()
    body = args.get("data")
    if not isinstance(body, dict):
        raise ValueError("data must be an import object")
    mode = str(args.get("mode") or "merge")
    return await import_data({**body, "mode": mode}, user)


async def _hide(args: dict, _ctx: PluginContext) -> dict:
    user = await _admin()
    return await delete_item(_module(args), str(args.get("item") or ""), False, user)


async def _delete(args: dict, _ctx: PluginContext) -> dict:
    user = await _admin()
    return await delete_item(_module(args), str(args.get("item") or ""), True, user)


async def _export(args: dict, _ctx: PluginContext) -> dict:
    user = await _admin()
    module = str(args.get("module") or "").strip() or None
    if module is not None:
        module = _module({"module": module})
    return await export(module, user)


async def _list_exportable_channels(_args: dict, _ctx: PluginContext) -> dict:
    return await list_exportable_channels(await _admin())


async def _import_current_channels(args: dict, _ctx: PluginContext) -> dict:
    return await import_current_channels({"providers": args.get("providers") or []}, await _admin())


async def _start_channel_job(args: dict, _ctx: PluginContext) -> dict:
    return await start_channel_import_job(
        {"providers": args.get("providers") or [], "overwrite": bool(args.get("overwrite", False))},
        await _admin(),
    )


async def _get_channel_job(args: dict, _ctx: PluginContext) -> dict:
    return await get_channel_import_job(str(args.get("job_id") or ""), await _admin())


async def _batch_delete_channels(args: dict, _ctx: PluginContext) -> dict:
    return await batch_delete_channel_templates({"ids": args.get("ids") or []}, await _admin())


async def _unhide(args: dict, _ctx: PluginContext) -> dict:
    user = await _admin()
    module = _module(args)
    item = str(args.get("item") or "")
    manifest = await get_item(module, item, user)
    return await upsert({"module": module, "manifest": {**manifest, "status": "published"}}, user)


_OBJECT = {"type": "object", "additionalProperties": True}
_MODULE = {"type": "string", "enum": ["mcp", "plugins", "skills", "prompts", "channels", "node-versions"]}


def register(reg: PluginRegistrar) -> None:
    reg.tool(name="marketplace_get_status", description="Read marketplace availability and configured modules.", params={"type": "object", "properties": {}})(_status)
    reg.tool(name="marketplace_list_items", description="List and search marketplace resources.", params={"type": "object", "properties": {"module": _MODULE, "q": {"type": "string"}, "kind": {"type": "string"}}, "required": ["module"]})(_list)
    reg.tool(name="marketplace_get_item", description="Read one complete marketplace manifest.", params={"type": "object", "properties": {"module": _MODULE, "item": {"type": "string"}}, "required": ["module", "item"]})(_get)
    reg.tool(name="marketplace_validate_manifest", description="Validate a proposed MCP, plugin, or Skill marketplace manifest without writing it.", params={"type": "object", "properties": {"module": _MODULE, "manifest": _OBJECT}, "required": ["module", "manifest"]})(_validate)
    reg.tool(name="marketplace_upsert_item", description="Create or update one validated marketplace manifest in GitHub.", params={"type": "object", "properties": {"module": _MODULE, "manifest": _OBJECT}, "required": ["module", "manifest"]})(_upsert)
    reg.tool(name="marketplace_import_items", description="Import a marketplace export package using merge or replace mode.", params={"type": "object", "properties": {"data": _OBJECT, "mode": {"type": "string", "enum": ["merge", "replace"]}}, "required": ["data"]})(_import)
    reg.tool(name="marketplace_hide_item", description="Hide a marketplace item without deleting its manifest.", params={"type": "object", "properties": {"module": _MODULE, "item": {"type": "string"}}, "required": ["module", "item"]})(_hide)
    reg.tool(name="marketplace_unhide_item", description="Restore one hidden marketplace item to published status.", params={"type": "object", "properties": {"module": _MODULE, "item": {"type": "string"}}, "required": ["module", "item"]})(_unhide)
    reg.tool(name="marketplace_delete_item", description="Permanently delete a marketplace item and its manifest.", params={"type": "object", "properties": {"module": _MODULE, "item": {"type": "string"}}, "required": ["module", "item"]})(_delete)
    reg.tool(name="marketplace_export", description="Export marketplace indexes and manifests for one module or all modules.", params={"type": "object", "properties": {"module": _MODULE}})(_export)
    reg.tool(name="marketplace_list_exportable_channels", description="List current platform channels that may be published as templates.", params={"type": "object", "properties": {}})(_list_exportable_channels)
    reg.tool(name="marketplace_import_current_channels", description="Publish selected current platform channels as marketplace templates.", params={"type": "object", "properties": {"providers": {"type": "array", "items": {"type": "string"}}}, "required": ["providers"]})(_import_current_channels)
    reg.tool(name="marketplace_start_channel_import", description="Start a background import of selected channel templates.", params={"type": "object", "properties": {"providers": {"type": "array", "items": {"type": "string"}}, "overwrite": {"type": "boolean"}}, "required": ["providers"]})(_start_channel_job)
    reg.tool(name="marketplace_get_channel_import", description="Read one channel import job state.", params={"type": "object", "properties": {"job_id": {"type": "string"}}, "required": ["job_id"]})(_get_channel_job)
    reg.tool(name="marketplace_batch_delete_channels", description="Permanently delete selected channel templates in one batch.", params={"type": "object", "properties": {"ids": {"type": "array", "items": {"type": "string"}}}, "required": ["ids"]})(_batch_delete_channels)
