import asyncio
import aiohttp
import base64
import hashlib
import json
import os
import re
import time
import uuid
from contextlib import asynccontextmanager, suppress
from collections import defaultdict, deque
from pathlib import Path

# 业务模块收在 server/ 目录下（根目录只保留入口与本文件绑定的配置）。
# 任何子进程入口(main/init_db/tunnel_server)都必须在最早处把 server/ 注入 sys.path，
# 这样原有的 `import channel` / `from db import ...` 等平铺 import 无需改动。
import sys as _sys

_sys.path.insert(0, str(Path(__file__).resolve().parent / "server"))

from dotenv_loader import load_project_env

load_project_env()

from typing import Any, Optional
from fastapi import FastAPI, HTTPException, Header, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.exceptions import RequestValidationError
from fastapi.responses import Response, StreamingResponse, JSONResponse, FileResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from starlette.datastructures import Headers
from starlette.middleware.gzip import GZipMiddleware as _GZipMiddleware, GZipResponder as _GZipResponder
from loguru import logger
import config
import model_catalog
import model_metadata
from channel import chat_protocols_from_legacy, _LEGACY_CHAT_KEYS
from admin import router as admin_router, loopback_router as admin_loopback_router
from providers import CustomProvider, EdgeOneAIProvider
from providers.cloudflare import CloudflareProvider
from providers.base import (
    IncompleteStreamError,
    EmptyNonStreamResponseError,
    is_output_intercepted_error,
    normalize_upstream_error_message,
    ChannelError,
    QuotaExhausted,
)
from proxy_utils import runtime_accounts, to_manager_config
from providers.proxy_manager import (
    get_proxy_manager,
    reset_outbound_proxy,
    take_outbound_proxy,
)
from rate_limiter import (
    RateLimiter,
    ModelClientPool,
    NoAvailableAccountError,
    begin_routing_timing,
    end_routing_timing,
    begin_routing_request_ctx,
    end_routing_request_ctx,
)
from limits.manager import LimitManager, begin_routing_redis_scope, end_routing_redis_scope, routing_redis_state
from message_utils import anthropic_to_openai_messages, openai_to_anthropic_response, convert_stream_to_anthropic, responses_to_openai_messages, openai_to_responses_response, iter_sse_payloads
from rd import JdbcClient
from db import PostgresClient
from request_log_writer import request_log_writer
import compaction_detect


# 文件日志目录。默认仓库内 logs/；releases+current 布局下经 LOG_DIR 指到跨版本
# 共享目录（shared/logs），避免随旧 release 被 GC 清掉。
_LOG_DIR = Path(os.environ.get("LOG_DIR") or Path(__file__).resolve().parent / "logs")
_file_log_sink_id = None


def _configure_file_logging() -> None:
    """Add the process log file sink once during application startup."""
    global _file_log_sink_id
    if _file_log_sink_id is not None:
        return
    _LOG_DIR.mkdir(parents=True, exist_ok=True)
    _file_log_sink_id = logger.add(
        str(_LOG_DIR / "ai-lubricant-{time:YYYY-MM-DD}.log"),
        level="DEBUG",
        rotation="00:00",
        retention="30 days",
        compression="zip",
        encoding="utf-8",
        enqueue=True,
        backtrace=True,
        diagnose=False,
    )
from usage_utils import normalize_usage, usage_value, estimate_usage, fill_usage_with_estimate, set_tokenizer_rules_getter, estimate_request_part_tokens, estimate_request_part_tokens as _estimate_request_part_tokens, estimate_input_tokens, estimate_input_token_parts, request_input_parts, estimate_request_tokens
from shared_init import init_shared_services
import attempt_builder
import retry_policy
from request_reservations import ApiKeyReservation, CandidateReservation
from request_state import RequestContext, AttemptContext, CandidateKey


# 网关管线共用辅助：实现已搬到 llm.gateway._helpers（请求面独立进程也用同一份）。
from llm.gateway._helpers import (  # noqa: E402
    _apply_global_request_defaults,
    _apply_request_defaults,
    _catalog_call,
    _merge_default_request_params,
    _request_defaults_from_metadata,
    _unsupported_snapshot_keyword,
)

BASE_DIR = Path(__file__).resolve().parent


# Token 使用统计 / 近期请求日志：状态已搬到 llm.gateway.recent_log
# （拆分独立网关进程时两个进程共用同一份实现）。旧名字保持绑定，调用点不变。
from llm.gateway.recent_log import (  # noqa: E402
    add_recent_log as _add_recent_log,
    recent_logs as _recent_logs_impl,
    update_token_stats,
)

_recent_logs = _recent_logs_impl()

# 渠道/账号加载实现已搬到 llm.gateway.providers_boot。
from llm.gateway.providers_boot import bootstrap_providers  # noqa: E402


# ── 进程角色：由服务地址与开关决定（server/service_flags.py）───────────────
# ① 服务地址（LLM_GATEWAY_URL / MCP_RUNTIME_URL）设了 = 该服务在别的进程/机器，main 不跑。
# ② 开关（LLM_SCHEDULER_ENABLED=true 等）= main 拉独立子进程（幂等，已在跑的跳过）。
# ③ 什么都不配 = 全部内嵌 main 一个进程（单体，默认）。
from service_flags import (  # noqa: E402
    gateway_embedded as _llm_gateway_standalone_impl,
    scheduler_embedded as _scheduler_embedded_impl,
    market_embedded as _market_embedded_impl,
    device_embedded as _device_embedded_impl,
    mcp_runtime_embedded as _mcp_embedded_impl,
    node_embedded as _node_embedded_impl,
    workflow_embedded as _workflow_embedded_impl,
)


def _llm_gateway_standalone() -> bool:
    """/v1 是否不在 main（网关有地址、或作为子进程跑）。"""
    return not _llm_gateway_standalone_impl()


def _llm_scheduler_embedded() -> bool:
    """LLM 定时面（模型刷新/清理/体检/定时检测/小时聚合/元数据导入/词表检查/
    授权扫描/账号动作/孤儿预占回收）是否内嵌本进程。"""
    return _scheduler_embedded_impl()


def _market_sync_embedded() -> bool:
    """市场同步域循环是否内嵌本进程。"""
    return _market_embedded_impl()


def _device_sync_embedded() -> bool:
    """设备/节点对账域循环是否内嵌本进程。"""
    return _device_embedded_impl()


def _mcp_runtime_embedded() -> bool:
    """MCP runtime（SSE 网关 + 插件 registry + 设备 WS）是否内嵌本进程。"""
    return _mcp_embedded_impl()


def _node_control_embedded() -> bool:
    """节点控制面（/ws/node + unary）是否内嵌本进程。"""
    return _node_embedded_impl()




async def _migrate_deprecated_builtin_channels(provider_configs: dict) -> None:
    """把已下架的 CLI 逆向渠道旧行迁移成空代码渠道。

    规范行有两种形态：codebuddy 等模板派生行靠 builtin_type 认领；旧的 canonical
    copilot/atomcode/eaichat 行靠渠道名认领且没有 builtin_type。两者都要覆盖。
    """
    deprecated = {"copilot", "codebuddy", "atomcode", "eaichat", "qoder"}
    for provider_name, provider_config in list(provider_configs.items()):
        if not isinstance(provider_config, dict):
            continue
        builtin_type = provider_config.get("builtin_type") or ""
        legacy_key = builtin_type or provider_name
        if legacy_key not in deprecated:
            continue
        migrated = dict(provider_config)
        migrated["builtin_type"] = "code"
        migrated["code"] = ""
        provider_configs[provider_name] = migrated
        try:
            await config.CONFIG_STORE.write_provider_async(provider_name, migrated)
            logger.warning(
                f"渠道 {provider_name} 的 builtin_type={builtin_type!r} 已下架，"
                f"已迁移为代码渠道（code 为空）。请在管理端「源码」Tab 贴上对应 spec 后保存。"
            )
        except Exception as exc:
            logger.error(f"渠道 {provider_name} 下架迁移写回失败: {exc}")


# 工作流内嵌工作循环的把手（lifespan 起，shutdown 停）。用模块级 dict 而非
# `main.xxx`：本文件被 `python main.py` 跑时模块名是 __main__，`main` 不是
# 本作用域的全局名，直接引用会 NameError。
_WORKFLOW_WORKER: dict[str, Any] = {}


@asynccontextmanager
async def lifespan(_app: FastAPI):
    """应用生命周期"""

    _configure_file_logging()
    logger.info(f"文件日志已启用: {_LOG_DIR}")
    logger.debug(f"Starting lifespan")

    # 进程角色一览：由服务地址与开关决定（service_flags）。打出来方便确认。
    import service_flags
    from service_supervisor import MANAGED
    _sub = [n for n, e in MANAGED.items() if getattr(service_flags, e["flag"])()]
    _embedded = [n for n in ("gateway", "scheduler", "market", "device", "mcp",
                             "node", "workflow", "tunnel") if n not in _sub]
    logger.info(
        "[topology] main 内嵌: {}；独立子进程: {}",
        ", ".join(_embedded) if _embedded else "（无）",
        ", ".join(_sub) if _sub else "（无）",
    )

    # 附件签名 URL 的 HMAC 密钥：缺失即生成随机值并写回 .env，不静默降级。
    try:
        import attachment_signing
        attachment_signing.ensure_signing_key()
    except Exception:
        logger.exception("[attachment] signing key bootstrap failed; signed URLs will fall back to login-state")

    # 浏览器插件密码管理器的列加密密钥：缺失即生成随机值并写回 .env（或回退从
    # AGENT_ATTACHMENT_SIGNING_KEY 派生）。缺密钥会让已存密码无法解密，不静默降级。
    try:
        import browser_password_crypto
        browser_password_crypto.ensure_password_key()
    except Exception:
        logger.exception("[browser-password] encryption key bootstrap failed; saved passwords will be unavailable")

    # Apple ID 密码列加密密钥（自动重登用）：同款路径。缺密钥只是退回「token 过期
    # 需人工重登」，已存的密码密文解不开时调用方按需重登，不静默降级。
    try:
        from user_platform.apple_signing import password_crypto
        password_crypto.ensure_apple_password_key()
    except Exception:
        logger.exception("[apple-signing] password key bootstrap failed; auto-relogin will be unavailable")

    await init_shared_services()
    try:
        from db import PostgresClient
        await PostgresClient.reconcile_stale_request_logs(max_age_minutes=10, batch_size=1000)
    except Exception:
        logger.exception("[request-log-reconciler] startup reconciliation failed")
    try:
        from request_payload_writer import payload_writer
        from clickhouse_config import get_settings
        ch = get_settings()
        if ch.enabled:
            payload_writer.start()
    except Exception:
        logger.exception("[request-payload-writer] startup failed; main service continues")
    # 撤销/异常请求的 API Key token 计费：成功请求的计费已由端点 _finalize_request_success_stats
    # 同步完成；worker 写完 finalized 行后，对 success=false 且有产出（completion_tokens>0）
    # 的行补记 API Key 账本。不调渠道 token——渠道已在 keep_served_usage 结算，避免双计。
    async def _on_request_log_finalized(payload: dict) -> None:
        if payload.get("success"):
            return
        api_key = payload.get("api_key")
        if not api_key:
            return
        completion = int(payload.get("completion_tokens") or 0)
        if completion <= 0:
            return  # 无产出（撤销/失败且未服务）不误记
        prompt = int(payload.get("prompt_tokens") or 0)
        cached = int(payload.get("cached_tokens") or 0)
        cache_creation = int(payload.get("cache_creation_tokens") or 0)
        total = int(payload.get("total_tokens") or 0) or (prompt + completion)
        await _record_api_key_usage(api_key, {
            "total_tokens": total, "prompt_tokens": prompt, "completion_tokens": completion,
        })
        update_token_stats(api_key, prompt, completion, cached, cache_creation, total)

    # 预占恢复：先声明本进程存活，再回滚心跳失效进程遗留的 Redis ledger。
    # 请求日志的 requesting 对账已在上方完成；两类启动恢复都结束后才启动请求日志队列。
    # 先等一个完整心跳 TTL，避免多实例同时滚动启动时把刚停旧实例的在途请求误判为孤儿。
    # 后台 reaper 会在 TTL 后自动接管；显式恢复动作仍发生在进入长期 queue wait 之前。
    await LimitManager.start_heartbeat()

    request_log_writer.set_on_finalized(_on_request_log_finalized)
    request_log_writer.start()

    # Agent/聊天对话存储（ClickHouse）。与 payload 双写独立：用单独的客户端实例
    # 服务请求处理中的读后即写，不共用后台 writer 的连接。未启用时对话端点会 503。
    # 2026-12-18 网关化：Agent 对话面随 Agent 域下线，不再初始化 conversation_store。
    if _AGENT_SURFACE_ENABLED:
        try:
            from clickhouse_config import get_settings as _ch_settings
            from integrations.clickhouse import ClickHousePayloadClient
            from agent_service_v2 import conversation_store
            _ch = _ch_settings()
            if _ch.enabled and _ch.addr:
                _conv_client = ClickHousePayloadClient(
                    addr=_ch.addr, database=_ch.database,
                    username=_ch.username, password=_ch.password,
                )
                await _conv_client.connect()
                await _conv_client.ensure_conversation_schema(ttl_days=365)
                await _conv_client.ensure_agent_message_events_schema(ttl_days=365)
                conversation_store.attach_client(_conv_client)
                await conversation_store.seed_message_id()
                logger.info("[conversation_store] ClickHouse ready, schema ensured")
                try:
                    from user_platform import task_message_store as _task_msgs
                    await _conv_client.ensure_task_messages_schema()
                    _task_msgs.attach_client(_conv_client)
                    logger.info("[task-messages] ClickHouse ready, schema ensured")
                except Exception:
                    logger.exception("[task-messages] init failed; task content stays in postgres")
                try:
                    reaped = await conversation_store.reap_stale_streaming_messages()
                    if reaped:
                        logger.info(
                            "[conversation_store] reaped {} stale streaming message(s) left by prior restart",
                            reaped,
                        )
                except Exception:
                    logger.exception("[conversation_store] stale streaming reap failed")
            else:
                logger.warning("[conversation_store] ClickHouse not enabled; agent/chat conversations unavailable")
        except Exception:
            logger.exception("[conversation_store] init failed; agent/chat conversations unavailable")


    # upstream 兼容层初始化（建 mc_* 表 + 可选系统用户）。默认关闭；
    # compat_enabled=false 时 init() 直接跳过，失败只 log 不影响主服务。
    try:
        import user_platform
        await user_platform.init()
    except Exception:
        logger.exception("[user-platform] init failed; main service continues")

    # 节点控制面：默认内嵌本进程。NODE_ENABLED=true（本机子进程）或
    # NODE_REMOTE=true（在别的机器）时本进程不挂，数据面经 AGENT_COMPOSE_BASE_URL 调它。
    # Tortoise.init 必须先于 node_server 的 ensure-additive-columns，故放在 user_platform.init() 之后。
    if _node_control_embedded():
        try:
            from node_server.wiring import startup as node_server_startup
            await node_server_startup(app)
        except Exception:
            logger.exception("[node-server] control plane startup failed; /ws/node unavailable")
    else:
        # 控制面拆出（NODE_ENABLED 本机子进程 / NODE_REMOTE 远端）：节点/前端仍打 8001，
        # 必须在这里把 /ws/node、NodeService、/health、脚本、二进制、internal/* 反代过去，
        # 否则落 SPA 兜底（WS 变 HTML、POST 变 405），节点全部掉线。
        # 地址解析统一在 service_flags.node_url()（显式 NODE_CONTROL_URL → 本机回环
        # → REMOTE 回落 AGENT_COMPOSE_BASE_URL；REMOTE 却无地址会抛错，启动即暴露）。
        import service_flags as _sf
        try:
            _node_base = _sf.node_url()
        except ValueError as _exc:
            logger.error("[node-server] {}", _exc)
            _node_base = ""
        if _node_base:
            from node_server.forward import register_forward_on as _register_node_forward
            _register_node_forward(app, _node_base)
        else:
            logger.warning("[node-server] 控制面拆出但无地址，未挂节点转发——节点将连不上")

    # SPA 回退路由必须**最后**注册（在 node_server_startup 挂载控制面路由之后）。
    # 它注册的是 ``GET /{full_path:path}`` 全捕获；Starlette 按路由注册顺序匹配，
    # 若在 import 期就注册，控制面在 lifespan 里才 include 的路由（tunnel / scripts /
    # git_proxy / 终端列表 / 公共二进制……）都排在它后面，GET 请求会先命中回退——
    # 隧道 GET（任务工作区「目录」/读文件）因此被吞成 404 "Not Found"，数据面无从访问。
    # POST 当时不受影响纯属侥幸（回退只注册 GET）。注册顺序即匹配顺序，兜底必须最后。
    try:
        register_spa_fallback(app)
    except Exception:
        logger.exception("[spa] fallback route registration failed")

    # 孤儿 agent/定时任务归属迁移：依赖兼容层的 mc_users 表，必须在 user_platform.init()
    # 建表之后执行（此前挂在 PostgresClient.init 的迁移链里，早于兼容层建表，全新部署
    # 会因 mc_users 不存在而启动失败）。兼容层关闭时 mc_users 永不建表，迁移内部按
    # 「表/owner 不存在则跳过」优雅返回；失败只 log 不阻断启动。
    try:
        from db import PostgresClient
        await PostgresClient.migrate_orphan_agents_owner()
    except Exception:
        logger.exception("[startup] orphan owner reparent migration failed; main service continues")

    # 存量单仓绑定 → mc_agent_git_repos 主仓配置行（多 git 配置）。依赖兼容层建表，
    # 必须在 user_platform.init() 之后；失败只 log 不阻断启动。
    try:
        from db import PostgresClient
        await PostgresClient.migrate_agent_git_repos_backfill()
    except Exception:
        logger.exception("[startup] agent git repos backfill migration failed; main service continues")

    # 通知出站 worker：回灌未推送 outbox → set Event → 消费循环。独立于 compat 开关，
    # 用 db pool 原生 SQL（node-server 进程也能 emit，主进程统一消费推送）。
    try:
        from user_platform import notify_core
        await notify_core.start()
    except Exception:
        logger.exception("[notify] outbox worker start failed; outbound notifications unavailable")

    # 设备/节点对账域 → services/device_sync。默认内嵌；DEVICE_ENABLED（本机子进程）
    # 或 DEVICE_REMOTE（在别处）时本进程不跑，由独立进程承载。
    _device_tasks = {}
    if _device_sync_embedded():
        from services.device_sync.loops import startup_init as _dev_init, start_loops as _dev_loops
        await _dev_init()
        _device_tasks = await _dev_loops()

    # Agent MCP principal 启动对账（2026-12-18 网关化后随 Agent 域下线）。
    if _AGENT_SURFACE_ENABLED:
        try:
            from agent_service_v2.api import reconcile_agent_mcp_principals
            await reconcile_agent_mcp_principals()
        except Exception:
            logger.exception("[agent] startup principal reconcile failed; agents without bound principal will lack MCP")

    # CDP 绑定直挂智能体：把历史 principal 的 cdp_client_id param grant 一次性搬进
    # agent_cdp_client_bindings 直绑表（flag 守卫，只跑一次）。必须在 principal 对账之后——
    # 搬迁按 agents.mcp_user_id 找现绑 principal，改绑完才是正确的归属。失败只 log。
    try:
        import mcp_plugin_store
        moved = await mcp_plugin_store.migrate_agent_cdp_binds_from_grants()
        if moved.get("migrated"):
            logger.info("[cdp] agent browser direct bindings migrated: {}", moved["migrated"])
    except Exception:
        logger.exception("[cdp] agent cdp binding migration failed; browser bindings may be missing until re-saved")

    # 站点服务（site-runner）整删后的存量清尾：catalog 不再声明这三条 builtin 服务行
    # （site-runner / internal-service / attachment），DB 里历史 seed 的行会继续出现在
    # 平台能力/MCP 选择器里误导配置。这里幂等删除——运行期已无 adapter，挂上也调不动。
    # 现有数据核对：三行均无 grant / token 引用；site 资源行由 db 初始化同步清理。
    try:
        from db import PostgresClient
        from mcp_builtin.catalog import BUILTIN_SERVICE_SPECS

        _live_service_names = {spec.name for spec in BUILTIN_SERVICE_SPECS}
        _retired_builtin_services = ("site-runner", "internal-service", "attachment")
        async with PostgresClient.pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT id, name FROM mcp_services "
                "WHERE name = ANY($1) AND builtin = TRUE",
                list(_retired_builtin_services),
            )
            stale = [r for r in rows if r["name"] not in _live_service_names]
            if stale:
                await conn.execute(
                    "DELETE FROM mcp_services WHERE id = ANY($1)",
                    [int(r["id"]) for r in stale],
                )
                logger.info("[mcp] removed retired builtin services: {}", [r["name"] for r in stale])
    except Exception:
        logger.exception("[mcp] retire stale builtin services failed; they stay visible in pickers")

    # 必选能力补齐对账（幂等）：历史 Agent 的 principal 缺 memory service grant 的补上
    # （memory 是平台基础能力，运行时 _with_mandatory_services 兜底挂载，但能力面板
    # 回显靠 grants——不补则面板永远显示未勾选）。失败只 log 不阻断启动。
    try:
        from db import PostgresClient

        async with PostgresClient.pool.acquire() as conn:
            mem_id = await conn.fetchval("SELECT id FROM mcp_services WHERE name='memory'")
            if mem_id is not None:
                result = await conn.execute(
                    """
                    INSERT INTO mcp_grants(principal_id, grant_key, grant_value)
                    SELECT a.mcp_user_id, 'service', CAST($1 AS varchar)
                    FROM agents a
                    WHERE a.mcp_user_id IS NOT NULL
                      AND NOT EXISTS (
                          SELECT 1 FROM mcp_grants g
                          WHERE g.principal_id = a.mcp_user_id
                            AND g.grant_key = 'service' AND g.grant_value = CAST($1 AS varchar)
                      )
                    ON CONFLICT (principal_id, grant_key, grant_value) DO NOTHING
                    """,
                    str(int(mem_id)),
                )
                added = int(result.split()[-1]) if result and result.split()[-1].isdigit() else 0
                if added:
                    logger.info("[agent] backfilled mandatory memory grants: {}", added)
    except Exception:
        logger.exception("[agent] mandatory memory grant backfill failed; capability panel may show memory unchecked")

    # 先订阅、再全量加载：注册 pubsub handler + 启动订阅/对账，避免加载空窗期漏消息。
    import runtime_sync
    import runtime_handlers
    runtime_handlers.register_for_role(runtime_handlers.ROLE_MAIN)
    await runtime_sync.start()

    await model_metadata.init_cache()
    # 元数据迁移完成后发布首个一致目录快照；provider 注册/初始化只能看到该版本。
    await model_catalog.reload_from_db(reason="startup")

    # 模型规则模版缓存要在渠道配置之前灌好：渠道的 model_id 改写条目可能引用模版，
    # 缓存为空时引用会被当成「模版不存在」跳过。对账循环是先 sleep 再跑，指望它
    # 兜底会留下 60s 空窗——启动时首轮拉模型正好落在这个窗口里。
    import channel as channel_module
    try:
        channel_module.set_model_rule_template_cache(await PostgresClient.get_model_rule_templates())
    except Exception:
        logger.exception("[startup] 预载模型规则模版失败；模版引用将在首次对账后生效")

    # 灌渠道配置内存快照（get_providers 之后全部读内存，不再查库）。
    await config.Config.reload_from_db()

    # 灌 API Key 内存快照：鉴权是每请求必经路径，校验走内存不查库。必须在
    # runtime_sync 已订阅 EVENT_APIKEY 之后灌，后续写路径广播与 60s 对账才能
    # 增量维护这份快照；否则首轮对账前的请求会拿到空快照、把合法 Key 误判 401。
    await config.Config.refresh_api_keys_cache()

    # 市场同步域（渠道目录 / 版本目录 / 内容源 / 市场发布）→ services/market_sync。
    # 默认内嵌；MARKET_ENABLED（本机子进程）或 MARKET_REMOTE（在别处）时不跑。
    _market_tasks = {}
    if _market_sync_embedded():
        from services.market_sync.loops import startup_init as _mkt_init, start_loops as _mkt_loops
        await _mkt_init()
        _market_tasks = await _mkt_loops()

    # 记忆衰减扫描器（Agent 记忆域，随 Agent 面一起下线）。
    memory_decay_task = None
    if _AGENT_SURFACE_ENABLED:
        from user_platform import memory_service as _memory_service
        memory_decay_task = asyncio.create_task(
            _memory_service.decay_loop(), name="memory-decay"
        )

    # 回收上次进程崩溃/重启遗留的上传暂存目录：第①阶段收文件写盘半截就崩，
    # cleanup_job 没被调用，2GB 的半截文件留在 temp 里把磁盘吃满。内存 _jobs
    # 重启即空，孤儿目录只能靠启动时扫一遍暂存根目录回收（运行时再由 _maybe_sweep 兜底）。
    try:
        from user_platform.marketplace import upload_jobs
        upload_jobs.sweep_orphan_dirs()
    except Exception:
        logger.exception("[upload-jobs] orphan temp sweep failed")

    # Tokenizer 词表版本检查 + 模型元数据自动导入：归 LLM 定时面（llm.scheduler）。
    # 默认内嵌；LLM_SCHEDULER_ENABLED（本机子进程）或 LLM_SCHEDULER_REMOTE（在别处）时不跑。
    _llm_tasks = {}
    if _llm_scheduler_embedded():
        import tokenizer_vocab_check
        import model_metadata_auto_import
        _llm_tasks["tokenizer_vocab_check"] = asyncio.create_task(
            tokenizer_vocab_check.check_loop(), name="tokenizer-vocab-check"
        )
        _llm_tasks["model_metadata_auto_import"] = asyncio.create_task(
            model_metadata_auto_import.sync_loop(), name="model-metadata-auto-import"
        )

    # 启动时从 PG 预载所有内置 HF 词表到进程内存，避免首次估算时联网或读文件。
    # 这是一个 await 调用，但只在启动时执行一次，词表数量有限（<20）。
    import usage_utils
    try:
        # 一次性迁移：本地磁盘已有词表先导入 PG（幂等），再从 PG 预载。
        await usage_utils.migrate_local_vocabs_to_pg()
        await usage_utils.load_hf_tokenizers_from_pg()
    except Exception as e:
        logger.warning(f"[startup] 预载 HF 词表失败，估算将降级: {type(e).__name__}: {e}")

    # 渠道/账号加载已搬到 llm.gateway.providers_boot（请求面进程共用）。
    # main 不内嵌 gateway（填了 LLM_GATEWAY_URL、或 LLM_GATEWAY_ENABLED=true，
    # 即 /v1 由独立网关承载）时：
    #   仍要加载渠道/账号快照——console 的模型列表、admin 的渠道测试/账号状态都读它；
    #   但不启动定时循环（归 scheduler）、不做启动期在线认证（避免与服务器双打上游）。
    if _llm_gateway_standalone():
        logger.info("[gateway] /v1 由独立网关承载：加载只读快照，不跑循环/不做在线认证")
        await bootstrap_providers(run_loops=False, online_auth_init=False)
    else:
        await bootstrap_providers()



    # main 是否负责拉起其他服务进程。默认 true（单体/本地一把起）；false 时 main
    # 只做数据面，每个服务各自独立启动（python -m xxx / 各自容器）——进程启动不在
    # main 手里。see service_flags.main_supervise_enabled()。
    import service_flags as _sf_flags
    if _sf_flags.main_supervise_enabled():
        # 自身初始化完成后，把开着的 *_ENABLED 服务拉成子进程（幂等）。
        # **后台任务，不 await**：「等端口就绪」每个最多 60s，8 个全开会把 uvicorn 的
        # lifespan 卡住、整站不可用。main 先完成启动，子进程边起边就绪。
        async def _start_services_bg() -> None:
            try:
                from service_supervisor import start_enabled_services
                _spawned = await asyncio.get_running_loop().run_in_executor(
                    None, start_enabled_services
                )
                if _spawned:
                    logger.info(
                        "[supervisor] {}",
                        ", ".join(f"{r['name']}={r['action']}" for r in _spawned),
                    )
            except Exception:
                logger.exception("[supervisor] 拉起独立服务失败")

        asyncio.create_task(_start_services_bg(), name="service-supervisor")
    else:
        logger.info("[supervisor] MAIN_SUPERVISE=false：main 不拉起任何服务，"
                    "各服务需独立启动（python -m llm.gateway / llm.scheduler / "
                    "services.market_sync / services.device_sync / mcp_runtime / "
                    "node_server / agent_service_v2.workflow_worker / tunnel_server）")

    logger.info("服务启动完成")

    # 启动工作流调度器（2026-12-18 网关化后默认关闭：Agent/工作流域下线）。
    # 闸门 = agent.runner.scheduler_wanted()：库里存在声明了启用 cron 启动方式的
    # 工作流定义。恢复：设 AI_LUBRICANT_AGENT_SURFACE_ENABLED=true 并把顶层
    # `from agent_service_v2.runner import AgentTaskRunner, scheduler_wanted` 放回。
    if _AGENT_SURFACE_ENABLED:
        from agent_service_v2.runner import AgentTaskRunner, scheduler_wanted

        try:
            if await scheduler_wanted():
                AgentTaskRunner.start()
            else:
                logger.info("无定时工作流（无启用 cron 启动方式），工作流调度器不启动")
        except Exception:
            logger.exception("工作流调度器启动失败")

    if _AGENT_SURFACE_ENABLED:
        # 工作流队列（方案 B）……（2026-12-18 网关化后默认关闭）
        try:
            from agent_service_v2 import workflow_service, workflow_store

            await workflow_store.ensure_queue_columns()
            # 系统工作流（issue 生命周期）：幂等注入平台自持 def（user_platform 表已就绪），
            # 必须在内嵌工作循环起来之前——恢复/收尾的 run 都可能要用它。
            try:
                from agent_service_v2.system_workflows import ensure_system_def

                _sys_def_id = await ensure_system_def()
                if _sys_def_id:
                    logger.info("系统工作流 def 就绪 (id={})", _sys_def_id)
            except Exception:
                logger.exception("系统工作流 def 注入失败（issue 派发/收口退化为无系统 run）")
            # 服务重启时在跑的工作流 run：有 checkpoint 的原地续跑；dispatched 未起跑
            # 的退回队列（工作进程重声明）；running 无 checkpoint 的按 retry_on_reboot
            # 从头重跑。recover 的「续跑」直接起本地 task（主进程自己是执行进程）。
            relaunched = await workflow_store.recover_interrupted_runs()
            if relaunched:
                logger.info("服务重启工作流恢复：%d 条在跑的 run 已重新启动", relaunched)
            # 内嵌工作循环：WORKFLOW_WORKER_ENABLED=true 时由独立子进程执行，
            # main 只入队（否则 run 永远 queued——开关注释里已写明）。
            if _workflow_embedded_impl():
                _worker_stop = asyncio.Event()
                _WORKFLOW_WORKER["stop"] = _worker_stop
                _WORKFLOW_WORKER["worker"] = asyncio.create_task(
                    workflow_service.run_worker_loop("embedded-main", stop_event=_worker_stop),
                    name="workflow-worker-embedded",
                )
                logger.info("内嵌工作流工作循环已启动（concurrency=%d）",
                            workflow_service.WORKER_CONCURRENCY)
                # 周期收割心跳停摆的 run（独立工作进程崩溃后由主服务接管）。
                # 同时扫 waiting run（唤醒条件评估）——两个周期任务合并一个循环：
                # reaper 按 STALE_SECONDS（默认 180s）跑，waker 按 WAKER_POLL_INTERVAL
                # （默认 5s）跑；取较细的 5s 作循环节拍，reaper 用计数器降频。
                async def _workflow_reaper_loop() -> None:
                    waker_interval = max(1.0, workflow_service.WAKER_POLL_INTERVAL)
                    stale = max(30.0, workflow_service.WORKER_STALE_SECONDS)
                    reap_every = max(1, int(stale / waker_interval))
                    tick = 0
                    while not _worker_stop.is_set():
                        try:
                            await asyncio.wait_for(_worker_stop.wait(), timeout=waker_interval)
                            return
                        except asyncio.TimeoutError:
                            pass
                        tick += 1
                        try:
                            await workflow_service.wake_scan_once()
                        except Exception:  # noqa: BLE001
                            logger.exception("[workflow-waker] periodic wake scan failed")
                        if tick % reap_every == 0:
                            try:
                                await workflow_service.reap_stale_runs_once()
                            except Exception:  # noqa: BLE001
                                logger.exception("[workflow-reaper] periodic reap failed")
                _WORKFLOW_WORKER["reaper"] = asyncio.create_task(
                    _workflow_reaper_loop(), name="workflow-reaper")
            else:
                logger.info("内嵌工作循环已禁用（WORKFLOW_ENABLED/WORKFLOW_REMOTE）——"
                            "请确保有独立 `python -m agent_service_v2.workflow_worker` 在跑")
        except Exception:
            logger.exception("工作流队列/工作循环启动失败")

    # GA 后台 worker（reflect/autonomous）已随 D6 统一智能体收敛移除：
    # autonomous/reflect 概念不再需要——无人值守走工作流（workflow_worker），
    # 交互态与 CDP 直接起 run。

    # 授权扫描器：一次授权 = 用户在页面点「授权」（main 收请求）+ 后台轮询直到拿到 token，
    # 是同一个操作，必须在同一个进程内闭环。轮询状态存 PG（account_auth_states），
    # main 重启可续；调度器不再启动它。
    # 账号动作调度器（签到/额度同步/refresh_auth）仍是定时面，随 scheduler 走。
    from admin import start_auth_scanner, stop_auth_scanner, start_account_action_scheduler, stop_account_action_scheduler
    await start_auth_scanner()
    if _llm_scheduler_embedded():
        await start_account_action_scheduler()
    else:
        # scheduler 进程独立：定期把它的 last_run/last_result（Redis）拉回本进程内存，
        # 让任务注册表「上次执行」列跨进程仍可显示。
        async def _sync_sched_state() -> None:
            from admin import sync_scheduler_state_from_redis
            while True:
                try:
                    await asyncio.sleep(30)
                    await sync_scheduler_state_from_redis()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    logger.warning("[scheduler-sync] state sync failed: {}", exc)

        _llm_tasks["scheduler_state_sync"] = asyncio.create_task(
            _sync_sched_state(), name="scheduler-state-sync"
        )

    # MCP Runtime 已合并进主程序：进程内恢复活动插件（builtin 常驻 + custom 热加载），
    # 注册进 registry 内存单例。不再拉起独立子进程/回环。失败不阻断主服务启动。
    if _mcp_runtime_embedded():
        try:
            from mcp_runtime.startup import restore_active_plugins
            await restore_active_plugins()
        except Exception:
            logger.exception("[mcp-runtime] restore_active_plugins failed; MCP 能力可能不可用")

    # Start a small ledger reaper for editor sessions. Runtime release is best
    # effort; the DB transition is authoritative and preserves history.
    editor_session_reaper: asyncio.Task | None = None

    async def _reap_editor_sessions() -> None:
        interval = max(60, int(os.environ.get("EDITOR_SESSION_REAPER_INTERVAL", "300")))
        pending_timeout = max(60, int(os.environ.get("EDITOR_SESSION_PENDING_TIMEOUT", "1800")))
        idle_timeout = max(300, int(os.environ.get("EDITOR_SESSION_IDLE_TIMEOUT", "86400")))
        while True:
            try:
                await asyncio.sleep(interval)
                from user_platform.node_client import get_local_node_client

                closed = await PostgresClient.reap_stale_editor_sessions(
                    pending_timeout_seconds=pending_timeout,
                    idle_timeout_seconds=idle_timeout,
                )
                client = get_local_node_client()
                for session in closed:
                    node_session_id = (session.get("node_session_id") or "").strip()
                    if not node_session_id:
                        continue
                    try:
                        await client.delete_node_session(node_session_id)
                    except Exception as exc:  # noqa: BLE001
                        logger.warning("[editor-session-reaper] release {} failed: {}", node_session_id, exc)
                if closed:
                    logger.info("[editor-session-reaper] closed {} stale sessions", len(closed))
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.warning("[editor-session-reaper] cycle failed: {}", exc)

    editor_session_reaper = asyncio.create_task(_reap_editor_sessions(), name="editor-session-reaper")

    # 节点绑定对账已归 services/device_sync.loops。
    # Agent 附件生命周期：active 过期 → expired（留续期窗口，不删文件）；
    # expired 超过宽限期 → purged + 删 object_store 物理文件（workspace_ref 不删，
    # 那是 agent 自己的工作区文件）。幂等，见 attachment_store.sweep_expired。
    attachment_sweeper: asyncio.Task | None = None

    async def _sweep_attachments() -> None:
        interval = max(300, int(os.environ.get("ATTACHMENT_SWEEP_INTERVAL", "3600")))
        while True:
            try:
                await asyncio.sleep(interval)
                import attachment_store
                await attachment_store.sweep_expired()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.warning("[attachment-sweeper] cycle failed: {}", exc)

    attachment_sweeper = asyncio.create_task(_sweep_attachments(), name="attachment-sweeper")

    # 会话运行时状态注册表空闲回收（Agent 会话域，随 Agent 面一起下线）。
    # 内存实例（实例本身只有几百字节，TTL 是护栏不是救命的；写穿保证 DB 始终有
    # 最新值，逐出后下次触碰从 DB 装回即收敛）。busy 判断除注册表自身标记外再并
    # 入两个入口的 _CONV_TASKS，避免漏回收正在跑但忘打标记的会话。
    session_state_sweeper: asyncio.Task | None = None

    def _extra_session_busy(conv_id: str) -> bool:
        for mod_name in ("agent_service_v2.api", "agent_service_v2.cdp_chat_service"):
            try:
                import importlib
                tasks = getattr(importlib.import_module(mod_name), "_CONV_TASKS", None)
                t = tasks.get(conv_id) if tasks else None
                if t is not None and not t.done():
                    return True
            except Exception:  # noqa: BLE001 — 模块未导入/无该表按不 busy
                continue
        return False

    async def _sweep_session_state() -> None:
        interval = max(300, int(os.environ.get("SESSION_STATE_SWEEP_INTERVAL", "300")))
        while True:
            try:
                await asyncio.sleep(interval)
                from agent_service_v2 import conversation_state
                conversation_state.sweep(ttl_seconds=1800.0, extra_busy=_extra_session_busy)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.warning("[session-state-sweeper] cycle failed: {}", exc)

    if _AGENT_SURFACE_ENABLED:
        session_state_sweeper = asyncio.create_task(
            _sweep_session_state(), name="session-state-sweeper"
        )

    orphan_reservation_reaper: asyncio.Task | None = None

    async def _reap_orphan_reservations_loop() -> None:
        interval = max(60, int(os.environ.get("ORPHAN_RESERVATION_REAP_INTERVAL", "60")))
        while True:
            try:
                await asyncio.sleep(interval)
                await LimitManager.reap_orphan_reservations()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.warning("[limit-reservation] orphan reap cycle failed: {}", exc)

    if _llm_scheduler_embedded():
        orphan_reservation_reaper = asyncio.create_task(
            _reap_orphan_reservations_loop(), name="orphan-reservation-reaper",
        )

    loop_lag_probe: asyncio.Task | None = None

    async def _loop_lag_probe() -> None:
        # 事件循环阻塞探针：单进程单事件循环下，任何同步阻塞（同步 IO、CPU 密集、
        # 大 json.dumps、time.sleep）会拖住整个循环，毫秒级接口偶发超时就是签名
        # （[req] 平时 7ms 偶尔几百 ms）。每秒心跳一次，实际唤醒晚于预期即说明循环
        # 被占。阈值 LOOP_LAG_THRESHOLD_MS（默认 200ms）。
        threshold_ms = max(50, int(os.environ.get("LOOP_LAG_THRESHOLD_MS", "200")))
        while True:
            t = time.perf_counter()
            try:
                await asyncio.sleep(1.0)
            except asyncio.CancelledError:
                raise
            lag_ms = (time.perf_counter() - t - 1.0) * 1000
            if lag_ms > threshold_ms:
                logger.warning(
                    "[loop-lag] event loop blocked {:.0f}ms (threshold {}ms)",
                    lag_ms, threshold_ms,
                )

    loop_lag_probe = asyncio.create_task(_loop_lag_probe(), name="loop-lag-probe")
    # 创空间保活 / 载体保活已归 services/device_sync.loops。

    # 局域网发现（UDP 广播应答，见 lan_discovery.py / docs/lan-discovery.md）。
    # 失败只 warning 不阻断启动；loopback HTTP bind 时自动抑制响应。
    try:
        from lan_discovery import start_lan_discovery

        await start_lan_discovery()
    except Exception:
        logger.exception("[lan-discovery] startup failed; main service continues")

    yield

    # 节点控制面子进程：先停它，避免主服务退场时它还在服务节点连接。
    try:
        from node_server.wiring import shutdown as node_server_shutdown
        await node_server_shutdown()
    except Exception:
        logger.exception("[node-server] supervisor shutdown failed")

    try:
        from lan_discovery import stop_lan_discovery

        await stop_lan_discovery()
    except Exception:
        logger.exception("[lan-discovery] shutdown failed")

    if orphan_reservation_reaper:
        orphan_reservation_reaper.cancel()
        try:
            await orphan_reservation_reaper
        except asyncio.CancelledError:
            pass
    if loop_lag_probe:
        loop_lag_probe.cancel()
        try:
            await loop_lag_probe
        except asyncio.CancelledError:
            pass
    if attachment_sweeper:
        attachment_sweeper.cancel()
        try:
            await attachment_sweeper
        except asyncio.CancelledError:
            pass
    if session_state_sweeper:
        session_state_sweeper.cancel()
        try:
            await session_state_sweeper
        except asyncio.CancelledError:
            pass
    # 未释放的连接、provider.close 长连接收尾）都不会让 Ctrl+C 无声挂死——
    # 超时后记录告警并继续下一步，保证进程一定能退出。
    async def _shutdown_step(name: str, coro, timeout: float = 5.0):
        try:
            await asyncio.wait_for(coro, timeout=timeout)
        except asyncio.TimeoutError:
            logger.warning(f"[shutdown] {name} 超时 {timeout}s，跳过继续关闭")
        except Exception as e:
            logger.warning(f"[shutdown] {name} 失败: {e}")

    import runtime_sync
    await _shutdown_step("runtime_sync", runtime_sync.stop())
    await _shutdown_step("auth_scanner", stop_auth_scanner())
    await _shutdown_step("account_action_scheduler", stop_account_action_scheduler())
    if _AGENT_SURFACE_ENABLED:
        from agent_service_v2.runner import AgentTaskRunner

        await _shutdown_step("agent_task_runner", AgentTaskRunner.stop())

    # 工作流工作循环：先置 stop（不再声明新 run），再等在跑的 run 收尾——
    # run_worker_loop 的 finally 会 drain 在跑的 run（它们各自把状态写成终态）。
    # 超时兜底：卡死的 run 也不许拖住进程退出，留给下次启动的 reaper 收割。
    try:
        _wstop = _WORKFLOW_WORKER.get("stop")
        _wtask = _WORKFLOW_WORKER.get("worker")
        _rtask = _WORKFLOW_WORKER.get("reaper")
        if _wstop is not None:
            _wstop.set()
        if _rtask is not None:
            _rtask.cancel()
            with suppress(asyncio.CancelledError):
                await _rtask
        if _wtask is not None:
            await _shutdown_step("workflow_worker", _wtask, timeout=30.0)
    except Exception:
        logger.exception("[workflow-worker] shutdown failed")

    await _shutdown_step("model_client_pool", ModelClientPool.stop())
    await _shutdown_step("request_log_writer", request_log_writer.stop(), timeout=10.0)
    try:
        from request_payload_writer import payload_writer
        await _shutdown_step("request_payload_writer", payload_writer.stop(), timeout=10.0)
    except Exception:
        logger.exception("[request-payload-writer] shutdown failed")
    if _AGENT_SURFACE_ENABLED:
        try:
            from agent_service_v2 import conversation_store
            _conv_client = getattr(conversation_store, "_client", None)
            if _conv_client is not None:
                await _shutdown_step("conversation_store", _conv_client.close(), timeout=10.0)
                conversation_store.attach_client(None)
        except Exception:
            logger.exception("[conversation_store] shutdown failed")
    try:
        import user_platform
        await _shutdown_step("user_platform", user_platform.close())
    except Exception:
        logger.exception("[user-platform] shutdown failed")
    try:
        from user_platform import notify_core
        await _shutdown_step("notify_worker", notify_core.stop())
    except Exception:
        logger.exception("[notify] outbox worker shutdown failed")
    try:
        from user_platform import session_sync_worker
        await _shutdown_step("env_sync_worker", session_sync_worker.stop())
    except Exception:
        logger.exception("[env-sync] session sync worker shutdown failed")
    for _cat_task in ((_market_tasks or {}) | (_device_tasks or {}) | (_llm_tasks or {})).values():
        if _cat_task is not None:
            _cat_task.cancel()

    await _shutdown_step("postgres", PostgresClient.close())
    from rd import JdbcClient as _JdbcClient
    await _shutdown_step("redis_pool", _JdbcClient.close(), timeout=5.0)
    logger.info("服务关闭")


app = FastAPI(
    title="Multi-Model Proxy",
    description="OpenAI Compatible API",
    lifespan=lifespan
)

# ── OpenAPI 规格加工：线上 GET /openapi.json 与离线导出共用 ───────────────────
# FastAPI 默认吐出的 tag 是路由文件里声明的英文名（admin / agent / ...），粒度粗、
# 对外读者不友好。这里覆盖 app.openapi()：走 server/openapi_tags.decorate_spec 把
# tag 切成「一级域 / 二级模块」的中文两级目录，与 scripts/export_openapi.py 离线导出
# 的 docs/openapi.json 走**同一份逻辑**，两处产物一致，不会漂移。
# 失败时回退原始规格——文档加工失败绝不阻塞服务正常响应。
_app_raw_openapi = app.openapi
try:  # openapi_tags 在 server/ 下；运行时 sys.path 已含 server（见 bootstrap）
    from openapi_tags import decorate_spec as _decorate_openapi_spec
except Exception:  # 模块缺失/循环导入时退回原样，不阻塞服务启动
    _decorate_openapi_spec = None
    logger.warning("[openapi] server/openapi_tags 载入失败，/openapi.json 将使用原始英文 tag")


def _openapi_with_cn_tags() -> dict:
    spec = _app_raw_openapi()
    if _decorate_openapi_spec is not None:
        try:
            return _decorate_openapi_spec(spec)
        except Exception:
            logger.exception("[openapi] tag 加工失败，回退原始规格")
    return spec


app.openapi = _openapi_with_cn_tags


@app.middleware("http")
async def _capture_user_session_cookie(request, call_next):
    """把当前请求的 C 端 session cookie 存入 contextvar，供 admin._require_admin
    做「C 端 session + role==admin」主鉴权（141 处调用点无需改签名）。

    同时记录每个请求的总耗时（method path status dur_ms），用于排查
    「大量接口都 300+ms」这类公共慢点：admin 与 C 端接口都不进 request_logs
    （那套只覆盖模型请求），这里补一条 loguru 行，控制台直接可见分布。
    """
    import time as _time
    _start = _time.perf_counter()
    try:
        from admin import set_current_user_cookie
        from user_platform.session import USER_SESSION_COOKIE
        set_current_user_cookie(request.cookies.get(USER_SESSION_COOKIE))
    except Exception:
        pass
    response = await call_next(request)
    _dur_ms = (_time.perf_counter() - _start) * 1000
    try:
        from loguru import logger
        logger.info(
            "[req] {} {} {} {:.0f}ms",
            request.method, request.url.path, response.status_code, _dur_ms,
        )
    except Exception:
        pass
    return response


# ── 前端产物缓存策略 + 静态压缩 ─────────────────────────────────────────────
# 打包后 JS/CSS/字体全带内容 hash，旧构建的文件会被直接删掉，而 index.html
# 本身不带 hash。若 HTML 被浏览器按启发式缓存复用，旧页面就会去请求已经消失
# 的 hash 文件 —— 懒加载分块 404 → React.lazy 抛错 → 没有 ErrorBoundary 时
# 整棵树卸载 = 白屏（线上日志里出现过整批 index-B4gZWLc9.js 404）。
# 因此：HTML 必须回源校验；带 hash 的 assets 可以长缓存；其余静态短缓存。
_HASHED_ASSET_RE = re.compile(r"-[A-Za-z0-9_-]{8,}\.[A-Za-z0-9]+$")


@app.middleware("http")
async def _frontend_cache_control(request, call_next):
    response = await call_next(request)
    try:
        path = request.url.path
        if path.startswith("/admin-static/"):
            if path.endswith(".html"):
                # 打包一次换一次内容，必须让浏览器每次都回源拿最新版。
                policy = "no-cache"
            elif "/assets/" in path and _HASHED_ASSET_RE.search(path.split("?")[0]):
                # 文件名自带内容指纹，变了就是新 URL，可以放心存一年。
                policy = "public, max-age=31536000, immutable"
            else:
                # iconfont.js / 验证码 wasm 等无指纹静态：短缓存，便于更新。
                policy = "public, max-age=3600"
            response.headers["Cache-Control"] = policy
        elif response.headers.get("content-type", "").startswith("text/html"):
            # SPA 回退（/console、/ops/... 等直接刷新拿到的也是 index.html）。
            response.headers["Cache-Control"] = "no-cache"
    except Exception:
        pass
    return response


_GZIP_CONTENT_TYPES = (
    "text/",
    "application/javascript",
    "application/json",
    "application/manifest+json",
    "application/xml",
    "image/svg+xml",
)


class _TypedGZipResponder(_GZipResponder):
    """按 Content-Type 决定是否 gzip。

    Starlette 自带的 GZipMiddleware 会无差别压缩，而 SSE（text/event-stream）
    的事件会被攒进 gzip 缓冲再 flush，长对话事件流会被延迟/打散；已带
    content-encoding 的响应也不该二次压缩。这两种情况都在 response.start 上
    一次性判定为「直通」。
    """

    async def send_with_gzip(self, message):
        await super().send_with_gzip(message)
        if message["type"] == "http.response.start" and not self.content_encoding_set:
            ct = Headers(raw=self.initial_message["headers"]).get("content-type", "").lower()
            # SSE 命中 text/ 前缀也必须排除：事件流被 gzip 攒批会延迟长对话输出。
            compressible = ct.startswith(_GZIP_CONTENT_TYPES) and not ct.startswith("text/event-stream")
            if not compressible:
                # 置 True 即走进 Starlette 的「已有编码 → 原样透传」分支。
                self.content_encoding_set = True


class _SelectiveGZipMiddleware(_GZipMiddleware):
    """文本类响应 gzip：首屏 3MB 的 JS/CSS/HTML 压到 1/4 左右；SSE 直通。"""

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and "gzip" in Headers(scope=scope).get("accept-encoding", "").lower():
            responder = _TypedGZipResponder(self.app, self.minimum_size, compresslevel=self.compresslevel)
            await responder(scope, receive, send)
            return
        await self.app(scope, receive, send)


# 放在 CORS 之前 add：Starlette 后加的在更外层，这样 CORS（含预检短路）
# 仍是最外层，gzip 只处理真正回源的响应。
app.add_middleware(
    _SelectiveGZipMiddleware,
    minimum_size=1024,
    compresslevel=6,
)


# CORS：/api/v1/users/* 等 C 端接口挂在主 app 上。原生客户端不受 CORS 限制，
# 但浏览器（含移动端 Web 预览 http://localhost:11180/11190）跨域且带 session
# cookie 请求时，必须回显具体 Origin —— allow_credentials=True 下不能用 "*"。
# 默认放行本机任意端口的 localhost/127.0.0.1（开发预览）；生产环境用
# MAIN_CORS_ORIGINS（逗号分隔的完整来源）追加正式域名。
_main_cors_origins = [
    o.strip()
    for o in os.environ.get("MAIN_CORS_ORIGINS", "").split(",")
    if o.strip()
]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_main_cors_origins,
    allow_origin_regex=r"https?://(localhost|127\.0\.0\.1)(:\d+)?",
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")
app.include_router(admin_router)

# 平台对外接口（/platform/v1/*）：用「平台接口密钥」鉴权（scope 化权限），与 /admin 的
# 会话鉴权完全隔离——这里不认 admin 会话 cookie / Bearer admin token。必须在 SPA
# catch-all 之前挂载，且 /platform 已进 _API_PREFIXES（未命中路由时返回 404 而非页面）。
from platform_api import router as platform_api_router
app.include_router(platform_api_router)

# 外部供应商框架导入（New API 等）：预览/提交路由。挂 admin 门禁，必须在 SPA catch-all 之前。
from channel_importer_api import router as channel_importer_router
app.include_router(channel_importer_router)

# 供应商/模型域管理接口（/admin/providers* 等）由 main 承载。main 已加载
# Config/渠道/模型/元数据全量内存快照，写路径落库后经 runtime_sync 广播 Redis，
# 其它进程（gateway/scheduler/其它 main）订阅 + 60s 对账保持一致——与其它 admin
# 接口同一套机制，不存在跨进程不一致。
#
# 历史教训：这组接口曾被拆到 llm-scheduler 进程内挂的「控制面 HTTP」。但该进程与
# 模型刷新/账号体检/定时检测/授权扫描等定时循环**共用同一个 asyncio 事件循环**，
# 任一循环里的同步阻塞（time.sleep / 同步 HTTP / 同步浏览器驱动）都会冻住整个进程，
# 连带把供应商管理页卡住几十秒（/admin/providers/* 偶发超时即此因）。故把写入口收回
# main：main 不跑这些 LLM 定时循环，不会被冻。server/control_plane.py 的拆分工具仍
# 保留供测试/参考，但生产不再从 main 摘除这些路由。
# 桌面上游型 OAuth 的本机回调（127.0.0.1:{port}/oauth/callback）。必须在 SPA catch-all
# 之前注册；/oauth 也进 _API_PREFIXES，未命中路由时返回 404 而不是回退 SPA 页面。
app.include_router(admin_loopback_router)


# FastAPI's APIRoute, unlike Starlette's Route, does not auto-add HEAD to a
# GET route. The SPA catch-all below is GET-only, so answer root health probes
# explicitly rather than returning 405.
@app.head("/", include_in_schema=False)
async def home_head() -> None:
    return None


@app.get("/admin-authz", include_in_schema=False)
async def admin_authz(request: Request):
    """nginx ``auth_request`` 的鉴权子请求：只验身份，不做业务。

    供应商管理接口（/admin/providers* 等）由 nginx 转发到 LLM 控制面网关
    （llm-scheduler 内挂的 HTTP）。控制面自身不鉴权——nginx 先把本端点当
    auth_request 打一遍：200 放行并把身份头转给控制面，401/403 直接拒绝。

    复用 admin 的同一套校验（C 端 session cookie + role==admin，应急 Bearer
    admin token），保证与 main 上的其它 admin 接口口径一致。返回的身份头
    ``X-Authz-User-Id`` / ``X-Authz-Is-Admin`` 由 nginx 用 auth_request_set
    取出后注入控制面请求；客户端伪造的同名头会被 nginx 覆盖。
    """
    from fastapi.responses import Response
    import admin as _admin

    authorization = request.headers.get("Authorization")
    ident = await _admin._require_admin_or_user(authorization)
    user_id, is_admin = ident
    return Response(
        status_code=200,
        headers={
            "X-Authz-User-Id": user_id,
            "X-Authz-Is-Admin": "true" if is_admin else "false",
        },
    )


@app.get("/_debug/tasks", include_in_schema=False)
async def debug_tasks(fmt: str = "text"):
    """卡死诊断：dump 当前事件循环里所有 asyncio 任务的栈。

    专为「进程活着但请求全卡、必须重启」这类死锁/永久挂起排查设计：
    - 不走鉴权、不碰 Redis / DB / 上游，只读内存中的 asyncio.all_tasks()，
      因此即使 Redis 连接池或某把锁把业务全卡死，这个端点自身仍能响应。
    - 输出每个 task 的名字、是否 done、以及它当前挂起在哪一帧（文件:行 函数）。
      卡死时打开 /_debug/tasks，看大量 task 停在同一行即是真凶。

    fmt=json 返回结构化；默认 text 便于直接肉眼看。
    """
    tasks = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
    dumped: list[dict] = []
    for t in tasks:
        frames = []
        # get_stack 返回该协程当前挂起点的调用栈（最外层在前）。
        for frame in t.get_stack():
            code = frame.f_code
            frames.append({
                "file": code.co_filename,
                "line": frame.f_lineno,
                "func": code.co_name,
            })
        dumped.append({
            "name": t.get_name(),
            "done": t.done(),
            "stack": frames,
        })
    # 按「最内层挂起帧」聚合，方便一眼看出多少 task 卡在同一处。
    from collections import Counter
    hotspots = Counter()
    for d in dumped:
        if d["stack"]:
            leaf = d["stack"][-1]
            hotspots[f"{leaf['file']}:{leaf['line']} {leaf['func']}"] += 1

    if fmt == "json":
        return JSONResponse({
            "task_count": len(dumped),
            "hotspots": hotspots.most_common(),
            "tasks": dumped,
        })

    lines = [f"total_tasks={len(dumped)}", "", "== 挂起热点（task 数 x 位置）=="]
    for loc, cnt in hotspots.most_common():
        lines.append(f"  {cnt:4d}  {loc}")
    lines.append("")
    lines.append("== 每个 task 的栈 ==")
    for d in dumped:
        lines.append(f"[{d['name']}] done={d['done']}")
        for fr in d["stack"]:
            lines.append(f"    {fr['file']}:{fr['line']} {fr['func']}")
        lines.append("")
    return PlainTextResponse("\n".join(lines))


# ── LLM 请求面（/v1 全部端点 + 重试编排 + 流工具）──────────────
# 实现已搬到 llm/gateway/endpoints.py：内嵌部署时 register_on(app) 挂回主 app，
# 独立部署时由 uvicorn llm.gateway.app:app 承载。下面 reverse-import 保留
# main 模块级的旧名字（lifespan/agent/测试仍在引用）。
from llm.gateway.endpoints import (  # noqa: E402
    router as gateway_router,
    register_on as register_gateway_routes,
    validate_api_key,
    _extract_api_key,
    _acquire_api_key_limit,
    _release_api_key_limit,
    _recheck_api_key_state,
    _openai_error,
    _API_DOC_PATHS,
    _is_api_doc_path,
    _api_docs_gate,
    _error_message_from_detail,
    _openai_error_type_for_status,
    _anthropic_error_type_for_status,
    openai_http_exception_handler,
    openai_validation_exception_handler,
    _context_parts,
    _build_reservation_body,
    _requested_output_tokens,
    _maybe_await,
    _get_model_info,
    _validate_context_budget,
    validate_upstream_context_budget,
    _validate_context_budget_for_parts,
    _record_api_key_usage,
    _finalize_request_success_stats,
    _outputs_text,
    _request_max_tokens,
    _validate_chat_request,
    _actual_model_from_route,
    _extract_response_model,
    _response_with_public_model,
    _stream_chunk_with_public_model,
    _log_request,
    _update_request_log,
    _schedule_update_request_log,
    _finalize_after_route_log_id,
    _schedule_finalize_request_log,
    _schedule_log_request,
    _log_notification,
    _schedule_notification,
    _client_ip,
    _build_security_block_log_data,
    _record_security_block,
    _new_request_id,
    _client_header,
    _extract_client_session_context,
    _parse_codex_turn_metadata,
    _extract_provider_request_identity,
    _first_user_content,
    _enforce_api_key_usage_limit,
    _notify_usage_threshold,
    _enforce_parent_constraints,
    _task_id_for_editor_session,
    _validate_editor_request_context,
    _validate_task_request_context,
    _resolve_request_context,
    _build_channel_attempt_log,
    _ensure_route_log_id,
    _acquire_client_with_routing_timing,
    _enqueue_started_log,
    _finalize_channel_attempt_log,
    _finalize_failed_attempt,
    _append_channel_retry_attempt,
    _channel_retry_total_duration,
    _is_transient_request_exception,
    _inner_retry_limit,
    _inner_retry_extra_status_codes,
    _should_inner_retry,
    _record_attempt_failure_to_pool,
    _handle_attempt_failure,
    _api_key_name,
    _sanitize_headers,
    _json_response_headers,
    _request_stream_enabled,
    _detect_header_client_type,
    _content_text,
    _detect_message_client_type,
    _detect_body_client_type,
    _detect_client_type,
    CLIENT_PRESET_LABELS,
    _client_label,
    _api_key_thinking_config,
    _thinking_config_supports_client,
    _thinking_config_mode,
    _inject_thinking_for_protocol,
    _apply_api_key_thinking,
    _resolve_compress_candidates,
    _prepare_client_request_body,
    _has_first_token_content,
    _stream_response_headers,
    _openai_stream_error_chunk,
    StreamStartedChannelError,
    _stream_error_from_exception,
    _prepend_stream_chunk,
    _prime_stream_before_response,
    _chunk_is_done_only,
    _normalize_usage_before_done,
    _duration_ms,
    _last_route_field,
    _last_route_first_token_ms,
    _last_route_response_headers,
    _last_route_upstream_status,
    _append_limited_router_response,
    _normalize_usage,
    _usage_value,
    _usage,
    UPSTREAM_ZERO_COMPLETION_MESSAGE,
    _usage_has_zero_completion,
    _raise_zero_completion_usage,
    _response_has_content,
    _append_content_text,
    _collect_response_content_text,
    _extract_response_content_text,
    _intercepted_by_output_rule,
    _attempt_failure_status,
    _validate_upstream_usage_payload,
    _chunk_has_stream_content,
    _validate_stream_completion,
    _zero_usage,
    _stream_payloads,
    _collect_stream_response_content_text,
    _merge_usage_dict,
    _extract_usage_payload,
    _usage_from_stream_chunk,
    _accumulate_stream_usage,
    _new_stream_summary,
    _new_stream_log_body,
    _append_stream_log_body,
    _append_stream_summary,
    _stream_summary_to_openai_response,
    _collect_non_stream_result,
    list_models,
    _DISABLED_EFFORTS,
    _normalize_openai_effort,
    _normalize_anthropic_effort,
    _convert_thinking_for_protocol,
    _build_protocol_kwargs,
    _post_process_anthropic_kwargs,
    _responses_access_error,
    _raise_responses_route_error,
    _validate_responses_request,
    dispatch_entry,
    chat_completions,
    _parse_error_detail,
    _as_lower_str_list,
    _as_int_set,
    _is_protocol_parameter_error,
    _canonical_context_overflow_exception,
    _is_non_retryable_upstream_error,
    _attach_last_route,
    RETRYABLE_CLIENT_MESSAGE,
    TERMINAL_ERROR_MESSAGES,
    _retryable_client_error_detail,
    _terminal_429_from_last_error,
    _overflow_window_from_last_error,
    _RETRYABLE_CODES,
    _retry_after_for_code,
    _terminal_client_error,
    _retryable_client_status,
    _run_group_fallback_pipeline,
    _run_request_orchestrator,
    _chat_with_retry_for_model,
    _chat_with_retry,
    responses_api,
    anthropic_messages,
    billing_usage,
    token_count,
    _model_output_modalities,
    _media_generation_kwargs,
    _tts_generation_kwargs,
    _audio_content_type,
    _tts_result_response,
    _media_generation_with_retry,
    _tts_generation_with_retry,
    _embedding_generation_kwargs,
    _embedding_with_retry,
    _media_generation_endpoint,
    _tts_endpoint,
    images_generations,
    videos_generations,
    audio_speech,
    embeddings_endpoint,
    _embeddings_endpoint,
)

# 纯数据面模式（main 不内嵌 gateway）：/v1 路由仍挂在 main 上，但拆分时实现体
# 是「转发到网关」（gateway_url：本机子进程 8002 或远端地址）——客户端永远只打
# main 一个地址，转发由服务端消化。此前拆分时不挂 /v1，POST 落到 GET-only SPA
# 兜底 → 405 {"detail":"Method Not Allowed"}（前端 /v1 直打 main 的链路全断）。
from llm.gateway.endpoints import register_forward_on as _register_gateway_forward
from service_flags import main_proxy_enabled as _main_proxy_enabled
if _llm_gateway_standalone():
    if not _main_proxy_enabled():
        # MAIN_PROXY=false：nginx 直连网关，main 不挂 /v1（也不内嵌）。
        logger.info("[gateway] MAIN_PROXY=false：/v1 由 nginx 直连网关承载，main 不挂载")
    else:
        from service_flags import gateway_url as _gw_url_impl
        try:
            _gw_url = _gw_url_impl()
        except ValueError as _exc:  # REMOTE=true 却无地址：配置错误，启动即暴露
            logger.error("[gateway] {}", _exc)
            _gw_url = ""
        if _gw_url:
            _register_gateway_forward(app, _gw_url)
            logger.info("[gateway] 拆分模式：/v1 转发到 {}", _gw_url)
        else:
            logger.warning("[gateway] gateway_embedded=True 但 gateway_url() 为空，"
                           "main 未挂载 /v1 路由（异常配置：拆分服务未起又无地址）")
else:
    register_gateway_routes(app)



# ── 2026-12-18 网关化：Agent / MCP / 工作流面下线 ───────────────────────────
# 主服务只保留 LLM 网关（/v1、/admin、/platform、/api/v1 兼容层登录）与可选的
# MCP runtime 转发。以下入口不再挂载：
#   agent_service_v2.api / .realtime / .llm_config_api / .cdp_chat_service
#   mcp.api（/mcp 管理面）
# 包与代码原地保留（便于回滚与后续清理），只是不再 include 路由。要恢复：把
# 上面几段 include_router 放回来即可（见 .archive/gateway-only-2026-12-18/）。
_AGENT_SURFACE_ENABLED = (os.environ.get("AI_LUBRICANT_AGENT_SURFACE_ENABLED") or "").strip().lower() in {
    "1", "true", "yes", "on",
}
if _AGENT_SURFACE_ENABLED:
    from agent_service_v2.api import router as agent_router

    app.include_router(agent_router)

    # 统一实时网关：一条 WS 承载 agent/chat/task 等业务频道的订阅与发送。
    from agent_service_v2.realtime import router as agent_realtime_router

    app.include_router(agent_realtime_router)

    from agent_service_v2.llm_config_api import router as agent_llm_config_router

    app.include_router(agent_llm_config_router)

    # CDP 网页对话的 client-scoped API。
    from agent_service_v2.cdp_chat_service import router as agent_client_router

    app.include_router(agent_client_router)

    from mcp.api import router as mcp_router

    app.include_router(mcp_router)
else:
    logger.info("[gateway-only] Agent / MCP 管理面未挂载"
                "（设 AI_LUBRICANT_AGENT_SURFACE_ENABLED=true 可恢复）")

# MCP Runtime 合并进主程序：SSE 网关（对外，token 鉴权）+ 管理 API（各路由自带
# _require_admin）。原独立子进程（supervisor + 回环）已退役，改为进程内挂载；插件在
# 主 lifespan 里 restore_active_plugins() 注册进 registry 内存单例。
# （注：这里的「回环」是 mcp-runtime 当年自己的端口，与节点控制面无关——
#  控制面（D1 后）已并入本进程，WS /ws/node 由 uvicorn 承载，见 lifespan 的
#  node_server.wiring.startup。）
from fastapi import WebSocket as _FastApiWebSocket
from mcp_runtime.sse_gateway import router as mcp_runtime_sse_router
from mcp_runtime.sse_gateway import device_ws as _device_ws_handler
from mcp_runtime.admin_api import router as mcp_runtime_admin_router

# MCP runtime 路由：默认内嵌；MCP_RUNTIME_ENABLED（本机子进程）或填了
# MCP_RUNTIME_URL / MCP_RUNTIME_REMOTE（在别处）时，main 上挂**转发路由**
# （mcp_runtime.forward：HTTP 全方法流式透传 + WebSocket 双向泵），把 /mcp/*
# 原样转给独立进程（python -m mcp_runtime，默认端口 8005）——客户端仍只打
# main 一个地址。此前拆分时直接不挂，POST 落 GET 兜底 → 405，管理端 MCP 页全断。
from service_flags import mcp_url as _mcp_url_impl
if _mcp_runtime_embedded():
    app.include_router(mcp_runtime_sse_router)
    app.include_router(mcp_runtime_admin_router)
elif not _main_proxy_enabled():
    # MAIN_PROXY=false：nginx 直连 mcp-runtime，main 不挂 /mcp
    logger.info("[mcp-runtime] MAIN_PROXY=false：/mcp/* 由 nginx 直连承载，main 不挂载")
else:
    try:
        _mcp_target = _mcp_url_impl()
    except ValueError as _exc:
        logger.error("[mcp-runtime] {}", _exc)
        _mcp_target = ""
    if _mcp_target:
        from mcp_runtime.forward import register_forward_on as _register_mcp_forward
        _register_mcp_forward(app, _mcp_target)
        logger.info("[mcp-runtime] 拆分模式：/mcp/* 转发到 {}", _mcp_target)
    else:
        logger.warning("[mcp-runtime] 非内嵌但 mcp_url() 为空，main 未挂载 /mcp/* "
                       "（异常配置：拆分服务未起又无地址）")


# 旧版 app 的根级别名（ws://host/ws/device → /mcp/device-control/ws/device）。
# 只在**内嵌**时挂：拆分模式下真实 handler 所在的 registry 在独立进程里，
# main 本地调是空转；拆分时的同名转发已由 mcp_runtime.forward 挂载。
if _mcp_runtime_embedded():
    @app.websocket("/ws/device")
    async def _device_ws_root_alias(websocket: _FastApiWebSocket):
        """旧版 app 拨的是 `ws://host/ws/device`（无 `/mcp` 前缀），而真实路由在
        `/mcp/device-control/ws/device`——路径不匹配，app 永远 403、卡在「连接中」。
        这里挂一条根级别名兜底到同一 handler，旧 app 不重装、重启服务即连。
        新版 app 已改拨规范路径，本别名仅为存量兼容。
        """
        await _device_ws_handler(websocket, "device-control")


# 资源镜像（skill / 插件）：服务端把市场资源 clone 成 tar.gz 存档，节点按 digest
# 命中缓存后按需拉取。fetch 端点不走 admin 鉴权（节点用 mirror token），其余管理
# 路由各自 _require_admin。
from resources_api import router as resources_router

app.include_router(resources_router)


# 健康检查只在**内嵌**时挂本进程版（拆分模式下 /mcp/* 已由转发路由承接，
# /mcp/health 会转给真实 runtime，返回的是拆分服务自身的健康态）。
if _mcp_runtime_embedded():
    @app.get("/mcp/health", include_in_schema=False)
    async def mcp_runtime_health() -> dict:
        return {"ok": True, "service": "mcp-runtime"}

# Optional upstream platform routes (/api/v1/users). Disabled by default;
# mounted only when AI_LUBRICANT_COMPAT_ENABLED is set. Import is lazy and
# failure-tolerant — it never blocks the main app or the /v1 pipeline.
try:
    import user_platform
    user_platform.mount_routes(app)
except Exception:
    logger.exception("[user-platform] mount skipped")

# AI 测试平台能力面（/api/v1/testing）：2026-12-18 网关化后默认不挂载。
# 设 AI_LUBRICANT_TESTING_SURFACE_ENABLED=true 可恢复。
if _AGENT_SURFACE_ENABLED:
    try:
        from testing_platform.surface.api import router as testing_router
        app.include_router(testing_router)
    except Exception:
        logger.exception("[testing-platform] mount skipped")



# ── 前端 SPA 静态资源与路由回退 ──────────────────────────────────────────
# 生产环境：将 user-frontend/dist 作为 SPA 资产目录暴露，并对未匹配的
# 浏览器路径回退到 index.html，避免刷新 /console、/manager 等子路由时 404。
# 用户门户(/console)与管理后台(/manager)共用同一套 React SPA 源码
# (user-frontend submodule，vendored upstream 前端，AGPL)，
# 构建产物输出到 user-frontend/dist。
_ADMIN_DIST_DIR = BASE_DIR / "user-frontend" / "dist"
_ADMIN_INDEX_FILE = _ADMIN_DIST_DIR / "index.html"

# API 前缀：这些路径交给后端路由处理，绝不回退到 SPA
# /auth 是 LobsterAI 环回回调路径（127.0.0.1:{port}/auth/callback，portal 登录页硬校验），
# /callback 是 DevEco Code 环回回调路径（127.0.0.1:{port}/callback，授权页硬编码），
# 不进这里会被 SPA catch-all 当页面吞掉，回调就变成前端页而非认领接口。
_API_PREFIXES = ("/admin", "/platform", "/agent", "/mcp", "/v1", "/api", "/static", "/docs", "/project-docs", "/openapi", "/redoc", "/oauth", "/authorize", "/auth", "/callback")

if _ADMIN_DIST_DIR.exists():
    app.mount("/admin-static", StaticFiles(directory=_ADMIN_DIST_DIR), name="admin-static")


# 注意：回退路由**不在这里注册**——它由 lifespan 在 ``node_server_startup`` 之后
# 调 ``app.add_api_route`` 最后注册（见 lifespan 内「SPA 回退路由必须最后注册」）。
# 若在 import 期用 @app.get 注册，会先于控制面（lifespan 才挂载）的 GET 路由匹配，
# 把 ``/api/nodes/sessions/{id}/files`` 等隧道 GET 吞成 404。
async def admin_spa_fallback(full_path: str):
    # 命中 API 前缀时让 FastAPI 返回正常 404（由上层异常处理）
    stripped = full_path.lstrip("/")
    if any(stripped == prefix.lstrip("/") or stripped.startswith(prefix.lstrip("/") + "/") for prefix in _API_PREFIXES):
        raise HTTPException(status_code=404, detail="Not Found")
    if not _ADMIN_INDEX_FILE.exists():
        # 没有前端产物时不渲染任何页面：根路径返回构建提示，API 不受影响。
        return PlainTextResponse(
            "user-frontend/dist 未构建：请在 user-frontend 下执行 pnpm install && pnpm build 后重启服务。"
        )
    return FileResponse(_ADMIN_INDEX_FILE)


def register_spa_fallback(app) -> None:
    """最后注册 SPA 全捕获 GET 回退（lifespan 在 node_server_startup 之后调用）。

    控制面路由（tunnel / scripts / git_proxy / 终端列表等）由
    ``node_server.wiring.startup`` 在 lifespan 里才 include；Starlette 按注册
    顺序做首个匹配，回退必须排在其后，否则 ``GET /api/nodes/sessions/{id}/files``
    这类隧道 GET 会先命中 ``/{full_path:path}`` 被吞成 404。
    """
    # 幂等：lifespan 可能重复执行（测试/重载场景），不重复追加。
    for route in app.router.routes:
        if getattr(route, "path", None) == "/{full_path:path}":
            return
    app.add_api_route(
        "/{full_path:path}", admin_spa_fallback, methods=["GET"], include_in_schema=False
    )


if __name__ == "__main__":
    # The data service speaks HTTP/1.1 + WebSockets + SSE. Since D1 the node
    # control plane (NodeConnect over WebSocket, /ws/node) is merged into THIS
    # process: uvicorn natively serves the WS endpoint and the whole control
    # surface mounts via node_server.wiring.startup(app) in lifespan. There is
    # no separate node_server process (or supervisor child) anymore.
    import socket
    import uvicorn

    # 监听端口可由 SERVER_PORT 覆盖（默认 8001）。托管平台（如创空间）要求进程
    # 自己绑固定端口（7860），容器形态在环境变量里设 SERVER_PORT=7860。
    listen_port = int(os.getenv("SERVER_PORT", "8001"))

    # Windows resolves localhost to ::1 first. Binding only 0.0.0.0 makes
    # sequential clients wait for the failed IPv6 connection before retrying
    # 127.0.0.1 (about two seconds on this host). Uvicorn's plain host="::"
    # socket is IPv6-only on Windows, so create an explicit dual-stack socket.
    # Hosts without IPv6 support keep the previous IPv4-only behaviour.
    try:
        listen_socket = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
        # Same flag uvicorn.Config.bind_socket sets on the sockets it creates.
        listen_socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listen_socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        listen_socket.bind(("::", listen_port))
        listen_socket.listen(2048)
    except OSError:
        if "listen_socket" in locals():
            listen_socket.close()
        uvicorn.run(app, host="0.0.0.0", port=listen_port)
    else:
        # NodeConnect is a long-lived WebSocket held by a client that may be busy
        # running a device job for tens of seconds. Uvicorn's defaults (ping every
        # 20s, close 1011 "keepalive ping timeout" after 20s without a pong) killed
        # healthy Mac nodes whenever the event loop hiccuped or the node's read
        # loop was briefly starved — dozens of reconnects per morning, each shown
        # to the operator as 节点离线 with devices flickering offline. A pong takes
        # single-digit ms; longer timeouts only change the blast radius of a true
        # stall, not how fast a dead peer is detected.
        uvicorn.Server(uvicorn.Config(
            app, ws_ping_interval=25.0, ws_ping_timeout=60.0,
        )).run(sockets=[listen_socket])
