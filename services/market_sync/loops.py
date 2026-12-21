"""市场同步域：循环集合与启动前初始化（独立进程入口见 ``services.market_sync.__main__``）。

本模块回答「一个只跑市场域循环、不服务 HTTP 的进程，最小启动序列是什么」——
代码从 main.py lifespan 原样拷贝（**不 import main**），顺序与 ``asyncio.create_task``
的 ``name=`` 保持一致，保证两边行为不漂移。

三件套：
- ``startup_init()`` —— 各循环启动前的一次性 await 初始化（5 个 ``load_snapshot``、
  内置渠道目录 loader 配置、上传暂存孤儿目录回收、代理路由配置预热）。
- ``start_loops()``  —— 拉起 14 个后台循环/worker，返回 ``{task 名: task}``。
- ``shutdown(tasks)`` —— 优雅取消全部循环并关闭 DB 连接池。

与主服务的嵌入契约（HANDOFF.md 有精确行号）：``MARKET_SYNC_ENABLED=true`` 时
主进程不内嵌这些循环，由 ``python -m services.market_sync`` 单独拉起本进程；
不开开关（默认）main 内嵌全部循环。
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

# 与 main.py 顶部同一约定：本文件在 services/market_sync/ 下，仓库根 = parents[2]。
# server/ 下是平铺 import 的业务模块（config/db/admin/marketplace_store…），必须在
# 最早处注入 sys.path；仓库根下的顶层包（user_platform 等）同样需要——main.py 靠
# 「脚本目录即 sys.path[0]」隐式获得，``python -m services.market_sync`` 从任意 cwd
# 启动时没有这条，故两处都显式注入。
_ROOT = Path(__file__).resolve().parents[2]
_SERVER = _ROOT / "server"
for _p in (str(_SERVER), str(_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from dotenv_loader import load_project_env

load_project_env()

from loguru import logger


def market_sync_embedded() -> bool:
    """main 是否内嵌本套循环：MARKET_REMOTE=true（在别的机器）或 MARKET_ENABLED=true
    （本机子进程）都不内嵌，否则内嵌（默认单体）。独立 market 进程自身不受影响。"""
    from service_flags import market_embedded as _flag
    return _flag()


# --------------------------------------------------------------------------- #
# 启动前初始化（main.py lifespan 原样拷贝；全部是各循环要求的 await / 一次性动作）
# --------------------------------------------------------------------------- #

async def startup_init() -> None:
    """各循环启动前的一次性初始化：目录快照加载 + 内置 loader 配置 + 孤儿暂存回收。

    顺序与 main.py lifespan 一致：先 ``configure_builtin_loader`` 再 ``load_snapshot``。
    """

    # 渠道目录先加载数据库最后成功快照，再由后台任务预同步 GitHub；添加渠道只读本地目录。
    from user_platform.marketplace import channel_catalog
    # ``admin._channel_catalog_builtin_entries`` 是纯函数（只读 admin 模块级
    # ``_BUILTIN_PROVIDER_TYPES`` 内置清单），但 import admin 会连带拉起
    # FastAPI 路由/providers/rate_limiter 等重依赖（本机实测 ~2.4s、无 DB/网络
    # 副作用，且在本进程 init_shared_services 之后 import 是安全的）。import 得动
    # 就用；import 失败则跳过 loader 配置——channel_catalog._system_entries() 在
    # loader 为 None 时返回空列表，目录只剩远端与「通用/自定义渠道」槽位，功能不
    # 残废（见 user_platform/marketplace/channel_catalog.py::_system_entries）。
    # 注意：不改 admin.py，仅按需 import。
    try:
        from admin import _channel_catalog_builtin_entries
        channel_catalog.configure_builtin_loader(_channel_catalog_builtin_entries)
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "[market-sync] import admin._channel_catalog_builtin_entries 失败（{}）；"
            "渠道目录将不带内置系统条目（cloudflare / edgeone-ai）", exc,
        )
    await channel_catalog.load_snapshot()

    # 节点发行版本快照：先加载 DB 里的上次成功快照，再由后台任务预同步 GitHub
    # node-releases/version.json；节点详情据此判断是否需要升级。
    import node_release_catalog
    await node_release_catalog.load_snapshot()

    # 编辑器 CLI 最新版本快照：后台定时从 npm dist-tags（与节点安装同源的
    # registry）拉各编辑器的最新版；机器详情页编辑器表据此显示「能否升级」与
    # 最新版本号（节点只上报已装版本，不比远端无从判定升级是否有效）。
    from user_platform import editor_release_catalog
    await editor_release_catalog.load_snapshot()

    # 移动端（控制 App）发行版本快照：与节点同构，先加载 DB 上次快照，再后台预同步
    # GitHub mobile-releases/version.json；App「检查更新」据此判断是否需要升级。
    import mobile_release_catalog
    await mobile_release_catalog.load_snapshot()

    # 设备控制 App（被控端）发行版本快照：与移动端同构，先加载 DB 上次快照，再后台
    # 预同步 GitHub device-control-releases/version.json；「添加设备」弹框据此拿下载直链。
    import device_control_release_catalog
    await device_control_release_catalog.load_snapshot()

    # 回收上次进程崩溃/重启遗留的上传暂存目录：第①阶段收文件写盘半截就崩，
    # cleanup_job 没被调用，2GB 的半截文件留在 temp 里把磁盘吃满。内存 _jobs
    # 重启即空，孤儿目录只能靠启动时扫一遍暂存根目录回收（运行时再由 _maybe_sweep 兜底）。
    # 与各循环无先后依赖，故并入 startup_init（main.py 里排在建任务之后，等价）。
    try:
        from user_platform.marketplace import upload_jobs
        upload_jobs.sweep_orphan_dirs()
    except Exception:
        logger.exception("[upload-jobs] orphan temp sweep failed")

    # 与模型/MCP 共用代理同步，嵌入运行时重复启动也幂等。
    from proxy_runtime import start as start_proxy_runtime
    await start_proxy_runtime()

    # 注入 node 模式代理所需的 NodeConnectManager（与 user_platform.mount_routes 同款）：
    # 市场源若绑定了 mode=node 的代理（资源中心「配置」里 proxy_id 指向 node 条目），
    # 发布链路（publisher 写 GitHub version.json/index）和拉取链路都经 proxy_manager
    # 走该代理；独立 market 进程不跑 HTTP 挂载，这段注入不会被执行，_node_manager 恒
    # 为 None → 任何经 node 代理的出站都抛 "node mode requires NodeConnectManager"。
    # control 侧提供 HTTP 门面（RemoteNodeConnectManager），本进程经 HTTP 复用即可。
    try:
        from user_platform.config import settings as _up_settings
        from user_platform.node_client.proxy import RemoteNodeConnectManager
        from providers.proxy_manager import set_node_manager

        set_node_manager(
            RemoteNodeConnectManager(
                base_url=_up_settings.agent_compose_base_url,
                token=_up_settings.node_control_token,
                timeout=max(1, _up_settings.agent_compose_timeout),
            )
        )
        logger.info("[market-sync] node 代理 manager 已注入")
    except Exception:
        logger.exception("[market-sync] node 代理 manager 注入失败；node 模式代理将不可用")


# --------------------------------------------------------------------------- #
# 后台循环（main.py lifespan 原样拷贝）
# --------------------------------------------------------------------------- #

async def start_loops() -> dict[str, asyncio.Task]:
    """拉起市场域全部后台循环/worker，返回 ``{task 名: task}`` 供 shutdown 取消。

    每个 task 的 ``name`` 与 main.py lifespan 完全一致，便于日志与排障对齐。
    """
    tasks: dict[str, asyncio.Task] = {}

    def _spawn(name: str, coro) -> None:
        tasks[name] = asyncio.create_task(coro, name=name)

    from user_platform.marketplace import channel_catalog
    _spawn("channel-catalog-sync", channel_catalog.sync_loop())

    import node_release_catalog
    _spawn("node-release-sync", node_release_catalog.sync_loop())

    from user_platform import editor_release_catalog
    _spawn("editor-release-sync", editor_release_catalog.sync_loop())

    import node_release_sync
    _spawn("node-release-auto-download", node_release_sync.sync_loop())

    import mobile_release_catalog
    _spawn("mobile-release-sync", mobile_release_catalog.sync_loop())

    import device_control_release_catalog
    _spawn("device-control-release-sync", device_control_release_catalog.sync_loop())

    from user_platform.marketplace import leaderboard_sync
    _spawn("leaderboard-sync", leaderboard_sync.sync_loop())

    from user_platform.marketplace import (
        agency_agents_convert,
        agentscope_convert,
        skillhub_convert,
    )
    _spawn("agency-agents-sync", agency_agents_convert.sync_loop())
    _spawn(
        "agency-agents-zh-sync",
        agency_agents_convert.sync_loop(repo="jnMetaCode/agency-agents-zh"),
    )
    _spawn("agentscope-sync", agentscope_convert.sync_loop())
    _spawn("skillhub-sync", skillhub_convert.sync_loop())

    from user_platform.marketplace import consumer_cache
    _spawn("marketplace-consumer-cache-sync", consumer_cache.sync_loop())

    from user_platform.marketplace import bootstrap as marketplace_bootstrap
    from user_platform.marketplace import publisher as marketplace_publisher
    _spawn("marketplace-bootstrap", marketplace_bootstrap.bootstrap_once())
    _spawn("marketplace-publisher", marketplace_publisher.worker_loop())

    logger.info(
        "[market-sync] 市场域 {} 个循环已启动: {}",
        len(tasks), ", ".join(tasks),
    )
    return tasks


async def shutdown(tasks: dict[str, asyncio.Task]) -> None:
    """优雅关闭：逆启动顺序取消全部循环 → 关闭 DB 连接池。

    ``bootstrap_once`` 是一次性任务，多半已自行结束；``await`` 一个已 done 的
    task 只会重放其结果（异常/取消），按同样方式吞掉即可。
    """
    for name, task in reversed(list(tasks.items())):
        if not task.done():
            task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception:
            logger.exception("[market-sync] 循环 {} 退出异常", name)

    # 与 workflow_worker 先例一致：退出前关 DB 连接池。
    try:
        from db import PostgresClient
        await PostgresClient.close()
    except Exception:  # noqa: BLE001
        logger.warning("[market-sync] PostgresClient.close 失败", exc_info=True)
