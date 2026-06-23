"""APScheduler-backed scheduler for GenericAgent 定时任务。

支持两种调度表达方式：
1. cron 表达式（标准 5 位：分 时 日 月 周）
2. repeat 类型：daily / weekday / weekly / monthly / once / every_Nh / every_Nm / every_Nd

APScheduler 负责：触发器解析、到期检测、下次运行时间计算、job 执行调度。
PostgreSQL 表 ``agent_scheduled_tasks`` 保留作为任务元数据和执行结果的存储。
"""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from typing import Any

from apscheduler.events import EVENT_JOB_ERROR, EVENT_JOB_EXECUTED, JobExecutionEvent
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger
from apscheduler.triggers.interval import IntervalTrigger
from loguru import logger

from db import PostgresClient

# repeat 类型 → APScheduler 触发器
REPEAT_TYPES = {"daily", "weekday", "weekly", "monthly", "once", "hourly"}


def _is_repeat_type(expr: str) -> bool:
    """判断表达式是 repeat 类型还是 cron 表达式。"""
    return expr.strip().lower() in REPEAT_TYPES or _is_every_n(expr)


def _is_every_n(expr: str) -> bool:
    e = expr.strip().lower()
    return (
        e.startswith("every_")
        and (e.endswith("h") or e.endswith("m") or e.endswith("d"))
        and e[6:-1].isdigit()
    )


def build_trigger(expr: str):
    """将调度表达式转换为 APScheduler 触发器。

    支持：
    - 标准 cron（5 位）：'0 9 * * 1-5'
    - repeat 关键字：daily/weekday/weekly/monthly/hourly/once
    - every_N：every_30m / every_2h / every_1d
    """
    e = expr.strip().lower()

    if e == "daily":
        return CronTrigger(hour=0, minute=0)
    if e == "weekday":
        return CronTrigger(day_of_week="mon-fri", hour=0, minute=0)
    if e == "weekly":
        return CronTrigger(day_of_week="mon", hour=0, minute=0)
    if e == "monthly":
        return CronTrigger(day=1, hour=0, minute=0)
    if e == "hourly":
        return CronTrigger(minute=0)
    if e == "once":
        # 立即触发一次（5 秒后）
        from datetime import datetime, timedelta
        return DateTrigger(run_date=datetime.now() + timedelta(seconds=5))

    if e.startswith("every_"):
        suffix = e[6:]
        unit = suffix[-1]
        try:
            value = int(suffix[:-1])
        except ValueError:
            raise ValueError(f"Invalid every_N expression: {expr}")
        if unit == "h":
            return IntervalTrigger(hours=value)
        elif unit == "m":
            return IntervalTrigger(minutes=value)
        elif unit == "d":
            return IntervalTrigger(days=value)
        raise ValueError(f"Invalid every_N unit '{unit}': {expr}")

    # 默认当作 cron 表达式
    return CronTrigger.from_crontab(expr)


def _validate_expression(expr: str) -> bool:
    """验证调度表达式是否合法。"""
    try:
        build_trigger(expr)
        return True
    except Exception:
        return False


async def _execute_job(job_id: int) -> None:
    """APScheduler 执行入口：从 DB 读取 prompt，通过对应 Agent 配置执行，记录结果。"""
    pool = getattr(PostgresClient, "pool", None)
    if not pool:
        logger.error(f"定时任务 {job_id} 执行失败: 数据库连接池不可用")
        return

    # 读取任务信息（含 agent_id 和调度表达式）
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT task_prompt, cron_expression, agent_id "
            "FROM agent_scheduled_tasks WHERE id=$1 AND enabled=true",
            job_id,
        )
    if not row:
        logger.warning(f"定时任务 {job_id} 不存在或已禁用，跳过执行")
        return

    task_prompt = row["task_prompt"]
    agent_id = row["agent_id"] if "agent_id" in row.keys() else None
    result_text = ""

    try:
        from agent.agent_main import GenericAgent
        from agent.tools import ToolContext, ToolRegistry

        # 优先用 agent_id 从 DB 加载配置；否则用默认配置
        agent = GenericAgent(agent_id=agent_id) if agent_id else GenericAgent()
        result = await agent.run_task(task_prompt, max_turns=40)

        if result:
            last = result[-1]
            result_text = json.dumps(last, ensure_ascii=False, default=str)[:2000]
        else:
            result_text = "status: completed\nsummary: no output"
    except asyncio.CancelledError:
        result_text = "status: aborted\nsummary: task cancelled"
        raise
    except Exception as e:
        result_text = f"status: failed\nsummary: {type(e).__name__}: {e}"
        logger.error(f"定时任务执行失败: id={job_id} error={e}")

    # 用触发器计算下次运行时间
    next_run = _compute_next_run(row["cron_expression"])

    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE agent_scheduled_tasks SET last_run_at=now(), last_result=$2, next_run_at=$3 WHERE id=$1",
            job_id, result_text, next_run,
        )
    logger.info(f"定时任务完成: id={job_id}")


def _compute_next_run(expr: str):
    """根据调度表达式计算下次运行时间。"""
    try:
        trigger = build_trigger(expr)
        now = datetime.now(timezone.utc)
        if isinstance(trigger, DateTrigger):
            return None  # 一次性任务无下次
        next_fire = trigger.get_next_fire_time(None, now)
        return next_fire.replace(tzinfo=None) if next_fire else None
    except Exception:
        return None


def _job_listener(event: JobExecutionEvent) -> None:
    if event.exception:
        logger.error(f"定时任务异常: job_id={event.job_id} error={event.exception}")
    else:
        logger.info(f"定时任务执行成功: job_id={event.job_id}")


class AgentScheduler:
    """APScheduler 封装层。

    - APScheduler 负责调度（cron / repeat / interval 触发器解析、到期检测、执行）
    - PostgreSQL 表 ``agent_scheduled_tasks`` 负责元数据持久化
    - 启动时从 DB 重新加载所有 enabled 任务到 APScheduler
    """

    def __init__(self) -> None:
        self._scheduler = AsyncIOScheduler(job_defaults={"coalesce": True, "max_instances": 1})
        self._scheduler.add_listener(_job_listener, EVENT_JOB_EXECUTED | EVENT_JOB_ERROR)

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------

    def start(self) -> None:
        """启动 APScheduler 并从 DB 重新加载任务。"""
        if self._scheduler.running:
            return
        self._scheduler.start()
        # 修复：使用 get_running_loop 而非已弃用的 get_event_loop
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(self._reload_jobs_from_db())
        except RuntimeError:
            # 没有运行中的事件循环，延迟加载
            asyncio.ensure_future(self._reload_jobs_from_db())
        logger.info("AgentScheduler 启动")

    def shutdown(self, wait: bool = True) -> None:
        if self._scheduler.running:
            self._scheduler.shutdown(wait=wait)
            logger.info("AgentScheduler 已停止")

    async def _reload_jobs_from_db(self) -> None:
        pool = getattr(PostgresClient, "pool", None)
        if not pool:
            return
        try:
            async with pool.acquire() as conn:
                rows = await conn.fetch(
                    "SELECT id, cron_expression FROM agent_scheduled_tasks WHERE enabled=true"
                )
            for row in rows:
                try:
                    trigger = build_trigger(row["cron_expression"])
                    self._scheduler.add_job(
                        _execute_job, trigger=trigger,
                        id=str(row["id"]),
                        kwargs={"job_id": int(row["id"])},
                        replace_existing=True,
                    )
                except Exception as e:
                    logger.error(f"加载定时任务 {row['id']} 失败: {e}")
            logger.info(f"从 DB 加载了 {len(rows)} 个定时任务")
        except Exception as e:
            logger.error(f"加载定时任务失败: {e}")

    # ------------------------------------------------------------------
    # 任务管理
    # ------------------------------------------------------------------

    async def add_job(
        self,
        name: str,
        cron_expression: str,
        task_prompt: str,
        skill_id: int | None = None,
        enabled: bool = True,
        agent_id: int | None = None,
    ) -> int:
        """创建定时任务。cron_expression 支持 cron / repeat 关键字 / every_N。返回 job_id。"""
        pool = getattr(PostgresClient, "pool", None)
        if not pool:
            return 0

        # 校验表达式
        if not _validate_expression(cron_expression):
            logger.error(f"无效的调度表达式: {cron_expression}")
            return 0

        # 写入 DB
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                """INSERT INTO agent_scheduled_tasks(name, cron_expression, task_prompt, skill_id, enabled, agent_id)
                   VALUES($1, $2, $3, $4, $5, $6) RETURNING id""",
                name, cron_expression, task_prompt, skill_id, enabled, agent_id,
            )
        job_id = int(row["id"]) if row else 0
        if not job_id:
            return 0

        # 注册到 APScheduler
        if enabled:
            try:
                trigger = build_trigger(cron_expression)
                self._scheduler.add_job(
                    _execute_job, trigger=trigger,
                    id=str(job_id),
                    kwargs={"job_id": job_id},
                )
            except Exception as e:
                logger.error(f"注册 APScheduler job 失败: id={job_id} error={e}")
                async with pool.acquire() as conn:
                    await conn.execute("DELETE FROM agent_scheduled_tasks WHERE id=$1", job_id)
                return 0

        return job_id

    async def cancel_job(self, job_id: int) -> bool:
        """禁用任务（DB 标记 + 从 APScheduler 移除）。"""
        pool = getattr(PostgresClient, "pool", None)
        if not pool:
            return False
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "UPDATE agent_scheduled_tasks SET enabled=false WHERE id=$1 AND enabled=true RETURNING id",
                job_id,
            )
        if row:
            try:
                self._scheduler.remove_job(str(job_id))
            except Exception:
                pass
            return True
        return False

    async def get_jobs(self, enabled: bool | None = None) -> list[dict]:
        pool = getattr(PostgresClient, "pool", None)
        if not pool:
            return []
        fields = (
            "id, name, cron_expression, task_prompt, skill_id, enabled, "
            "last_run_at, next_run_at, last_result, created_at"
        )
        if enabled is None:
            sql = f"SELECT {fields} FROM agent_scheduled_tasks ORDER BY created_at DESC"
            params: list[Any] = []
        else:
            sql = f"SELECT {fields} FROM agent_scheduled_tasks WHERE enabled=$1 ORDER BY created_at DESC"
            params = [enabled]
        async with pool.acquire() as conn:
            rows = await conn.fetch(sql, *params)
        result = []
        for row in rows:
            job = dict(row)
            for key in ("last_run_at", "next_run_at", "created_at"):
                if job.get(key) is not None:
                    job[key] = str(job[key])
            result.append(job)
        return result

    async def get_enabled_jobs(self) -> list[dict]:
        return await self.get_jobs(enabled=True)

    async def run_now(self, job_id: int) -> bool:
        """立即触发执行一个任务。"""
        pool = getattr(PostgresClient, "pool", None)
        if not pool:
            return False
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT id FROM agent_scheduled_tasks WHERE id=$1 AND enabled=true", job_id,
            )
        if not row:
            return False
        asyncio.create_task(_execute_job(job_id))
        return True
