"""LLM 定时任务域：启动序列与循环集合（独立进程入口，见 ``llm.scheduler.__main__``）。

本模块回答「一个只跑定时循环、不服务 HTTP 的进程，最小启动序列是什么」——顺序
忠实复刻 main.py lifespan 里 LLM/账号相关的片段（requirement 见 HANDOFF.md）。

三段式：
- ``startup()``      —— 全部前置初始化（共享服务 / 心跳 / runtime_sync / 目录与
                       配置缓存 / 词表 / provider 引导 + 账号加载与模型快照）。
- ``start_loops()``  —— 拉起 5 + 2 + 2 个循环与调度器，返回 ``{名称: task}``。
- ``shutdown(...)``  —— 逆序取消、关闭连接。

与主服务的嵌入契约（HANDOFF.md 有精确行号）：``LLM_SCHEDULER_ENABLED=true`` 时
main 不内嵌这些循环，由 ``python -m llm.scheduler`` 单独拉起本进程；不开开关（默认）
main 内嵌全部循环（单体）。
"""
from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

# 与 main.py 顶部同一约定：本文件在 llm/scheduler/ 下，仓库根 = parents[2]。
# server/ 是平铺业务模块（config/db/admin/rate_limiter/runtime_sync…），必须在
# 最早处注入 sys.path，这样原有的 `import channel` / `from db import ...` 等
# 平铺 import 无需改动。
_ROOT = Path(__file__).resolve().parents[2]
_SERVER = _ROOT / "server"
if str(_SERVER) not in sys.path:
    sys.path.insert(0, str(_SERVER))

from loguru import logger


def scheduler_embedded() -> bool:
    """main 是否内嵌本套循环：LLM_SCHEDULER_REMOTE=true（在别的机器）或
    LLM_SCHEDULER_ENABLED=true（本机子进程）都不内嵌，否则内嵌（默认单体）。
    独立 scheduler 进程自身不受影响。"""
    from service_flags import scheduler_embedded as _flag
    return _flag()


# --------------------------------------------------------------------------- #
# 每实例必备件（request 面进程也要有；scheduler 进程只跑循环但也带齐，原因见注释）
# --------------------------------------------------------------------------- #

async def _on_request_log_finalized(payload: dict) -> None:
    """撤销/异常请求的 API Key token 计费回写（等价 main.py 里的回调）。

    成功请求计费已由请求端点同步完成；worker 写完 finalized 行后，对 success=false
    且有产出的行补记 API Key 账本（不调渠道 token——渠道在 keep_served_usage 结算）。
    scheduler 进程本身不产生请求日志，但保留了与主进程/网关进程相同的回调实现，
    这样「同一套 writer 语义」不因进程拆分而漂移，也为未来 scheduler 内嵌请求面留好位。
    """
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
    from rate_limiter import RateLimiter
    from llm.gateway.recent_log import update_token_stats

    await RateLimiter.record_usage(api_key, total)
    update_token_stats(api_key, prompt, completion, cached, cache_creation, total)


async def _reap_orphan_reservations_loop() -> None:
    """回收心跳失效进程遗留的 Redis 预占（等价 main.py 的 orphan_reservation_reaper）。"""
    from limits.manager import LimitManager

    interval = max(60, int(os.environ.get("ORPHAN_RESERVATION_REAP_INTERVAL", "60")))
    while True:
        try:
            await asyncio.sleep(interval)
            await LimitManager.reap_orphan_reservations()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning("[limit-reservation] orphan reap cycle failed: {}", exc)


# --------------------------------------------------------------------------- #

async def _bootstrap_providers(run_loops: bool = False, online_auth_init: bool = True) -> None:
    """provider 引导实现复用 llm.gateway.providers_boot（与 main/网关同一份）。"""
    from llm.gateway.providers_boot import bootstrap_providers
    await bootstrap_providers(run_loops=run_loops, online_auth_init=online_auth_init)



# --------------------------------------------------------------------------- #
# 三段式入口
# --------------------------------------------------------------------------- #

async def startup() -> None:
    """全部前置初始化：共享服务 / 心跳 / 订阅 / 缓存 / 词表 / provider 引导 + 账号加载。

    与 main.py lifespan 的同名片段顺序一致；不服务 HTTP（无 FastAPI app、无 SPA 回退、
    无上行/节点控制面）。账号快照加载与模型路由表刷新走 ``ModelClientPool.initialize``；
    initialize 当前版本会连循环一起起（HANDOFF 建议加 ``start_loops=False`` 参数拆分），
    ``start_loops()`` 会用现有 task 句柄去重、不重复起。
    """
    from shared_init import init_shared_services

    await init_shared_services()

    # 每实例必备件 ①：先声明本进程存活，再回滚心跳失效进程遗留的 Redis ledger。
    from limits.manager import LimitManager
    await LimitManager.start_heartbeat()

    # 每实例必备件 ②：先订阅、再全量加载（注册 pubsub handler + 启动订阅/对账）。
    import runtime_sync
    import runtime_handlers
    runtime_handlers.register_for_role(runtime_handlers.ROLE_SCHEDULER)
    await runtime_sync.start()

    # 目录与配置缓存（顺序敏感：模版缓存 → config 快照 → API Key 快照）。
    import model_metadata
    import model_catalog
    await model_metadata.init_cache()
    await model_catalog.reload_from_db(reason="scheduler-startup")

    # 模型规则模版缓存要在渠道配置之前灌好（渠道 model_id 改写条目可能引用模版）。
    import channel as channel_module
    from db import PostgresClient
    try:
        channel_module.set_model_rule_template_cache(
            await PostgresClient.get_model_rule_templates()
        )
    except Exception:
        logger.exception("[scheduler] 预载模型规则模版失败；模版引用将在首次对账后生效")

    # 灌渠道配置内存快照 + API Key 内存快照（对账/广播依赖已在上方订阅）。
    import config
    await config.Config.reload_from_db()
    await config.Config.refresh_api_keys_cache()

    # Tokenizer 词表：启动时从 PG 预载所有内置 HF 词表（数量 <20）。
    import usage_utils
    try:
        await usage_utils.migrate_local_vocabs_to_pg()
        await usage_utils.load_hf_tokenizers_from_pg()
    except Exception as e:
        logger.warning(f"[scheduler] 预载 HF 词表失败，估算将降级: {type(e).__name__}: {e}")

    # provider 引导 + 账号加载 + 模型快照 + 5 个循环（scheduler 是循环的宿主，
    # run_loops=True 让 initialize 启动它们；start_loops() 会复用这些句柄）。
    await _bootstrap_providers(run_loops=True)

    # 每实例必备件 ③/④：请求日志队列 + finalized 回调。
    # 独立 scheduler 进程不产生请求日志（请求面在别的进程），writer 空转无害；
    # 保留是为了语义不漂移 + 未来 scheduler 内嵌请求面的兼容位。
    from request_log_writer import request_log_writer
    request_log_writer.set_on_finalized(_on_request_log_finalized)
    request_log_writer.start()

    logger.info("[scheduler] 启动初始化完成")


def _adopt_or_start_pool_loop(attr: str, loop_fn) -> asyncio.Task | None:
    """复用 ModelClientPool 已启动的循环 task；没有就补起一个（并登记回类属性）。

    ``initialize(start_loops=True)``（现状）已在 startup() 里起过，这里复用句柄；
    若未来按 HANDOFF 改成 ``initialize(start_loops=False)``，也不会出现「登记到 None
    导致 5 个循环全没跑」的静默缺口。登记回 ``ModelClientPool.<attr>`` 是为了让
    ``ModelClientPool.stop()`` 的取消/收尾继续有效。
    """
    from rate_limiter import ModelClientPool
    task = getattr(ModelClientPool, attr, None)
    if task is not None and not task.done():
        return task
    try:
        task = asyncio.create_task(loop_fn(), name=attr.lstrip("_"))
    except RuntimeError:
        # 无运行中事件循环（理论上不会发生：本函数只在 loop 内被调用）。
        return None
    setattr(ModelClientPool, attr, task)
    return task


async def start_loops() -> dict[str, asyncio.Task | None]:
    """拉起 5 + 2 + 2 个循环与调度器，返回 ``{名称: task}`` 供 shutdown 取消。

    5 个 ModelClientPool 循环（refresh / clean_response / check / scheduled_test /
    hourly_stats）通常已由 ``startup()`` 里的 ``initialize()`` 启动，这里只登记/补起；
    后两组各在进程内独立 create_task。
    """
    from rate_limiter import ModelClientPool

    tasks: dict[str, asyncio.Task | None] = {}

    # —— ModelClientPool 的 5 个循环（复用已有句柄；缺则补起）——
    tasks["_refresh_task"] = _adopt_or_start_pool_loop(
        "_refresh_task", ModelClientPool.refresh_models_loop)
    tasks["_clean_response_task"] = _adopt_or_start_pool_loop(
        "_clean_response_task", ModelClientPool.clean_response_loop)
    tasks["_check_task"] = _adopt_or_start_pool_loop(
        "_check_task", ModelClientPool.check_account_loop)
    tasks["_scheduled_test_task"] = _adopt_or_start_pool_loop(
        "_scheduled_test_task", ModelClientPool.scheduled_test_loop)
    tasks["_hourly_stats_task"] = _adopt_or_start_pool_loop(
        "_hourly_stats_task", ModelClientPool._hourly_stats_loop)

    # —— main.py lifespan 的 2 个循环 ——
    import model_metadata_auto_import
    tasks["model_metadata_auto_import"] = asyncio.create_task(
        model_metadata_auto_import.sync_loop(), name="model-metadata-auto-import"
    )
    import tokenizer_vocab_check
    tasks["tokenizer_vocab_check"] = asyncio.create_task(
        tokenizer_vocab_check.check_loop(), name="tokenizer-vocab-check"
    )

    # —— admin.py 的账号动作调度器（start 函数内部 create_task，随后取句柄）——
    # 授权扫描器不在这里：它属于「用户点授权」这条操作，必须和收请求的 main 在同一
    # 进程（见 main.py lifespan），调度器只管时间驱动的账号动作。
    import admin as admin_module

    await admin_module.start_account_action_scheduler()
    tasks["account_action_scheduler"] = admin_module._account_action_task

    # —— 每实例必备件 ⑤：孤儿预占回收循环 ——
    tasks["orphan_reservation_reaper"] = asyncio.create_task(
        _reap_orphan_reservations_loop(), name="orphan-reservation-reaper"
    )

    # —— 跨进程触发通道：消费数据服务转发来的「立即执行/立即检测」指令 ——
    # 拆分部署时管理端按钮在数据服务进程，这里消费 Redis Stream 并入自己的
    # 本地队列（pending 去重互斥仍在消费者进程内，与内嵌模式语义一致）。
    try:
        from scheduler_ipc import consume_triggers
        tasks["trigger_consumer"] = await consume_triggers(
            _handle_forwarded_account_action, _handle_forwarded_scheduled_test
        )
        logger.info("[scheduler] 触发转发通道已启动（Redis Stream）")
    except Exception as exc:  # noqa: BLE001
        logger.warning("[scheduler] 触发转发通道启动失败（内嵌部署无需它）: {}", exc)

    logger.info(
        "[scheduler] 循环已启动: {}",
        {k: (None if t is None else not t.done()) for k, t in tasks.items()},
    )
    return tasks


async def _handle_forwarded_account_action(
    provider_name: str, action_id: str, accounts: list[str], admin_token: str
) -> None:
    """消费转发的「立即执行」：读渠道配置 → 逐账号入本地账号动作队列。

    与 admin.run_provider_account_actions_all 的入队段同逻辑（pending 去重、
    switch 门禁），但消费者在本进程。凭据/渠道配置都读共享 DB，进程无关。
    """
    import admin as admin_module
    from rate_limiter import ModelClientPool
    from admin import _account_action_queue, _account_action_pending

    if _account_action_queue is None or _account_action_pending is None:
        logger.warning("[scheduler] 转发的账号动作被丢弃（本地队列未就绪）：{}", provider_name)
        return
    try:
        cfg = await admin_module._read_provider_config(provider_name)
    except Exception as exc:  # noqa: BLE001
        logger.warning("[scheduler] 转发的账号动作读配置失败 {} {}: {}", provider_name, action_id, exc)
        return
    known = {m["id"] for m in admin_module._account_actions_meta(provider_name, cfg)}
    lookup_id = admin_module._REFRESH_TASK_ID if admin_module._is_refresh_task_id(action_id) else action_id
    if lookup_id not in known:
        logger.warning("[scheduler] 转发的账号动作未知 {} {}: {}", provider_name, action_id, lookup_id)
        return
    enqueued = 0
    for acc in cfg.get("accounts") or []:
        if not isinstance(acc, dict):
            continue
        uname = (acc.get("username") or "").strip()
        if not uname or acc.get("switch") is False:
            continue
        if accounts and uname not in accounts:
            continue
        key = (provider_name, uname, action_id)
        if key in _account_action_pending:
            continue
        _account_action_pending.add(key)
        _account_action_queue.put_nowait({
            "provider_name": provider_name, "action_id": action_id,
            "username": uname, "key": key,
            "pool": ModelClientPool.get_provider_pool(provider_name),
        })
        enqueued += 1
    logger.info("[scheduler] 转发的账号动作已入队 {} {}: {} 个账号", provider_name, action_id, enqueued)


async def _handle_forwarded_scheduled_test(provider_name: str, overrides: dict) -> None:
    """消费转发的「立即检测」：直接调 trigger_scheduled_test_now（本进程队列就绪）。"""
    from rate_limiter import ModelClientPool
    try:
        enqueued, _ts = await ModelClientPool.trigger_scheduled_test_now(provider_name, overrides)
        logger.info("[scheduler] 转发的定时检测已入队 {}: {} 个任务", provider_name, enqueued)
    except Exception as exc:  # noqa: BLE001
        logger.exception("[scheduler] 转发的定时检测入队失败 {}: {}", provider_name, exc)


async def shutdown(tasks: dict[str, asyncio.Task | None]) -> None:
    """优雅关闭：取消循环 → 停调度器 → 停 ModelClientPool → 停 writer/subscription → 关连接。"""
    # 1) 取消进程内循环（5 个 pool 循环不在此列——它们由 ModelClientPool.stop 收）。
    for key in (
        "model_metadata_auto_import", "tokenizer_vocab_check",
        "orphan_reservation_reaper",
    ):
        task = tasks.get(key)
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass

    # 2) 停 admin 的账号动作调度器（授权扫描器归 main，生命周期由 main 负责）。
    from admin import stop_account_action_scheduler
    await stop_account_action_scheduler()

    # 3) 停 ModelClientPool（含 5 个循环 + reliability flush + LimitManager.shutdown
    #    + 各 provider 长连接 session）。
    from rate_limiter import ModelClientPool
    await ModelClientPool.stop()

    # 4) 停请求日志 writer、runtime_sync 订阅/对账。
    from request_log_writer import request_log_writer
    await request_log_writer.stop()
    import runtime_sync
    await runtime_sync.stop()

    # 5) 关 DB 连接池。
    from db import PostgresClient
    try:
        await PostgresClient.close()
    except Exception:
        logger.warning("[scheduler] PostgresClient.close 失败", exc_info=True)