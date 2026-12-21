"""跨进程触发/状态通道：数据服务 ⇄ LLM scheduler 进程。

拆分后（main 不内嵌 scheduler，**默认**），账号动作 / 定时检测的「手动立即执行」
按钮在数据服务进程，而消费者（队列 worker）在 scheduler 进程；任务注册表的
last_run / last_result 也在 scheduler 进程内存里。这条通道解决两者的跨进程语义：

1. **触发转发**：数据服务把「立即执行 / 立即检测」指令 XADD 进 Redis Stream，
   scheduler 进程消费后入自己的本地队列（去重互斥仍在消费者进程内，语义不变）。
2. **last_run / last_result 落 Redis**：scheduler 侧每次点火/出结果写 Redis hash，
   数据服务读 Redis 展示——替代原来「进程内存 dict」（重启即清）的口径，拆分后
   天然跨进程。

兼容性：全部 best-effort——Redis 不可用时触发端返回明确错误、写入端只记日志；
只有不开 ``LLM_SCHEDULER_ENABLED``（main 内嵌定时面，默认）时调用方根本不走本模块，
行为与拆分前完全一致。
"""
from __future__ import annotations

import asyncio
import json
import os
import time
import uuid
from typing import Any

from loguru import logger

STREAM_KEY = "ai-lubricant:scheduler:triggers"
GROUP = "scheduler-workers"
CONSUMER = "scheduler"
# last_run / last_result 的 Redis hash 键（带 REDIS_PREFIX_KEY 前缀由 rd 层处理）
LAST_RUN_KEY = "ai-lubricant:scheduler:last-run"
LAST_RESULT_KEY = "ai-lubricant:scheduler:last-result"
# trigger 的 Redis TTL 兜底：scheduler 进程不在时指令最多堆积 1 小时
STREAM_TTL_SECONDS = 3600


def scheduler_embedded() -> bool:
    """main 是否内嵌 LLM 定时面。默认内嵌；LLM_SCHEDULER_ENABLED=true（本机子进程）
    或 LLM_SCHEDULER_REMOTE=true（在别的机器）时由独立 ``python -m llm.scheduler``
    进程承载，main 里的手动触发走本模块转发过去。"""
    from service_flags import scheduler_embedded as _flag
    return _flag()


def _redis():
    try:
        from rd import JdbcClient
        return JdbcClient.redis
    except Exception as exc:  # noqa: BLE001
        logger.warning("[scheduler-ipc] Redis 不可用: {}", exc)
        return None


async def _redis_async():
    """取 Redis 客户端；未初始化时惰性 ping() 建连（与 shared_init 同入口）。"""
    from rd import JdbcClient
    if JdbcClient.redis is None:
        try:
            await JdbcClient.ping()
        except Exception as exc:  # noqa: BLE001
            logger.warning("[scheduler-ipc] Redis 连接失败: {}", exc)
            return None
    return JdbcClient.redis


# ─────────────────────────── 数据服务侧（生产者）─────────────────────────── #

async def forward_trigger(kind: str, payload: dict) -> dict:
    """把「立即执行/立即检测」指令投递给 scheduler 进程。

    返回 {"forwarded": bool, "detail": str}；内嵌模式调用方不会走到这里。
    """
    redis = await _redis_async()
    if redis is None:
        return {"forwarded": False, "detail": "Redis 不可用，无法转发到 scheduler 进程"}
    try:
        entry = {
            "id": uuid.uuid4().hex,
            "kind": kind,  # "account_action" | "scheduled_test"
            "ts": str(time.time()),
            "payload": json.dumps(payload, ensure_ascii=False, default=str),
        }
        msg_id = await redis.xadd(STREAM_KEY, entry)
        try:
            await redis.execute_command("XTRIM", STREAM_KEY, "MINID", "~", str(int(time.time() - STREAM_TTL_SECONDS) * 1000))
        except Exception:  # noqa: BLE001 — 裁剪失败不影响投递
            pass
        logger.info("[scheduler-ipc] forwarded {} trigger id={}", kind, msg_id)
        return {"forwarded": True, "detail": "已转发到 scheduler 进程"}
    except Exception as exc:  # noqa: BLE001
        logger.exception("[scheduler-ipc] forward failed")
        return {"forwarded": False, "detail": f"转发失败: {exc}"}


async def forward_account_action(provider_name: str, action_id: str, accounts: list[str], admin_token: str) -> dict:
    return await forward_trigger("account_action", {
        "provider_name": provider_name,
        "action_id": action_id,
        "accounts": accounts,
        "admin_token": admin_token or "",
    })


async def forward_scheduled_test(provider_name: str, overrides: dict | None) -> dict:
    return await forward_trigger("scheduled_test", {
        "provider_name": provider_name,
        "overrides": overrides or {},
    })


# ─────────────────────────── scheduler 侧（消费者）───────────────────────── #

async def consume_triggers(handle_account_action, handle_scheduled_test, *, poll_seconds: float = 2.0) -> asyncio.Task:
    """scheduler 进程启动时拉起：消费触发流，回调到本地入队逻辑。

    ``handle_account_action(provider_name, action_id, accounts, admin_token)``
    ``handle_scheduled_test(provider_name, overrides)``
    """
    redis = await _redis_async()
    if redis is None:
        logger.warning("[scheduler-ipc] Redis 不可用，触发转发通道未启动")
        return asyncio.create_task(asyncio.sleep(0))

    try:
        await redis.xgroup_create(STREAM_KEY, GROUP, id="0", mkstream=True)
    except Exception:
        pass  # BUSYGROUP：组已存在

    stop = asyncio.Event()
    task_ref: dict[str, Any] = {}

    async def _loop() -> None:
        while not stop.is_set():
            try:
                try:
                    await asyncio.wait_for(stop.wait(), timeout=poll_seconds)
                    return
                except asyncio.TimeoutError:
                    pass
                resp = await redis.xreadgroup(
                    GROUP, CONSUMER, {STREAM_KEY: ">"}, count=10, block=int(poll_seconds * 1000)
                )
                for _stream, messages in (resp or []):
                    for msg_id, fields in messages or []:
                        try:
                            data = {
                                (k.decode() if isinstance(k, bytes) else k):
                                (v.decode() if isinstance(v, bytes) else v)
                                for k, v in (fields or {}).items()
                            }
                            kind = data.get("kind") or ""
                            payload = json.loads(data.get("payload") or "{}")
                            if kind == "account_action":
                                await handle_account_action(
                                    payload.get("provider_name") or "",
                                    payload.get("action_id") or "",
                                    payload.get("accounts") or [],
                                    payload.get("admin_token") or "",
                                )
                            elif kind == "scheduled_test":
                                await handle_scheduled_test(
                                    payload.get("provider_name") or "",
                                    payload.get("overrides") or {},
                                )
                            try:
                                await redis.xack(STREAM_KEY, GROUP, msg_id)
                            except Exception:  # noqa: BLE001
                                pass
                        except Exception as exc:  # noqa: BLE001 — 单条失败不影响后续
                            logger.exception("[scheduler-ipc] trigger 处理失败")
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.warning("[scheduler-ipc] 消费循环异常（下轮重试）: {}", exc)
                await asyncio.sleep(poll_seconds)

    async def _runner() -> None:
        try:
            await _loop()
        finally:
            task_ref["done"] = True

    t = asyncio.create_task(_runner(), name="scheduler-trigger-consumer")
    t._stop_event = stop  # type: ignore[attr-defined]
    return t


# ─────────────────────── last_run / last_result（Redis hash）────────────── #

async def record_last_run(scope: str, key_parts: list[str], ts: float | None = None) -> None:
    """记「上次触发时间」。scope: health_check / scheduled_test / account_action。

    key_parts 例：[provider] 或 [provider, task_id]。
    """
    redis = await _redis_async()
    if redis is None:
        return
    field = ":".join(key_parts)
    try:
        await redis.hset(LAST_RUN_KEY, f"{scope}:{field}", str(float(ts if ts is not None else time.time())))
    except Exception as exc:  # noqa: BLE001 — 可降级数据，失败只记日志
        logger.warning("[scheduler-ipc] record_last_run 失败 {}: {}", field, exc)


async def record_last_result(scope: str, key_parts: list[str], result: dict) -> None:
    """记「最近一次执行结果」（JSON，带 TTL 30 天防膨胀）。"""
    redis = await _redis_async()
    if redis is None:
        return
    field = ":".join(key_parts)
    try:
        await redis.hset(LAST_RESULT_KEY, f"{scope}:{field}", json.dumps(result, ensure_ascii=False, default=str))
        await redis.execute_command("EXPIRE", LAST_RESULT_KEY, str(30 * 86400))
    except Exception as exc:  # noqa: BLE001
        logger.warning("[scheduler-ipc] record_last_result 失败 {}: {}", field, exc)


async def read_last_run(scope: str, key_parts: list[str]) -> float | None:
    redis = await _redis_async()
    if redis is None:
        return None
    field = f"{scope}:{':'.join(key_parts)}"
    try:
        v = await redis.hget(LAST_RUN_KEY, field)
        return float(v) if v else None
    except Exception:  # noqa: BLE001
        return None


async def read_last_result(scope: str, key_parts: list[str]) -> dict | None:
    redis = await _redis_async()
    if redis is None:
        return None
    field = f"{scope}:{':'.join(key_parts)}"
    try:
        v = await redis.hget(LAST_RESULT_KEY, field)
        return json.loads(v) if v else None
    except Exception:  # noqa: BLE001
        return None
