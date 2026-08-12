"""GenericAgent — the top-level agent orchestrator.

Supports two modes:
1. Config-based: pass AgentConfig directly (legacy, for internal use)
2. DB-based: pass agent_id, config loaded from agents table (multi-tenant)
"""
from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone
from dataclasses import dataclass
from typing import Any

from agent.agent_loop import BaseHandler, agent_runner_loop
from agent.config import AgentConfig
from agent.llm_bridge import GatewayLLMBridge
from agent.memory import MemorySystem
from agent.tools import ToolContext, ToolRegistry

logger = logging.getLogger(__name__)


def _decode_json_list(value: Any) -> list[dict]:
    """Decode a JSONB column that may arrive as a JSON string or a Python list."""
    if not value:
        return []
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except Exception:
            return []
    if isinstance(value, list):
        return [v for v in value if isinstance(v, dict)]
    return []


@dataclass(slots=True)
class SubagentHandle:
    task: str
    llm: GatewayLLMBridge
    asyncio_task: asyncio.Task


class _AgentHandler(BaseHandler):
    def __init__(self, tools_registry: ToolRegistry, max_turns: int) -> None:
        super().__init__(tools_registry=tools_registry, max_turns=max_turns)


class GenericAgent:
    def __init__(
        self,
        config: AgentConfig | None = None,
        agent_id: int | None = None,
        llm: GatewayLLMBridge | None = None,
        tools: ToolRegistry | None = None,
        run_as_caller: str | None = None,
    ) -> None:
        self.agent_id = agent_id
        self._llm = llm
        self._tools = tools
        self.sub_agents: list[SubagentHandle] = []
        # 父级事件出口：子 agent spawn 时从这里取 on_event，把子 agent 的
        # content/tool 事件透传回主对话 SSE 流（详见 spawn_subagent_async）。
        self._event_sink = None
        # 子 agent 自增序号，仅用于事件聚合与展示，非持久化。
        self._subagent_seq = 0
        # MCP 工具仅需要附加一次；子 agent 复用同一 ToolRegistry 时保持幂等。
        self._mcp_attached = False
        self._mcp_manager = None
        # Agent 归属 user_id（_ensure_config 时从 DB 填充，仅供展示/日志）。
        self._agent_owner: str | None = None
        # 运行身份：解析网关 api_key 时按「当前发起请求的用户」校验权限，而非 Agent
        # owner。这样平台 Agent（owner=NULL）对所有用户可见，但每个用户运行时用自己的
        # 身份校验绑定 key —— 无权访问该 key 就发送失败。None = 管理员上下文（全量查找）。
        self._run_as_caller: str | None = run_as_caller

        if config is not None:
            self.config = config
        elif agent_id is not None:
            self.config = None  # Lazy load from DB
        else:
            self.config = AgentConfig()

        if self.config is not None:
            # LLM 延迟解析：运行时按绑定的网关 API Key + 模型构造桥。
            if self._tools is None:
                self._tools = ToolRegistry(ToolContext(self.config))

    async def _ensure_config(self) -> AgentConfig:
        if self.config is not None:
            return self.config
        if self.agent_id is None:
            self.config = AgentConfig()
            return self.config

        from db import PostgresClient
        if not PostgresClient.pool:
            self.config = AgentConfig()
            return self.config

        async with PostgresClient.pool.acquire() as conn:
            row = await conn.fetchrow("SELECT * FROM agents WHERE id=$1", self.agent_id)
        if not row:
            logger.warning("Agent %d not found, using default config", self.agent_id)
            self.config = AgentConfig()
            return self.config

        d = dict(row)
        # 记录 owner，供网关 key 归属校验用（NULL=平台 Agent，走管理员全量查找分支）。
        self._agent_owner = d.get("user_id")
        self.config = AgentConfig.from_dict({
            "api_key": d.get("api_key", ""),
            "model": d.get("model", ""),
            "llm_config_id": d.get("llm_config_id"),
            # 网关秘钥绑定（新链路）：主/子 Agent 各自的网关 key + 模型名。
            "main_api_key_id": d.get("main_api_key_id"),
            "main_model": d.get("main_model", ""),
            "subagent_api_key_id": d.get("subagent_api_key_id"),
            "subagent_model": d.get("subagent_model", ""),
            "max_turns": d.get("max_turns", 80),
            "memory_enabled": d.get("memory_enabled", True),
            "skill_auto_learn": d.get("skill_auto_learn", True),
            "workspace_root": d.get("workspace_root", "agent/workspace"),
            "allowed_roots": d.get("allowed_roots", ["agent/workspace", "agent/temp"]),
            "denied_patterns": d.get("denied_patterns", ["/etc/", "/var/", ".env"]),
            "thinking_enabled": d.get("thinking_enabled", False),
            "reasoning_effort": d.get("reasoning_effort", ""),
            "mcp_servers": _decode_json_list(d.get("mcp_servers")),
            "mcp_user_id": d.get("mcp_user_id"),
        })
        return self.config

    async def _ensure_llm(self) -> "GatewayLLMBridge":
        if self._llm is not None:
            return self._llm
        await self._ensure_config()
        self._llm = await self._resolve_gateway_bridge(
            self.config.main_api_key_id, self.config.main_model, role="main_agent"
        )
        return self._llm

    async def _resolve_gateway_bridge(
        self, api_key_id: int | None, model: str, *, role: str
    ) -> "GatewayLLMBridge":
        """按（网关 api_key_id + 模型名）构造走网关的 LLM 桥。

        - api_key 归属校验按「当前运行用户」（_run_as_caller），而非 Agent owner：
          平台 Agent（owner=NULL）对所有用户可见，但每个用户运行时用自己的身份校验
          绑定 key —— 无权访问该 key（不在自己名下、也不在所在分组授权内）就发送失败。
          _run_as_caller=None 表示管理员上下文，走全量查找。复用 agent.api 的解析器。
        - 无绑定 / 无权 / 已禁用 / 未选模型 → 抛 RuntimeError（Agent 使用失败），
          满足"没有网关 key 权限则不可用/使用失败"的诉求。
        - provider 白/黑名单由该 key 的配置决定（与聊天发送链路口径一致）。
        """
        from agent.llm_bridge import GatewayLLMBridge
        from agent.api import _resolve_caller_api_key
        import config as _config_mod
        from fastapi import HTTPException

        if not api_key_id:
            raise RuntimeError(
                f"Agent 未绑定网关 API Key（role={role}），"
                "请在 Agent 编辑器的「模型」中选择秘钥与模型"
            )
        if not model:
            raise RuntimeError(
                f"Agent 未选择 role={role} 的模型，请在「模型」中选择模型"
            )
        try:
            key_row = await _resolve_caller_api_key(api_key_id, self._run_as_caller)
        except HTTPException as exc:
            # 无权/不存在/已禁用 → 转成 agent 层可读错误（Agent 使用失败）。
            raise RuntimeError(f"Agent 绑定的网关 API Key 不可用：{exc.detail}") from exc
        api_key = key_row["key"]
        api_key_name = key_row.get("name") or ""
        cfg = self.config or AgentConfig()
        provider_whitelist, provider_blacklist = await _config_mod.Config.get_api_key_provider_filter(api_key)
        return GatewayLLMBridge(
            api_key=api_key,
            api_key_name=api_key_name,
            model=model,
            provider_whitelist=provider_whitelist,
            provider_blacklist=provider_blacklist,
            thinking_enabled=cfg.thinking_enabled,
            reasoning_effort=cfg.reasoning_effort,
        )

    async def _resolve_subagent_llm(self) -> "GatewayLLMBridge | None":
        """子 agent 网关桥解析；未绑定专用 key/模型则返回 None，由调用方 fallback 到主桥。"""
        config = self.config or await self._ensure_config()
        if not config.subagent_api_key_id and not config.subagent_model:
            return None
        # 子 Agent 有独立 key → 用它；仅有独立模型 → 复用主 key 换模型（在 spawn 侧 fork 处理）。
        if config.subagent_api_key_id:
            return await self._resolve_gateway_bridge(
                config.subagent_api_key_id,
                config.subagent_model or config.main_model,
                role="subagent",
            )
        return None

    async def _ensure_tools(self) -> ToolRegistry:
        if self._tools is None:
            config = await self._ensure_config()
            self._tools = ToolRegistry(ToolContext(config))
        # MCP 工具挂载与 ToolRegistry 是否预置无关：api.py 会预塞内置 registry，
        # 这里仍需把 agent 的有效 MCP 服务注册进去。挂一次即可（幂等标记）。
        if not self._mcp_attached:
            await self._attach_mcp_tools(self._tools)
            self._mcp_attached = True
        return self._tools

    async def _attach_mcp_tools(self, tools: ToolRegistry) -> None:
        """把 agent 的有效 MCP 服务的工具注册成代理工具，进入 LLM 工具 schema。

        - 有效集由 mcp_client.resolve_effective_services 解析（内置默认挂、可 per-agent 关，
          并上显式勾选的非内置）。
        - 工具 schema 优先取服务的 tools_cache（restore_active_plugins 已写入），
          缺失再回退 SSE tools/list。
        - per-agent 的 `config`（来自 mcp_servers 条目的 config 字段）拼进工具 description，
          让 LLM 在 tools/call 时感知本 Agent 的配置（仅 LLM 感知，不透传到 runtime）。
        - 调用统一走 MCPManager.call_tool（MCP-over-SSE 网关）。
        - 整体防御：runtime 挂掉/服务未加载/缓存缺失都只跳过该服务并告警，绝不阻断 agent。
        """
        from agent.mcp_client import MCPManager, resolve_effective_services

        config = await self._ensure_config()
        try:
            services = await resolve_effective_services(config.mcp_servers)
        except Exception as exc:  # noqa: BLE001
            logger.warning("[mcp] resolve_effective_services failed: %s", exc)
            return
        if not services:
            return

        # per-agent per-service config 索引：mcp_servers 条目里带 config 的服务。
        # 兼容老条目（无 config 键）→ 空配置，描述不被改动。
        per_service_config: dict[str, dict] = {}
        for item in config.mcp_servers or []:
            if not isinstance(item, dict):
                continue
            sname = item.get("name")
            cfg = item.get("config")
            if sname and isinstance(cfg, dict) and cfg:
                per_service_config[sname] = cfg

        service_tokens = await self._collect_service_tokens(services)
        manager = MCPManager(service_tokens=service_tokens)
        self._mcp_manager = manager

        attached = 0
        for svc in services:
            service_name = svc.get("name")
            if not service_name:
                continue
            try:
                mcp_tools = await self._tools_for_service(svc)
            except Exception as exc:  # noqa: BLE001 — 单个服务失败不影响其它服务
                logger.warning("[mcp] discover tools failed service=%s: %s", service_name, exc)
                continue
            cfg_hint = ""
            cfg = per_service_config.get(service_name)
            if cfg:
                try:
                    cfg_hint = "\n\nAgent 配置:\n" + json.dumps(cfg, ensure_ascii=False, indent=2)
                except Exception:  # noqa: BLE001 — 序列化失败不阻断注册
                    cfg_hint = ""
            for tool in mcp_tools:
                namespaced = f"{service_name}__{tool.name}"
                manager.tools[namespaced] = tool
                schema = tool.to_openai_schema()
                if cfg_hint:
                    schema["function"]["description"] = (schema["function"].get("description") or "") + cfg_hint

                def _proxy(args: dict, _name: str = namespaced):
                    return manager.call_tool(_name, args or {})

                tools.register(namespaced, _proxy, schema)
                attached += 1
        logger.info("[mcp] attached %d MCP tool(s) from %d service(s)", attached, len(services))

    async def _collect_service_tokens(self, services: list[dict]) -> dict[str, str]:
        """为开启鉴权的服务取一个可用 token（SSE ?token= / Bearer 用）。

        取不到 token 的鉴权服务不放进映射——调用时网关会 401，届时降级为该工具报错，
        但不阻断 agent 初始化。

        统一口径：agent 绑定了 mcp_user_id 时，**所有**开启鉴权的 MCP 服务都固定
        使用该用户的 token（前提是该用户已获该服务授权，即 token 在服务
        allowed_tokens 内）。这样 agent 的全部 MCP 请求都以同一个 MCP 用户身份发出；
        对 cdp-bridge 而言，该 token 经 runtime 的 token→client 路由落到对应客户端的
        浏览器会话池。未绑定用户或该用户未获授权时，不从 allowed_tokens 任取，避免
        跨用户串台——该服务的工具调用会 401 并降级为工具报错。
        """
        import mcp_plugin_store

        config = self.config or await self._ensure_config()
        bound_user_id = getattr(config, "mcp_user_id", None)
        bound_token = ""
        if bound_user_id is not None:
            try:
                user = await mcp_plugin_store.get_mcp_user(int(bound_user_id), mask_token=False)
            except Exception as exc:  # noqa: BLE001
                logger.warning("[mcp] get bound mcp_user failed user_id=%s: %s", bound_user_id, exc)
                user = None
            if user and user.get("enabled") and user.get("token"):
                bound_token = user["token"]
            elif user and user.get("enabled") and user.get("token_hash"):
                logger.warning(
                    "[mcp] bound principal user_id=%s has no recoverable plaintext token; "
                    "rotate it or provision the token to this Agent runtime",
                    bound_user_id,
                )

        # principal 的明文 token 不落库。Agent 调用时签发短生命周期 identity token，
        # 网关再由 agent_id → agents.mcp_user_id → principal grants 判权。
        identity_token = ""
        if bound_user_id is not None:
            try:
                import builtin_tool_store

                _row, identity_token = await builtin_tool_store.issue_token(
                    "agent", str(config.id), display_token=False,
                    expires_at=datetime.now(timezone.utc) + timedelta(hours=6),
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("[mcp] issue agent identity token failed agent_id=%s: %s", config.id, exc)

        tokens: dict[str, str] = {}
        # 市场 MCP 以本次对话发起者身份调用。token 只存在于本次 Agent
        # runtime，不返回前端；adapter 会再次核验用户仍为平台管理员。
        marketplace_services = [svc for svc in services if svc.get("name") == "marketplace-status"]
        if marketplace_services:
            try:
                import builtin_tool_store

                target_id = self._run_as_caller if self._run_as_caller is not None else "__admin__"
                _row, marketplace_token = await builtin_tool_store.issue_token(
                    "user", str(target_id), display_token=False,
                    expires_at=datetime.now(timezone.utc) + timedelta(hours=6),
                )
                tokens["marketplace-status"] = marketplace_token
            except Exception as exc:  # noqa: BLE001
                logger.warning("[mcp] issue marketplace identity token failed: %s", exc)

        for svc in services:
            if svc.get("name") == "marketplace-status":
                continue
            if not svc.get("auth_enabled"):
                continue
            name = svc.get("name")
            svc_id = svc.get("id")
            if not name or svc_id is None:
                continue
            # 新 principal：Agent identity token 由网关映射到绑定 principal 后按 grant 判权。
            if identity_token:
                try:
                    scope = await mcp_plugin_store.get_mcp_principal_grant_scope(
                        int(bound_user_id), str(name),
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.warning("[mcp] resolve principal grant failed service=%s: %s", name, exc)
                    scope = None
                if scope is not None:
                    tokens[name] = identity_token
                    continue
            # 兼容旧 principal plaintext token + mcp_service_users 授权。
            try:
                auth = await mcp_plugin_store.get_service_auth(int(svc_id))
            except Exception as exc:  # noqa: BLE001
                logger.warning("[mcp] get_service_auth failed service=%s: %s", name, exc)
                continue
            allowed = auth.get("allowed_tokens") or set()
            if bound_token and bound_token in allowed:
                tokens[name] = bound_token
                continue
            # 未绑定/未授权：不任取 token，避免跨用户串台。
            logger.warning(
                "[mcp] service=%s 开启鉴权但 agent 未绑定获授权的 MCP 用户，调用可能 401",
                name,
            )
        return tokens

    async def _tools_for_service(self, svc: dict) -> list:
        """取服务工具列表：优先 tools_cache，缺失回退 SSE tools/list。"""
        from agent.mcp_client import MCPServerConfig, MCPTool

        service_name = svc.get("name") or ""
        cache = svc.get("tools_cache")
        tools: list = []
        if isinstance(cache, list) and cache:
            for entry in cache:
                if not isinstance(entry, dict):
                    continue
                tools.append(
                    MCPTool(
                        name=entry.get("name") or "",
                        description=entry.get("description") or "",
                        input_schema=entry.get("input_schema") or {},
                        service_name=service_name,
                    )
                )
            tools = [t for t in tools if t.name]
            if tools:
                return tools

        # tools_cache 缺失/为空：回退 SSE tools/list。
        cfg = MCPServerConfig.from_dict({
            "name": service_name,
            "transport": svc.get("transport") or "stdio",
            "command": svc.get("command"),
            "args": svc.get("args") or [],
            "url": svc.get("url"),
            "builtin": bool(svc.get("builtin")) or svc.get("kind") == "builtin",
        })
        mgr = self._mcp_manager
        if mgr is None:
            from agent.mcp_client import MCPManager
            mgr = MCPManager()
        return await mgr.discover_tools(cfg)

    @property
    def llm(self) -> GatewayLLMBridge | None:
        return self._llm

    @property
    def tools(self) -> ToolRegistry | None:
        return self._tools

    def set_event_sink(self, on_event) -> None:
        """注入父级事件出口，spawn 出的子 agent 会把事件透传到这里。

        主对话流（agent.run_task 直接被调用，或 api.py 直接调 agent_runner_loop）
        在开始前调用本方法，spawn_subagent_async 内部取用。
        """
        self._event_sink = on_event

    async def run_task(
        self,
        prompt: str,
        system_prompt: str = "",
        max_turns: int | None = None,
        on_event=None,
    ) -> list[dict[str, Any]]:
        config = await self._ensure_config()
        llm = await self._ensure_llm()
        tools = await self._ensure_tools()
        # 记录事件出口给本 agent 内 spawn 出的子 agent 透传用。
        if on_event is not None:
            self._event_sink = on_event

        handler = _AgentHandler(tools, max_turns or config.max_turns)
        outputs: list[dict[str, Any]] = []
        async for item in agent_runner_loop(
            llm,
            system_prompt or "",
            prompt,
            handler,
            tools.get_schema(),
            max_turns=max_turns or config.max_turns,
            verbose=False,
            on_event=on_event,
        ):
            outputs.append(item)
        return outputs

    async def spawn_subagent_async(
        self,
        task: str,
        model: str | None = None,
        api_key: str | None = None,
        llm_model_id: int | None = None,
    ) -> SubagentHandle:
        """异步派生子 agent，选择走网关的 LLM 桥与模型。

        解析顺序：
        1. 显式 model 字符串：复用主 agent 的网关桥（同 key），仅覆盖模型名。
        2. 子 Agent 专用绑定（subagent_api_key_id）：独立网关 key + 模型。
        3. 旧配置 config.subagent_model：复用主桥（同 key）换模型。
        4. 跟随主 agent。

        ``llm_model_id`` 为历史签名保留（已不再走 agent_llm_models 库存），传入时按
        「跟随主桥」处理，避免调用方报错。
        """
        parent_llm = await self._ensure_llm()
        child_llm: "GatewayLLMBridge"
        if model is not None:
            child_llm = parent_llm.fork(model=model)
        else:
            config = self.config or await self._ensure_config()
            mapped = await self._resolve_subagent_llm()
            if mapped is not None:
                child_llm = mapped
            elif config.subagent_model:
                child_llm = parent_llm.fork(model=config.subagent_model)
            else:
                child_llm = parent_llm.fork()
        self._subagent_seq += 1
        handle_id = f"sub-{id(self)}-{self._subagent_seq}"
        handle_name = f"子 Agent {self._subagent_seq}"
        task_handle = asyncio.create_task(self._run_subagent_task(handle_id, handle_name, task, child_llm))
        handle = SubagentHandle(task=task, llm=child_llm, asyncio_task=task_handle)
        self.sub_agents.append(handle)
        return handle

    def spawn_subagent(
        self,
        task: str,
        model: str | None = None,
        api_key: str | None = None,
    ) -> SubagentHandle:
        """同步派生子 agent（兼容入口）。

        仅支持显式模型覆盖；不读取 subagent 角色映射（同步函数无法做 DB I/O）。
        需要按角色映射派生时请使用 spawn_subagent_async。
        """
        if self._llm is None:
            raise RuntimeError("LLM 尚未初始化，无法派生子 agent（请先调用 _ensure_llm）")
        child_llm = self._llm.fork(model=model)
        self._subagent_seq += 1
        handle_id = f"sub-{id(self)}-{self._subagent_seq}"
        handle_name = f"子 Agent {self._subagent_seq}"
        task_handle = asyncio.create_task(self._run_subagent_task(handle_id, handle_name, task, child_llm))
        handle = SubagentHandle(task=task, llm=child_llm, asyncio_task=task_handle)
        self.sub_agents.append(handle)
        return handle

    async def _run_subagent_task(
        self,
        handle_id: str,
        handle_name: str,
        task: str,
        llm: GatewayLLMBridge | None,
    ) -> list[dict[str, Any]]:
        child = GenericAgent(
            config=self.config,
            agent_id=self.agent_id,
            llm=llm,
            tools=self._tools,
            run_as_caller=self._run_as_caller,
        )

        # 构造事件转发器：把子 agent 的事件改写为 subagent_* 前缀并带上 handle_id，
        # 先发 subagent_start，结束后发 subagent_end。仅当父级挂了事件出口时透传。
        parent_sink = self._event_sink

        async def forward(event: dict) -> None:
            if not parent_sink:
                return
            base_type = event.get("type", "")
            out = {
                "subagent_id": handle_id,
                "subagent_name": handle_name,
                **event,
                "type": f"subagent_{base_type}" if base_type else "subagent_event",
            }
            try:
                await parent_sink(out)
            except Exception:  # noqa: BLE001 — 子 agent 事件出口失败不应阻断其自身执行
                logger.debug("[subagent] failed to forward event %s", base_type, exc_info=True)

        if parent_sink:
            try:
                await parent_sink({
                    "type": "subagent_start",
                    "subagent_id": handle_id,
                    "subagent_name": handle_name,
                    "task": task,
                })
            except Exception:  # noqa: BLE001
                logger.debug("[subagent] failed to forward start event", exc_info=True)

        outputs: list[dict[str, Any]] = []
        try:
            if parent_sink:
                outputs = await child.run_task(task, on_event=forward)
            else:
                outputs = await child.run_task(task)
        finally:
            if parent_sink:
                summary = ""
                if outputs:
                    last = outputs[-1]
                    summary = str(last.get("data") or "") if isinstance(last, dict) else str(last)
                try:
                    await parent_sink({
                        "type": "subagent_end",
                        "subagent_id": handle_id,
                        "subagent_name": handle_name,
                        "summary": summary[:500],
                    })
                except Exception:  # noqa: BLE001
                    logger.debug("[subagent] failed to forward end event", exc_info=True)
        return outputs
