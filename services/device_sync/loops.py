"""设备/节点对账域：启动序列与循环集合（独立进程入口，见 ``services.device_sync.__main__``）。

本模块回答「一个只跑设备/环境/节点对账循环、不服务 HTTP 的进程，最小启动序列是什么」——
函数体全部**复制**自 main.py lifespan 的对应片段（不 import main），行号见每个函数的
块注释与 ``HANDOFF.md``。

三段式：
- ``startup_init()``  —— 启动前的一次性 await（环境代码目录准备恢复等）。
- ``start_loops()``   —— 拉起全部设备/节点域循环，返回 ``{名称: task}``（名称与
                        main.py 里 ``asyncio.create_task(..., name=...)`` 一致）。
- ``shutdown(tasks)`` —— 逆序取消循环、停 env-session worker、关兼容层与连接池。

与主服务的嵌入契约（HANDOFF.md 有精确行号与替换文本）：``DEVICE_SYNC_ENABLED=true``
时主进程不内嵌这些循环，由 ``python -m services.device_sync`` 单独拉起；不开开关
（默认）main 内嵌。

**域边界**：只搬设备（iOS/Android 对账 + 自动认领 + WDA 续签 + bot 脚本）、环境会话
同步 / 环境目录恢复、节点归属对账、创空间保活、节点载体（seed/绑定/保活）。
通知域（``notify_core`` 的 outbox 投递 worker）**不搬**——设备侧只通过
``notify_core.emit_notification`` 往 ``mc_notify_outbox`` 写行（走 Tortoise 连接，
独立进程可用），投递仍由主进程的 notify worker 完成。
"""
from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

# 与 main.py / llm.scheduler 顶部同一约定：任何子进程入口都必须在最早处把仓库根与
# server/ 注入 sys.path——server/ 下是平铺 import 的业务模块（db/config/shared_init…），
# 仓库根下是 user_platform/mcp_builtin/specs 等包与资源。本文件在 services/device_sync/，
# 仓库根 = parents[2]。
_ROOT = Path(__file__).resolve().parents[2]
_SERVER = _ROOT / "server"
for _p in (str(_ROOT), str(_SERVER)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from loguru import logger


def device_sync_embedded() -> bool:
    """main 是否内嵌本套循环：DEVICE_REMOTE=true（在别的机器）或 DEVICE_ENABLED=true
    （本机子进程）都不内嵌，否则内嵌（默认单体）。独立 device 进程自身不受影响。"""
    from service_flags import device_embedded as _flag
    return _flag()


# ── 启动前的一次性 await ──────────────────────────────────────────────────────

async def startup_init() -> None:
    """启动前一次性初始化（必须在 ``start_loops()`` 之前 await）。

    前置约定：调用方（``__main__``）已先执行 ``init_shared_services(lightweight=True)``。
    它内部会 ``import user_platform; await user_platform.init()``（见
    ``server/shared_init.py`` 末尾），这一步建好 Tortoise 连接与全部 ``mc_*`` 表——
    本域所有循环都读写这些表（TaskEnvironment / BotScriptDeployment / Bot /
    StudioDeployment / NodeCarrierSpec / NodeCarrierBinding / NodeOwner …），
    **因此无需在这里再调一次 user_platform.init()**。若将来把本函数改成不经
    ``init_shared_services`` 直连，必须先自己 await ``user_platform.init()``。

    环境「代码目录」准备恢复（main.py 349-356 原文搬运）：进程重启会丢掉在途的
    clone task，这里把 provisioning 的环境重跑一遍（节点 clone 幂等，目录已在就秒回）。
    同时也是存量 worktree/fresh 环境的首次验证入口（迁移把它们标成 provisioning）。
    """
    try:
        from user_platform import environment_service
        await environment_service.recover_pending_provisions()
    except Exception:
        logger.exception("[env] provision recovery failed; stuck-provisioning environments stay failed")


# ── 循环集合 ─────────────────────────────────────────────────────────────────

async def start_loops() -> dict[str, "asyncio.Task | None"]:
    """拉起全部设备/节点域循环，返回 ``{名称: task}`` 供 ``shutdown()`` 取消。

    名称与 main.py 的 ``name=`` 参数一致（便于对账日志/排障）。
    ``env-session-sync`` 由 ``session_sync_worker.start()`` 内部 create_task，这里
    取其模块级 ``_task`` 句柄登记（全局间隔 ≤0 时为 None，表示本部署关闭）。
    """
    tasks: dict[str, "asyncio.Task | None"] = {}

    # env-session 后台同步 worker（main.py 341-347）：固定间隔把每个环境的会话副本
    # （元信息 + 活跃会话内容）对账到节点。间隔 = settings.env_session_sync_interval
    # （0 = 关闭）；失败只 log。注意与通知域区分：这是环境会话同步，不是 notify。
    try:
        from user_platform import session_sync_worker
        await session_sync_worker.start()
        tasks["env-session-sync"] = getattr(session_sync_worker, "_task", None)
    except Exception:
        tasks["env-session-sync"] = None
        logger.exception("[env-sync] session sync worker start failed; env session copies stay manual")

    # WDA 自动续签扫描器（main.py 505-511）：每 6h 扫一遍已认领 iOS 设备，到期窗口内
    # 自动派发 renew job（护栏：data.ios.last_auto_renew_at 12h 防风暴 + running
    # snapshot 幂等）。compat 关闭时循环内部自查退出。
    from user_platform import ios_auto_renew
    tasks["ios-wda-auto-renew"] = asyncio.create_task(
        ios_auto_renew.sync_loop(), name="ios-wda-auto-renew"
    )

    # iOS 设备自动扫描对账（main.py 520-526）：每 30s 一轮，把「节点清单」与「服务端
    # 资源行」收敛到一致（节点明确报未认领→删陈旧行；拔线→标离线保留；插上→自动在线）。
    from user_platform import ios_device_reconcile
    tasks["ios-device-reconcile"] = asyncio.create_task(
        ios_device_reconcile.sync_loop(), name="ios-device-reconcile"
    )

    # Android 设备自动扫描对账（main.py 528-533，与 iOS 同构）：每 30s 一轮合并节点
    # adb 清单，归一 phase/failed_reason 落库。「发现即装」在节点侧，这里只收敛状态。
    from user_platform import android_device_reconcile
    tasks["android-device-reconcile"] = asyncio.create_task(
        android_device_reconcile.sync_loop(), name="android-device-reconcile"
    )

    # 设备自动认领（main.py 535-545）：节点上插着的 iPhone 被自动扫描并接入
    # （「插上就进来」）。30s 循环共用 device_claim_core 的认领流程（与手动认领锁互斥）；
    # AI_LUBRICANT_DEVICE_AUTO_CLAIM=0 一键关。Android 同构：节点发现即装
    # （APK + tcpip 自主），这一循环补发兑换码完成归属绑定。
    from user_platform import device_auto_claim as _device_auto_claim
    tasks["ios-auto-claim"] = asyncio.create_task(
        _device_auto_claim.ios_sync_loop(), name="ios-auto-claim"
    )
    tasks["android-auto-claim"] = asyncio.create_task(
        _device_auto_claim.android_sync_loop(), name="android-auto-claim"
    )

    # Bot 无障碍脚本部署对账（main.py 547-552，60s 一轮 + 每部署 120s 冷却）：设备
    # 在线时按 desired 状态部署/拉起/停止 App 侧脚本；与节点自愈守护同口径。
    from user_platform import bot_script_service as _bot_script_service
    tasks["bot-script-reconcile"] = asyncio.create_task(
        _bot_script_service.reconcile_loop(), name="bot-script-reconcile"
    )

    # 节点归属对账（main.py 870-897 原文搬运）：本地归属行与权威控制面账本对齐。
    # 启动即清一轮历史孤儿，之后按 NODE_BINDING_RECONCILE_INTERVAL（默认 300s）巡检。
    tasks["node-binding-reconciler"] = asyncio.create_task(
        _reconcile_group_node_bindings(), name="node-binding-reconciler"
    )

    # 创空间节点保活（main.py 991-1001）：免费档创空间闲置会休眠，节点随之掉线。
    # 循环只对**离线**的创空间节点打一次公开地址探针把它叫醒——在线节点不打。
    # 无创空间部署时该循环空转（每轮一次 DB 查询），代价可忽略。
    try:
        from user_platform.studio_deploy import keepalive_loop as _studio_keepalive_loop

        tasks["studio-keepalive"] = asyncio.create_task(
            _studio_keepalive_loop(), name="studio-keepalive"
        )
    except Exception:
        tasks["studio-keepalive"] = None
        logger.exception("[studio] keepalive loop startup failed; device_sync continues")

    # 节点载体（创空间 / AutoClaw 沙箱 / 自定义载体）（main.py 1003-1021）：
    # ① 灌出厂 spec —— DB 缺行才灌（运营改过的不覆盖）；坏出厂文件跳过并告警。
    # ② 共享保活循环 —— 只对 keepalive_policy=timed 的绑定按各自 interval 唤醒。
    # ③ Phase 3 迁移：给已有创空间补挂载体绑定（缺行才补，孤儿不补）。
    try:
        from user_platform.carrier_service import keepalive_loop as _carrier_keepalive_loop
        from user_platform.carrier_service import seed_builtin_specs, sync_studio_bindings

        # seed / studio-sync 是一次性任务。main.py 里 create_task 未持句柄（asyncio 只
        # 保留弱引用，理论上可能被 GC 中断）；这里登记进 tasks 持有强引用，更稳。
        tasks["carrier-seed"] = asyncio.create_task(seed_builtin_specs(), name="carrier-seed")
        tasks["carrier-studio-sync"] = asyncio.create_task(
            sync_studio_bindings(), name="carrier-studio-sync"
        )
        tasks["carrier-keepalive"] = asyncio.create_task(
            _carrier_keepalive_loop(), name="carrier-keepalive"
        )
    except Exception:
        tasks.setdefault("carrier-seed", None)
        tasks.setdefault("carrier-studio-sync", None)
        tasks["carrier-keepalive"] = None
        logger.exception("[carrier] keepalive loop startup failed; device_sync continues")

    logger.info(
        "[device-sync] 循环已启动: {}",
        {k: (None if t is None else not t.done()) for k, t in tasks.items()},
    )
    return tasks


async def _reconcile_group_node_bindings() -> None:
    """main.py 875-893 原文搬运：本地归属行对权威节点控制面账本。"""
    interval = max(60, int(os.environ.get("NODE_BINDING_RECONCILE_INTERVAL", "300")))
    first = True
    while True:
        try:
            # 启动即清一轮历史孤儿（删除路径漏清归属行时期留下的），之后按间隔巡检。
            if not first:
                await asyncio.sleep(interval)
            first = False
            from user_platform.node_client import get_local_node_client
            from user_platform.nodes_service import nodes_service

            if not get_local_node_client().enabled:
                continue
            await nodes_service.reconcile_bindings()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning("[node-binding-reconciler] cycle failed: {}", exc)


# ── 优雅关闭 ─────────────────────────────────────────────────────────────────

async def shutdown(tasks: dict[str, "asyncio.Task | None"]) -> None:
    """取消全部循环 → 停 env-session worker → 关兼容层（含 Tortoise）→ 关连接池。

    反向于启动顺序。每个 task 独立 try/except，任何一步失败都不阻断其余收尾。
    """
    for name, task in tasks.items():
        if task is None or task.done():
            continue
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception:  # noqa: BLE001
            logger.warning("[device-sync] cancel {} failed", name, exc_info=True)

    # env-session worker 内部持有自己的 task；stop() 会取消并清状态（未启动时是 no-op）。
    try:
        from user_platform import session_sync_worker
        await session_sync_worker.stop()
    except Exception:
        logger.exception("[env-sync] session sync worker shutdown failed")

    # 兼容层关闭：停 init_shared_services 时 user_platform.init() 一并拉起的内部 worker
    # （task_runtime / autopilot / webhook review / bots / import scheduler）并关 Tortoise。
    try:
        import user_platform
        await user_platform.close()
    except Exception:
        logger.exception("[user-platform] shutdown failed")

    try:
        from db import PostgresClient
        await PostgresClient.close()
    except Exception:
        logger.warning("[device-sync] postgres close failed", exc_info=True)

    try:
        from rd import JdbcClient as _JdbcClient
        await _JdbcClient.close()
    except Exception:
        logger.warning("[device-sync] redis close failed", exc_info=True)