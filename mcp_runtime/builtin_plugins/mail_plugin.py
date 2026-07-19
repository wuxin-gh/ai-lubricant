"""Read-only mail MCP built-in adapter."""
from __future__ import annotations

from typing import Any

from mcp_builtin.mail.client import MailClient, MailClientError
from mcp_runtime.plugin_loader import PluginContext, PluginRegistrar


MAX_LIMIT = 100


def _accounts(ctx: PluginContext) -> list[dict]:
    return list(ctx.resources.get("upstream_accounts") or [])


def _configured_address(ctx: PluginContext, address: str) -> dict | None:
    normalized = (address or "").strip().lower()
    for config in _accounts(ctx):
        if not config.get("enabled", True):
            continue
        for mapping in config.get("addresses") or []:
            if (mapping.get("address") or "").strip().lower() == normalized:
                return {"config": config, "mapping": mapping, "requested_address": normalized}
    return None


def _bounded_int(value: Any, *, default: int, low: int, high: int, name: str) -> int:
    if value is None:
        return default
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} 必须是整数") from exc
    if number < low or number > high:
        raise ValueError(f"{name} 必须在 {low} 到 {high} 之间")
    return number


def _configured_account(ctx: PluginContext, config_id: Any) -> dict | None:
    try:
        wanted = int(config_id)
    except (TypeError, ValueError):
        return None
    return next(
        (item for item in _accounts(ctx)
         if item.get("enabled", True) and int(item.get("id") or -1) == wanted),
        None,
    )


async def _query_messages(args: dict, ctx: PluginContext, *, require_address: bool) -> dict:
    args = args or {}
    address = str(args.get("address") or "").strip().lower()
    config_id = args.get("config_id")
    resolved = _configured_address(ctx, address) if address else None
    if require_address and not address:
        raise ValueError("address 为必填项")
    if config_id is not None:
        config = _configured_account(ctx, config_id)
        if not config:
            raise ValueError(f"邮件配置 {config_id} 不存在或已禁用")
        if address and (not resolved or resolved["config"] is not config):
            raise ValueError(f"该邮箱地址不属于所选邮箱配置: {address}")
    elif resolved:
        config = resolved["config"]
    else:
        raise ValueError(f"未找到已启用的邮箱配置: {address}")

    limit = _bounded_int(args.get("limit"), default=20, low=1, high=MAX_LIMIT, name="limit")
    offset = _bounded_int(args.get("offset"), default=0, low=0, high=100000, name="offset")
    keyword = str(args.get("keyword") or "").strip()[:500] or None
    source_address = ""
    if resolved:
        source_address = (resolved["mapping"].get("source_address") or address).strip().lower()
    forwarded = bool(source_address) and source_address != address

    client = MailClient(
        config.get("username") or "", config.get("password") or "",
        config.get("base_url") or "", config.get("secret_key") or "",
    )
    try:
        async with ctx.http_session() as session:
            messages = await client.list_mail(
                session, limit=limit, offset=offset,
                address=source_address or None, keyword=keyword,
            )
    except MailClientError as exc:
        raise ValueError(str(exc)) from exc

    for message in messages:
        message.update({
            "requested_address": address,
            "received_address": source_address,
            "forwarded": forwarded,
            "forwarded_from": source_address if forwarded else None,
            "forwarded_to": address if forwarded else None,
        })
    return {
        "requested_address": address, "received_address": source_address,
        "forwarded": forwarded,
        "forwarded_from": source_address if forwarded else None,
        "forwarded_to": address if forwarded else None,
        "messages": messages, "count": len(messages), "limit": limit, "offset": offset,
    }


async def _mail_list(args: dict, ctx: PluginContext) -> dict:
    return await _query_messages(args, ctx, require_address=True)


async def _query_messages_action(args: dict, ctx: PluginContext) -> dict:
    return await _query_messages(args, ctx, require_address=False)


def register(reg: PluginRegistrar) -> None:
    reg.tool(
        name="mail_list",
        description=(
            "List mail for a configured address. The address may be a configured forwarding alias; "
            "results explicitly identify the source mailbox when an alias is used."
        ),
        params={
            "type": "object",
            "properties": {
                "address": {"type": "string", "description": "A configured primary or forwarding-alias email address."},
                "keyword": {"type": "string", "description": "Optional upstream keyword filter."},
                "limit": {"type": "integer", "minimum": 1, "maximum": MAX_LIMIT, "default": 20},
                "offset": {"type": "integer", "minimum": 0, "default": 0},
            },
            "required": ["address"],
        },
    )(_mail_list)
    reg.action(
        name="query_messages",
        description="Query messages for a selected mailbox configuration.",
        params={
            "type": "object",
            "properties": {
                "config_id": {"type": "integer"},
                "address": {"type": "string"},
                "keyword": {"type": "string"},
                "limit": {"type": "integer", "minimum": 1, "maximum": MAX_LIMIT, "default": 20},
                "offset": {"type": "integer", "minimum": 0, "default": 0},
            },
            "required": ["config_id"],
        },
    )(_query_messages_action)


def apply_config(_ctx: PluginContext) -> None:
    """Config is read dynamically from PluginContext by each tool call."""


__all__ = ["register", "apply_config"]
