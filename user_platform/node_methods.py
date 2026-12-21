"""节点/机器运行域能力面方法 —— ``node.*``。

注册机制同 ``kb/methods.py``：``@register_method`` 一处注册，MCP（``/mcp/node/sse``）
单通道生效（本域不进 HTTP 面 —— 管理端/用户侧已有完整的 routes_nodes 路由）。

薄包装层：每个方法只做参数转 + 异常归一，业务在 ``nodes_service``（全部复用
既有 HTTP 路由的同一服务层调用，不新写控制逻辑）。

身份口径（见 ``mcp_identity``）：
- **read 类**（list/get/status/logs）——调用方为平台身份（平台 principal /
  平台 Agent）→ 全量；调用方为用户/用户 Agent → 只见自己名下（list_my_nodes
  同口径），非本人节点返回 not_found（不泄露存在性）。
- **write/execute 类**（approve/upgrade/命令执行/编辑器安装）——仅平台身份
  （管理员配置的 principal / 平台 Agent）放行；用户身份的节点运维走网页。
  这是刻意的收口：MCP 面是给「平台运维 Agent」用的，不替代网页的归属权体系。
"""
from __future__ import annotations

import uuid
from typing import Any, Mapping

from loguru import logger

from testing_platform.surface.methods import (
    MethodError,
    register_method,
)

from .nodes_service import NodesServiceError, nodes_service
from .node_client.terminal import run_terminal_command
from .mcp_identity import forbid, resolve_caller


def _err(exc: Exception) -> MethodError:
    """NodesServiceError / RPCError / NodeServerUnavailable / HTTPException → MethodError。"""
    from fastapi import HTTPException

    from .node_client.errors import NodeServerUnavailable, RPCError

    if isinstance(exc, HTTPException):
        code = {404: "not_found", 403: "forbidden", 400: "invalid_params", 503: "unavailable"}.get(
            int(getattr(exc, "status_code", 0) or 0), "node_error",
        )
        return MethodError(str(getattr(exc, "detail", "") or exc), code=code)
    if isinstance(exc, NodesServiceError):
        code = {
            "not_found": "not_found",
            "invalid_argument": "invalid_params",
        }.get(str(getattr(exc, "reason", "")), "node_error")
        return MethodError(str(exc), code=code)
    if isinstance(exc, RPCError):
        code = {
            "NOT_FOUND": "not_found",
            "INVALID_ARGUMENT": "invalid_params",
            "UNAVAILABLE": "unavailable",
            "PERMISSION_DENIED": "forbidden",
        }.get(str(getattr(exc, "code", "")), "node_error")
        return MethodError(str(getattr(exc, "message", "") or exc), code=code)
    if isinstance(exc, NodeServerUnavailable):
        return MethodError(f"节点服务未启用：{exc}", code="unavailable")
    return MethodError(str(exc), code="node_error")


async def _invoke(coro) -> Any:  # noqa: ANN001 — 包装任意 service 协程
    try:
        return await coro
    except Exception as exc:  # noqa: BLE001 — 统一归一
        raise _err(exc) from exc


async def _require_platform() -> None:
    """write/execute 类的门槛：仅平台身份（管理员配置的 principal / 平台 Agent）。"""
    user, is_admin = await resolve_caller()
    if user is None and is_admin:
        return
    forbid("节点写操作仅限平台身份的 MCP 调用方（平台级 principal / 平台 Agent）")


def _mask_secret(row: Mapping[str, Any]) -> dict[str, Any]:
    """入驻结果脱敏：secret / 安装命令是单机一次性凭证，列表面永不出口。"""
    out = dict(row)
    out.pop("secret", None)
    out.pop("otpauth_uri", None)
    return out


# ── read：列表 / 详情 / 终端 / 审批目录 ───────────────────────────────────────


@register_method(
    "node.list",
    kind="read",
    description="列出节点/机器。平台身份返回全量台账（跨用户）；用户身份只返回自己名下的"
                "机器（与「我的机器」页同口径）。可按 status 过滤（pending/approved/revoked）。",
    params_schema={
        "type": "object",
        "properties": {
            "status": {"type": "string", "description": "按状态过滤（可空）"},
            "view": {
                "type": "string",
                "enum": ["nodes", "machines"],
                "description": "nodes=控制面台账原样；machines=一台机器一行的扁平台账（附归属列）。缺省 nodes。",
            },
        },
    },
    returns_schema={"type": "object", "properties": {"nodes": {"type": "array"}}},
)
async def node_list(params: Mapping[str, Any]) -> dict[str, Any]:
    user, is_admin = await resolve_caller()
    view = str(params.get("view") or "nodes").strip().lower()
    status = str(params.get("status") or "").strip() or None
    if user is None and is_admin:
        if view == "machines":
            return await _invoke(nodes_service.list_all_machines())
        return await _invoke(nodes_service.list_nodes(status))
    # 用户身份：只见自己名下（管理节点名下的执行机器跟随派生）。
    return await _invoke(nodes_service.list_my_nodes(user))


@register_method(
    "node.get",
    kind="read",
    description="按 node_id 取单节点详情（含版本判定：节点程序/runtime/编辑器各自的"
                " current/latest/needs_upgrade，服务端算好）。非本人节点按 not_found 处理。",
    params_schema={
        "type": "object",
        "properties": {"node_id": {"type": "string", "description": "节点 id"}},
        "required": ["node_id"],
    },
    returns_schema={"type": "object"},
)
async def node_get(params: Mapping[str, Any]) -> dict[str, Any]:
    user, is_admin = await resolve_caller()
    node_id = str(params.get("node_id") or "").strip()
    detail = await _invoke(nodes_service.get_node_detail(node_id))
    if user is None and is_admin:
        return detail
    if await nodes_service.user_can_use_node(user, node_id) is None:
        raise MethodError("node not found", code="not_found")
    return detail


@register_method(
    "node.list_terminals",
    kind="read",
    description="列出节点当前打开的主机终端（每行：id / 正在运行的命令 / 属主 / 浏览器是否 attached）。",
    params_schema={
        "type": "object",
        "properties": {"node_id": {"type": "string"}},
        "required": ["node_id"],
    },
    returns_schema={"type": "object", "properties": {"terminals": {"type": "array"}}},
)
async def node_list_terminals(params: Mapping[str, Any]) -> dict[str, Any]:
    user, is_admin = await resolve_caller()
    node_id = str(params.get("node_id") or "").strip()
    if not (user is None and is_admin):
        if await nodes_service.user_can_use_node(user, node_id) is None:
            raise MethodError("node not found", code="not_found")
    from .node_client.terminal import request_terminals
    from .config import settings

    base = (settings.agent_compose_base_url or "").rstrip("/")
    token = (settings.node_control_token or "").strip()
    if not base or not token:
        raise MethodError("控制面未配置", code="unavailable")
    return await _invoke(request_terminals(base, token, f"/internal/node-terminals/{node_id}"))


@register_method(
    "node.shell_approval_catalog",
    kind="read",
    description="列出节点 shell 命令确认策略目录（PRESET_APPROVAL_CATALOG：可 auto-allow 的命令键与危险结构说明），"
                "配合 node.shell_approval 读写该节点的 auto-allow 清单。",
    params_schema={
        "type": "object",
        "properties": {"node_id": {"type": "string"}},
        "required": ["node_id"],
    },
    returns_schema={"type": "object"},
)
async def node_shell_approval_catalog(params: Mapping[str, Any]) -> dict[str, Any]:
    from .node_client.tools import PRESET_APPROVAL_CATALOG

    return {"catalog": PRESET_APPROVAL_CATALOG}


@register_method(
    "node.shell_approval",
    kind="read",
    description="读节点当前的 shell 命令 auto-allow 策略（每行 command_key + shell_flavor）。",
    params_schema={
        "type": "object",
        "properties": {"node_id": {"type": "string"}},
        "required": ["node_id"],
    },
    returns_schema={"type": "object", "properties": {"policies": {"type": "array"}}},
)
async def node_shell_approval(params: Mapping[str, Any]) -> dict[str, Any]:
    user, is_admin = await resolve_caller()
    node_id = str(params.get("node_id") or "").strip()
    if not (user is None and is_admin):
        if await nodes_service.user_can_use_node(user, node_id) is None:
            raise MethodError("node not found", code="not_found")
    from . import shell_approval_service

    rows = await shell_approval_service.list_node_policy(node_id)
    return {"policies": rows}


# ── write：入驻 / 审批 / 删除 / 升级 / 编辑器 / 审批策略 ──────────────────────


@register_method(
    "node.onboard",
    kind="write",
    description="入驻一个新节点（management=管理节点 / execution=执行节点），返回 node_id 与"
                "一次性安装凭证信息（install_command/script_url）。secret 本身不回显——"
                "接入引导（bootstrap）已由服务端按 node_id 落 Redis，目标机贴安装命令即可。",
    params_schema={
        "type": "object",
        "properties": {
            "role": {"type": "string", "enum": ["execution", "management"]},
            "startup_method": {"type": "string", "enum": ["standalone", "docker", "docker-compose", "systemd"]},
            "node_name": {"type": "string"},
            "manager_node_id": {"type": "string", "description": "execution 角色可指定所属管理节点"},
            "proxy_config_id": {"type": "string", "description": "出口代理池条目 id；空=直连"},
            "server_address": {"type": "string", "description": "节点拨回的服务端地址（空=当前请求 origin）"},
        },
    },
    returns_schema={"type": "object"},
)
async def node_onboard(params: Mapping[str, Any]) -> dict[str, Any]:
    await _require_platform()
    role = str(params.get("role") or "execution").strip().lower()
    if role not in ("execution", "management"):
        raise MethodError("role 必须是 execution / management", code="invalid_params")
    result = await _invoke(nodes_service.onboard_node(
        role=role,
        startup_method=str(params.get("startup_method") or "standalone"),
        node_name=params.get("node_name"),
        manager_node_id=params.get("manager_node_id"),
        labels=params.get("labels"),
        proxy_config_id=str(params.get("proxy_config_id") or ""),
    ))
    if result.get("node_id") and result.get("secret"):
        try:
            from .nodes_service import save_node_bootstrap

            await save_node_bootstrap(
                result["node_id"],
                secret=result["secret"],
                server_url=str(params.get("server_address") or "").strip(),
                role=(result.get("node") or {}).get("role") or role,
                startup_method=(result.get("node") or {}).get("startup_method")
                or str(params.get("startup_method") or "standalone"),
                proxy_config_id=str(params.get("proxy_config_id") or ""),
            )
        except Exception:  # noqa: BLE001 — bootstrap 是便利件，失败不影响入驻
            logger.warning("[node.mcp] save bootstrap failed for {}", result.get("node_id"))
    return _mask_secret(result)


@register_method(
    "node.approve",
    kind="write",
    description="审批通过一个待审节点（pending → approved）。",
    params_schema={
        "type": "object",
        "properties": {"node_id": {"type": "string"}},
        "required": ["node_id"],
    },
    returns_schema={"type": "object"},
)
async def node_approve(params: Mapping[str, Any]) -> dict[str, Any]:
    user, is_admin = await resolve_caller()
    node_id = str(params.get("node_id") or "").strip()
    if not (user is None and is_admin):
        if await nodes_service.user_can_use_node(user, node_id) is None:
            raise MethodError("node not found", code="not_found")
    return await _invoke(nodes_service.approve_node(node_id))


@register_method(
    "node.delete",
    kind="write",
    description="硬删除一个节点（级联清归属绑定）。不可恢复。",
    params_schema={
        "type": "object",
        "properties": {"node_id": {"type": "string"}},
        "required": ["node_id"],
    },
    returns_schema={"type": "object"},
)
async def node_delete(params: Mapping[str, Any]) -> dict[str, Any]:
    user, is_admin = await resolve_caller()
    node_id = str(params.get("node_id") or "").strip()
    if not (user is None and is_admin):
        # 归属人可以删自己的机器（与用户侧删除路由同口径）。
        if await nodes_service.user_can_use_node(user, node_id) is None:
            raise MethodError("node not found", code="not_found")
    return await _invoke(nodes_service.delete_node(node_id))


@register_method(
    "node.upgrade",
    kind="execute",
    description="统一升级节点：服务端按 version.json 选 runtime + 节点程序资产，先热切换 runtime"
                "再替换节点程序并重启。proxy_config_id 空则回退节点常驻代理绑定。",
    params_schema={
        "type": "object",
        "properties": {
            "node_id": {"type": "string"},
            "proxy_config_id": {"type": "string", "description": "下载用的代理条目 id；空=节点常驻绑定"},
        },
        "required": ["node_id"],
    },
    returns_schema={"type": "object"},
)
async def node_upgrade(params: Mapping[str, Any]) -> dict[str, Any]:
    user, is_admin = await resolve_caller()
    node_id = str(params.get("node_id") or "").strip()
    if not (user is None and is_admin):
        if await nodes_service.user_can_use_node(user, node_id) is None:
            raise MethodError("node not found", code="not_found")
    return await _invoke(nodes_service.upgrade_node(
        node_id,
        proxy_config_id=str(params.get("proxy_config_id") or ""),
    ))


@register_method(
    "node.upgrade_status",
    kind="read",
    description="读节点升级进度快照（阶段 + 下载进度）。没跑过升级 = not_found。",
    params_schema={
        "type": "object",
        "properties": {"node_id": {"type": "string"}},
        "required": ["node_id"],
    },
    returns_schema={"type": "object"},
)
async def node_upgrade_status(params: Mapping[str, Any]) -> dict[str, Any]:
    user, is_admin = await resolve_caller()
    node_id = str(params.get("node_id") or "").strip()
    if not (user is None and is_admin):
        if await nodes_service.user_can_use_node(user, node_id) is None:
            raise MethodError("node not found", code="not_found")
    return await _invoke(nodes_service.upgrade_status(node_id))


@register_method(
    "node.editor_install",
    kind="execute",
    description="在节点上安装/升级一个编辑器 CLI（claude/codex/gemini/opencode）或内置运行时"
                "（editor=lubricant）。异步受理：返回受理结果，进度用 node.editor_install_status 轮询。",
    params_schema={
        "type": "object",
        "properties": {
            "node_id": {"type": "string"},
            "editor": {"type": "string", "description": "claude/codex/gemini/opencode/lubricant"},
            "action": {"type": "string", "enum": ["install", "upgrade"], "description": "缺省 install"},
        },
        "required": ["node_id", "editor"],
    },
    returns_schema={"type": "object"},
)
async def node_editor_install(params: Mapping[str, Any]) -> dict[str, Any]:
    user, is_admin = await resolve_caller()
    node_id = str(params.get("node_id") or "").strip()
    editor = str(params.get("editor") or "").strip().lower()
    from .nodes_service import SUPPORTED_EDITORS

    if editor != "lubricant" and editor not in SUPPORTED_EDITORS:
        raise MethodError(f"不支持的编辑器：{editor}", code="invalid_params")
    action = str(params.get("action") or "install").strip().lower()
    if action not in ("install", "upgrade"):
        raise MethodError("action 必须是 install / upgrade", code="invalid_params")
    if not (user is None and is_admin):
        if await nodes_service.user_can_use_node(user, node_id) is None:
            raise MethodError("node not found", code="not_found")
    if action == "upgrade":
        return await _invoke(nodes_service.manage_editor(node_id, editor, "upgrade"))
    return await _invoke(nodes_service.start_editor_install(node_id, editor))


@register_method(
    "node.editor_install_status",
    kind="read",
    description="轮询节点编辑器/内置运行时的安装进度快照。",
    params_schema={
        "type": "object",
        "properties": {"node_id": {"type": "string"}, "editor": {"type": "string"}},
        "required": ["node_id", "editor"],
    },
    returns_schema={"type": "object"},
)
async def node_editor_install_status(params: Mapping[str, Any]) -> dict[str, Any]:
    user, is_admin = await resolve_caller()
    node_id = str(params.get("node_id") or "").strip()
    editor = str(params.get("editor") or "").strip().lower()
    if not (user is None and is_admin):
        if await nodes_service.user_can_use_node(user, node_id) is None:
            raise MethodError("node not found", code="not_found")
    return await _invoke(nodes_service.editor_install_status(node_id, editor))


@register_method(
    "node.editor_uninstall",
    kind="execute",
    description="卸载节点上的一个编辑器 CLI（npm 包类）或内置运行时（editor=lubricant："
                "停服 → 删服务目录 → 清台账）。占用守卫：节点上仍有绑定同 provider 的"
                "编辑器实例时拒绝；手动安装类编辑器（cursor/码道/QoderCN）不可自动卸载。",
    params_schema={
        "type": "object",
        "properties": {
            "node_id": {"type": "string"},
            "editor": {"type": "string", "description": "claude/codex/gemini/opencode/lubricant 等"},
        },
        "required": ["node_id", "editor"],
    },
    returns_schema={"type": "object"},
)
async def node_editor_uninstall(params: Mapping[str, Any]) -> dict[str, Any]:
    user, is_admin = await resolve_caller()
    node_id = str(params.get("node_id") or "").strip()
    editor = str(params.get("editor") or "").strip().lower()
    from .nodes_service import SUPPORTED_EDITORS

    if editor != "lubricant" and editor not in SUPPORTED_EDITORS:
        raise MethodError(f"不支持的编辑器：{editor}", code="invalid_params")
    if not (user is None and is_admin):
        if await nodes_service.user_can_use_node(user, node_id) is None:
            raise MethodError("node not found", code="not_found")
    return await _invoke(nodes_service.uninstall_editor(node_id, editor))


@register_method(
    "node.shell_approval_set",
    kind="write",
    description="设置/删除节点的一条 shell 命令 auto-allow 策略。command_key 来自"
                " node.shell_approval_catalog；delete=true 时删除该条。",
    params_schema={
        "type": "object",
        "properties": {
            "node_id": {"type": "string"},
            "command_key": {"type": "string"},
            "shell_flavor": {"type": "string", "enum": ["posix", "powershell"]},
            "delete": {"type": "boolean"},
        },
        "required": ["node_id", "command_key"],
    },
    returns_schema={"type": "object"},
)
async def node_shell_approval_set(params: Mapping[str, Any]) -> dict[str, Any]:
    await _require_platform()
    node_id = str(params.get("node_id") or "").strip()
    command_key = str(params.get("command_key") or "").strip()
    if not command_key:
        raise MethodError("command_key 必填", code="invalid_params")
    from . import shell_approval_service
    from .routes_nodes_terminal import _normalize_shell

    shell = _normalize_shell(str(params.get("shell_flavor") or "posix"))
    if params.get("delete"):
        ok = await shell_approval_service.delete_node_policy(node_id, command_key, shell)
        return {"deleted": bool(ok)}
    row = await shell_approval_service.upsert_node_policy(node_id, command_key, shell)
    return {"policy": row}


@register_method(
    "node.shell_approval_clear",
    kind="write",
    description="清空节点某 shell 形态（或全部）的 auto-allow 策略。",
    params_schema={
        "type": "object",
        "properties": {
            "node_id": {"type": "string"},
            "shell_flavor": {"type": "string", "enum": ["posix", "powershell"],
                             "description": "空=清全部形态"},
        },
        "required": ["node_id"],
    },
    returns_schema={"type": "object"},
)
async def node_shell_approval_clear(params: Mapping[str, Any]) -> dict[str, Any]:
    await _require_platform()
    node_id = str(params.get("node_id") or "").strip()
    from . import shell_approval_service
    from .routes_nodes_terminal import _normalize_shell

    shell_raw = str(params.get("shell_flavor") or "").strip()
    shell = _normalize_shell(shell_raw) if shell_raw else None
    removed = await shell_approval_service.clear_node_policy(node_id, shell)
    return {"removed": int(removed)}


# ── execute：远程命令执行（一次性 PTY，跑完即销毁）────────────────────────────


async def _control_endpoint() -> tuple[str, str]:
    from .config import settings

    base = (settings.agent_compose_base_url or "").rstrip("/")
    token = (settings.node_control_token or "").strip()
    if not base or not token:
        raise MethodError("控制面未配置（AGENT_COMPOSE_BASE_URL / NODE_CONTROL_TOKEN）", code="unavailable")
    return base, token


async def _open_ephemeral_terminal(base: str, token: str, node_id: str, owner: str) -> str:
    """在节点上开一个一次性的 host PTY，返回 terminal_id。

    控制面只在 WS 连接建立时 get_or_create PTY（HTTP 面没有"建终端"入口），所以
    这里起一条 aiohttp WS 握手 → 等到 ``connected`` 帧 → 立即关 WS（PTY 独立于
    socket 存活，REAPER TTL 内有效）→ 交给 ``/internal/node-terminal/{id}/commands``
    的 HTTP 命令通道执行。执行端（node.exec）随后显式 DELETE 终端。
    """
    import asyncio
    import json

    import aiohttp

    terminal_id = f"mcp-{uuid.uuid4().hex[:16]}"
    ws_url = base.replace("https://", "wss://").replace("http://", "ws://")
    ws_url = f"{ws_url}/internal/node-terminal/{node_id}"
    timeout = aiohttp.ClientTimeout(total=30)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as client:
            async with client.ws_connect(
                ws_url,
                params={"terminal_id": terminal_id, "owner": f"mcp:{owner}"},
                headers={"Authorization": f"Bearer {token}"},
            ) as ws:
                # 第一帧是 connected（identity 回显）或 error（节点离线/未审批/不支持）。
                msg = await asyncio.wait_for(ws.receive(), timeout=20)
                if msg.type != aiohttp.WSMsgType.TEXT:
                    raise MethodError("节点终端握手失败（连接被关闭）", code="unavailable")
                frame = json.loads(msg.data or "{}")
                if str(frame.get("type") or "") != "connected":
                    detail = str(frame.get("data") or "unknown")
                    raise MethodError(f"节点终端握手失败：{detail}", code="unavailable")
    except MethodError:
        raise
    except Exception as exc:  # noqa: BLE001 — 节点离线/未审批/无 terminal 能力
        raise MethodError(f"无法在节点上打开终端：{exc}", code="unavailable") from exc
    return terminal_id


async def _delete_terminal(base: str, token: str, node_id: str, terminal_id: str) -> None:
    from .node_client.terminal import request_terminals

    try:
        await request_terminals(
            base, token, f"/internal/node-terminals/{node_id}/{terminal_id}",
            method="DELETE", timeout=10,
        )
    except Exception:  # noqa: BLE001 — 清理失败交给 reaper TTL 兜底
        logger.warning("[node.exec] cleanup terminal failed node={} terminal={}", node_id, terminal_id)


@register_method(
    "node.exec",
    kind="execute",
    description="在节点上执行一条单行 shell 命令（一次性终端：跑完即销毁），返回 status/"
                "exit_code/output/output_truncated。工作目录 cwd 可指定（缺省节点 home）。\n"
                "安全口径：命令需节点 shell 审批策略放行——只读命令直接执行；修改系统/文件/"
                "网络的命令要求先用 node.shell_approval_set 把其 command_key 加入该节点 "
                "auto-allow 清单（平台身份操作），否则拒绝并返回 command_key 供审批。",
    params_schema={
        "type": "object",
        "properties": {
            "node_id": {"type": "string"},
            "command": {"type": "string", "description": "单行 shell 命令（不支持交互式程序）"},
            "cwd": {"type": "string", "description": "工作目录（绝对路径，可空）"},
            "timeout_ms": {"type": "integer", "description": "命令超时毫秒（上限 10 分钟），缺省 120s"},
            "max_output_bytes": {"type": "integer", "description": "输出截断字节数上限"},
        },
        "required": ["node_id", "command"],
    },
    returns_schema={"type": "object"},
)
async def node_exec(params: Mapping[str, Any]) -> dict[str, Any]:
    user, is_admin = await resolve_caller()
    node_id = str(params.get("node_id") or "").strip()
    command = str(params.get("command") or "").strip()
    if not command:
        raise MethodError("command 必填", code="invalid_params")

    # 归属：平台身份全量；用户/用户 Agent 只能在自己名下的节点上执行。
    platform = user is None and is_admin
    if not platform:
        if await nodes_service.user_can_use_node(user, node_id) is None:
            raise MethodError("node not found", code="not_found")

    # shell 审批策略：只读放行，其余命令要求已在节点 auto-allow 清单。
    from . import shell_approval_service
    from .node_client.tools import command_key_for, command_requires_confirmation

    node_row = await _invoke(nodes_service.get_node_if_exists(node_id))
    if not node_row:
        raise MethodError(f"node {node_id} not found", code="not_found")
    shell_flavor = shell_approval_service.infer_node_shell_flavor(node_row)
    auto_keys = await shell_approval_service.list_node_auto_allow_keys(node_id, shell_flavor)
    if command_requires_confirmation(command, shell_flavor, auto_keys):
        key = command_key_for(command, shell_flavor) or command.split()[0]
        raise MethodError(
            f"该命令需要审批：请平台身份先调 node.shell_approval_set"
            f"（node_id={node_id}, command_key={key!r}, shell_flavor={shell_flavor!r}）"
            "把命令加入 auto-allow 清单后重试",
            code="approval_required",
            details={"command_key": key, "shell_flavor": shell_flavor},
        )

    base, token = await _control_endpoint()
    terminal_id = await _open_ephemeral_terminal(base, token, node_id, user or "platform")
    try:
        result = await _invoke(run_terminal_command(
            base, token, node_id, terminal_id, command,
            cwd=str(params.get("cwd") or ""),
            timeout_ms=int(params.get("timeout_ms") or 0),
            max_output_bytes=int(params.get("max_output_bytes") or 0),
        ))
    finally:
        await _delete_terminal(base, token, node_id, terminal_id)
    # 审计（best-effort，同 node_shell_exec 的 node.terminal_exec 口径）。
    try:
        from .deps import resolve_team_id
        from .team_users_service import team_users_service

        await team_users_service.record_audit(
            await resolve_team_id(user or "platform"),
            str(user or "platform"),
            "node.terminal_exec",
            request={"node_id": node_id, "command": command[:500], "shell_flavor": shell_flavor,
                     "source": "mcp.node.exec"},
            response={"status": result.get("status"), "exit_code": result.get("exit_code"),
                      "output_bytes": len(result.get("output") or "")},
        )
    except Exception:  # noqa: BLE001 — 审计失败不影响结果
        pass
    return result
