"""GenericAgent — the top-level agent orchestrator.

Supports two modes:
1. Config-based: pass AgentConfig directly (legacy, for internal use)
2. DB-based: pass agent_id, config loaded from agents table (multi-tenant)
"""
from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from typing import Any

from agent.agent_loop import BaseHandler, agent_runner_loop
from agent.config import AgentConfig
from agent.llm_bridge import LLMBridge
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
    llm: LLMBridge
    asyncio_task: asyncio.Task


class _AgentHandler(BaseHandler):
    def __init__(self, tools_registry: ToolRegistry, max_turns: int) -> None:
        super().__init__(tools_registry=tools_registry, max_turns=max_turns)


class GenericAgent:
    def __init__(
        self,
        config: AgentConfig | None = None,
        agent_id: int | None = None,
        llm: LLMBridge | None = None,
        tools: ToolRegistry | None = None,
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

        if config is not None:
            self.config = config
        elif agent_id is not None:
            self.config = None  # Lazy load from DB
        else:
            self.config = AgentConfig()

        if self.config is not None:
            # LLM 延迟解析：需要从 DB 读 agent_llm_configs，交由 _ensure_llm 处理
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
        self.config = AgentConfig.from_dict({
            "api_key": d.get("api_key", ""),
            "model": d.get("model", ""),
            "llm_config_id": d.get("llm_config_id"),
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

    def _merge_thinking(self, llm_config: dict) -> dict:
        """把 agent 级思考模式配置合并进 llm_config dict。

        LLMBridge 只认 llm_config，故在构造前把 thinking_enabled/reasoning_effort 写进去；
        fork() 会逐字拷贝 self.llm_config，子 agent 自动继承。
        """
        if not llm_config:
            return llm_config
        cfg = self.config or AgentConfig()
        merged = dict(llm_config)
        merged["thinking_enabled"] = cfg.thinking_enabled
        merged["reasoning_effort"] = cfg.reasoning_effort
        return merged

    async def _ensure_llm(self) -> LLMBridge:
        if self._llm is not None:
            return self._llm
        await self._ensure_config()
        llm_config, model_name = await self._resolve_llm_for_role("main_agent")
        self._llm = LLMBridge(llm_config, model_name)
        return self._llm

    async def _resolve_llm_for_role(self, role: str) -> tuple[dict, str]:
        """按角色解析 (llm_config, model_name)。

        顺序：角色映射 -> 旧字段 llm_config_id + model -> 默认 LLM 配置 + model。
        解析失败抛 RuntimeError，提示需要配置。
        """
        from db import PostgresClient
        config = self.config or await self._ensure_config()
        if PostgresClient.pool and self.agent_id is not None:
            resolved = await PostgresClient.resolve_agent_llm_role(self.agent_id, role)
            if resolved:
                return self._merge_thinking(resolved), resolved.get("model_name") or config.model

        # fallback：旧字段 / 默认 LLM 配置
        llm_config = await self._resolve_llm_config(config)
        if not llm_config:
            raise RuntimeError(
                f"Agent 没有关联可用的 LLM 配置（role={role}, llm_config_id={config.llm_config_id}），"
                "请在 Agent 编辑器的「模型选择」中关联模型"
            )
        model_name = config.model or (llm_config.get("models") or [None])[0]
        if not model_name:
            raise RuntimeError(
                f"Agent 未配置 role={role} 的模型名，请在「模型选择」中选择模型"
            )
        return self._merge_thinking(llm_config), model_name

    async def _resolve_subagent_llm(self) -> LLMBridge | None:
        """子 agent 角色映射解析；找不到则返回 None，由调用方 fallback。"""
        from db import PostgresClient
        if not PostgresClient.pool or self.agent_id is None:
            return None
        try:
            resolved = await PostgresClient.resolve_agent_llm_role(self.agent_id, "subagent")
        except Exception:
            return None
        if not resolved:
            return None
        return LLMBridge(self._merge_thinking(resolved), resolved.get("model_name") or "")

    async def _resolve_llm_config(self, config: AgentConfig) -> dict | None:
        """按 llm_config_id 解析 LLM 配置行；空则取默认（第一个 enabled）。"""
        from db import PostgresClient
        if not PostgresClient.pool:
            return None
        if config.llm_config_id:
            row = await PostgresClient.get_agent_llm_config(config.llm_config_id)
            if row and row.get("enabled"):
                return row
        return await PostgresClient.get_default_agent_llm_config()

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

        cdp-bridge 特例：当 agent 绑定了 mcp_user_id 时，cdp-bridge 固定用该用户
        的 token，而非任取。这样在该用户浏览器面板里发起的对话，agent 一定操作
        「打开面板的那个浏览器会话池」，避免和其它客户端的会话串台。
        """
        import mcp_plugin_store

        config = self.config or await self._ensure_config()
        bound_user_id = getattr(config, "mcp_user_id", None)
        bound_cdp_token = ""
        if bound_user_id is not None:
            try:
                user = await mcp_plugin_store.get_mcp_user(int(bound_user_id), mask_token=False)
            except Exception as exc:  # noqa: BLE001
                logger.warning("[mcp] get bound mcp_user failed user_id=%s: %s", bound_user_id, exc)
                user = None
            if user and user.get("enabled") and user.get("token"):
                bound_cdp_token = user["token"]

        tokens: dict[str, str] = {}
        for svc in services:
            if not svc.get("auth_enabled"):
                continue
            name = svc.get("name")
            svc_id = svc.get("id")
            if not name or svc_id is None:
                continue
            # cdp-bridge 必须绑定 MCP 用户，并且只允许使用该用户 token。
            # 未绑定/用户禁用/token 缺失时绝不能从服务 allowed_tokens 任取，避免跨用户串台。
            if name == "cdp-bridge":
                if bound_cdp_token:
                    tokens[name] = bound_cdp_token
                else:
                    logger.warning(
                        "[mcp] cdp-bridge requires an enabled bound mcp_user_id with token; "
                        "service token fallback is disabled"
                    )
                continue
            try:
                auth = await mcp_plugin_store.get_service_auth(int(svc_id))
            except Exception as exc:  # noqa: BLE001
                logger.warning("[mcp] get_service_auth failed service=%s: %s", name, exc)
                continue
            allowed = auth.get("allowed_tokens") or set()
            token = next(iter(allowed), "")
            if token:
                tokens[name] = token
            else:
                logger.warning("[mcp] service=%s 开启鉴权但无可用 token，调用可能 401", name)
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
    def llm(self) -> LLMBridge | None:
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
        """异步派生子 agent，支持按角色映射/显式覆盖选择 LLM 与模型。

        解析顺序：
        1. 显式 llm_model_id：从模型库存解析具体 LLM 配置+模型名
        2. 显式 model 字符串：复用主 agent 的 LLM 配置，仅覆盖模型名
        3. subagent 角色映射：使用映射的 LLM 配置+模型
        4. 旧配置 config.subagent_model：复用主 LLM 配置
        5. 跟随主 agent
        """
        parent_llm = await self._ensure_llm()
        child_llm: LLMBridge
        if llm_model_id is not None:
            from db import PostgresClient
            row = await PostgresClient.get_agent_llm_model_with_config(llm_model_id)
            if not row or not row.get("model_enabled") or not row.get("config_enabled"):
                raise RuntimeError(f"子 Agent 模型 {llm_model_id} 不可用")
            child_llm = LLMBridge(
                {
                    "id": row.get("llm_config_id"),
                    "name": row.get("name"),
                    "base_url": row.get("base_url"),
                    "chat_path": row.get("chat_path"),
                    "api_key": row.get("api_key"),
                    "protocol": row.get("protocol"),
                    "enabled": row.get("config_enabled"),
                    "timeout_seconds": row.get("timeout_seconds"),
                    "max_retries": row.get("max_retries"),
                },
                row["model_name"],
            )
        elif model is not None:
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
        llm: LLMBridge | None,
    ) -> list[dict[str, Any]]:
        child = GenericAgent(
            config=self.config,
            agent_id=self.agent_id,
            llm=llm,
            tools=self._tools,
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
