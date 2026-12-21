"""Optional upstream compatibility services (data service only).

The compatibility layer is disabled by default and must never become a hard
runtime dependency of the model request pipeline. It runs inside the data
service (``main.py``). The node control service is a separate, self-contained
package (:mod:`node_server`) that shares no Python code with this one; the data
service reaches it only over HTTP through :mod:`user_platform.node_client`.
"""
from __future__ import annotations

from loguru import logger

from .config import settings

_initialized = False


async def init() -> bool:
    """Initialize the data service's compatibility layer when enabled."""
    global _initialized
    if _initialized:
        return True
    if not settings.enabled:
        # 与 mount_routes 的 disabled 日志同因：无声跳过导致 mc_* 表不建、
        # bootstrap admin 不播种，排障时日志里一片空白。
        logger.warning(
            "[user-platform] 兼容层未启用 (AI_LUBRICANT_COMPAT_ENABLED=false)："
            "mc_* 表不初始化、bootstrap admin 不播种。"
        )
        return False
    if not settings.database_url:
        logger.warning("[user-platform] enabled but database URL is empty; skipped")
        return False

    try:
        from .database import init_database

        await init_database()
        if settings.user_adapter_enabled:
            from .user_adapter import ensure_system_user

            await ensure_system_user()
        from .user_adapter import seed_bootstrap_admin

        await seed_bootstrap_admin()
        # SOP 内置播种（ensure_builtin_sops）已退役：运行时技能唯一来源是
        # Skill 库（mc_agent_skills），原始 .md 保留在 agent_service_v2/sop/ 存档。
        # AI 测试平台：播种内置基础方法类（时间/随机/密钥/编码，全局作用域，
        # 幂等不覆盖）。失败只记日志——绝不阻断兼容层/主服务启动。
        try:
            from testing_platform.assets import ensure_builtin_method_classes

            created = await ensure_builtin_method_classes()
            if created:
                logger.info("[testing-platform] seeded {} builtin method classes", created)
        except Exception:
            logger.exception("[testing-platform] built-in method class seeding failed")
        # AI 测试平台：接口导入任务定时调度（扫 mc_test_api_import_job 到期任务，
        # 抓取 URL 文档 → 按 source_format 显式导入）。表已由 init_database 建好。
        # 失败只记日志——绝不阻断兼容层/主服务启动。
        try:
            from testing_platform.importers import start_import_scheduler

            await start_import_scheduler()
        except Exception:
            logger.exception("[testing-platform] import scheduler start failed")
        from .webhook_review_worker import webhook_review_worker

        await webhook_review_worker.start()
        from .task_runtime_worker import task_runtime_worker

        await task_runtime_worker.start()
        # 智能体自动化调度器（2026-11-23）：到期 schedule 触发器点火 + 排队泵 +
        # 运行收口。与工作流的 APScheduler 解耦（DB 轮询式）。失败不阻断启动。
        try:
            from .autopilot_scheduler import autopilot_scheduler

            await autopilot_scheduler.start()
        except Exception:
            logger.exception("[autopilot] scheduler start failed")
        # git 仓库注册表（mc_git_repos）启动回填：存量 mc_agent_git_repos 绑定按
        # 归一 URL 收敛进注册表（同 URL 多绑定 → 同一 repo_id），未生成过简介的
        # 仓库置 pending 并后台补生成。幂等、best-effort——失败只记日志，绝不
        # 阻断兼容层/主服务启动（绑定创建路径上还有信号 + provision 链路兜底）。
        try:
            from .models_environment import ensure_registry_backfill

            backfill = await ensure_registry_backfill()
            if backfill.get("ok") and not backfill.get("skipped"):
                logger.info("[git-registry] startup backfill: {}", backfill)
        except Exception:
            logger.exception("[git-registry] startup backfill skipped")
        # Bot 通道框架：注册全部通道适配器（微信/飞书），resume 已接入 bot 的监听。
        try:
            from .bots import framework as bots_framework

            await bots_framework.start_all()
        except Exception:
            logger.exception("[bots] start_all failed")
        _initialized = True
        logger.info("[user-platform] initialized")
        return True
    except Exception:
        logger.exception("[user-platform] initialization failed; main service continues")
        return False


async def close() -> None:
    """Close the data service's compatibility layer."""
    global _initialized
    if not _initialized:
        return
    try:
        try:
            from testing_platform.importers import stop_import_scheduler

            await stop_import_scheduler()
        except Exception:
            logger.exception("[testing-platform] import scheduler stop failed")
        from .task_runtime_worker import task_runtime_worker

        await task_runtime_worker.stop()
        try:
            from .autopilot_scheduler import autopilot_scheduler

            await autopilot_scheduler.stop()
        except Exception:
            logger.exception("[autopilot] scheduler stop failed")
        try:
            from .bots import framework as bots_framework

            await bots_framework.stop_all()
        except Exception:
            logger.exception("[bots] stop_all failed")
        from .webhook_review_worker import webhook_review_worker

        await webhook_review_worker.stop()
        from .database import close_database

        await close_database()
    except Exception:
        logger.exception("[user-platform] shutdown failed")
    finally:
        _initialized = False


def mount_routes(app) -> bool:
    """Mount the data-service surface, called only by ``main.py``.

    Browser/app node routes remain on this public service, but calls behind them
    use the separate control service. This process never builds NodeService or
    holds a live Registry.
    """
    if not settings.enabled:
        # 无声跳过曾让「console 登录失败 + 全部 /api/v1/* 404」无从排障——
        # 部署 .env 常从 .env.example 复制（默认 false），必须留一行可见日志。
        logger.warning(
            "[user-platform] 兼容层未启用 (AI_LUBRICANT_COMPAT_ENABLED=false)："
            "/console、/api/v1/users|teams|server 全部路由不挂载；管理端不受影响。"
            "如需用户门户请在 .env 设 AI_LUBRICANT_COMPAT_ENABLED=true 并重建容器。"
        )
        return False
    try:
        from .routes import router as user_router
        from .routes_task import router as task_router
        from .routes_task_workspace import router as task_workspace_router
        from .routes_editors import router as editors_router, admin_router as editor_admin_router
        from .routes_editors_workspace import router as editors_workspace_router
        from .routes_project import router as project_router
        from .routes_webhook import router as project_webhook_router
        from .routes_webhook_receive import router as webhook_receive_router
        from .routes_git import identity_router as git_identity_router, bot_router as git_bot_router
        from .routes_mcp_principals import router as mcp_principals_router
        from .routes_skill import skill_router, plugin_router
        from .routes_notify import router as notify_router
        from .routes_notify_devices import router as notify_devices_router
        from .routes_user_notifications import router as user_notifications_router
        from .routes_team_notify import router as team_notify_router
        from .routes_server import router as server_router
        from .routes_captcha import router as captcha_router
        from .routes_user_models import models_router as user_models_router
        from .routes_team_users import router as team_users_router
        from .routes_team_models import router as team_models_router
        from .routes_nodes import admin_router as nodes_admin_router, team_router as nodes_team_router
        from .routes_studio import admin_router as studio_admin_router
        from .routes_nps_studios import (
            admin_router as nps_studios_admin_router,
            heartbeat_router as nps_studios_heartbeat_router,
        )
        from .routes_carriers import admin_router as carriers_admin_router
        from .routes_nodes_terminal import router as nodes_terminal_router
        from .routes_nodes_files import (
            router as nodes_files_router,
            team_router as nodes_files_team_router,
        )
        from .routes_node_bootstrap import router as node_bootstrap_router
        from .routes_builtin_tools import router as builtin_tools_router
        from .routes_browser_passwords import router as browser_passwords_router
        from .routes_totp import router as totp_credentials_router
        from .routes_ios import router as ios_router
        from .routes_build import router as project_build_router, upload_router as project_build_upload_router
        from .routes_project_prompts import (
            admin_router as project_prompts_admin_router,
            user_router as project_prompts_user_router,
        )
        from .routes_resources import router as resource_references_router
        from .routes_github_recognize import router as github_recognize_router
        # 项目成员密钥（项目管理员签发、成员自管）：2026-11 权限收敛批次
        from .routes_member_keys import router as member_keys_router
        from .routes_environment import router as environment_router
        from .routes_notes import router as notes_router
        from .system_env_upload import router as system_env_upload_router
        from .routes_shell_approval import router as shell_approval_router
        from .routes_tunnel import router as tunnel_router
        from .routes_ddns import router as ddns_router
        # 任务层（Issue，mc_work_task）+ Squad（小队）：service 已接真业务
        # （A2/A3 批次，2026-10-27）。import 在此处，include 统一放到下方批次列表
        # （原先 179/235 两处重复 include 会让路由注册两遍，已去重）。
        from .routes_squad import router as squad_router
        from .routes_work_task import router as work_task_router
        # 智能体自动化（Autopilot，2026-11-23）：登录态 CRUD/运行 + 公开 webhook 面。
        from .routes_autopilot import router as autopilot_router, public_router as autopilot_public_router
        # 协作域（D12 收件箱 + D13 评论/产物/关系，2026-10-27 批次）
        from .routes_collab import router as collab_router
        # 版本容器（D8，2026-10-28）
        from .routes_version import router as version_router
        # 记忆管理面（人：预筛 + 终审 + 作用域列表，2026-10-28）
        from .routes_memory import router as memory_router
        # 统一 Bot（用户资源域：微信/飞书通道 + 绑 agent，2026-11 Bot 抽象重构）
        from .routes_bots import router as bots_router
        # 设备脚本管理面（Android 卡片）+ Bot 无障碍脚本重试
        from .routes_device_scripts import router as device_scripts_router
        # Marvis 执行器：agent WS 端点（token 认证）+ 管理 REST。见
        # docs/marvis-agent-ws-contract.md。ws_router 不含 /api/v1 前缀（agent
        # 直连 /marvis-agents/ws），admin_router 自带 /api/v1/admin 前缀。
        from .routes_marvis_agents import (
            ws_router as marvis_agents_ws_router,
            admin_router as marvis_agents_admin_router,
        )
        # 新执行器 marvis-exec（2026-12-06，与上面的旧 agent 完全独立）：/marvis-exec/ws
        from .routes_marvis_exec import (
            ws_router as marvis_exec_ws_router,
            admin_router as marvis_exec_admin_router,      
            download_router as marvis_exec_download_router,
        )
        # 一键安装的**公开**入口（/api/v1/public/marvis-exec/*）：零状态机器没
        # 管理员会话，install.sh/ps1 与单平台 bundle 必须免会话鉴权。
        from .routes_marvis_exec_public import router as marvis_exec_public_router
        app.include_router(server_router)
        app.include_router(captcha_router)
        app.include_router(user_models_router)
        app.include_router(user_router)
        app.include_router(task_router)
        app.include_router(task_workspace_router)
        app.include_router(editors_router)
        app.include_router(editors_workspace_router)
        app.include_router(editor_admin_router)
        app.include_router(project_router)
        app.include_router(project_webhook_router)
        app.include_router(webhook_receive_router)
        app.include_router(git_identity_router)
        app.include_router(git_bot_router)
        app.include_router(mcp_principals_router)
        app.include_router(skill_router)
        app.include_router(plugin_router)
        app.include_router(notify_router)
        app.include_router(notify_devices_router)
        app.include_router(user_notifications_router)
        app.include_router(team_notify_router)
        app.include_router(team_users_router)
        app.include_router(team_models_router)
        app.include_router(nodes_admin_router)
        app.include_router(nodes_team_router)
        app.include_router(studio_admin_router)
        # NPS 创空间（tunnel 服务里跑的 npc 客户端节点）：同前缀 /api/v1/admin，
        # 路径 /nps-studios 与既有节点路由不冲突。
        app.include_router(nps_studios_admin_router)
        # 创空间容器里 watchdog 的心跳：容器无平台会话，用节点凭据认证，故不挂
        # 登录依赖。与 system_env_upload_router 同一处理（node 无法满足会话依赖）。
        app.include_router(nps_studios_heartbeat_router)
        # 节点载体（创空间/AI 沙箱…）：与 studio 同前缀 /api/v1/admin，挂在其后
        # 不影响已有路径（路由前缀 /node-carriers、/nodes/{id}/carrier 与 studio 的
        # /nodes/{id}/studio 不冲突）。
        app.include_router(carriers_admin_router)
        app.include_router(environment_router)
        app.include_router(notes_router)
        # Node → server archive ingest for the system-env panel. Token-authenticated
        # (one-time, signed), so it is mounted alongside the user routes rather than
        # behind the session dependency the node cannot satisfy.
        app.include_router(system_env_upload_router)
        app.include_router(nodes_terminal_router)
        app.include_router(nodes_files_router)
        app.include_router(nodes_files_team_router)
        app.include_router(node_bootstrap_router)
        app.include_router(builtin_tools_router)
        app.include_router(browser_passwords_router)
        app.include_router(totp_credentials_router)
        app.include_router(ios_router)
        # 项目页「构建」tab：用户路由 + 节点产物公开上传（token 鉴权）。
        app.include_router(project_build_router)
        app.include_router(project_build_upload_router)
        app.include_router(project_prompts_admin_router)
        app.include_router(project_prompts_user_router)
        app.include_router(resource_references_router)
        app.include_router(github_recognize_router)
        app.include_router(member_keys_router)
        app.include_router(shell_approval_router)
        app.include_router(tunnel_router)
        app.include_router(ddns_router)
        app.include_router(squad_router)
        app.include_router(work_task_router)
        app.include_router(autopilot_router)
        app.include_router(autopilot_public_router)
        app.include_router(collab_router)
        app.include_router(version_router)
        app.include_router(memory_router)
        app.include_router(bots_router)
        app.include_router(device_scripts_router)
        # Marvis 执行器（agent WS + 管理 REST）
        app.include_router(marvis_agents_ws_router)
        app.include_router(marvis_agents_admin_router)
        app.include_router(marvis_exec_ws_router)
        app.include_router(marvis_exec_admin_router)
        app.include_router(marvis_exec_download_router)
        app.include_router(marvis_exec_public_router)

        # 市场。两组路由都常驻挂载：「看市场」与「管市场」的分界改在请求时判定——
        # - 公开 /status 一直可用，前端据此探测 enabled/writable（导航显隐靠它）。
        # - /admin/* 由 admin_router 的 _require_market_writable 按请求时配置放行，
        #   未配 github_token 时返回 404。挂载时不再按状态取舍：市场配置支持热更新
        #   （资源中心 → 配置，保存即 reload_settings），启动后才配 token 的部署
        #   无需重启即可管理市场。
        try:
            from .marketplace import config as marketplace_config
            from .marketplace import admin_router as marketplace_admin_router
            from .marketplace import router as marketplace_router

            app.include_router(marketplace_router)
            app.include_router(marketplace_admin_router)
            marketplace_settings = marketplace_config.settings
            if marketplace_settings.enabled:
                logger.info(
                    "[marketplace] mounted (writable={})",
                    marketplace_settings.writable,
                )
            else:
                logger.info("[marketplace] mounted but not enabled (no usable repo_url)")
        except Exception:
            logger.exception("[marketplace] route mount skipped")

        # 市场存储中转（P1）：/api/v1/public/storage/{backend_id}/{zone}/{key}。
        # 常驻挂载：默认 github 部署 zones 全绑 github，端点对未配置 backend 恒 404
        # 无副作用；zone 绑到非 github 后端后，发行物下载地址即落在本端点上
        # （302 直链优先 + 回落流中转，见 storage_relay 模块 docstring）。
        try:
            from .marketplace.storage_relay import router as storage_relay_router

            app.include_router(storage_relay_router)
            logger.info("[marketplace] storage relay mounted")
        except Exception:
            logger.exception("[marketplace] storage relay mount skipped")

        # 市场存储源管理（P2）：/api/v1/marketplace/storage/*。常驻挂载，接口
        # 内部 _require_admin 鉴权；未配置任何非 github 后端时列表恒返回空 +
        # github 默认绑定，无副作用。
        try:
            from .marketplace.storage_admin import router as storage_admin_router

            app.include_router(storage_admin_router)
            logger.info("[marketplace] storage admin mounted")
        except Exception:
            logger.exception("[marketplace] storage admin mount skipped")

        # Provider node mode is remote: control owns Registry/NodeConnect; data
        # receives an equivalent streaming response facade over HTTP.
        try:
            from .node_client.proxy import RemoteNodeConnectManager
            from providers.proxy_manager import set_node_manager

            set_node_manager(
                RemoteNodeConnectManager(
                    base_url=settings.agent_compose_base_url,
                    token=settings.node_control_token,
                    timeout=max(1, settings.agent_compose_timeout),
                )
            )
        except Exception:
            logger.exception("[user-platform] remote node proxy setup failed")

        # Preserve Connect server-stream framing while forwarding
        # FollowNodeSession to the control process.
        try:
            from starlette.routing import Route
            from .node_client.follow import proxy_follow_asgi

            class _FollowProxyASGI:
                async def __call__(self, scope, receive, send):
                    if scope.get("type") != "http":
                        return
                    await proxy_follow_asgi(
                        scope,
                        receive,
                        send,
                        base_url=settings.agent_compose_base_url,
                        token=settings.node_control_token,
                    )

            app.router.routes.insert(
                0,
                Route(
                    "/agentcompose.v2.NodeService/FollowNodeSession",
                    _FollowProxyASGI(),
                    methods=["POST"],
                ),
            )

            # Same Connect server-stream passthrough, for FollowToolRun (tunnel
            # manager: captures cloudflared's trycloudflare domain from stdout).
            from .node_client.follow_toolrun import proxy_follow_toolrun_asgi

            class _FollowToolRunProxyASGI:
                async def __call__(self, scope, receive, send):
                    if scope.get("type") != "http":
                        return
                    await proxy_follow_toolrun_asgi(
                        scope,
                        receive,
                        send,
                        base_url=settings.agent_compose_base_url,
                        token=settings.node_control_token,
                    )

            app.router.routes.insert(
                0,
                Route(
                    "/agentcompose.v2.NodeService/FollowToolRun",
                    _FollowToolRunProxyASGI(),
                    methods=["POST"],
                ),
            )
        except Exception:
            logger.exception("[user-platform] follow proxy mount failed")

        logger.info("[user-platform] platform routes mounted")
        return True
    except Exception:
        logger.exception("[user-platform] route mount failed; main service continues")
        return False


__all__ = ["close", "init", "mount_routes", "settings"]
